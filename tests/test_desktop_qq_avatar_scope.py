"""Offline tests for QQ avatar scope and the upstream request contract."""

import asyncio
import base64
import logging
from types import SimpleNamespace

import pytest

from app.adapters.onebot_v11 import server
from app.web.services import qq_avatar

PATH = "/api/v1/identity/qq-avatar"
HEADER = "X-Avatar-Generation"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class Connection:
    def __init__(self, account, gate=None):
        self.account = account
        self.closed = False
        self.gate = gate

    async def call_api(self, action, timeout):
        assert action == "get_login_info"
        if self.gate:
            await self.gate.wait()
        return {"user_id": self.account}


def adapter():
    logger = logging.getLogger("preview.identity")
    logger.disabled = True
    return server.OneBotV11Server(None, logger=logger)


async def bind(target, account):
    target._connection = Connection(account)
    await target._resolve_login_info(target.connection)


@pytest.mark.asyncio
async def test_connection_generation():
    target = adapter()
    gate = asyncio.Event()
    old = Connection(10101, gate)
    target._connection = old
    task = asyncio.create_task(target._resolve_login_info(old))
    await asyncio.sleep(0)
    assert target.verified_login is None
    await bind(target, 20202)
    gate.set()
    await task
    assert target.verified_login == (target.connection, 20202)
    target._connection = Connection(30303)
    assert target.verified_login is None
    await target._resolve_login_info(target.connection)
    assert target.verified_login[1] == 30303
    target._connection.closed = True
    assert target.verified_login is None


@pytest.mark.asyncio
async def test_image_scope_stale_timeout_and_validation(monkeypatch):
    module = qq_avatar
    target = adapter()

    class Live:
        adapter = target
        is_connected = property(lambda self: target.connected)
        self_id = property(lambda self: target.self_id)

    store = module.QQAvatar(Live())

    def request(method="HEAD", stamp="", *, query=None, site="same-origin"):
        return SimpleNamespace(
            method=method, query=query or {}, headers={HEADER: stamp, "Sec-Fetch-Site": site}
        )

    async def check():
        return await store.serve(request())

    assert (await check()).status == 204
    await bind(target, 10101)
    assert (await store.serve(request(query={"id": "other"}))).status == 204
    assert (await store.serve(request(site="cross-site"))).status == 204
    stamp = (await check()).headers[HEADER]
    started = asyncio.Event()
    release = asyncio.Event()

    async def delayed(account):
        assert account == 10101
        started.set()
        await release.wait()
        return "image/png", PNG

    monkeypatch.setattr(module, "_download", delayed)
    old = asyncio.create_task(store.serve(request("GET", stamp)))
    await asyncio.wait_for(started.wait(), 1)
    await bind(target, 20202)
    current = (await check()).headers[HEADER]
    assert current != stamp
    release.set()
    assert (await old).status == 204
    assert (await store.serve(request("GET", stamp))).status == 204
    assert (await store.serve(request("GET"))).status == 204
    counts = []

    async def valid(account):
        counts.append(account)
        await asyncio.sleep(0.01)
        return "image/png", PNG

    monkeypatch.setattr(module, "_download", valid)
    replies = await asyncio.gather(*[store.serve(request("GET", current)) for _ in range(4)])
    assert counts == [20202]
    assert all(r.body == PNG and r.headers["Cache-Control"] == "private, no-store" for r in replies)
    target._connection.closed = True
    assert (await check()).status == 204
    assert store._value is None
    await bind(target, 20202)
    assert current != (await check()).headers[HEADER]
    for bad in (
        ("image/svg+xml", PNG),
        ("image/png", b"not an image"),
        ("image/png", PNG + b"x" * 262144),
        ("image/png", PNG[:16] + b"\x7f" * 4 + PNG[20:]),
    ):
        await bind(target, 30303)

        async def invalid(account, bad=bad):
            return bad

        monkeypatch.setattr(module, "_download", invalid)
        fresh = (await check()).headers[HEADER]
        assert (await store.serve(request("GET", fresh))).status == 204
        assert (await check()).status == 204

    async def timeout(account):
        await asyncio.sleep(5)

    monkeypatch.setattr(module, "_download", timeout)
    monkeypatch.setattr(module, "_TIMEOUT", 0.01)
    await bind(target, 40404)
    token = (await check()).headers[HEADER]
    assert (await asyncio.wait_for(store.serve(request("GET", token)), 1)).status == 204
    assert store._value is None


@pytest.mark.asyncio
async def test_source_contract_offline(monkeypatch):
    module = qq_avatar
    seen = []

    class Session:
        def __init__(self, **kwargs):
            assert not kwargs["trust_env"] and not kwargs["auto_decompress"]
            assert isinstance(kwargs["cookie_jar"], module.aiohttp.DummyCookieJar)
            assert kwargs["timeout"].total == 3.0

        def get(self, url, **kwargs):
            assert url == "https://q1.qlogo.cn/g"
            assert kwargs["params"] == {"b": "qq", "nk": "10101", "s": "100"}
            assert kwargs["allow_redirects"] is False
            assert set(kwargs["headers"]) == {"Accept", "Accept-Encoding"}
            seen.append(True)
            return fixture

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class Response:
        status = 200
        content_type = "image/png"
        content_length = len(PNG)
        chunks = [PNG]

        @property
        def content(self):
            return self

        async def iter_chunked(self, size):
            for chunk in self.chunks:
                yield chunk

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    fixture = Response()
    monkeypatch.setattr(module.aiohttp, "ClientSession", Session)
    assert await module._download(10101) == ("image/png", PNG)
    fixture.status = 302
    assert await module._download(10101) is None
    fixture.status = 200
    fixture.content_type = "image/svg+xml"
    assert await module._download(10101) is None
    fixture.content_type = "image/jpeg"
    fixture.content_length = 262145
    assert await module._download(10101) is None
    fixture.content_length = None
    fixture.chunks = [b"a" * 16384] * 17
    assert await module._download(10101) is None
    assert len(seen) == 5
