"""Core-owned message event processing that is not command dispatch.

v0.1 responsibilities: log incoming messages (DEBUG shows raw JSON, INFO a
one-line summary) and upsert user/group rows into SQLite. AI and other
features must join as plugins subscribing to the event bus instead.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from app.message.event import MessageEvent
from app.sandbox.prompt_trace import bind_trace_log_mask, log_mask_for_bindings
from app.utils.narrator import narrate

if TYPE_CHECKING:
    from app.core.bot import Bot


class CoreRouter:
    def __init__(self, bot: Bot) -> None:
        self._bot = bot
        self._log = bot.log
        # The mask is resolved on *every* call, not bound once at construction:
        # a 「主人」 saved while the process runs must start masking at once, and an
        # empty/unreadable binding list must fail closed instead of printing the
        # sender's QQ in the clear (audit 2026-11-25 高危②, 隐私红线).
        self._qq_mask = self._live_qq_mask
        bind_trace_log_mask(getattr(getattr(bot, "ai", None), "log", None), self._qq_mask)
        bind_trace_log_mask(getattr(getattr(bot, "sandbox", None), "_log", None), self._qq_mask)

    def _live_qq_mask(self, text: str) -> str:
        """Mask QQ-shaped ids with the *one* shared log mask (fail-closed)."""
        try:
            mapping = self._bot.core_friend_map()
        except Exception:  # noqa: BLE001 - a broken config must never print raw ids
            mapping = {}
        return log_mask_for_bindings(tuple(mapping))(text)

    async def on_message(self, event: MessageEvent) -> None:
        self._bot.metrics.inc("messages_received")
        text = event.message.text or event.message.to_cq_string()
        mask = self._qq_mask
        # 遮罩永远可调用（名单为空时是 fail-closed 的兜底），所以这里没有「原样输出」分支。
        user = mask(str(event.user_id))
        log_text = mask(text)
        # 群号也是号码：同一份遮罩，不再直接原样拼进 scope/detail（审计 2026-11-25）。
        scope = f"group={mask(str(event.group_id))} " if event.is_group else ""
        self._log.info("Message %suser=%s message=%s", scope, user, log_text)
        from app.utils import console

        channel = "群聊" if event.is_group else "私聊"
        where = f"群 {mask(str(event.group_id))}" if event.is_group else "私聊"
        display = mask(str(event.sender.display_name or event.user_id))
        narrate().sense(
            f"{console.paint(channel, 'bright_cyan')} "
            f"{console.paint(display, 'bold')} "
            f"{console.paint('›', 'bright_black')} {log_text}",
            detail=f"{where} · user {user}",
        )
        if self._bot.config.bot.debug:
            self._log.debug("MessageEvent raw: %s", mask(str(event.raw_event)))

        await self._record(event)

    @staticmethod
    def _group_name(event: MessageEvent) -> str | None:
        """群名只在协议真的提供时采用，否则返回 ``None``。

        NapCat 的 OneBot 适配器把群名放在事件扩展字段 ``group_name``
        (``napcat.mjs`` 的 ``handleGroupMessage``: ``e.group_name = n.peerName``)；
        OneBot 11 标准没有这个字段，所以换别的协议实现时拿不到是正常的。
        取不到就返回 ``None``，由 ``upsert_group`` 的 ``COALESCE`` 保住库里旧值，
        行为与改造前完全一致。群名是用户可改的不可信文本，这里只做去空白。
        """
        raw = getattr(event, "raw_event", None)
        if not isinstance(raw, dict):
            return None
        name = raw.get("group_name")
        if not isinstance(name, str):
            return None
        name = name.strip()
        return name or None

    async def _record(self, event: MessageEvent) -> None:
        """Best-effort persistence; failures only log."""
        try:
            now = int(time.time())
            await self._bot.database.upsert_user(event.user_id, event.sender.display_name, now)
            if event.is_group and event.group_id is not None:
                await self._bot.database.upsert_group(event.group_id, self._group_name(event), now)
        except Exception:  # noqa: BLE001
            self._bot.log.exception("Failed to persist message metadata")
