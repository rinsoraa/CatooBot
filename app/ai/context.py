"""Short-term conversation context, isolated per session.

Session ids are ``private:<user_id>`` and ``group:<group_id>`` so no context
can ever leak between users or groups. Only recent turns are kept (v0.2 has
no long-term memory); turns are mirrored into SQLite so context survives a
CatooBot restart. Long-term memory / RAG would extend this class later.
"""

from __future__ import annotations

import hashlib
import logging
import time
from typing import TYPE_CHECKING, Any

from app.ai.models import ChatMessage

if TYPE_CHECKING:
    from app.config.settings import AIContextConfig
    from app.database.database import Database


class ConversationManager:
    def __init__(
        self,
        context_config: AIContextConfig,
        database: Database | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._config = context_config
        self._db = database
        self._log = logger or logging.getLogger("CatooBot.AI.Context")
        self._sessions: dict[str, list[ChatMessage]] = {}
        self._loaded: set[str] = set()

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    # ---------------------------------------------------------------- read

    async def get_context(self, session_id: str) -> list[ChatMessage]:
        """Recent turns of a session (copy). Empty when context is disabled."""
        if not self._config.enabled:
            return []
        if session_id not in self._loaded:
            await self._load_session(session_id)
        return list(self._sessions.get(session_id, []))

    # --------------------------------------------------------------- write

    async def append_user_message(self, session_id: str, content: str) -> bool | None:
        return await self._append(session_id, ChatMessage.user(content))

    async def append_assistant_message(self, session_id: str, content: str) -> bool | None:
        return await self._append(session_id, ChatMessage.assistant(content))

    async def clear_context(self, session_id: str) -> None:
        """Delete one session's context (other sessions are untouched)."""
        self._sessions.pop(session_id, None)
        self._loaded.discard(session_id)
        if self._db is not None:
            await self._db.execute("DELETE FROM conversations WHERE session_id = ?", (session_id,))
        self._log.info("Cleared context for session=%s", session_id)

    async def delete_message(
        self,
        session_id: str,
        *,
        message_id: int | None = None,
        content_hash: str = "",
    ) -> dict[str, Any]:
        """Delete **exactly one** message of a session (P2，按条删除).

        以前只有会话级 ``clear_context``：要撤掉“她说错的那一条”，只能清整段会话。
        这里按行 id 或内容哈希定位一条，删完把缓存丢掉重载——不靠索引对位，
        而索引在 ``_trim`` 之后本来就不稳。

        返回**状态迁移记录**（不含正文）：被删 id、定位方式、剩余条数、缓存是否重载。
        同一内容出现多次时删**最近那条**（人的意图通常是“刚刚那句”）。
        """
        record: dict[str, Any] = {
            "session_id": session_id,
            "matched_by": "",
            "deleted_id": None,
            "deleted": 0,
            "remaining": None,
            "cache_reloaded": False,
        }
        if self._db is None:
            return record
        target_id: int | None = None
        if message_id is not None:
            record["matched_by"] = "id"
            row = await self._db.fetchone(
                "SELECT id FROM conversations WHERE session_id = ? AND id = ?",
                (session_id, int(message_id)),
            )
            target_id = int(row["id"]) if row else None
        elif content_hash:
            record["matched_by"] = "content_sha256"
            rows = await self._db.fetchall(
                "SELECT id, content FROM conversations WHERE session_id = ? ORDER BY id DESC",
                (session_id,),
            )
            for row in rows:
                digest = hashlib.sha256(str(row["content"]).encode("utf-8")).hexdigest()
                if digest == str(content_hash):
                    target_id = int(row["id"])
                    break  # DESC：先命中的就是最近那条
        else:
            return record
        if target_id is None:
            record["remaining"] = await self.count_messages(session_id)
            return record
        await self._db.execute(
            "DELETE FROM conversations WHERE session_id = ? AND id = ?", (session_id, target_id)
        )
        # 缓存整段重载：删一行会让内存列表与库错位，重载是唯一不会错的收敛方式。
        self._sessions.pop(session_id, None)
        self._loaded.discard(session_id)
        await self.get_context(session_id)
        record["deleted_id"] = target_id
        record["deleted"] = 1
        record["cache_reloaded"] = True
        record["remaining"] = await self.count_messages(session_id)
        self._log.info(
            "Deleted one message session=%s id=%s remaining=%s",
            session_id,
            target_id,
            record["remaining"],
        )
        return record

    async def reload_session(self, session_id: str) -> None:
        """Rebuild one session's in-memory copy from SQLite (R-24: 外部按行删过之后)。

        删除走了裸 SQL 事务（要和 turns 一起原子提交），内存里的列表就与库错位了；
        整段重载是唯一不会错的收敛方式——不做局部对位。
        """
        self._sessions.pop(session_id, None)
        self._loaded.discard(session_id)
        await self.get_context(session_id)

    async def count_messages(self, session_id: str) -> int:
        """Row count for one session (evidence helper; no content)."""
        if self._db is None:
            return len(self._sessions.get(session_id, []))
        row = await self._db.fetchone(
            "SELECT COUNT(*) AS n FROM conversations WHERE session_id = ?", (session_id,)
        )
        return int(row["n"]) if row else 0

    async def reset(self) -> None:
        """Forget everything (used at shutdown / tests)."""
        self._sessions.clear()
        self._loaded.clear()

    # ------------------------------------------------------------ internals

    def _trim(self, messages: list[ChatMessage]) -> list[ChatMessage]:
        max_messages = self._config.max_messages
        return messages[-max_messages:]

    async def _append(self, session_id: str, message: ChatMessage) -> bool | None:
        if not self._config.enabled:
            return None
        if session_id not in self._loaded:
            await self._load_session(session_id)
        if message.created_at is None:
            message.created_at = time.time()
        history = self._sessions.setdefault(session_id, [])
        history.append(message)
        self._sessions[session_id] = self._trim(history)
        if self._db is not None:
            try:
                await self._db.execute(
                    "INSERT INTO conversations"
                    " (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                    (session_id, message.role, message.content, int(time.time())),
                )
            except Exception:  # noqa: BLE001 - a DB hiccup must not eat the reply
                self._log.exception("Failed to persist conversation turn")
                return False  # cache is truthful; durable mirror is UNKNOWN, never resend
        return True

    async def _load_session(self, session_id: str) -> None:
        """Lazily restore one session from SQLite (restart persistence)."""
        self._loaded.add(session_id)
        if self._db is None:
            return
        try:
            rows = await self._db.fetchall(
                "SELECT role, content, created_at FROM conversations"
                " WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            )
        except Exception:  # noqa: BLE001 - persistence trouble must not break chat
            self._log.exception("Failed to load context for session=%s", session_id)
            return
        messages = [
            ChatMessage(
                role=row["role"],
                content=row["content"],
                created_at=float(row["created_at"]) if row["created_at"] else None,
            )
            for row in rows
        ]
        self._sessions[session_id] = self._trim(messages)
        if messages:
            self._log.debug("Restored %d messages for session=%s", len(messages), session_id)
