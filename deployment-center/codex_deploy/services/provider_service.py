"""SSRF-hardened provider connectivity probing and model discovery service."""
from __future__ import annotations

import asyncio
import contextvars
import ipaddress
import json
import socket
import ssl
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Any, Final, Literal
from urllib.parse import urlsplit, urlunsplit

import httpcore
import httpx
from pydantic import BaseModel, Field, field_validator

from ..config import import_config_defaults
from ..security import redact

_CONFIG_DEFAULTS = import_config_defaults()

MAX_RESPONSE_BYTES: Final[int] = 2 * 1024 * 1024
MAX_PAGES: Final[int] = 20
REQUEST_TIMEOUT_SECONDS: Final[float] = 10.0
ANTHROPIC_VERSION: Final[str] = "2023-06-01"

FORBIDDEN_HOSTNAMES: Final[frozenset[str]] = frozenset(
    {
        "localhost",
        "metadata",
        "metadata.google.internal",
    }
)
FORBIDDEN_HOSTNAME_SUFFIXES: Final[tuple[str, ...]] = (
    ".localhost",
    ".local",
    ".internal",
)

DnsResolver = Callable[[str, int], Awaitable[Sequence[str]]]
SocketOption = (
    tuple[int, int, int]
    | tuple[int, int, bytes | bytearray]
    | tuple[int, int, None, int]
)

# Per-request pre-validated (hostname, port, public_ips) to prevent DNS rebinding TOCTOU.
_PINNED_IPS_VAR: contextvars.ContextVar[tuple[str, int, tuple[str, ...]] | None] = (
    contextvars.ContextVar("codex_deploy_provider_pinned_ips", default=None)
)


class ProviderServiceError(RuntimeError):
    """Domain validation or SSRF policy error mapped to HTTP 400."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class ProviderModelsRequest(BaseModel):
    """Request payload for testing provider connectivity and listing available models."""

    engine: Literal["codex", "claude"]
    base_url: str = Field(min_length=1, max_length=512)
    api_key: str = Field(min_length=1, max_length=4096)

    @field_validator("base_url")
    @classmethod
    def clean_base_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or any(ch.isspace() or ord(ch) < 32 or ch == "\x7f" for ch in cleaned):
            raise ValueError("Base URL 格式无效")
        return cleaned

    @field_validator("api_key")
    @classmethod
    def clean_api_key(cls, value: str) -> str:
        cleaned = value.strip()
        if (
            not cleaned
            or not cleaned.isascii()
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) >= 127 for ch in cleaned)
        ):
            raise ValueError("API Key 包含非法或非 ASCII 字符")
        return cleaned


def _safe_error(text: str, api_key: str) -> str:
    cleaned = redact(text, api_key)
    if api_key and api_key in cleaned:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    return cleaned.strip()[:300]


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if ``ip_obj`` is not a globally routable unicast public IP."""
    target: ipaddress.IPv4Address | ipaddress.IPv6Address = ip_obj
    if isinstance(target, ipaddress.IPv6Address) and target.ipv4_mapped is not None:
        target = target.ipv4_mapped
    return bool(
        target.is_private
        or target.is_loopback
        or target.is_link_local
        or target.is_multicast
        or target.is_reserved
        or target.is_unspecified
        or not target.is_global
    )


async def default_dns_resolver(hostname: str, port: int) -> list[str]:
    """Resolve ``hostname`` asynchronously via the running event loop."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            raw_ip = str(sockaddr[0])
            if "%" in raw_ip:
                raw_ip = raw_ip.split("%", 1)[0]
            ips.append(raw_ip)
    return ips


async def _resolve_and_verify_public_ips(
    dns_resolver: DnsResolver,
    hostname: str,
    port: int,
) -> tuple[str, ...]:
    """Resolve ``hostname`` once and assert every returned address is a public unicast IP."""
    try:
        resolved_ips = list(await dns_resolver(hostname, port))
    except OSError:
        raise ProviderServiceError(400, "域名无法解析，请检查中转站地址") from None
    if not resolved_ips:
        raise ProviderServiceError(400, "域名未解析到有效公网 IP 地址")

    validated: list[str] = []
    for ip_text in resolved_ips:
        try:
            addr = ipaddress.ip_address(ip_text)
        except ValueError:
            raise ProviderServiceError(400, "域名解析结果包含无效 IP 地址") from None
        if _is_forbidden_ip(addr):
            raise ProviderServiceError(
                400, "出于 SSRF 安全防护，禁止探测解析到内网、回环或云元数据地址的域名"
            )
        canonical = str(addr)
        if canonical not in validated:
            validated.append(canonical)
    return tuple(validated)


class _PinnedPublicNetworkBackend(httpcore.AsyncNetworkBackend):
    """SSRF-safe httpcore network backend pinning TCP sockets to pre-validated public IPs.

    Eliminates DNS rebinding (TOCTOU) by never letting the OS resolver re-query a
    hostname during TCP connection, while preserving the original hostname for
    TLS SNI, X.509 certificate verification, and HTTP ``Host`` headers.
    """

    def __init__(
        self,
        dns_resolver: DnsResolver,
        delegate: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._dns_resolver = dns_resolver
        self._delegate: httpcore.AsyncNetworkBackend = delegate or httpcore.AnyIOBackend()

    async def _resolve_public_ips(self, host: str, port: int) -> tuple[str, ...]:
        normalized = host.strip().lower().rstrip(".")
        if not normalized:
            raise ProviderServiceError(400, "Base URL 缺少有效主机名")

        try:
            literal_ip = ipaddress.ip_address(normalized)
        except ValueError:
            literal_ip = None
        if literal_ip is not None:
            if _is_forbidden_ip(literal_ip):
                raise ProviderServiceError(400, "出于 SSRF 安全防护，禁止探测内网、回环或保留 IP 地址")
            return (str(literal_ip),)

        if normalized in FORBIDDEN_HOSTNAMES or any(
            normalized.endswith(suffix) for suffix in FORBIDDEN_HOSTNAME_SUFFIXES
        ):
            raise ProviderServiceError(400, "出于 SSRF 安全防护，禁止探测本地或内网主机名")

        pinned = _PINNED_IPS_VAR.get()
        if pinned is not None and pinned[0] == normalized and pinned[1] == port and pinned[2]:
            return pinned[2]

        return await _resolve_and_verify_public_ips(self._dns_resolver, normalized, port)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        ips = await self._resolve_public_ips(host, port)
        last_exc: Exception | None = None
        for pinned_ip in ips:
            try:
                return await self._delegate.connect_tcp(
                    pinned_ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc
        raise httpcore.ConnectError("no validated public IP addresses available")  # pragma: no cover

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise ProviderServiceError(400, "出于 SSRF 安全防护，禁止探测本地 Unix Socket")

    async def sleep(self, seconds: float) -> None:
        await self._delegate.sleep(seconds)


class _PinnedPublicTransport(httpx.AsyncHTTPTransport):
    """AsyncHTTPTransport backed by a DNS-pinned, zero-keepalive SSRF-safe pool."""

    def __init__(
        self,
        network_backend: httpcore.AsyncNetworkBackend,
        *,
        verify: ssl.SSLContext | str | bool = True,
    ) -> None:
        super().__init__(verify=verify, trust_env=False, http1=True, http2=False, retries=0)
        ssl_context = httpx.create_ssl_context(verify=verify, trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=10,
            max_keepalive_connections=0,
            http1=True,
            http2=False,
            retries=0,
            network_backend=network_backend,
        )


def _validate_provider_url(raw_url: str) -> tuple[str, str, int, str, bool]:
    """Validate strict HTTPS URL syntax and static host/IP SSRF rules."""
    if any(ch.isspace() or ord(ch) < 32 or ch == "\x7f" for ch in raw_url):
        raise ProviderServiceError(400, "中转站地址不能包含空白或控制字符")
    parsed = urlsplit(raw_url)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ProviderServiceError(400, "中转站连通测试仅支持 HTTPS 地址")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ProviderServiceError(400, "Base URL 不能包含凭据、查询参数或片段")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ProviderServiceError(400, "Base URL 缺少有效主机名")

    try:
        port = 443 if parsed.port is None else parsed.port
    except ValueError:
        raise ProviderServiceError(400, "Base URL 端口无效") from None
    if port < 1 or port > 65535:
        raise ProviderServiceError(400, "Base URL 端口无效")

    if hostname in FORBIDDEN_HOSTNAMES or any(
        hostname.endswith(suffix) for suffix in FORBIDDEN_HOSTNAME_SUFFIXES
    ):
        raise ProviderServiceError(400, "出于 SSRF 安全防护，禁止探测本地或内网主机名")

    is_ip_literal = False
    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        is_ip_literal = True
        if _is_forbidden_ip(ip_obj):
            raise ProviderServiceError(400, "出于 SSRF 安全防护，禁止探测内网、回环或保留 IP 地址")

    normalized_path = parsed.path.rstrip("/")
    return parsed.netloc, hostname, port, normalized_path, is_ip_literal


def _build_candidate_urls(engine: Literal["codex", "claude"], netloc: str, base_path: str) -> list[str]:
    cleaned_path = base_path.rstrip("/")
    if cleaned_path.endswith("/v1"):
        paths = [f"{cleaned_path}/models", f"{cleaned_path[:-3]}/models"]
    elif engine == "codex":
        paths = [f"{cleaned_path}/models", f"{cleaned_path}/v1/models"]
    else:
        paths = [f"{cleaned_path}/v1/models", f"{cleaned_path}/models"]

    urls: list[str] = []
    for path in paths:
        normalized = path if path.startswith("/") else "/" + path
        url = urlunsplit(("https", netloc, normalized, "", ""))
        if url not in urls:
            urls.append(url)
    return urls


def _build_auth_headers(engine: Literal["codex", "claude"], api_key: str) -> list[dict[str, str]]:
    if engine == "codex":
        return [{"Authorization": f"Bearer {api_key}", "Accept": "application/json"}]
    return [
        {
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "Accept": "application/json",
        },
        {
            "Authorization": f"Bearer {api_key}",
            "anthropic-version": ANTHROPIC_VERSION,
            "Accept": "application/json",
        },
    ]


def _extract_model_page(payload: object) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Parse one page of provider ``/models`` response into normalized items + cursor info."""
    raw_entries: object
    has_more = False
    last_id: str | None = None

    if isinstance(payload, list):
        raw_entries = payload
    elif isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            raw_entries = payload["data"]
        elif isinstance(payload.get("models"), list):
            raw_entries = payload["models"]
        else:
            raise ValueError("中转站返回的模型列表格式无法识别")
        if payload.get("has_more") is True:
            raw_last = payload.get("last_id")
            if isinstance(raw_last, str) and raw_last.strip():
                has_more = True
                last_id = raw_last.strip()
    else:
        raise ValueError("中转站返回的模型列表格式无法识别")

    assert isinstance(raw_entries, list)
    items: list[dict[str, Any]] = []
    for entry in raw_entries:
        if isinstance(entry, str):
            model_id = entry.strip()
            if _CONFIG_DEFAULTS.is_valid_model_name(model_id):
                items.append({"id": model_id, "display_name": model_id})
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("available") is False or entry.get("enabled") is False:
            continue
        raw_id = entry.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raw_id = entry.get("model")
        if not isinstance(raw_id, str):
            continue
        model_id = raw_id.strip()
        if not _CONFIG_DEFAULTS.is_valid_model_name(model_id):
            continue
        raw_display = entry.get("display_name")
        display_name = (
            raw_display.strip() if isinstance(raw_display, str) and raw_display.strip() else model_id
        )
        item: dict[str, Any] = {
            "id": model_id,
            "display_name": display_name,
        }
        raw_types = entry.get("supported_endpoint_types")
        if isinstance(raw_types, list):
            item["supported_endpoint_types"] = [
                str(t).strip() for t in raw_types if isinstance(t, str) and t.strip()
            ]
        items.append(item)
    return items, has_more, last_id


class _UpstreamError(RuntimeError):
    """Internal typed error carrying a redacted user-facing Chinese failure reason."""


class ProviderModelsService:
    """Probes upstream Codex/Claude relay ``/models`` endpoints with strict SSRF protection."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        dns_resolver: DnsResolver | None = None,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
        timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self._dns_resolver: DnsResolver = dns_resolver or default_dns_resolver
        self._timeout_seconds = timeout_seconds
        self._owns_client = http_client is None
        if http_client is not None:
            self._client = http_client
        else:
            pinned_backend = _PinnedPublicNetworkBackend(
                self._dns_resolver,
                delegate=network_backend,
            )
            self._client = httpx.AsyncClient(
                transport=_PinnedPublicTransport(pinned_backend),
                timeout=httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, 6.0)),
                follow_redirects=False,
                trust_env=False,
            )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _read_page(
        self,
        url: str,
        headers: dict[str, str],
        params: dict[str, str] | None,
        api_key: str,
    ) -> tuple[int, object | None, str]:
        try:
            async with self._client.stream(
                "GET",
                url,
                headers=headers,
                params=params,
                follow_redirects=False,
                timeout=self._timeout_seconds,
            ) as resp:
                status_code = resp.status_code
                if 300 <= status_code < 400:
                    raise _UpstreamError(
                        f"中转站返回重定向响应（HTTP {status_code}），出于安全策略已拒绝跟随"
                    )
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        raise _UpstreamError("中转站模型列表响应超过 2 MiB 限制")
                    chunks.append(chunk)
                raw_bytes = b"".join(chunks)
        except (_UpstreamError, ProviderServiceError):
            raise
        except UnicodeEncodeError as exc:
            detail = _safe_error(f"UnicodeEncodeError: {exc.reason}", api_key)
            raise _UpstreamError(f"请求头包含非法或非 ASCII 字符：{detail}") from None
        except httpx.TimeoutException:
            raise _UpstreamError("连接中转站超时，请检查地址与网络连通性") from None
        except httpx.HTTPError as exc:
            detail = _safe_error(f"{type(exc).__name__}: {exc}", api_key)
            raise _UpstreamError(f"连接中转站失败：{detail}") from None

        if status_code != 200:
            snippet = _safe_error(raw_bytes.decode("utf-8", errors="replace"), api_key)[:160]
            return status_code, None, snippet

        try:
            parsed: object = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise _UpstreamError("中转站返回的模型列表不是有效 JSON") from None
        return status_code, parsed, ""

    async def fetch_models(self, req: ProviderModelsRequest) -> dict[str, Any]:
        """Validate SSRF rules, pin resolved public IPs, probe ``/models``, and return normalized models."""
        netloc, hostname, port, normalized_path, is_ip_literal = _validate_provider_url(req.base_url)
        if is_ip_literal:
            pinned_ips: tuple[str, ...] = (hostname,)
        else:
            pinned_ips = await _resolve_and_verify_public_ips(self._dns_resolver, hostname, port)

        candidate_urls = _build_candidate_urls(req.engine, netloc, normalized_path)
        header_variants = _build_auth_headers(req.engine, req.api_key)
        started = time.monotonic()

        def _elapsed_ms() -> int:
            return max(0, int((time.monotonic() - started) * 1000))

        def _fail(message: str) -> dict[str, Any]:
            return {
                "ok": False,
                "engine": req.engine,
                "latency_ms": _elapsed_ms(),
                "count": 0,
                "models": [],
                "items": [],
                "error": _safe_error(message, req.api_key),
            }

        last_error = "中转站未返回可用模型列表"
        pin_token = _PINNED_IPS_VAR.set((hostname, port, pinned_ips))
        try:
            for url in candidate_urls:
                path_not_found = False
                for idx, headers in enumerate(header_variants):
                    try:
                        status, payload, snippet = await self._read_page(url, headers, None, req.api_key)
                    except _UpstreamError as exc:
                        return _fail(str(exc))

                    if status in {404, 405}:
                        last_error = f"中转站未提供模型列表接口（HTTP {status}）"
                        path_not_found = True
                        break

                    if status in {401, 403}:
                        detail_part = f"：{snippet}" if snippet else ""
                        last_error = f"中转站鉴权失败（HTTP {status}），请检查 API Key{detail_part}"
                        if idx + 1 < len(header_variants):
                            continue
                        return _fail(last_error)

                    if status != 200:
                        detail_part = f"：{snippet}" if snippet else ""
                        return _fail(f"中转站返回异常状态（HTTP {status}）{detail_part}")

                    try:
                        page_items, has_more, last_id = _extract_model_page(payload)
                    except ValueError as exc:
                        return _fail(str(exc))

                    merged: dict[str, dict[str, Any]] = {}
                    for item in page_items:
                        merged.setdefault(item["id"], item)

                    seen_cursors: set[str] = set()
                    pages = 1
                    while has_more and last_id and pages < MAX_PAGES and last_id not in seen_cursors:
                        seen_cursors.add(last_id)
                        pages += 1
                        try:
                            next_status, next_payload, next_snippet = await self._read_page(
                                url,
                                headers,
                                {"after_id": last_id},
                                req.api_key,
                            )
                        except _UpstreamError as exc:
                            return _fail(str(exc))
                        if next_status != 200:
                            detail_part = f"：{next_snippet}" if next_snippet else ""
                            return _fail(f"拉取模型分页失败（HTTP {next_status}）{detail_part}")
                        try:
                            next_items, has_more, last_id = _extract_model_page(next_payload)
                        except ValueError as exc:
                            return _fail(str(exc))
                        for item in next_items:
                            merged.setdefault(item["id"], item)

                    sorted_items = sorted(merged.values(), key=lambda entry: str(entry["id"]))
                    return {
                        "ok": True,
                        "engine": req.engine,
                        "latency_ms": _elapsed_ms(),
                        "count": len(sorted_items),
                        "models": [str(item["id"]) for item in sorted_items],
                        "items": sorted_items,
                        "endpoint": url,
                    }

                if path_not_found:
                    continue
        finally:
            _PINNED_IPS_VAR.reset(pin_token)

        return _fail(last_error)
