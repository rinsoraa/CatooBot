"""OneBot API-only WebSocket status check. Never subscribe to events."""

import asyncio
import json
import re
import secrets
import socket
import time
from contextlib import asynccontextmanager

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException


class OneBotStatusProbe:
    def __init__(self) -> None:
        self._status = "offline"
        self._checked_at = 0.0

    @property
    def status(self) -> str:
        return self._status if time.monotonic() - self._checked_at < 8.0 else "offline"

    async def check(self, port: int | None, token: str | None) -> str:
        if port is None and token is None:
            result = "offline"
        elif (
            type(port) is not int
            or not 1024 <= port <= 65535
            or not isinstance(token, str)
            or not re.fullmatch(r"[0-9A-F]{64}", token)
        ):
            raise ValueError("invalid_onebot_status_target")
        else:
            result = "failed"
            try:
                async with asyncio.timeout(3):
                    # NapCat accepts the upgrade, then returns retcode 1403 and closes.
                    async with _open(port, None) as endpoint:
                        denied = json.loads(await endpoint.recv())
                    if (
                        isinstance(denied, dict)
                        and denied.get("status") == "failed"
                        and denied.get("retcode") == 1403
                    ):
                        async with _open(port, token) as endpoint:
                            echo = secrets.token_hex(12)
                            await endpoint.send(
                                json.dumps({"action": "get_status", "params": {}, "echo": echo})
                            )
                            if _confirmed(json.loads(await endpoint.recv()), echo):
                                result = "ready"
            except (WebSocketException, OSError, ValueError, TypeError, RecursionError):
                pass
        self._checked_at = time.monotonic()
        self._status = result
        return result


@asynccontextmanager
async def _open(port: int, token: str | None):
    # Preconnect a fixed numeric loopback socket. The WebSocket library gets no DNS or proxy route.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", port))
        headers = {"Authorization": f"Bearer {token}"} if token is not None else None
        async with connect(
            f"ws://127.0.0.1:{port}/api",
            sock=sock,
            additional_headers=headers,
            max_size=4096,
            max_queue=1,
            compression=None,
            ping_interval=None,
            close_timeout=0.25,
        ) as endpoint:
            yield endpoint


def _confirmed(message: object, echo: str) -> bool:
    if not isinstance(message, dict):
        return False
    data = message.get("data")
    return (
        "post_type" not in message
        and message.get("echo") == echo
        and message.get("status") == "ok"
        and type(message.get("retcode")) is int
        and message["retcode"] == 0
        and isinstance(data, dict)
        and data.get("online") is True
        and data.get("good") is True
    )
