"""SSRF-hardened POST /codex-deploy/api/provider/models endpoint and service tests."""
from __future__ import annotations

import json
import logging
import ssl
from collections.abc import Callable, Iterable

import httpcore
import httpx
import pytest
from fastapi.testclient import TestClient

from codex_deploy.services.provider_service import (
    MAX_RESPONSE_BYTES,
    ProviderModelsRequest,
    ProviderModelsService,
    ProviderServiceError,
    _extract_model_page,
    _PinnedPublicNetworkBackend,
    _UpstreamError,
)

from .conftest import login_and_get_csrf


async def _public_dns(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


def _attach_service(
    client: TestClient,
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    dns_resolver: Callable[[str, int], object] | None = None,
) -> httpx.AsyncClient:
    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
        trust_env=False,
    )
    client.app.state.provider_service = ProviderModelsService(
        http_client=http_client,
        dns_resolver=dns_resolver or _public_dns,  # type: ignore[arg-type]
    )
    return http_client


def test_provider_models_requires_auth_and_csrf(center_client: TestClient) -> None:
    payload = {
        "engine": "codex",
        "base_url": "https://relay.example.com/v1",
        "api_key": "sk-test-auth-123456",
    }
    assert center_client.post("/codex-deploy/api/provider/models", json=payload).status_code == 401

    csrf = login_and_get_csrf(center_client)
    assert center_client.post("/codex-deploy/api/provider/models", json=payload).status_code == 403
    assert (
        center_client.post(
            "/codex-deploy/api/provider/models",
            json=payload,
            headers={"X-CSRF-Token": "wrong-" + csrf},
        ).status_code
        == 403
    )


def test_codex_bearer_probe_dedup_sort_filter_and_explicit_path(center_client: TestClient) -> None:
    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}
    seen_requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((str(request.url), request.headers.get("authorization", "")))
        if request.url.path == "/models":
            return httpx.Response(404, json={"error": "not found"})
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "gpt-6.2-sol", "display_name": "GPT 6.2 Sol", "supported_endpoint_types": ["responses"]},
                        {"id": "gpt-6.2-astra", "available": True},
                        {"id": "gpt-6.2-sol"},  # duplicate
                        {"id": "disabled-model", "available": False},
                        {"id": "off-model", "enabled": False},
                        {"id": "../evil-traversal"},
                        {"id": "bad model name"},
                        {"model": "opus[1m]", "display_name": "Opus 1M"},
                        "sonnet[1m]",
                    ]
                },
            )
        return httpx.Response(404)

    _attach_service(center_client, handler)
    resp = center_client.post(
        "/codex-deploy/api/provider/models",
        json={
            "engine": "codex",
            "base_url": "https://relay.example.com/v1/",
            "api_key": "sk-codex-probe-secret-999",
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True
    assert data["engine"] == "codex"
    assert isinstance(data["latency_ms"], int) and data["latency_ms"] >= 0
    assert data["models"] == ["gpt-6.2-astra", "gpt-6.2-sol", "opus[1m]", "sonnet[1m]"]
    assert data["count"] == 4
    assert data["endpoint"] == "https://relay.example.com/v1/models"
    items_by_id = {item["id"]: item for item in data["items"]}
    assert items_by_id["gpt-6.2-sol"]["display_name"] == "GPT 6.2 Sol"
    assert items_by_id["gpt-6.2-sol"]["supported_endpoint_types"] == ["responses"]
    assert items_by_id["opus[1m]"]["display_name"] == "Opus 1M"
    assert seen_requests == [
        ("https://relay.example.com/v1/models", "Bearer sk-codex-probe-secret-999"),
    ]


def test_catalog_capabilities_do_not_infer_support_from_model_name(center_client: TestClient) -> None:
    csrf = login_and_get_csrf(center_client)

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "GET" and req.url.path == "/v1/models"
        return httpx.Response(200, json={"models": [
            {"slug": "astra", "context_window": 272000, "max_context_window": 872000,
             "input_modalities": ["text", "image"], "supported_tools": ["image_generation"],
             "capabilities": {"tools": {"supported": False}, "untrusted": "do-not-echo"}},
            "opus[1m]",
            {"id": "unsupported", "supported_endpoint_types": ["messages"]},
        ]})

    _attach_service(center_client, handler)
    response = center_client.post(
        "/codex-deploy/api/provider/models",
        json={"engine": "codex", "base_url": "https://relay.example.com/v1", "api_key": "test-secret"},
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 200
    assert "do-not-echo" not in response.text
    data = response.json()
    assert data["models"] == ["astra", "opus[1m]"]
    known, unknown = data["items"]
    assert known["capabilities"] == {
        "context_window": 272000, "max_context_window": 872000, "max_input_tokens": None,
        "image_input": True, "image_generation": True, "tools": False,
    }
    assert "上限 872,000" in known["capability_summary"]
    assert all(field is None for field in unknown["capabilities"].values())


def test_invalid_model_ids_are_distinct_from_empty_or_protocol_filtered_lists() -> None:
    with pytest.raises(ValueError, match="provider.invalid_model_id"):
        _extract_model_page({"models": ["bad id", {"id": "../bad"}, None]}, "codex")
    assert _extract_model_page({"models": []}, "codex") == ([], False, None)
    incompatible = {"id": "other-model", "supported_endpoint_types": ["messages"]}
    assert _extract_model_page({"models": [incompatible]}, "codex") == ([], False, None)


def test_claude_x_api_key_single_path_no_credential_fallback_and_pagination(center_client: TestClient) -> None:
    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}

    # 1. Direct x-api-key with has_more + last_id pagination (2 pages) + path /v1/models.
    calls: list[tuple[str, str | None, str | None, str | None]] = []

    def paginated_handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            (
                str(request.url),
                request.headers.get("x-api-key"),
                request.headers.get("authorization"),
                request.headers.get("anthropic-version"),
            )
        )
        after_id = request.url.params.get("after_id")
        if after_id is None:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "claude-sonnet-4-6", "display_name": "Claude Sonnet 4.6"},
                        {"id": "claude-opus-4-6[1m]"},
                    ],
                    "has_more": True,
                    "last_id": "cursor-page-1",
                },
            )
        if after_id == "cursor-page-1":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "claude-haiku-4-5"},
                        {"id": "claude-sonnet-4-6"},
                    ],
                    "has_more": False,
                },
            )
        return httpx.Response(400)

    _attach_service(center_client, paginated_handler)
    r1 = center_client.post(
        "/codex-deploy/api/provider/models",
        json={
            "engine": "claude",
            "base_url": "https://anthropic.example.com",
            "api_key": "sk-ant-page-secret-111",
        },
        headers=headers,
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["ok"] is True
    assert d1["models"] == ["claude-haiku-4-5", "claude-opus-4-6[1m]", "claude-sonnet-4-6"]
    assert d1["count"] == 3
    assert len(calls) == 2
    assert calls[0][1] == "sk-ant-page-secret-111"
    assert calls[0][3] == "2023-06-01"
    assert "after_id=cursor-page-1" in calls[1][0]

    # A 404 must not move credentials to another path or authentication scheme.
    fallback_calls: list[tuple[str, bool, bool]] = []

    def fallback_handler(request: httpx.Request) -> httpx.Response:
        has_x_key = "x-api-key" in request.headers
        has_bearer = request.headers.get("authorization", "").startswith("Bearer ")
        fallback_calls.append((request.url.path, has_x_key, has_bearer))
        if request.url.path == "/v1/models":
            return httpx.Response(404)
        if request.url.path == "/models" and has_x_key:
            return httpx.Response(401, json={"error": "use bearer"})
        if request.url.path == "/models" and has_bearer:
            return httpx.Response(200, json={"models": ["sonnet", "opus[1m]"]})
        return httpx.Response(500)

    _attach_service(center_client, fallback_handler)
    r2 = center_client.post(
        "/codex-deploy/api/provider/models",
        json={
            "engine": "claude",
            "base_url": "https://relay-claude.example.com/v1",
            "api_key": "sk-ant-bearer-secret-222",
        },
        headers=headers,
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["ok"] is False and d2["code"] == "provider.not_found"
    assert d2["params"] == {"status": 404}
    assert fallback_calls == [("/v1/models", True, False)]


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://relay.example.com/v1",
        "ftp://relay.example.com/v1",
        "https://user:pass@relay.example.com/v1",
        "https://relay.example.com/v1?x=1",
        "https://relay.example.com/v1#frag",
        "https://relay.example.com:0/v1",
        "https://localhost/v1",
        "https://sub.localhost/v1",
        "https://printer.local/v1",
        "https://metadata.google.internal/v1",
        "https://127.0.0.1/v1",
        "https://10.0.0.1/v1",
        "https://172.16.0.1/v1",
        "https://192.168.1.10/v1",
        "https://169.254.169.254/latest/meta-data",
        "https://100.64.0.1/v1",
        "https://0.0.0.0/v1",
        "https://[::1]/v1",
        "https://[::ffff:127.0.0.1]/v1",
        "https://[::ffff:169.254.169.254]/v1",
    ],
)
def test_provider_models_ssrf_static_url_and_ip_blocks(
    center_client: TestClient,
    blocked_url: str,
) -> None:
    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}

    def forbid_network(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("SSRF-blocked URL must never trigger upstream network requests")

    _attach_service(center_client, forbid_network)
    resp = center_client.post(
        "/codex-deploy/api/provider/models",
        json={
            "engine": "codex",
            "base_url": blocked_url,
            "api_key": "sk-ssrf-secret-0001",
        },
        headers=headers,
    )
    assert resp.status_code == 400, (blocked_url, resp.status_code, resp.text)
    assert "sk-ssrf-secret-0001" not in resp.text


@pytest.mark.parametrize(
    "dns_ips",
    [
        ["127.0.0.1"],
        ["10.0.0.5"],
        ["169.254.169.254"],
        ["93.184.216.34", "169.254.169.254"],  # mixed public + metadata IP must STILL be rejected
        ["::ffff:127.0.0.1"],
        [],  # empty resolution must be rejected
    ],
)
def test_provider_models_ssrf_dns_rebinding_and_redirect_blocks(
    center_client: TestClient,
    dns_ips: list[str],
) -> None:
    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}

    async def evil_dns(_host: str, _port: int) -> list[str]:
        return dns_ips

    def forbid_network(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("DNS-blocked target must never open HTTP connection")

    _attach_service(center_client, forbid_network, dns_resolver=evil_dns)
    resp = center_client.post(
        "/codex-deploy/api/provider/models",
        json={
            "engine": "codex",
            "base_url": "https://rebind.example.com/v1",
            "api_key": "sk-dns-secret-9999",
        },
        headers=headers,
    )
    assert resp.status_code == 400
    assert "sk-dns-secret-9999" not in resp.text


def test_provider_models_blocks_redirects_oversize_timeout_and_redacts_api_key(
    center_client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}
    secret_key = "sk-test-provider-demo-xyz9"
    short_key = "k99"

    # 1. 302 redirect to localhost must NOT be followed.
    redirect_hits: list[str] = []

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        redirect_hits.append(str(request.url))
        return httpx.Response(302, headers={"Location": "http://127.0.0.1:9999/internal"})

    _attach_service(center_client, redirect_handler)
    r_redir = center_client.post(
        "/codex-deploy/api/provider/models",
        json={"engine": "codex", "base_url": "https://relay.example.com/v1", "api_key": secret_key},
        headers=headers,
    )
    assert r_redir.status_code == 200
    assert r_redir.json()["ok"] is False
    assert r_redir.json()["code"] == "provider.redirect" and r_redir.json()["params"] == {"status": 302}
    assert len(redirect_hits) == 1
    assert secret_key not in r_redir.text

    # 2. Upstream error echoing api_key (both long & short) must be completely redacted from response and logs.
    def leak_error_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            text=f"Unauthorized for Bearer {secret_key} and short={short_key}",
        )

    with caplog.at_level(logging.DEBUG):
        _attach_service(center_client, leak_error_handler)
        r_auth = center_client.post(
            "/codex-deploy/api/provider/models",
            json={"engine": "codex", "base_url": "https://relay.example.com/v1", "api_key": secret_key},
            headers=headers,
        )
        assert r_auth.status_code == 200
        assert r_auth.json()["ok"] is False
        assert r_auth.json()["code"] == "provider.auth" and r_auth.json()["params"] == {"status": 401}
        assert secret_key not in r_auth.text

        r_short = center_client.post(
            "/codex-deploy/api/provider/models",
            json={"engine": "codex", "base_url": "https://relay.example.com/v1", "api_key": short_key},
            headers=headers,
        )
        assert r_short.status_code == 200
        assert short_key not in r_short.text

    for rec in caplog.records:
        assert secret_key not in rec.getMessage()

    # 3. Upstream ConnectError containing api_key is redacted.
    def exception_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"dial failed with {secret_key}", request=request)

    _attach_service(center_client, exception_handler)
    r_exc = center_client.post(
        "/codex-deploy/api/provider/models",
        json={"engine": "codex", "base_url": "https://relay.example.com/v1", "api_key": secret_key},
        headers=headers,
    )
    assert r_exc.status_code == 200
    assert r_exc.json()["ok"] is False
    assert secret_key not in r_exc.text

    # 4. Timeout returns ok=False cleanly.
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    _attach_service(center_client, timeout_handler)
    r_to = center_client.post(
        "/codex-deploy/api/provider/models",
        json={"engine": "codex", "base_url": "https://relay.example.com/v1", "api_key": secret_key},
        headers=headers,
    )
    assert r_to.status_code == 200
    assert r_to.json()["ok"] is False
    assert r_to.json()["code"] == "provider.timeout"

    # 5. Response exceeding 2 MiB limit is rejected cleanly.
    def oversize_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 1024))

    _attach_service(center_client, oversize_handler)
    r_big = center_client.post(
        "/codex-deploy/api/provider/models",
        json={"engine": "codex", "base_url": "https://relay.example.com/v1", "api_key": secret_key},
        headers=headers,
    )
    assert r_big.status_code == 200
    assert r_big.json()["ok"] is False
    assert r_big.json()["code"] == "provider.too_large" and r_big.json()["params"] == {"mib": 2}

    # 6. Invalid JSON and control characters in api_key.
    _attach_service(center_client, lambda _req: httpx.Response(200, text="<html>not json</html>"))
    r_bad_json = center_client.post(
        "/codex-deploy/api/provider/models",
        json={"engine": "codex", "base_url": "https://relay.example.com/v1", "api_key": secret_key},
        headers=headers,
    )
    assert r_bad_json.status_code == 200
    assert r_bad_json.json()["ok"] is False
    assert r_bad_json.json()["code"] == "provider.invalid_json"

    r_ctrl = center_client.post(
        "/codex-deploy/api/provider/models",
        json={
            "engine": "codex",
            "base_url": "https://relay.example.com/v1",
            "api_key": "sk-bad\nsecret-line",
        },
        headers=headers,
    )
    assert r_ctrl.status_code == 422
    assert "sk-bad" not in r_ctrl.text


def test_provider_models_rejects_non_ascii_api_key_without_leaking_in_response_or_logs(
    center_client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Major-1: non-ASCII api_key returns 422 and never leaks to HTTP response or logs."""
    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}
    non_ascii_key = "sk-中文测试-123456"

    with caplog.at_level(logging.DEBUG):
        resp = center_client.post(
            "/codex-deploy/api/provider/models",
            json={
                "engine": "codex",
                "base_url": "https://relay.example.com/v1",
                "api_key": non_ascii_key,
            },
            headers=headers,
        )
    assert resp.status_code == 422
    assert non_ascii_key not in resp.text
    assert "中文测试" not in resp.text
    for rec in caplog.records:
        assert non_ascii_key not in rec.getMessage()
        assert "中文测试" not in rec.getMessage()


@pytest.mark.asyncio
async def test_read_page_catches_unicode_encode_error_and_redacts_secret() -> None:
    """Major-1 defense-in-depth: _read_page converts UnicodeEncodeError into redacted _UpstreamError."""
    raw_secret = "sk-中文秘密-987654"

    class RaisingClient:
        def stream(self, *_args: object, **_kwargs: object) -> object:
            raise UnicodeEncodeError("ascii", f"Bearer {raw_secret}", 10, 14, "ordinal not in range(128)")

    service = ProviderModelsService(
        http_client=RaisingClient(),  # type: ignore[arg-type]
        dns_resolver=_public_dns,
    )
    with pytest.raises(_UpstreamError) as exc_info:
        await service._read_page(
            "https://relay.example.com/v1/models",
            {"Authorization": f"Bearer {raw_secret}"},
            None,
            raw_secret,
        )
    assert raw_secret not in str(exc_info.value)
    assert "中文秘密" not in str(exc_info.value)
    assert str(exc_info.value) == "provider.invalid_key"


class _FakePinnedStream(httpcore.AsyncNetworkStream):
    """Minimal in-memory HTTP/1.1 AsyncNetworkStream recording TLS SNI and raw HTTP bytes."""

    def __init__(
        self,
        *,
        on_start_tls: Callable[[str | None], None],
        on_request: Callable[[bytes], bytes],
    ) -> None:
        self._on_start_tls = on_start_tls
        self._on_request = on_request
        self._response_buf = bytearray()

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self._on_start_tls(server_hostname)
        return self

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if not buffer:
            return
        self._response_buf.extend(self._on_request(buffer))

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if not self._response_buf:
            return b""
        chunk = bytes(self._response_buf[:max_bytes])
        del self._response_buf[:max_bytes]
        return chunk

    async def aclose(self) -> None:
        return None


class _RecordingBackend(httpcore.AsyncNetworkBackend):
    """Test delegate backend recording exact TCP peer IPs, TLS SNI hostnames, and HTTP Host headers."""

    def __init__(self, responses: list[dict[str, object]]) -> None:
        self._responses = list(responses)
        self.tcp_targets: list[tuple[str, int]] = []
        self.tls_hostnames: list[str | None] = []
        self.raw_requests: list[bytes] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[object] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.tcp_targets.append((host, port))

        def handle_req(raw: bytes) -> bytes:
            self.raw_requests.append(raw)
            body_obj = self._responses.pop(0)
            body = json.dumps(body_obj).encode("utf-8")
            return (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
                + body
            )

        return _FakePinnedStream(
            on_start_tls=self.tls_hostnames.append,
            on_request=handle_req,
        )

    async def sleep(self, seconds: float) -> None:
        return None


@pytest.mark.asyncio
async def test_provider_service_pins_validated_public_ip_against_dns_rebinding_and_preserves_sni_host() -> None:
    """Major-3: eliminate DNS rebinding TOCTOU by pinning TCP to validated IP while keeping SNI and Host."""
    dns_calls = 0

    async def rebinding_dns(host: str, port: int) -> list[str]:
        nonlocal dns_calls
        dns_calls += 1
        assert host == "rebind.example.com"
        assert port == 443
        if dns_calls == 1:
            return ["93.184.216.34"]
        # Second DNS lookup attempts to rebind to loopback!
        return ["127.0.0.1"]

    backend = _RecordingBackend(
        responses=[
            {"data": [{"id": "gpt-6.2-astra"}], "has_more": True, "last_id": "p1"},
            {"data": [{"id": "gpt-6.2-sol"}], "has_more": False},
        ]
    )
    service = ProviderModelsService(
        dns_resolver=rebinding_dns,
        network_backend=backend,
    )
    try:
        result = await service.fetch_models(
            ProviderModelsRequest(
                engine="codex",
                base_url="https://rebind.example.com/v1",
                api_key="sk-pin-test-123456",
            )
        )
    finally:
        await service.aclose()

    assert result["ok"] is True
    assert result["models"] == ["gpt-6.2-astra", "gpt-6.2-sol"]
    # Single DNS lookup only: second malicious 127.0.0.1 answer is never consulted.
    assert dns_calls == 1
    assert backend.tcp_targets == [("93.184.216.34", 443), ("93.184.216.34", 443)]
    assert backend.tls_hostnames == ["rebind.example.com", "rebind.example.com"]
    assert len(backend.raw_requests) == 2
    for raw_req in backend.raw_requests:
        assert b"Host: rebind.example.com\r\n" in raw_req

    # Direct backend safeguard: without pinned context, DNS resolving to 127.0.0.1 is blocked before TCP dial.
    delegate = _RecordingBackend(responses=[])
    pinned_backend = _PinnedPublicNetworkBackend(
        dns_resolver=rebinding_dns,  # dns_calls >= 2 -> returns 127.0.0.1
        delegate=delegate,
    )
    with pytest.raises(ProviderServiceError) as exc_info:
        await pinned_backend.connect_tcp("rebind.example.com", 443)
    assert exc_info.value.status_code == 400
    assert delegate.tcp_targets == []

    # Unix socket connections are unconditionally forbidden.
    with pytest.raises(ProviderServiceError) as unix_exc:
        await pinned_backend.connect_unix_socket("/var/run/docker.sock")
    assert unix_exc.value.status_code == 400

