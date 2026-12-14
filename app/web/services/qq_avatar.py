"""Read-only, authenticated QQ avatar projection. No client-supplied address or user ID."""

from __future__ import annotations

import asyncio
import secrets
import time
from typing import Any

import aiohttp
from aiohttp import web

_MAX_BYTES = 256 * 1024
_MAX_SIDE = 512
_TTL = 300
_RETRY = 20
_TIMEOUT = 3.0
_HEADERS = {
    "Cache-Control": "private, no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
_IMAGE_HOST = "https://q1.qlogo.cn/g"


def _valid_image(data: bytes, mime: str) -> bool:
    """Bound decode work. Browser decoding is a second, independent validity gate."""
    if not (32 <= len(data) <= _MAX_BYTES):
        return False
    if mime == "image/png":
        if not (
            data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            and data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82")
        ):
            return False
        w, h = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        return 0 < w <= _MAX_SIDE and 0 < h <= _MAX_SIDE and b"acTL" not in data
    if (
        mime != "image/jpeg"
        or not data.startswith(b"\xff\xd8\xff")
        or not data.endswith(b"\xff\xd9")
    ):
        return False
    pos = 2
    while pos + 9 < len(data) and data[pos] == 0xFF:
        marker = data[pos + 1]
        size = int.from_bytes(data[pos + 2 : pos + 4], "big")
        if size < 2 or pos + 2 + size > len(data):
            return False
        if marker in (0xC0, 0xC1, 0xC2):
            h = int.from_bytes(data[pos + 5 : pos + 7], "big")
            w = int.from_bytes(data[pos + 7 : pos + 9], "big")
            return size >= 8 and 0 < w <= _MAX_SIDE and 0 < h <= _MAX_SIDE
        if marker == 0xDA:
            break
        pos += size + 2
    return False


async def _download(account: int) -> tuple[str, bytes] | None:
    # Fixed QQ avatar origin and parameters used by the bundled NapCat QQ sign-in view.
    timeout = aiohttp.ClientTimeout(total=_TIMEOUT, connect=1.5)
    async with (
        aiohttp.ClientSession(
            timeout=timeout,
            trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),
            auto_decompress=False,
        ) as client,
        client.get(
            _IMAGE_HOST,
            params={"b": "qq", "nk": str(account), "s": "100"},
            allow_redirects=False,
            headers={"Accept": "image/jpeg, image/png", "Accept-Encoding": "identity"},
        ) as response,
    ):
        if response.status != 200 or response.content_type not in ("image/jpeg", "image/png"):
            return None
        if (response.content_length or 0) > _MAX_BYTES:
            return None
        data = bytearray()
        async for chunk in response.content.iter_chunked(16384):
            if len(data) + len(chunk) > _MAX_BYTES:
                return None
            data.extend(chunk)
        return response.content_type, bytes(data)


class QQAvatar:
    """A single connection-scoped memory entry; HEAD never contacts QQ."""

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self._session: tuple[object, int] | None = None
        self._stamp = ""
        self._value: tuple[str, bytes] | None = None
        self._until = 0.0
        self._lock = asyncio.Lock()

    def _sync(self) -> str:
        session = getattr(self.bot.adapter, "verified_login", None)
        if not self.bot.is_connected or not session or session[1] != self.bot.self_id:
            session = None
        if session is not None and (type(session[1]) is not int or not 0 < session[1] < 10**20):
            session = None
        if session is not self._session:
            self._session = session
            self._stamp = secrets.token_hex(16) if session else ""
            self._value = None
            self._until = 0
            self._lock = asyncio.Lock()
        if self._until and time.monotonic() >= self._until:
            self._stamp = secrets.token_hex(16) if session else ""
            self._value = None
            self._until = 0
        return self._stamp

    async def serve(self, request: web.Request) -> web.Response:
        def missing() -> web.Response:
            return web.Response(status=204, headers=_HEADERS)

        if request.query or request.headers.get("Sec-Fetch-Site") not in (
            None,
            "same-origin",
            "none",
        ):
            return missing()
        stamp = self._sync()
        if not stamp or (self._until and self._value is None):
            return missing()
        headers = {**_HEADERS, "X-Avatar-Generation": stamp}
        if request.method == "HEAD":
            return web.Response(status=200, headers=headers)
        if request.headers.get("X-Avatar-Generation") != stamp:
            return missing()
        async with self._lock:
            if self._sync() != stamp or self._session is None:
                return missing()
            if not self._until:
                try:
                    async with asyncio.timeout(_TIMEOUT + 0.5):
                        value = await _download(self._session[1])
                    if value and not _valid_image(value[1], value[0]):
                        value = None
                except Exception:
                    # Never log upstream URLs, request details, connection exceptions or IDs.
                    value = None
                if self._sync() != stamp:
                    return missing()
                self._value = value
                self._until = time.monotonic() + (_TTL if value else _RETRY)
            if not self._value:
                return missing()
            mime, body = self._value
            return web.Response(body=body, content_type=mime, headers=headers)
