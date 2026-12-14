"""High-level OneBot API surface used by Bot / plugins.

Every method funnels through :meth:`OneBotCaller.call_api` so echo matching,
timeouts and disconnect cleanup stay in one place. Messages accept
:class:`Message`, plain ``str`` or a single :class:`Segment` for convenience.
"""

from __future__ import annotations

from typing import Any, Protocol

from app.adapters.onebot_v11.models import SentMessageId
from app.message.message import Message
from app.message.segment import Segment


class OneBotCaller(Protocol):
    """Anything that can perform a raw OneBot API call (the server/connection)."""

    async def call_api(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any: ...


def _normalize_node(node: dict[str, Any]) -> dict[str, Any]:
    """One merged-forward node in OneBot 11 array form."""
    content = node.get("content", "")
    if isinstance(content, str):
        content = [{"type": "text", "data": {"text": content}}]
    elif not isinstance(content, list):
        content = [{"type": "text", "data": {"text": str(content)}}]
    return {
        "type": "node",
        "data": {
            "name": str(node.get("name", "")),
            "uin": str(node.get("uin", "")),
            "content": content,
        },
    }


def _serialize_message(message: Message | str | Segment) -> list[dict[str, Any]]:
    """Normalize user-provided message content into OneBot array format."""
    if isinstance(message, Message):
        return message.to_onebot()
    if isinstance(message, Segment):
        return [message.to_onebot()]
    if isinstance(message, str):
        return Message.text_message(message).to_onebot()
    raise TypeError(f"Unsupported message type: {type(message).__name__}")


def _sent_message_id(result: Any) -> int:
    raw = result.get("message_id") if isinstance(result, dict) else None
    valid = (isinstance(raw, int) and not isinstance(raw, bool)) or (
        isinstance(raw, str) and raw.removeprefix("-").isdigit()
    )
    value = int(raw) if valid and isinstance(raw, (int, str)) else -1
    return SentMessageId(
        value, confirmed=bool(valid and value not in (0, -1) and getattr(result, "confirmed", True))
    )


class BotApi:
    """Typed convenience wrapper over :class:`OneBotCaller`."""

    def __init__(self, caller: OneBotCaller) -> None:
        self._caller = caller

    async def call_api(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        return await self._caller.call_api(action, params, timeout)

    # ------------------------------------------------------------- messaging

    async def send_private_msg(self, user_id: int, message: Message | str | Segment) -> int:
        result = await self._caller.call_api(
            "send_private_msg",
            {"user_id": user_id, "message": _serialize_message(message)},
        )
        return _sent_message_id(result)

    async def send_group_msg(self, group_id: int, message: Message | str | Segment) -> int:
        result = await self._caller.call_api(
            "send_group_msg",
            {"group_id": group_id, "message": _serialize_message(message)},
        )
        return _sent_message_id(result)

    async def delete_msg(self, message_id: int) -> None:
        await self._caller.call_api("delete_msg", {"message_id": message_id})

    async def get_msg(self, message_id: int) -> dict[str, Any]:
        """Fetch one message (recall context, quote handling, moderation)."""
        result = await self._caller.call_api("get_msg", {"message_id": message_id})
        return dict(result) if isinstance(result, dict) else {}

    async def send_forward_msg(
        self,
        nodes: list[dict[str, Any]],
        *,
        group_id: int | None = None,
        user_id: int | None = None,
    ) -> int:
        """Send a merged-forward message (OneBot ``send_forward_msg``).

        Each node is ``{"name": str, "uin": str, "content": str | Message}``;
        the target follows the same rule as :meth:`send_msg`.
        """
        payload: dict[str, Any] = {"messages": [_normalize_node(node) for node in nodes]}
        if group_id is not None:
            payload["group_id"] = group_id
        elif user_id is not None:
            payload["user_id"] = user_id
        else:
            raise ValueError("send_forward_msg requires group_id or user_id")
        result = await self._caller.call_api("send_forward_msg", payload)
        return _sent_message_id(result)

    async def send_msg(
        self,
        message: Message | str | Segment,
        *,
        user_id: int | None = None,
        group_id: int | None = None,
    ) -> int:
        """Route by target: group_id wins if both are given."""
        if group_id is not None:
            return await self.send_group_msg(group_id, message)
        if user_id is not None:
            return await self.send_private_msg(user_id, message)
        raise ValueError("send_msg requires user_id or group_id")

    # ------------------------------------------------------------------ info

    async def get_login_info(self) -> dict[str, Any]:
        result = await self._caller.call_api("get_login_info")
        return dict(result) if isinstance(result, dict) else {}

    async def get_friend_list(self) -> list[dict[str, Any]]:
        result = await self._caller.call_api("get_friend_list")
        return list(result) if isinstance(result, list) else []

    async def get_group_info(self, group_id: int, no_cache: bool = False) -> dict[str, Any]:
        result = await self._caller.call_api(
            "get_group_info", {"group_id": group_id, "no_cache": no_cache}
        )
        return dict(result) if isinstance(result, dict) else {}

    async def get_group_list(self) -> list[dict[str, Any]]:
        result = await self._caller.call_api("get_group_list")
        return list(result) if isinstance(result, list) else []

    async def get_group_member_info(
        self, group_id: int, user_id: int, no_cache: bool = False
    ) -> dict[str, Any]:
        result = await self._caller.call_api(
            "get_group_member_info",
            {"group_id": group_id, "user_id": user_id, "no_cache": no_cache},
        )
        return dict(result) if isinstance(result, dict) else {}

    async def get_user_info(self, user_id: int) -> dict[str, Any]:
        """Nicely portable subset (NapCat supports get_stranger_info too)."""
        result = await self._caller.call_api(
            "get_stranger_info", {"user_id": user_id, "no_cache": False}
        )
        return dict(result) if isinstance(result, dict) else {}

    # ------------------------------------------------------------ QQ social

    async def send_like(self, user_id: int, times: int = 1) -> dict[str, Any]:
        """给好友主页点赞（NapCat/go-cqhttp 扩展 ``send_like``）。

        结果只有 retcode，无法反向确认「我赞了谁」，核验弱由调用方如实标 UNKNOWN。
        """
        result = await self._caller.call_api("send_like", {"user_id": user_id, "times": times})
        return dict(result) if isinstance(result, dict) else {}

    async def get_profile_like(self) -> list[dict[str, Any]]:
        """读取「谁赞了我」列表（NapCat/go-cqhttp 扩展 ``get_profile_like``）。

        仅作弱参考：它是**入站**点赞者列表，不是「我赞了谁」的反查，不能核验 send_like 生效。
        """
        result = await self._caller.call_api("get_profile_like")
        return list(result) if isinstance(result, list) else []

    async def send_qzone_msg(
        self,
        content: str,
        *,
        images: list[str] | None = None,
        ugc_right: int = 1,
        target_uins: list[int | str] | None = None,
    ) -> dict[str, Any]:
        """发表 QQ 空间说说（NapCat 扩展 ``send_qzone_msg``）。

        成功返回 ``{"tid": ...}`` —— tid 是服务端回执，也是后续 ``delete_qzone_msg`` 的凭据。
        查看权限 ``ugc_right``：1 所有人 / 4 好友 / 16 部分好友 / 64 仅自己 / 128 部分好友不可见。
        """
        params: dict[str, Any] = {"content": content, "ugc_right": ugc_right}
        if images:
            params["images"] = list(images)
        if target_uins:
            params["target_uins"] = [str(u) for u in target_uins]
        result = await self._caller.call_api("send_qzone_msg", params)
        return dict(result) if isinstance(result, dict) else {}

    async def delete_qzone_msg(self, tid: str) -> dict[str, Any]:
        """撤回自己发的 QQ 空间说说（NapCat 扩展 ``delete_qzone_msg``）。

        按 ``tid`` 删除；成功返回 ``{"success": True}``。只能删自己发的说说。
        """
        result = await self._caller.call_api("delete_qzone_msg", {"tid": str(tid)})
        return dict(result) if isinstance(result, dict) else {}
