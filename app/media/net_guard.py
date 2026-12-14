"""Remote media fetch guard (D30 — 网络层).

为什么需要它
------------
入站图片/表情包要下载才能做视觉理解，而下载是**唯一一处把外部 URL 变成我们进程里的
字节**的地方。此前的实现是 `httpx.AsyncClient(follow_redirects=True)` 直接 GET：
没有协议限制、没有主机白名单、不拦内网/环回/链路本地/云元数据地址、不限制重定向跳数、
不限制体积、不校验 content-type。任何一个 QQ 用户都能发一个指向 `169.254.169.254` 或
内网地址的“图片”，让 Bot 去访问并读到返回内容。

本模块把这件事收成**一条路**，并且每条限制都默认安全：

1. **协议**：默认只允许 ``https``（``allow_http`` 打开才放行 http）；
2. **主机**：DNS 解析后的**每一个** IP 都必须不是私网/环回/链路本地/保留/组播/未指定地址，
   且不在云元数据名单里；主机名字面量命中 ``localhost``/``metadata.*`` 等直接拒；
   可选 ``allowed_hosts`` 白名单（非空即只允许其中主机）；
3. **重定向**：关闭自动跟随，**逐跳**重新走完整校验（含 https→http 降级、跳数上限）；
4. **体积**：流式读取，超过 ``max_bytes`` 立刻中止（不是读完再比）；
5. **类型**：``content-type`` 必须在允许前缀内（默认只收 ``image/``）。

解析与建连绑定：每跳解析一次、全量校验后固定地址集合；底层 TCP 仅连接集合中的
数字 IP，HTTP URL/Host、TLS SNI 与证书校验仍使用原主机。每跳独立连接池，禁止代理、
环境代理和环境 CA 覆盖；任一配置/连接失败均不回退到普通域名连接。
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx
from httpcore._backends.auto import AutoBackend

#: 默认只允许 https。
ALLOWED_SCHEMES = frozenset({"https"})

#: 主机名字面量命中即拒（不是解析后判断，先拦名字）。
BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "metadata",
        "metadata.google.internal",
        "instance-data",
        "metadata.azure.com",
    }
)

#: 云元数据地址：即使它属于链路本地，也单独列出来，便于日志里一眼看出是攻击面。
METADATA_IPS = frozenset({"169.254.169.254", "100.100.100.200", "fd00:ec2::254"})

Resolver = Callable[[str, int], list[str]]


class MediaFetchRejected(Exception):
    """Raised when a URL or response violates the fetch policy."""

    def __init__(self, reason: str, *, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}{(': ' + detail) if detail else ''}")


@dataclass(frozen=True)
class FetchPolicy:
    """Every knob defaults to the safe side."""

    #: 非空时只允许这些主机（精确匹配，忽略大小写）。
    allowed_hosts: frozenset[str] = frozenset()
    allow_http: bool = False
    max_bytes: int = 8 * 1024 * 1024
    allowed_content_types: tuple[str, ...] = ("image/",)
    max_redirects: int = 3
    timeout_seconds: float = 15.0
    #: 关掉只用于单元测试里需要离线构造的场景；生产不要关。
    verify_dns: bool = True


def _is_blocked_ip(raw: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return True  # 解析不出 IP 就当作不可用
    if str(ip) in METADATA_IPS or getattr(ip, "scope_id", None) or not ip.is_global:
        return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def default_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    return sorted({str(info[4][0]) for info in infos})


def _host_from_url(parts: Any) -> str:
    return str(parts.hostname or "").strip().lower()


@dataclass(frozen=True)
class PinnedTarget:
    url: str
    host: str
    port: int
    ips: tuple[str, ...]


def resolve_target(
    url: str, policy: FetchPolicy, *, resolver: Resolver | None = None
) -> PinnedTarget:
    """Resolve once and retain exactly the validated addresses for TCP dialing."""
    text = str(url or "").strip()
    if not text:
        raise MediaFetchRejected("empty_url")
    parts = urlsplit(text)
    scheme = (parts.scheme or "").lower()
    schemes = set(ALLOWED_SCHEMES)
    if policy.allow_http:
        schemes.add("http")
    if scheme not in schemes:
        raise MediaFetchRejected("scheme_not_allowed", detail=scheme or "(missing)")
    host = _host_from_url(parts)
    if not host:
        raise MediaFetchRejected("host_missing")
    if host in BLOCKED_HOSTNAMES:
        raise MediaFetchRejected("host_blocked", detail=host)
    if policy.allowed_hosts and host not in {item.lower() for item in policy.allowed_hosts}:
        raise MediaFetchRejected("host_not_allowlisted", detail=host)

    if parts.username is not None or parts.password is not None:
        raise MediaFetchRejected("url_credentials_not_allowed")
    try:
        port = parts.port if parts.port is not None else (443 if scheme == "https" else 80)
        if not 1 <= port <= 65535:
            raise ValueError("invalid port")
        host = host.encode("idna").decode("ascii")
    except (ValueError, UnicodeError) as exc:
        raise MediaFetchRejected("invalid_url") from exc
    # IP 字面量直接判；域名先解析再逐个判（防止只拦字面量）。
    literal = None
    try:
        ipaddress.ip_address(host)
        literal = host
    except ValueError:
        literal = None
    ips = [literal] if literal else []
    if not literal and policy.verify_dns:
        try:
            ips = (resolver or default_resolver)(host, port)
        except Exception as exc:  # noqa: BLE001 - 解析失败按不可用处理
            raise MediaFetchRejected("dns_failed", detail=f"{type(exc).__name__}") from exc
    if not ips:
        raise MediaFetchRejected("dns_empty", detail=host)
    blocked = [ip for ip in ips if _is_blocked_ip(ip)]
    if blocked:
        # 一个域名解析出多个地址时，任意一个落在受限网段就整体拒绝：
        # 否则攻击者可以让域名同时解析到公网与私网，靠连接顺序赌一次。
        raise MediaFetchRejected("address_blocked", detail=",".join(sorted(blocked))[:120])
    return PinnedTarget(
        text, host, port, tuple(dict.fromkeys(str(ipaddress.ip_address(ip)) for ip in ips))
    )


def validate_url(url: str, policy: FetchPolicy, *, resolver: Resolver | None = None) -> str:
    """Compatibility API; production fetch retains the resolved PinnedTarget."""
    return resolve_target(url, policy, resolver=resolver).url


def _content_type_ok(content_type: str, policy: FetchPolicy) -> bool:
    value = str(content_type or "").split(";")[0].strip().lower()
    if not value:
        return False
    return any(value.startswith(prefix) for prefix in policy.allowed_content_types)


class PinnedBackend(httpcore.AsyncNetworkBackend):
    """Dial numeric validated IPs only; httpcore retains the original TLS hostname.

    No hostname is ever delegated to the real socket backend. A multi-IP failure
    may try the next member of the same validated set, never a fresh DNS answer.
    """

    def __init__(self, target: PinnedTarget, backend: Any = None) -> None:
        # Defense in depth: reject forged/empty targets, not just resolver results.
        if not target.ips or any(_is_blocked_ip(ip) for ip in target.ips):
            raise MediaFetchRejected("address_blocked")
        self.target = target
        self.backend = backend if backend is not None else AutoBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        observed = host.decode("ascii") if isinstance(host, bytes) else str(host)
        if observed.lower() != self.target.host.lower() or port != self.target.port:
            raise MediaFetchRejected("pinned_origin_mismatch")
        last = None
        for ip in self.target.ips:
            try:
                return await self.backend.connect_tcp(
                    host=ip,
                    port=port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
        raise MediaFetchRejected("pinned_connect_failed") from last

    async def connect_unix_socket(self, *args, **kwargs):
        raise MediaFetchRejected("unix_socket_not_allowed")

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


class PinnedTransport(httpx.AsyncHTTPTransport):
    """httpx 0.28 / httpcore 1.0 adapter with a fixed network backend.

    The inherited HTTPX request/response adapter uses ``_pool``; construct that
    pool explicitly instead of mutating its private backend or rewriting the URL.
    Interface compatibility is exercised by isolated in-memory HTTP/TLS tests.
    """

    def __init__(self, target: PinnedTarget, backend: Any = None) -> None:
        import certifi

        # Explicit trust store: SSL_CERT_FILE / SSL_CERT_DIR must not override it.
        context = ssl.create_default_context(cafile=certifi.where())
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=context,
            network_backend=PinnedBackend(target, backend),
            max_connections=1,
            max_keepalive_connections=0,
            retries=0,
            http1=True,
            http2=False,
        )


def _default_client_factory(policy: FetchPolicy, target: PinnedTarget):
    def factory():
        return httpx.AsyncClient(
            timeout=policy.timeout_seconds,
            follow_redirects=False,
            trust_env=False,
            transport=PinnedTransport(target),
        )

    return factory


async def safe_fetch(
    url: str,
    policy: FetchPolicy,
    *,
    client_factory: Callable[[], Any] | None = None,
    resolver: Resolver | None = None,
) -> tuple[bytes, str]:
    """Download one remote media object under ``policy`` (逐跳校验 + 流式限流)."""
    # client_factory is a test-only response seam; production always uses the
    # pinned transport. Never share a connection pool across redirect hops.
    current = str(url)
    for _hop in range(policy.max_redirects + 1):
        target = resolve_target(current, policy, resolver=resolver)
        factory = client_factory or _default_client_factory(policy, target)
        async with factory() as client, client.stream("GET", target.url) as response:
            if getattr(response, "is_redirect", False):
                location = (getattr(response, "headers", {}) or {}).get("location")
                if not location:
                    raise MediaFetchRejected("redirect_without_location")
                # 下一跳会重新走 validate_url：https→http 降级、跳数与私网都在那里拦。
                current = urljoin(current, str(location))
                continue
            response.raise_for_status()
            content_type = str(
                (getattr(response, "headers", {}) or {}).get("content-type", "") or ""
            )
            if not _content_type_ok(content_type, policy):
                raise MediaFetchRejected("content_type_not_allowed", detail=content_type[:80])
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > policy.max_bytes:
                    raise MediaFetchRejected("too_large", detail=f">{policy.max_bytes}")
                chunks.append(chunk)
            return b"".join(chunks), content_type
    raise MediaFetchRejected("too_many_redirects")
