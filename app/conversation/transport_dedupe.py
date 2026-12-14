"""R-29：对话层的 transport id 幂等（单一实现）。

为什么需要它
------------
去重目前只在 OneBot gateway 的 `_DedupeCache` 里（`gateway.py:436`），可生产是
``gateway_enabled=false``——那条路根本没启用。外站重连补发、或同一个 `message_id`
被投两次时，对话层会把同一条消息再收一遍：多一个回合、多一份历史、多回一句。
R-25 已经证明外站会重投，所以这不是理论场景。

口径（Chief 2026-11-08 定）
--------------------------
1. 键是 ``(session_id, transport_id)``——同一条消息在同一会话内只认一次；
2. seen 集合**有界**，并另记**单调总量**计数（不能从有界集合长度反推）；
3. 命中要留痕、**可审计但不记正文**：只记 session id、transport id 与计数。

空的 transport id **不参与去重**：系统内部生成的消息没有 id，按 id 去重会把它们
全并成一条。
"""

from __future__ import annotations

import logging
from typing import Any


class TransportDedupe:
    """Bounded ``(session, transport_id)`` memory with monotonic counters."""

    def __init__(self, *, max_keys: int = 2048, logger: logging.Logger | None = None) -> None:
        self._log = logger or logging.getLogger("CatooBot.Conversation")
        self._max = max(1, int(max_keys))
        self._seen: dict[str, int] = {}
        #: 单调总量：只增不减，集合被挤出也不影响
        self.accepted = 0
        self.duplicates = 0
        self.evicted = 0
        self.skipped_without_id = 0

    @staticmethod
    def key(session_id: str, transport_id: str) -> str:
        return f"{str(session_id)}:{str(transport_id)}"

    def is_duplicate(self, session_id: str, transport_id: str, *, now: float | None = None) -> bool:
        """True when this exact (session, transport id) was already accepted."""
        transport = str(transport_id or "")
        if not transport:
            # 没有 id 的消息不去重：它们本来就分不清是不是同一条
            self.skipped_without_id += 1
            return False
        key = self.key(session_id, transport)
        if key in self._seen:
            self.duplicates += 1
            self._log.info(
                "[Conversation] duplicate transport id dropped session=%s message_id=%s"
                " duplicates_total=%s",
                str(session_id),
                transport,
                self.duplicates,
            )
            return True
        self.accepted += 1
        self._seen[key] = int(float(now if now is not None else 0.0))
        while len(self._seen) > self._max:
            self._seen.pop(next(iter(self._seen)))
            self.evicted += 1
        return False

    def snapshot(self) -> dict[str, Any]:
        """Counters only — no message text ever reaches this reading."""
        return {
            "tracked": len(self._seen),
            "max_keys": self._max,
            "accepted": self.accepted,
            "duplicates": self.duplicates,
            "evicted": self.evicted,
            "skipped_without_id": self.skipped_without_id,
        }
