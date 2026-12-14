"""The real Core's desktop control routes (production, not the prototype).

``POST /api/v1/desktop/shutdown`` exists because on Windows the GUI shell has no
console to send ``CTRL_BREAK`` to, while the Core only stops on SIGINT/SIGTERM:
the shell asks for a graceful stop over HTTP and then waits for its empty
confirmation.

``POST /api/v1/desktop/chat`` is the shell's own chat entry (v1.2 S4/S5): the
user types in the desktop window and the *same* Core conversation chain answers.
**It only serves the local first-party conversation** (``local:<person>``, the
same implementation as ``/api/v1/chat/first-party``): the caller must be the
configured owner, and a ``group_id`` is refused before anything is written
(审计 2026-11-26: the old group branch wrote fake ``group:<gid>`` history that
the 「消息」page then displayed). QQ conversations go through the QQ chain, never
through this route. It calls the real chain — ``sandbox.conversation_turn`` →
``commit_conversation_response`` → history — never ``behavior/test-response``
(which hard-codes ``user_id="0"``, skips recording and writes no ``conversations``
row: money spent, a usage row, and no chat). Identity comes from the validated
owner binding; another QQ number is refused with 400 and **never** creates or
merges a person.

Both routes are ordinary ``/api/v1`` routes, so the WebServer's session
middleware (401 without a session cookie) and its CSRF check (403 without
``X-CSRF-Token``) gate them before any handler runs.

This module lives under ``app/web/routes/`` on purpose: ``app/desktop/`` is the
isolated prototype package and must never be imported by production ``run.py``
(its own docstring says so). Keeping the desktop routes here preserves that
invariant and makes the candidate→main reflow independent of the prototype.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from aiohttp import web

from app.web.api.common import API_PREFIX, MAX_BODY_BYTES, bad_request, fail, ok, read_json
from app.web.api_errors import unavailable

_log = logging.getLogger("CatooBot.Web")

#: a QQ number as the protocol carries it (digits, no leading zero)
_QQ_ID = re.compile(r"[1-9][0-9]{4,19}")


def _body_reader(request: web.Request) -> Any:
    """Shared "empty body or exactly {}" guard for bodyless control routes."""

    async def _reject_body() -> web.Response | None:
        if request.content_length and request.content_length > MAX_BODY_BYTES:
            return fail(bad_request("请求体过大", code="request.too_large"), request=request)
        raw = await request.read()
        text = raw.strip()
        if not text:
            return None  # empty body
        try:
            obj = json.loads(text.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return fail(
                bad_request("控制路由不接受请求体", code="request.no_body_allowed"),
                request=request,
            )
        if obj == {}:
            return None  # exactly an empty JSON object
        return fail(
            bad_request("控制路由不接受请求体", code="request.no_body_allowed"),
            request=request,
        )

    return _reject_body


def register_desktop_routes(
    app: web.Application,
    *,
    lifecycle: Any,
    bot: Any = None,
) -> None:
    """Mount ``/api/v1/desktop/*`` on an already-built WebServer app.

    Shutdown: empty body (``{}`` tolerated); the only action is
    ``lifecycle.request_stop()``, deferred by a beat so the 200 leaves the socket
    first; a repeated call stays 200 and schedules no second stop.

    Chat: needs ``bot`` (the assembled Core). Without it the route answers 503
    instead of pretending, so a shell never gets a silent "empty reply".
    """
    scheduled = False

    async def shutdown(request: web.Request) -> web.Response:
        nonlocal scheduled
        rejected = await _body_reader(request)()
        if rejected is not None:
            return rejected
        if not scheduled:
            scheduled = True
            # Defer the actual stop by a beat so the 200 is flushed first.
            asyncio.get_running_loop().call_later(0.2, lifecycle.request_stop)
        return ok({"shutdown": "scheduled"}, request=request)

    app.router.add_post(f"{API_PREFIX}/desktop/shutdown", shutdown)

    async def chat(request: web.Request) -> web.Response:
        """One real conversation turn for the desktop window."""
        if bot is None:
            return fail(
                unavailable("内核未装配会话链（bot 不可用）", code="desktop.not_ready"),
                request=request,
            )
        body = await read_json(request, required=True)
        user_id = str(body.get("user_id") or "").strip()
        text = str(body.get("text") or "").strip()
        group_id = str(body.get("group_id") or "").strip()
        if not _QQ_ID.fullmatch(user_id):
            return fail(
                bad_request("user_id 必须是 QQ 号", code="request.invalid_field", field="user_id"),
                request=request,
            )
        if not text:
            return fail(
                bad_request("text 不能为空", code="request.invalid_field", field="text"),
                request=request,
            )
        if group_id:
            # 群聊不在这个入口（审计 2026-11-26）：带 ``group_id`` 时这一路既不校验
            # 主人也不校验群号，会把用户句和她的话写进 ``group:<gid>`` 的
            # ``conversations`` 并 ``save_turn``，于是「消息」页显示出一段并不存在的
            # 群记录。群聊走 QQ 那边自己的链路；这个入口只做本机第一方对话。
            return fail(
                bad_request(
                    "这个入口只做本机聊天；群聊请到 QQ 那边发",
                    code="chat.group_not_supported",
                    field="group_id",
                ),
                request=request,
            )

        # 本机第一方对话只有一条实现：`/chat/first-party` 与这里共用
        # ``app.conversation.first_party``，都落在 ``local:<person>``。
        # 以前这一路把回复写进 ``private:<qq>``，等于把本机聊天混进 QQ 私聊历史
        # ——「消息」页会把它当成 QQ 那边说的话（第 2 阶段要求两段分开）。
        from app.conversation.first_party import FirstPartyChatError, FirstPartyChatService

        service = FirstPartyChatService(bot)
        try:
            owner_qq, _person_id = service.resolve_owner()
        except FirstPartyChatError as exc:
            return fail(bad_request(exc.message, code=exc.code), request=request)
        if user_id != owner_qq:
            return fail(
                bad_request(
                    "这一页只认主人：换主人请到设置里改主人 QQ 号",
                    code="chat.not_owner",
                    field="user_id",
                ),
                request=request,
            )
        try:
            local = await service.send(text)
        except FirstPartyChatError as exc:
            return fail(bad_request(exc.message, code=exc.code), request=request)
        return ok(
            {
                "reply": str(local.get("reply") or ""),
                "person_id": str(local.get("person_id") or ""),
                "session_id": str(local.get("session_id") or ""),
                "turn_id": str(local.get("turn_id") or ""),
                "silent": bool(local.get("silent")),
                "silent_reason": str(local.get("silent_reason") or ""),
            },
            request=request,
        )

    app.router.add_post(f"{API_PREFIX}/desktop/chat", chat)
