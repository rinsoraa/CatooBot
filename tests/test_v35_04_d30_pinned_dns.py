"""DNS pinning through real HTTPX/httpcore adapters; in-memory sockets only.

No live DNS, Internet, private-network or metadata access. The injected backend
is the socket boundary; the HTTP parser, Host generation and TLS invocation are real.
"""

from __future__ import annotations

import socket
import ssl

import httpcore
import httpx
import pytest

from app.media import net_guard as guard

PUBLIC = "93.184.216.34"
OTHER = "1.1.1.1"


class MemoryStream(httpcore.AsyncNetworkStream):
    def __init__(self, response, *, tls_error=False):
        self.response = response
        self.writes = []
        self.tls = []
        self.closed = False
        self.tls_error = tls_error

    async def read(self, max_bytes, timeout=None):
        data, self.response = self.response[:max_bytes], self.response[max_bytes:]
        return data

    async def write(self, buffer, timeout=None):
        self.writes.append(buffer)

    async def aclose(self):
        self.closed = True

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.tls.append((ssl_context, server_hostname))
        if self.tls_error:
            raise httpcore.ConnectError("synthetic certificate verification failure")
        return self

    def get_extra_info(self, info):
        return None


class MemoryBackend:
    def __init__(self, streams, failures=()):
        self.streams = list(streams)
        self.failures = set(failures)
        self.calls = []

    async def connect_tcp(self, host, port, **kwargs):
        self.calls.append((host, port))
        if host in self.failures:
            raise httpcore.ConnectError("synthetic TCP failure")
        return self.streams.pop(0)


def image():
    return MemoryStream(
        b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nContent-Length: 3\r\nConnection: "
        b"close\r\n\r\nPNG"
    )


def redirect(location):
    return MemoryStream(
        (
            "HTTP/1.1 302 Found\r\nLocation: "
            + location
            + "\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        ).encode()
    )


@pytest.fixture(autouse=True)
def no_real_sockets(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("Real DNS/network is forbidden in this test")

    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(socket, "create_connection", denied)


def install(monkeypatch, streams, failures=()):
    backend = MemoryBackend(streams, failures)
    monkeypatch.setattr(guard, "AutoBackend", lambda: backend)
    return backend


async def test_dns_change_cannot_change_actual_tcp_destination(monkeypatch):
    stream = image()
    backend = install(monkeypatch, [stream])
    resolutions = []

    def rebind(host, port):
        resolutions.append((host, port))
        return [PUBLIC] if len(resolutions) == 1 else ["127.0.0.1"]

    data, _ = await guard.safe_fetch(
        "https://cdn.example:8443/a.png", guard.FetchPolicy(), resolver=rebind
    )
    assert data == b"PNG"
    assert resolutions == [("cdn.example", 8443)]
    assert backend.calls == [(PUBLIC, 8443)]
    assert b"Host: cdn.example:8443\r\n" in b"".join(stream.writes)
    context, sni = stream.tls[0]
    assert sni in ("cdn.example", b"cdn.example")
    assert context.check_hostname is True and context.verify_mode == ssl.CERT_REQUIRED
    assert stream.closed


@pytest.mark.parametrize(
    "addresses", [[PUBLIC, "10.0.0.1"], [PUBLIC, "169.254.169.254"], ["100.64.0.1"], ["::1"], []]
)
async def test_bad_or_mixed_dns_never_dials(monkeypatch, addresses):
    backend = install(monkeypatch, [])
    with pytest.raises(guard.MediaFetchRejected):
        await guard.safe_fetch(
            "https://cdn.example/a", guard.FetchPolicy(), resolver=lambda *_: addresses
        )
    assert backend.calls == []


async def test_multi_ip_fallback_uses_only_validated_numeric_set(monkeypatch):
    backend = install(monkeypatch, [image()], failures=[PUBLIC])
    data, _ = await guard.safe_fetch(
        "https://cdn.example/a", guard.FetchPolicy(), resolver=lambda *_: [PUBLIC, OTHER]
    )
    assert data == b"PNG"
    assert backend.calls == [(PUBLIC, 443), (OTHER, 443)]


async def test_all_ip_failures_do_not_fallback_to_hostname(monkeypatch):
    backend = install(monkeypatch, [], failures=[PUBLIC, OTHER])
    with pytest.raises(guard.MediaFetchRejected, match="pinned_connect_failed"):
        await guard.safe_fetch(
            "https://cdn.example/a", guard.FetchPolicy(), resolver=lambda *_: [PUBLIC, OTHER]
        )
    assert backend.calls == [(PUBLIC, 443), (OTHER, 443)]


async def test_redirect_repins_each_origin_preserves_each_host_and_sni(monkeypatch):
    first, second = redirect("https://other.example/b"), image()
    backend = install(monkeypatch, [first, second])
    seen = []

    def resolve(host, port):
        seen.append(host)
        return [PUBLIC if host == "cdn.example" else OTHER]

    assert (await guard.safe_fetch("https://cdn.example/a", guard.FetchPolicy(), resolver=resolve))[
        0
    ] == b"PNG"
    assert seen == ["cdn.example", "other.example"]
    assert backend.calls == [(PUBLIC, 443), (OTHER, 443)]
    assert b"Host: other.example\r\n" in b"".join(second.writes)
    assert second.tls[0][1] in ("other.example", b"other.example")


async def test_same_origin_redirect_rechecks_and_blocks_new_private_dns(monkeypatch):
    backend = install(monkeypatch, [redirect("/b")])
    answers = iter([[PUBLIC], ["10.0.0.1"]])
    with pytest.raises(guard.MediaFetchRejected, match="address_blocked"):
        await guard.safe_fetch(
            "https://cdn.example/a", guard.FetchPolicy(), resolver=lambda *_: next(answers)
        )
    assert backend.calls == [(PUBLIC, 443)]


async def test_tls_verification_failure_is_not_bypassed_or_retried_in_cleartext(monkeypatch):
    stream = image()
    stream.tls_error = True
    backend = install(monkeypatch, [stream])
    with pytest.raises(httpx.ConnectError, match="certificate verification"):
        await guard.safe_fetch(
            "https://cdn.example/a", guard.FetchPolicy(), resolver=lambda *_: [PUBLIC]
        )
    assert backend.calls == [(PUBLIC, 443)]
    assert stream.writes == []


async def test_environment_proxy_and_ca_overrides_are_ignored(monkeypatch):
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.setenv(name, "http://127.0.0.1:8888")
    monkeypatch.setenv("SSL_CERT_FILE", "nonexistent-hostile-ca.pem")
    monkeypatch.setenv("SSL_CERT_DIR", "nonexistent-hostile-ca-dir")
    stream = image()
    backend = install(monkeypatch, [stream])
    data, _ = await guard.safe_fetch(
        "https://cdn.example/a", guard.FetchPolicy(), resolver=lambda *_: [PUBLIC]
    )
    assert data == b"PNG" and backend.calls == [(PUBLIC, 443)]
    assert b"CONNECT " not in b"".join(stream.writes)
    assert stream.tls[0][0].verify_mode == ssl.CERT_REQUIRED


async def test_backend_rejects_unexpected_origin_and_unix_socket():
    backend = MemoryBackend([])
    pinned = guard.PinnedBackend(
        guard.PinnedTarget("https://cdn.example/a", "cdn.example", 443, (PUBLIC,)), backend
    )
    with pytest.raises(guard.MediaFetchRejected, match="pinned_origin_mismatch"):
        await pinned.connect_tcp("other.example", 443)
    with pytest.raises(guard.MediaFetchRejected, match="pinned_origin_mismatch"):
        await pinned.connect_tcp("cdn.example", 80)
    with pytest.raises(guard.MediaFetchRejected, match="unix_socket_not_allowed"):
        await pinned.connect_unix_socket("unused")
    assert backend.calls == []


async def test_explicit_http_uses_pinned_tcp_without_tls(monkeypatch):
    stream = image()
    backend = install(monkeypatch, [stream])
    assert (
        await guard.safe_fetch(
            "http://cdn.example/a", guard.FetchPolicy(allow_http=True), resolver=lambda *_: [PUBLIC]
        )
    )[0] == b"PNG"
    assert backend.calls == [(PUBLIC, 80)] and stream.tls == []


async def test_public_ipv6_is_passed_as_numeric_address(monkeypatch):
    ipv6 = "2606:4700:4700::1111"
    backend = install(monkeypatch, [image()])
    assert (
        await guard.safe_fetch(
            "https://cdn.example/a", guard.FetchPolicy(), resolver=lambda *_: [ipv6]
        )
    )[0] == b"PNG"
    assert backend.calls == [(ipv6, 443)]


async def test_dns_failure_and_disabled_resolution_fail_closed(monkeypatch):
    backend = install(monkeypatch, [])

    def fail(*_):
        raise OSError("synthetic DNS failure")

    with pytest.raises(guard.MediaFetchRejected, match="dns_failed"):
        await guard.safe_fetch("https://cdn.example/a", guard.FetchPolicy(), resolver=fail)
    with pytest.raises(guard.MediaFetchRejected, match="dns_empty"):
        await guard.safe_fetch(
            "https://cdn.example/a", guard.FetchPolicy(verify_dns=False), resolver=fail
        )
    assert backend.calls == []


@pytest.mark.parametrize("ips", [(), (PUBLIC, "127.0.0.1")])
def test_forged_pinned_target_is_rejected(ips):
    with pytest.raises(guard.MediaFetchRejected):
        guard.PinnedBackend(
            guard.PinnedTarget("https://cdn.example/a", "cdn.example", 443, ips), MemoryBackend([])
        )
