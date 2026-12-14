"""`/api/v1` 社交域：用户 / 群组 / 会话 / 关系 / 承诺 / 空间（WebUI v1.0 · W5 §7.2）。

路由只做「校验 → 调既有 Service」：

* 读走 :class:`~app.web.services.social_read.SocialReadService`（纯投影）；
* 用户画像写 ``AdminService.save_user_profile``；群参与开关写
  ``AdminService.set_group_participation``（与旧 ``POST /groups/toggle``
  共用同一条写入路径）；
* 概览薄薄地转发 ``SocialAdminService.dashboard()``。

所有写操作由会话中间件强制 CSRF（v1 路径不在豁免表里）。
"""

from __future__ import annotations

import json
from typing import Any

from aiohttp import web
from aiohttp.multipart import BodyPartReader

from app.conversation.first_party import (
    FirstPartyChatError,
    FirstPartyChatService,
    LocalAttachment,
    is_qq_session,
)
from app.sandbox.commitments import CommitmentStatus
from app.web.api.common import (
    API_PREFIX,
    bad_request,
    conflict,
    json_endpoint,
    not_found,
    ok,
    read_json,
    read_query_int,
    unavailable,
    unprocessable,
)
from app.web.routes.base import WebContext
from app.web.services.social_read import SocialReadService

#: PATCH /social/users/{person_id} 允许的字段
USER_PROFILE_FIELDS = frozenset({"nickname_override", "notes", "tags", "initiative_enabled"})

#: 承诺状态过滤的合法值（CommitmentStatus）
COMMITMENT_STATUSES = frozenset(status.value for status in CommitmentStatus)


class SocialApiRoutes(WebContext):
    """`/api/v1/social/*`（W5）。

    另外挂一组第一方对话：``/api/v1/chat/first-party/*``——本机「聊天」页用它，
    和 QQ 私聊分开存（``local:<person_id>``），见
    :mod:`app.conversation.first_party`。
    """

    _social_read_service: SocialReadService | None = None
    _first_party_chat: FirstPartyChatService | None = None

    def _social_read(self) -> SocialReadService:
        if self._social_read_service is None:
            self._social_read_service = SocialReadService(
                self._bot,
                admin=getattr(self, "_admin", None),
                social_admin=getattr(self, "_social_admin", None),
            )
        return self._social_read_service

    def _first_party(self) -> FirstPartyChatService:
        if self._first_party_chat is None:
            self._first_party_chat = FirstPartyChatService(self._bot)
        return self._first_party_chat

    # ------------------------------------------------------ first-party chat

    async def _v1_local_chat_messages(self, request: web.Request) -> web.Response:
        """本机「聊天」的历史：只有这一路，不与 QQ 私聊混。"""
        limit = read_query_int(request, "limit", default=80, minimum=1, maximum=200)
        try:
            payload = await self._first_party().history(limit=limit)
        except FirstPartyChatError as exc:
            raise unprocessable(exc.message, code=exc.code) from exc
        return ok(payload, request=request)

    async def _v1_local_chat_send(self, request: web.Request) -> web.Response:
        """说一句（可带一个表情或一个文件）、回一句；只落本机会话。

        body 两种写法都收：``JSON {text?, sticker_id?}`` 与 ``multipart``
        （``text`` / ``sticker_id`` / ``file``）。**识别一律在服务端做**：客户端
        传 ``media_context`` 会被拒（能塞描述就等于能伪造"她看到了什么"）。
        """
        try:
            text, sticker_id, attachment = await _read_chat_payload(request)
            payload = await self._first_party().send(
                text, sticker_id=sticker_id, attachment=attachment
            )
        except FirstPartyChatError as exc:
            # 拒绝原因（没填主人 / 多位主人 / 沙盒没起来 / 对不上档案 / 空话 /
            # 文件太大）必须作为 422 的中文说明回给页面，不能变成 500。
            raise unprocessable(exc.message, code=exc.code) from exc
        return ok(payload, request=request)

    async def _v1_local_chat_clear(self, request: web.Request) -> web.Response:
        """清空本机这段对话（``POST /chat/first-party/clear``，需 ``confirm=clear``）。

        会话 id 不接受调用方指定：由服务端按当前主人算出来（``local:<人物>``），
        所以「清到别人的那段」在这里没有入口——请求体里出现 ``session_id`` 直接
        400，免得有人以为它有用。QQ 服务器上的原消息不动，记忆与关系也不动，
        只删本机这段记录；回包只给条数，不给正文。
        """
        body = await read_json(request, required=False)
        if "session_id" in body:
            raise bad_request(
                "这一段由软件自己认，不用传会话标识",
                code="chat.session_id_not_accepted",
                field="session_id",
            )
        if str(body.get("confirm") or "") != "clear":
            raise bad_request(
                "清空本机这段记录要二次确认（confirm=clear）",
                code="chat.confirm_required",
                field="confirm",
            )
        try:
            payload = await self._first_party().clear()
        except FirstPartyChatError as exc:
            raise unprocessable(exc.message, code=exc.code) from exc
        return ok(payload, request=request)

    # ------------------------------------------------------------------ users

    async def _v1_social_users(self, request: web.Request) -> web.Response:
        query = request.query.get("q", "") or ""
        limit = read_query_int(request, "limit", default=50, minimum=1, maximum=200)
        offset = read_query_int(request, "offset", default=0, minimum=0, maximum=100_000)
        page = await self._social_read().users_page(query=query, limit=limit, offset=offset)
        return ok(page, request=request)

    async def _v1_social_user_detail(self, request: web.Request) -> web.Response:
        person_id = str(request.match_info["person_id"])
        data = await self._social_read().user_detail(person_id)
        if data is None:
            raise not_found(f"用户不存在：{person_id}", code="social.user_not_found")
        return ok(data, request=request)

    async def _v1_social_user_patch(self, request: web.Request) -> web.Response:
        person_id = str(request.match_info["person_id"])
        service = self._social_read()
        current = await service.user_detail(person_id)
        if current is None:
            raise not_found(f"用户不存在：{person_id}", code="social.user_not_found")
        body = await read_json(request)
        unknown = sorted(set(body) - USER_PROFILE_FIELDS)
        if unknown:
            raise unprocessable(f"不支持的字段：{unknown[0]}", field=unknown[0])
        person = current["person"]
        qq = str(person.get("qq") or "")
        if not qq:
            raise bad_request("该用户没有可写入的 QQ 标识", code="social.user_qq_missing")
        merged = self._merge_profile(person, body)
        await self._admin.save_user_profile(qq, merged)
        updated = await service.user_detail(person_id)
        assert updated is not None  # 刚更新过，用户必然存在
        return ok({"person": updated["person"]}, request=request)

    @staticmethod
    def _merge_profile(person: dict[str, Any], body: dict[str, Any]) -> dict[str, str]:
        """PATCH 语义：缺省字段沿用现值，绝不用空值覆盖已有资料。"""
        if "nickname_override" in body and not isinstance(body["nickname_override"], str):
            raise unprocessable("nickname_override 必须是字符串", field="nickname_override")
        if "notes" in body and not isinstance(body["notes"], str):
            raise unprocessable("notes 必须是字符串", field="notes")
        if "tags" in body and not isinstance(body["tags"], list):
            raise unprocessable("tags 必须是字符串数组", field="tags")
        if "initiative_enabled" in body and not isinstance(body["initiative_enabled"], bool):
            raise unprocessable("initiative_enabled 必须是布尔值", field="initiative_enabled")
        override = body.get("nickname_override", person.get("nickname_override") or "")
        notes = body.get("notes", person.get("notes") or "")
        tags = body.get("tags", person.get("tags") or [])
        if isinstance(person.get("initiative_enabled"), bool) and "initiative_enabled" not in body:
            enabled = person["initiative_enabled"]
        else:
            enabled = body.get("initiative_enabled", True)
        return {
            "nickname_override": str(override).strip(),
            "notes": str(notes),
            "tags": json.dumps([str(tag) for tag in tags], ensure_ascii=False),
            "initiative_enabled": "1" if enabled else "0",
        }

    # ----------------------------------------------------------------- groups

    async def _v1_social_groups(self, request: web.Request) -> web.Response:
        items = await self._admin.list_groups()
        return ok({"items": items, "count": len(items)}, request=request)

    async def _v1_social_group_recent_messages(self, request: web.Request) -> web.Response:
        group_id = request.match_info["group_id"]
        if not (
            group_id.isascii()
            and group_id.isdecimal()
            and not group_id.startswith("0")
            and 1 <= len(group_id) <= 20
        ):
            raise not_found("找不到这个群。", code="social.group_not_found")
        account = self._bot.self_id
        from app.conversation.topic_context import active_web_group_inbox

        assembler = active_web_group_inbox(self._bot)
        if not self._bot.is_connected or not account or assembler is None:
            raise unavailable("暂时收不到群消息。", code="social.group_feed_unavailable")
        monitor = getattr(getattr(self._bot, "social", None), "monitor", None)
        if monitor is not None and monitor.replay_pending(group_id):
            raise conflict("这段群消息暂时无法显示。", code="social.group_feed_withheld")
        items = assembler.web_recent(group_id, str(account))
        response = ok(
            {"session_id": f"group:{group_id}", "items": items, "count": len(items)},
            request=request,
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    async def _v1_social_group_patch(self, request: web.Request) -> web.Response:
        group_id = str(request.match_info["group_id"])
        body = await read_json(request)
        if "participation_enabled" not in body:
            raise unprocessable("缺少 participation_enabled", field="participation_enabled")
        enabled = body["participation_enabled"]
        if not isinstance(enabled, bool):
            raise unprocessable("participation_enabled 必须是布尔值", field="participation_enabled")
        await self._admin.set_group_participation(group_id, enabled)
        rows = await self._admin.list_groups()
        updated = next((row for row in rows if str(row.get("group_id")) == group_id), None)
        return ok(
            updated or {"group_id": group_id, "participation_enabled": enabled},
            request=request,
        )

    # --------------------------------------------------------------- sessions

    async def _v1_social_sessions(self, request: web.Request) -> web.Response:
        return ok(self._social_read().sessions(), request=request)

    async def _v1_social_sessions_recent(self, request: web.Request) -> web.Response:
        """会话列表（不含正文），复用 :meth:`AdminService.list_sessions`。

        只读，只回 ``session_id``/消息数/最近时间/类型，不吐任何消息正文。
        本机 ``local:*`` 由服务层白名单排掉（``admin.list_sessions``）：前端过滤
        只是把行藏起来，任何调用方照样读得到（审计 2026-11-26）。
        """
        sessions = await self._admin.list_sessions()
        return ok({"items": sessions, "count": len(sessions)}, request=request)

    async def _v1_social_session_messages(self, request: web.Request) -> web.Response:
        """单会话消息正文，等价 :meth:`AdminService.session_context`（只读）。

        复用既有 ``session_context()``（``id/role/content/created_at``，
        ``LIMIT 200``），不新写 SQL、不进任何检索、不改删除/清理语义。

        通道白名单：非 ``private:`` / ``group:`` 的 id 一律 404。本机那段不在这张
        表上被读出来——只回空列表等于"什么都不说"，负控过不去。
        """
        session_id = str(request.match_info["session_id"])
        if not is_qq_session(session_id):
            raise not_found(
                "这一段不在「消息」里：本机聊天到「聊天」页看",
                code="social.session_channel_not_allowed",
            )
        messages = await self._admin.session_context(session_id)
        return ok(
            {"session_id": session_id, "items": messages, "count": len(messages)},
            request=request,
        )

    # ------------------------------------------------------------ relations

    async def _v1_social_relationships(self, request: web.Request) -> web.Response:
        limit = read_query_int(request, "limit", default=50, minimum=1, maximum=200)
        items = await self._social_read().relationships(limit=limit)
        return ok({"items": items, "count": len(items)}, request=request)

    # ---------------------------------------------------------- commitments

    async def _v1_social_commitments(self, request: web.Request) -> web.Response:
        status = request.query.get("status", "") or ""
        person = request.query.get("person", "") or ""
        if status and status not in COMMITMENT_STATUSES:
            raise bad_request(f"未知的承诺状态：{status}", code="social.status_unknown")
        items = await self._social_read().commitments(status=status, person=person)
        return ok(
            {
                "items": items,
                "count": len(items),
                "status": status or None,
                "person": person or None,
            },
            request=request,
        )

    async def _v1_social_commitment_detail(self, request: web.Request) -> web.Response:
        commitment_id = str(request.match_info["commitment_id"])
        data = await self._social_read().commitment_detail(commitment_id)
        if data is None:
            raise not_found(f"承诺不存在：{commitment_id}", code="social.commitment_not_found")
        return ok(data, request=request)

    # --------------------------------------------------------------- spaces

    async def _v1_social_spaces(self, request: web.Request) -> web.Response:
        return ok(self._social_read().spaces(), request=request)

    # ------------------------------------------------------------- overview

    async def _v1_social_overview(self, request: web.Request) -> web.Response:
        social_admin = getattr(self, "_social_admin", None)
        data = await social_admin.dashboard() if social_admin is not None else {"enabled": False}
        return ok(data, request=request)

    # ----------------------------------------------------------- registration

    def _register_v1_social(self, app: web.Application) -> None:
        from app.web.services.qq_avatar import QQAvatar

        wrap = json_endpoint
        self._qq_avatar = QQAvatar(self._bot)
        app.router.add_get(f"{API_PREFIX}/identity/qq-avatar", wrap(self._qq_avatar.serve))
        app.router.add_get(f"{API_PREFIX}/social/users", wrap(self._v1_social_users))
        app.router.add_get(
            f"{API_PREFIX}/social/users/{{person_id}}", wrap(self._v1_social_user_detail)
        )
        app.router.add_patch(
            f"{API_PREFIX}/social/users/{{person_id}}", wrap(self._v1_social_user_patch)
        )
        app.router.add_get(f"{API_PREFIX}/social/groups", wrap(self._v1_social_groups))
        app.router.add_patch(
            f"{API_PREFIX}/social/groups/{{group_id}}", wrap(self._v1_social_group_patch)
        )
        app.router.add_get(
            f"{API_PREFIX}/social/groups/{{group_id}}/recent-messages",
            wrap(self._v1_social_group_recent_messages),
        )
        app.router.add_get(f"{API_PREFIX}/social/sessions", wrap(self._v1_social_sessions))
        app.router.add_get(
            f"{API_PREFIX}/social/sessions/recent", wrap(self._v1_social_sessions_recent)
        )
        app.router.add_get(
            f"{API_PREFIX}/social/sessions/{{session_id}}/messages",
            wrap(self._v1_social_session_messages),
        )
        app.router.add_get(
            f"{API_PREFIX}/social/relationships", wrap(self._v1_social_relationships)
        )
        app.router.add_get(f"{API_PREFIX}/social/commitments", wrap(self._v1_social_commitments))
        app.router.add_get(
            f"{API_PREFIX}/social/commitments/{{commitment_id}}",
            wrap(self._v1_social_commitment_detail),
        )
        app.router.add_get(f"{API_PREFIX}/social/spaces", wrap(self._v1_social_spaces))
        app.router.add_get(f"{API_PREFIX}/social/overview", wrap(self._v1_social_overview))
        # 第一方「聊天」：本机会话，独立于 QQ 私聊
        app.router.add_get(
            f"{API_PREFIX}/chat/first-party/messages", wrap(self._v1_local_chat_messages)
        )
        app.router.add_post(
            f"{API_PREFIX}/chat/first-party/messages", wrap(self._v1_local_chat_send)
        )
        app.router.add_post(f"{API_PREFIX}/chat/first-party/clear", wrap(self._v1_local_chat_clear))


#: 本机上传的粗上限（与视频那一档对齐），超过就在读完之前先拒
_CHAT_UPLOAD_CEILING = 64 * 1024 * 1024


async def _read_capped(part: Any, cap: int) -> bytes:
    """按块读一个 multipart part，**边读边算**大小：超了立刻停，不先收完再比。"""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await part.read_chunk(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > cap:
            raise FirstPartyChatError(
                "chat.file_too_large", f"文件太大了（上限 {cap // (1024 * 1024)} MB）"
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_chat_payload(
    request: web.Request,
) -> tuple[str, str, LocalAttachment | None]:
    """把这一条读成 ``(text, sticker_id, attachment)``。

    ``JSON`` 与 ``multipart`` 两种都收；``media_context`` 一律拒——识别归服务端，
    客户端能塞描述就等于能伪造"她看到了什么"（这一轮的提示内容）。
    """
    content_type = str(request.content_type or "")
    if content_type.startswith(("multipart/", "application/x-www-form-urlencoded")):
        if request.content_length and request.content_length > _CHAT_UPLOAD_CEILING + 8192:
            raise FirstPartyChatError(
                "chat.file_too_large",
                f"文件太大了（上限 {_CHAT_UPLOAD_CEILING // (1024 * 1024)} MB）",
            )
        text = ""
        sticker_id = ""
        attachment: LocalAttachment | None = None
        reader = await request.multipart() if content_type.startswith("multipart/") else None
        if reader is not None:
            async for part in reader:
                if not isinstance(part, BodyPartReader):
                    raise bad_request("不支持嵌套的聊天附件", code="chat.multipart_nested")
                name = str(part.name or "")
                if name == "media_context":
                    raise bad_request(
                        "这一轮的识别由服务端完成，不用传它",
                        code="chat.media_context_not_accepted",
                        field="media_context",
                    )
                if name == "file":
                    data = await _read_capped(part, _CHAT_UPLOAD_CEILING)
                    attachment = LocalAttachment(
                        filename=str(part.filename or ""),
                        data=data,
                        content_type=str(part.headers.get("Content-Type", "")),
                    )
                    continue
                if name == "text":
                    text = str(await part.text() or "").strip()
                elif name == "sticker_id":
                    sticker_id = str(await part.text() or "").strip()
        else:
            form = await request.post()
            text = str(form.get("text") or "").strip()
            sticker_id = str(form.get("sticker_id") or "").strip()
            if "media_context" in form:
                raise bad_request(
                    "这一轮的识别由服务端完成，不用传它",
                    code="chat.media_context_not_accepted",
                    field="media_context",
                )
        return text, sticker_id, attachment

    body = await read_json(request, required=True)
    if "media_context" in body:
        raise bad_request(
            "这一轮的识别由服务端完成，不用传它",
            code="chat.media_context_not_accepted",
            field="media_context",
        )
    return (
        str(body.get("text") or "").strip(),
        str(body.get("sticker_id") or "").strip(),
        None,
    )
