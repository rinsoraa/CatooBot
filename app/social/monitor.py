"""Group Conversation Monitor (v0.9 §8/§10/§25).

Keeps a bounded, per-group ring buffer of recent messages and tracks how many
*external* (non-bot) messages are waiting to be observed. The buffer is memory
only — deeper history always comes from Topic / Memory, never from here
(spec v0.9 §10).
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Sequence
from typing import Any

from app.social.models import GroupMessage


def _id_order(message_id: str) -> tuple[int, str]:
    """Ordering key for transport ids (R-25).

    OneBot ids are decimal strings. Comparing them as text drops every message
    whose id gains a digit (``"10" < "9"``), so a real message could be treated
    as already observed and never reach the observer. Numeric ids therefore
    compare as numbers; anything else keeps a stable string order.
    """
    text = str(message_id)
    if text.isdigit():
        return (1, f"{int(text):020d}")
    return (0, text)


class GroupConversationMonitor:
    def __init__(
        self,
        *,
        max_messages: int = 30,
        logger: logging.Logger | None = None,
    ) -> None:
        self._log = logger or logging.getLogger("CatooBot.Social")
        self._max = max(1, int(max_messages))
        self._buffers: dict[str, deque[GroupMessage]] = {}
        #: per group -> message_id up to which the observer has consumed
        self._observed_until: dict[str, str] = {}
        #: R-25: 落在水位之后的门外消息 **id 集合**（只负责去重）
        self._behind: dict[str, set[str]] = {}
        #: R-25: behind 的**单调总量**——有界集合贴顶也不能把总量截成 60
        self._behind_total: dict[str, int] = {}
        #: R-25: 已观察过的 id（有界）——观察面用它，不再靠"id 在不在缓冲里"
        self._observed_ids: dict[str, set[str]] = {}
        #: R-25: 缓冲满被挤出时仍未观察的消息数（第二条丢法，单调）
        self._evicted: dict[str, int] = {}
        #: bounded WARN: 每群只警告前几次，避免日志被同一件事刷满
        self._skipped_warned: dict[str, int] = {}
        #: R-24: 已删除消息的墓碑（防外站重投复活），容量 = 缓冲上限 × 2
        self._tombstones: dict[str, set[str]] = {}
        #: R-24: 该群有一次失效没做成 → 回放必须拒绝展示，而不是给旧文本
        self._replay_pending: dict[str, bool] = {}

    # ---------------------------------------------------------------- record

    def record(
        self,
        group_id: str,
        message_id: str,
        user_id: str,
        nickname: str,
        content: str,
        *,
        timestamp: float,
        is_bot: bool = False,
        reply_to: str | None = None,
    ) -> GroupMessage:
        message = GroupMessage(
            message_id=str(message_id),
            group_id=str(group_id),
            user_id=str(user_id),
            nickname=nickname,
            timestamp=timestamp,
            content=content,
            is_bot_message=is_bot,
            reply_to=str(reply_to) if reply_to is not None else None,
        )
        # R-24：删掉的消息不允许被外站重投复活（同一 message_id 再来一遍）。
        if str(message.message_id) in self._tombstones.get(str(group_id), set()):
            self._log.warning(
                "[Social.Monitor] refused to resurrect a deleted message group=%s id=%s",
                str(group_id),
                message.message_id,
            )
            return message
        seen = self._observed_until.get(str(group_id))
        key = str(group_id)
        # R-25：缓冲**保留全部消息**（回放/WebUI 要看得见人发过什么），按 id 去重，
        # 重投不会长出副本；观察面改用独立的"已观察 id"集合 + 水位过滤。
        buffer = self._buffers.setdefault(key, deque())
        if any(existing.message_id == message.message_id for existing in buffer):
            return message
        buffer.append(message)
        observed = self._observed_ids.get(key, set())
        if (
            not is_bot
            and seen is not None
            and _id_order(message.message_id) < _id_order(seen)
            and message.message_id not in observed
        ):
            behind_ids = self._behind.setdefault(key, set())
            first_sight = message.message_id not in behind_ids
            behind_ids.add(message.message_id)
            while len(behind_ids) > self._max * 2:
                behind_ids.pop()
            if first_sight:
                # 单调总量：有界集合贴顶也不能把总量截成 60
                self._behind_total[key] = self._behind_total.get(key, 0) + 1
                warned = self._skipped_warned.get(key, 0)
                if warned < 3:
                    self._skipped_warned[key] = warned + 1
                    self._log.warning(
                        "[Social.Monitor] message behind the observation watermark "
                        "group=%s id=%s watermark=%s behind_total=%d",
                        key,
                        message.message_id,
                        seen,
                        self._behind_total[key],
                    )
        while len(buffer) > self._max:
            dropped = buffer.popleft()
            # 第二条丢法：缓冲满把**未观察**的消息挤出去，观察者再也看不到它。
            if (
                dropped.external
                and dropped.message_id not in observed
                and (seen is None or _id_order(dropped.message_id) > _id_order(seen))
            ):
                self._evicted[key] = self._evicted.get(key, 0) + 1
        return message

    def record_bot(self, group_id: str, message_id: str, content: str, timestamp: float) -> None:
        """Record the character's own message (never counts for observation)."""
        self.record(
            group_id,
            message_id,
            user_id="bot",
            nickname="",
            content=content,
            timestamp=timestamp,
            is_bot=True,
        )

    # ------------------------------------------------------------------ read

    def invalidate(self, group_id: str, message_ids: Sequence[str], *, reason: str) -> int:
        """R-24：删掉的消息必须**主动**从回放缓冲里失效，而不是等重启/滑窗。

        同步内存操作，返回真正移除的条数；失败返回 -1 并把该群标成
        ``replay_pending``——回放要拒绝展示，而不是把旧文本当成还在。
        """
        key = str(group_id)
        ids = [str(item) for item in message_ids if str(item)]
        try:
            buffer = self._buffers.get(key)
            removed = 0
            if buffer is not None:
                keep = [m for m in buffer if m.message_id not in set(ids)]
                removed = len(list(buffer)) - len(keep)
                buffer.clear()
                buffer.extend(keep)
            tombstones = self._tombstones.setdefault(key, set())
            tombstones.update(ids)
            # 有界：墓碑与缓冲同寿命，最多留下一倍冗余
            while len(tombstones) > self._max * 2:
                tombstones.pop()
            self._replay_pending[key] = False
            self._log.info(
                "[Social.Monitor] invalidated %d message(s) group=%s reason=%s",
                removed,
                key,
                str(reason or "-"),
            )
            return removed
        except Exception:  # noqa: BLE001 - 失效失败必须可见，不许静默
            self._replay_pending[key] = True
            self._log.warning(
                "[Social.Monitor] invalidate failed group=%s reason=%s — replay withheld",
                key,
                str(reason or "-"),
                exc_info=True,
            )
            return -1

    def replay_pending(self, group_id: str) -> bool:
        return bool(self._replay_pending.get(str(group_id), False))

    def recent(self, group_id: str, limit: int | None = None) -> list[GroupMessage]:
        buffer = self._buffers.get(str(group_id))
        if not buffer:
            return []
        return list(buffer)[-(limit or len(buffer)) :]

    def external_recent(self, group_id: str, limit: int | None = None) -> list[GroupMessage]:
        return [m for m in self.recent(group_id, limit) if m.external]

    def last_bot_message(self, group_id: str) -> GroupMessage | None:
        for message in reversed(self.recent(str(group_id))):
            if message.is_bot_message:
                return message
        return None

    def last_external_message(self, group_id: str) -> GroupMessage | None:
        for message in reversed(self.recent(str(group_id))):
            if message.external:
                return message
        return None

    # ------------------------------------------------------------ observation

    def unobserved(self, group_id: str) -> list[GroupMessage]:
        """External messages the observer has not yet consumed (spec v0.9 §82)."""
        seen = self._observed_until.get(str(group_id))
        observed = self._observed_ids.get(str(group_id), set())
        result: list[GroupMessage] = []
        for message in self.recent(str(group_id)):
            if not message.external:
                continue
            if message.message_id in observed:
                continue
            if seen is None or _id_order(message.message_id) > _id_order(seen):
                result.append(message)
        return result

    def unobserved_count(self, group_id: str) -> int:
        return len(self.unobserved(str(group_id)))

    def mark_observed(self, group_id: str) -> None:
        """Mark the batch just consumed and advance the pointer to its maximum (R-25)."""
        key = str(group_id)
        batch = self.unobserved(key)
        observed = self._observed_ids.setdefault(key, set())
        for message in batch:
            observed.add(message.message_id)
        # 容量至少缓冲×4：掉出去的老 id 重投会被误判成 behind（假丢失），
        # 而水位挡不住它——水位只有一个数，分辨不了同一侧的两类 id。
        while len(observed) > self._max * 4:
            observed.pop()
        if batch:
            newest = max(batch, key=lambda m: _id_order(m.message_id))
            self._observed_until[key] = newest.message_id

    def is_bot_message_id(self, group_id: str, message_id: str) -> bool:
        return any(
            m.is_bot_message and m.message_id == str(message_id) for m in self.recent(str(group_id))
        )

    def behind_watermark_count(self, group_id: str) -> int:
        """R-25: 落在水位之后、永远等不到观察的消息**总量**（单调，不贴 60 顶）。"""
        return int(self._behind_total.get(str(group_id), 0))

    def behind_watermark_distinct(self, group_id: str) -> int:
        """R-25: 同上去重后的界内条数（有界集合，只做去重，不当总量）。"""
        return len(self._behind.get(str(group_id), set()))

    def evicted_unobserved_count(self, group_id: str) -> int:
        """R-25: 缓冲满被挤出时仍未观察的消息数（第二条丢法）。"""
        return int(self._evicted.get(str(group_id), 0))

    # ------------------------------------------------------------------ view

    def snapshot(self, group_id: str) -> dict[str, Any]:
        recent = self.recent(str(group_id))
        last_bot = self.last_bot_message(str(group_id))
        observed_ids = self._observed_ids.get(str(group_id), set())
        return {
            "group_id": str(group_id),
            "recent_count": len(recent),
            "unobserved": self.unobserved_count(str(group_id)),
            "behind_watermark": self.behind_watermark_count(str(group_id)),
            # 界内去重条数（近似：有界集合会掉老 id，不要拿它当丢失率）
            "behind_watermark_distinct": self.behind_watermark_distinct(str(group_id)),
            "evicted_unobserved": self.evicted_unobserved_count(str(group_id)),
            "replay_pending": self.replay_pending(str(group_id)),
            "last_bot_message": last_bot.content if last_bot else "",
            "recent_messages": [
                {
                    "user_id": m.user_id,
                    "nickname": m.nickname,
                    "content": m.content[:80],
                    "is_bot": m.is_bot_message,
                    "message_id": m.message_id,
                    # R-25/R-24：回放里看得见，但要能一眼看出"机器人没看见它"
                    "observed": m.message_id in observed_ids,
                }
                for m in recent[-10:]
            ],
        }

    def groups(self) -> list[str]:
        return sorted(self._buffers)
