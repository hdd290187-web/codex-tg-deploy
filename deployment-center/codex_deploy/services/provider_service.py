"""SSRF-hardened provider connectivity probing and model discovery service."""
from __future__ import annotations

import asyncio
import contextvars
import ipaddress
import json
import re
import socket
import ssl
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import asdict
from typing import Any, Final, Literal
from urllib.parse import urlsplit, urlunsplit

import httpcore
import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..config import resolve_endpoint, validated_base_url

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

    model_config = ConfigDict(extra="forbid")
    engine: Literal["codex", "claude"]
    auth_mode: Literal["official", "custom"] | None = None
    base_url: str = Field(default="", max_length=512)
    api_key: str = Field(min_length=1, max_length=4096, repr=False)

    @field_validator("base_url")
    @classmethod
    def clean_base_url(cls, value: str) -> str:
        cleaned = value.strip()
        if any(ch.isspace() or ord(ch) < 32 or ch == "\x7f" for ch in cleaned):
            raise ValueError("provider.invalid_url")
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
            raise ValueError("provider.invalid_key")
        return cleaned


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
        raise ProviderServiceError(400, "provider.blocked") from None
    if not resolved_ips:
        raise ProviderServiceError(400, "provider.blocked")

    validated: list[str] = []
    for ip_text in resolved_ips:
        try:
            addr = ipaddress.ip_address(ip_text)
        except ValueError:
            raise ProviderServiceError(400, "provider.blocked") from None
        if _is_forbidden_ip(addr):
            raise ProviderServiceError(400, "provider.blocked")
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
            raise ProviderServiceError(400, "provider.blocked")

        try:
            literal_ip = ipaddress.ip_address(normalized)
        except ValueError:
            literal_ip = None
        if literal_ip is not None:
            if _is_forbidden_ip(literal_ip):
                raise ProviderServiceError(400, "provider.blocked")
            return (str(literal_ip),)

        if normalized in FORBIDDEN_HOSTNAMES or any(
            normalized.endswith(suffix) for suffix in FORBIDDEN_HOSTNAME_SUFFIXES
        ):
            raise ProviderServiceError(400, "provider.blocked")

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
        raise ProviderServiceError(400, "provider.blocked")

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
    try:
        parsed = urlsplit(validated_base_url(raw_url))
    except ValueError:
        raise ProviderServiceError(400, "provider.blocked") from None
    if parsed.scheme != "https":
        raise ProviderServiceError(400, "provider.blocked")
    hostname = parsed.hostname or ""
    port = parsed.port or 443

    if hostname in FORBIDDEN_HOSTNAMES or any(
        hostname.endswith(suffix) for suffix in FORBIDDEN_HOSTNAME_SUFFIXES
    ):
        raise ProviderServiceError(400, "provider.blocked")

    is_ip_literal = False
    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        is_ip_literal = True
        if _is_forbidden_ip(ip_obj):
            raise ProviderServiceError(400, "provider.blocked")

    normalized_path = parsed.path.rstrip("/")
    return parsed.netloc, hostname, port, normalized_path, is_ip_literal


def _catalog_url(engine: str, netloc: str, base_path: str) -> str:
    # Respect the exact path selected by the operator, even on 401/404.
    prefix = base_path.rstrip("/")
    if engine == "claude" and not prefix.endswith("/v1"):
        prefix += "/v1"
    return urlunsplit(("https", netloc, f"{prefix}/models", "", ""))


def _build_auth_headers(engine: str, api_key: str) -> dict[str, str]:
    if engine == "codex":
        return {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    return {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION, "Accept": "application/json"}


def _extract_model_page(payload: object, engine: str) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Parse one page of provider ``/models`` response into normalized items + cursor info."""
    # The deployment center adds gateway/ to its import path during config initialization.
    from codex_tg.models import ProviderModel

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
            raise ValueError("provider.invalid_response")
        if payload.get("has_more") is True:
            raw_last = payload.get("last_id")
            if not isinstance(raw_last, str) or not raw_last.strip():
                raise ValueError("provider.pagination")
            has_more = True
            last_id = raw_last.strip()
    else:
        raise ValueError("provider.invalid_response")

    assert isinstance(raw_entries, list)
    items: list[dict[str, Any]] = []
    has_valid_id = False
    for entry in raw_entries:
        model = ProviderModel.from_catalog(entry)
        if model is None:
            continue
        has_valid_id = True
        if not ProviderModel.supports_engine(engine, entry):
            continue
        item: dict[str, Any] = {
            "id": model.model,
            "display_name": model.display_name,
            "capabilities": asdict(model.capabilities),
            "capability_summary": model.capabilities.summary(),
        }
        raw_types = entry.get("supported_endpoint_types") if isinstance(entry, dict) else None
        if isinstance(raw_types, list):
            item["supported_endpoint_types"] = [
                str(t).strip() for t in raw_types if isinstance(t, str) and t.strip()
            ]
        items.append(item)
    if raw_entries and not has_valid_id:
        raise ValueError("provider.invalid_model_id")
    return items, has_more, last_id


class _UpstreamError(RuntimeError):
    """Internal code with safe parameters only."""

    def __init__(self, code: str, **params: int) -> None:
        super().__init__(code)
        self.params = params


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
                headers={**headers, "Accept-Encoding": "identity", "Cookie": ""},
                params=params,
                follow_redirects=False,
                timeout=self._timeout_seconds,
            ) as resp:
                status_code = resp.status_code
                if 300 <= status_code < 400:
                    raise _UpstreamError("provider.redirect", status=status_code)
                if status_code != 200:
                    return status_code, None, ""
                if resp.headers.get("content-encoding", "identity").lower() != "identity":
                    raise _UpstreamError("provider.invalid_response")
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        raise _UpstreamError("provider.too_large", mib=MAX_RESPONSE_BYTES // 1024**2)
                    chunks.append(chunk)
                raw_bytes = b"".join(chunks)
        except UnicodeEncodeError:
            raise _UpstreamError("provider.invalid_key") from None
        except httpx.TimeoutException:
            raise _UpstreamError("provider.timeout") from None
        except httpx.HTTPError:
            raise _UpstreamError("provider.failed") from None
        try:
            parsed: object = json.loads(raw_bytes.decode("utf-8"))
        except (ValueError, RecursionError):
            raise _UpstreamError("provider.invalid_json") from None
        return status_code, parsed, ""

    async def fetch_models(self, req: ProviderModelsRequest) -> dict[str, Any]:
        """Bound the whole discovery request, including pagination, DNS and slow responses."""
        try:
            return await asyncio.wait_for(self._fetch_catalog(req), timeout=self._timeout_seconds)
        except asyncio.TimeoutError:
            raise ProviderServiceError(400, "provider.timeout") from None

    async def _fetch_catalog(self, req: ProviderModelsRequest) -> dict[str, Any]:
        try:
            base = validated_base_url(req.base_url) if req.base_url else ""
            _, base = resolve_endpoint(req.engine, req.auth_mode, base, req.api_key)
        except ValueError:
            raise ProviderServiceError(400, "provider.blocked") from None
        netloc, hostname, port, normalized_path, is_ip_literal = _validate_provider_url(base)
        if is_ip_literal:
            pinned_ips: tuple[str, ...] = (hostname,)
        else:
            pinned_ips = await _resolve_and_verify_public_ips(self._dns_resolver, hostname, port)

        url = _catalog_url(req.engine, netloc, normalized_path)
        headers = _build_auth_headers(req.engine, req.api_key)
        started = time.monotonic()

        def _elapsed_ms() -> int:
            return max(0, int((time.monotonic() - started) * 1000))

        def _fail(code: str, **params: int) -> dict[str, Any]:
            return {
                "ok": False, "engine": req.engine, "latency_ms": _elapsed_ms(),
                "count": 0, "models": [], "items": [], "error": code, "code": code, "params": params,
            }

        pin_token = _PINNED_IPS_VAR.set((hostname, port, pinned_ips))
        try:
            merged: dict[str, dict[str, Any]] = {}
            seen_cursors: set[str] = set()
            params = None
            for _page in range(MAX_PAGES):
                try:
                    status, payload, _ = await self._read_page(url, headers, params, req.api_key)
                except _UpstreamError as exc:
                    return _fail(str(exc), **exc.params)
                if status in {404, 405}:
                    return _fail("provider.not_found", status=status)
                if status in {401, 403}:
                    return _fail("provider.auth", status=status)
                if status != 200:
                    return _fail("provider.failed", status=status)
                try:
                    items, has_more, cursor = _extract_model_page(payload, req.engine)
                except (ValueError, TypeError, OverflowError, RecursionError):
                    return _fail("provider.invalid_response")
                # Never return reflected secrets as catalog entries or pagination markers.
                if any(req.api_key in value for item in items for value in (
                    item["id"], item["display_name"], *item.get("supported_endpoint_types", ()),
                )):
                    return _fail("provider.invalid_response")
                for item in items:
                    merged.setdefault(item["id"], item)
                if not has_more:
                    ordered = sorted(merged.values(), key=lambda entry: str(entry["id"]))
                    return {
                        "ok": True, "engine": req.engine, "latency_ms": _elapsed_ms(),
                        "count": len(ordered), "models": [str(item["id"]) for item in ordered],
                        "items": ordered, "endpoint": url,
                    }
                if (not cursor or cursor in seen_cursors or req.api_key in cursor
                        or not re.fullmatch(r"[A-Za-z0-9_./:+~-]{1,256}", cursor)):
                    return _fail("provider.pagination")
                seen_cursors.add(cursor)
                params = {"after_id": cursor}
            return _fail("provider.pagination")
        finally:
            _PINNED_IPS_VAR.reset(pin_token)
