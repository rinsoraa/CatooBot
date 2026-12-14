"""AdminService: the only bridge between WebUI routes and CatooBot core.

Routes never touch SQLite connections, providers or sockets directly — every
operation goes through this service, which also guarantees the degradation
rule: admin-side failures are logged and returned as data, never thrown into
the chat pipeline.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from app.character.persona import Persona
from app.config.settings import project_path
from app.conversation.first_party import is_local_session, is_qq_session
from app.maintenance import literal_copies

if TYPE_CHECKING:
    from app.core.bot import Bot

LOG_TAIL_LINES = 400


class SessionChannelNotAllowed(ValueError):
    """这个会话通道不许从这边动（白名单之外，例如本机 ``local:``）。

    整站只有一个 WebUI 账号，所以「归属」不是「谁登录的」而是**哪条通道**：
    清空与删条只接受 QQ 两侧（``private:`` / ``group:``），本机那段走它自己的
    端点（Chief 2026-11-26 拍板，审计 2026-11-26 建议）。
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class AdminService:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self._log = logging.getLogger("CatooBot.Web")

    # ------------------------------------------------------------- dashboard

    async def live_status(self) -> dict[str, Any]:
        """Small, whitelisted snapshot for the live WebSocket (Task 17).

        Only what an authenticated admin can already read on a page: her state
        line, the model router snapshot, counters and the loop watchdog. No
        conversation text, no raw protocol payloads.
        """
        bot = self.bot
        sandbox = ""
        sandbox_engine = getattr(bot, "sandbox", None)
        if sandbox_engine is not None:
            try:
                sandbox = sandbox_engine.status_line()
            except Exception:  # noqa: BLE001 - a status snapshot must never raise
                sandbox = ""
        watchdog = getattr(bot, "watchdog", None)
        gateway = getattr(bot, "onebot_gateway", None)
        database = getattr(bot, "database", None)
        scheduler = getattr(bot, "runtime_scheduler", None)
        return {
            "online": bot.is_connected,
            "sandbox": sandbox,
            "models": [
                {
                    "name": model["name"],
                    "enabled": model["enabled"],
                    "cooldown": model["in_cooldown"],
                    "fails": model["failure_count"],
                }
                for model in bot.ai.router.snapshot()
            ],
            "metrics": bot.metrics.snapshot(),
            "watchdog": watchdog.stats() if watchdog is not None else {},
            "plugins": bot.plugins.failure_counts,
            # ---- v1 additive blocks (契约 §8 的 status 轻量版) ----------------
            # 旧键全部保留：旧客户端只读 online/sandbox/models/metrics/watchdog。
            "qq": {
                "online": bot.is_connected,
                "self_id": bot.self_id,
                "last_event_at": self._last_event_at(gateway),
            },
            "world": self._world_live(sandbox_engine),
            "runtime": {
                "scheduler": self._scheduler_live(scheduler),
                "database": {
                    "connected": bool(
                        database is not None and getattr(database, "_conn", None) is not None
                    )
                },
            },
        }

    @staticmethod
    def _last_event_at(gateway: Any) -> float | None:
        """Last accepted inbound event time (None when the gateway is off)."""
        if gateway is None:
            return None
        try:
            return float(getattr(gateway, "last_event_at", 0.0) or 0.0) or None
        except (TypeError, ValueError):  # noqa: BLE001 - a status snapshot never raises
            return None

    @staticmethod
    def _scheduler_live(scheduler: Any) -> dict[str, Any]:
        if scheduler is None:
            return {
                "running": False,
                "interval_seconds": None,
                "ticks": None,
                "catchups": None,
                "last_tick_at": None,
            }
        return {
            "running": bool(scheduler.running),
            "interval_seconds": float(scheduler.interval),
            "ticks": int(scheduler.ticks),
            "catchups": int(scheduler.catchups),
            "last_tick_at": float(scheduler.last_tick_at) or None,
        }

    @staticmethod
    def _world_live(sandbox: Any) -> dict[str, Any]:
        """Read-only world snapshot for the v1 status/world topics (never raises)."""
        block: dict[str, Any] = {
            "phase": None,
            "location": None,
            "action": None,
            "world_revision": None,
            "cognitive_revision": None,
        }
        if sandbox is None:
            return block
        try:
            definition = sandbox.actions.definition(sandbox.current_action)
            block.update(
                {
                    "phase": sandbox.phase.value,
                    "location": sandbox.context().get("location"),
                    "action": definition.name if definition is not None else None,
                    "world_revision": int(getattr(sandbox, "world_revision", 0) or 0),
                    "cognitive_revision": int(getattr(sandbox, "cognitive_revision", 0) or 0),
                }
            )
        except Exception:  # noqa: BLE001 - a status snapshot must never raise
            pass
        return block

    async def dashboard(self) -> dict[str, Any]:
        bot = self.bot
        router = bot.ai.router
        models = router.snapshot()
        current = next(
            (m["name"] for m in models if m["enabled"] and not m["in_cooldown"]),
            None,
        )
        return {
            "online": bot.is_connected,
            "self_id": bot.self_id,
            "started_at": bot.started_at,
            "current_model": current,
            "models": models,
            "metrics": bot.metrics.snapshot(),
            "users": await self._count("users"),
            "groups": await self._count("groups"),
            "memories": await self._count("memories"),
            "sessions": await self._count_sessions(),
            "webui": bot.web is not None,
        }

    async def _count(self, table: str) -> int:
        if not self.bot.database or self.bot.database._conn is None:
            return 0
        try:
            row = await self.bot.database.fetchone(f"SELECT COUNT(*) AS n FROM {table}")
            return int(row["n"]) if row else 0
        except Exception:  # noqa: BLE001
            return 0

    async def _count_sessions(self) -> int:
        try:
            row = await self.bot.database.fetchone(
                "SELECT COUNT(DISTINCT session_id) AS n FROM conversations"
                " WHERE (session_id LIKE 'private:%' OR session_id LIKE 'group:%')"
            )
            return int(row["n"]) if row else 0
        except Exception:  # noqa: BLE001
            return 0

    # ------------------------------------------------------------- character

    async def get_persona(self) -> Persona:
        return self.bot.personas.persona

    #: 身份字段的唯一权威是 `config/character_bible.md`（Owner 2026-11-02 裁定）。
    #: WebUI 只展示编译结果；这里逐字段拒绝改动，让“只读”在**服务端**成立，
    #: 而不是只靠页面上把输入框锁住（手搓一个 PATCH 请求照样能改）。
    IDENTITY_READONLY_FIELDS: tuple[str, ...] = (
        "name",
        "nickname",
        "age",
        "birthday",
        "gender",
        "occupation",
        "location",
        "height",
        "background",
    )

    async def save_persona(self, data: dict[str, Any]) -> Persona:
        """Validate + persist + hot-apply. Raises ValueError on bad input."""
        current = self.bot.personas.persona
        incoming_identity = data.get("identity") if isinstance(data, dict) else None
        if isinstance(incoming_identity, dict):
            current_identity = current.identity.model_dump()
            changed = sorted(
                field
                for field in self.IDENTITY_READONLY_FIELDS
                if field in incoming_identity
                and field in current_identity
                and str(incoming_identity[field]) != str(current_identity[field])
            )
            if changed:
                raise ValueError(
                    "identity_readonly: 身份字段以 config/character_bible.md 为唯一权威，"
                    "不能通过 WebUI 修改（被拒绝的字段：" + "、".join(changed) + "）"
                )
        merged = {**current.model_dump(), **data}
        try:
            persona = Persona.model_validate(merged)
        except Exception as exc:
            raise ValueError(f"Invalid persona data: {exc}") from exc
        return await self.bot.personas.save(persona)

    async def character_state(self) -> dict[str, Any]:
        return self.bot.character.states.state.model_dump()

    async def set_state(self, **changes: Any) -> dict[str, Any]:
        state = await self.bot.character.states.update(**changes)
        return state.model_dump()

    # ---------------------------------------------------------------- memory

    async def list_memories(self, **filters: Any) -> list[dict[str, Any]]:
        if self.bot.memory is None:
            return []
        memories = await self.bot.memory.list_memories(**filters)
        return [m.model_dump() for m in memories]

    async def memory_action(
        self, action: str, memory_id: int, data: dict[str, Any] | None = None
    ) -> bool:
        if self.bot.memory is None:
            return False
        if action == "delete":
            return await self.bot.memory.delete_memory(memory_id)
        if action == "edit" and data:
            return await self.bot.memory.edit_memory(
                memory_id,
                str(data.get("content", "")).strip(),
                str(data.get("category", "fact")),
                float(data.get("importance", 0.5)),
            )
        return False

    # ----------------------------------------------------------- users/groups

    async def list_users(self) -> list[dict[str, Any]]:
        if not self.bot.database or self.bot.database._conn is None:
            return []
        rows = await self.bot.database.fetchall(
            """SELECT u.user_id, u.nickname, u.last_seen,
                      COALESCE(p.interaction_count, r.interaction_count, 0) AS interactions,
                      COALESCE(r.stage, 'new') AS stage,
                      COALESCE(p.initiative_enabled, 1) AS initiative_enabled,
                      p.nickname_override, p.notes, p.tags
               FROM users u
               LEFT JOIN user_profiles p ON p.user_id = u.user_id
               LEFT JOIN relationships r ON r.user_id = u.user_id
               ORDER BY u.last_seen DESC LIMIT 200"""
        )
        return [dict(row) for row in rows]

    async def save_user_profile(self, user_id: str, data: dict[str, Any]) -> None:
        enabled = data.get("initiative_enabled")
        await self.bot.database.execute(
            """INSERT INTO user_profiles
                   (user_id, nickname_override, notes, tags, initiative_enabled)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                   nickname_override=excluded.nickname_override,
                   notes=excluded.notes, tags=excluded.tags,
                   initiative_enabled=excluded.initiative_enabled""",
            (
                user_id,
                data.get("nickname_override") or None,
                data.get("notes", ""),
                str(data.get("tags", "[]")),
                1 if enabled is None or str(enabled) == "1" else 0,
            ),
        )

    async def list_groups(self) -> list[dict[str, Any]]:
        if not self.bot.database or self.bot.database._conn is None:
            return []
        rows = await self.bot.database.fetchall(
            """SELECT g.group_id, g.name, g.last_seen,
                      COALESCE(p.participation_enabled, 1) AS participation_enabled,
                      p.notes, p.tags, p.interaction_count
                 FROM groups g
                 LEFT JOIN group_profiles p ON p.group_id = g.group_id
                ORDER BY g.last_seen DESC LIMIT 200"""
        )
        return [dict(row) for row in rows]

    async def set_group_participation(self, group_id: str, enabled: bool) -> None:
        """The single write path for a group's participation switch (W5).

        Both the legacy ``POST /groups/toggle`` form and the v1
        ``PATCH /api/v1/social/groups/{group_id}`` call this method, so the
        upsert semantics cannot drift apart.
        """
        now = int(time.time())
        await self.bot.database.execute(
            """INSERT INTO group_profiles (group_id, participation_enabled, last_seen)
               VALUES (?, ?, ?)
               ON CONFLICT(group_id) DO UPDATE SET
                   participation_enabled=excluded.participation_enabled""",
            (str(group_id), 1 if enabled else 0, now),
        )

    # -------------------------------------------------------------- sessions

    async def list_sessions(self) -> list[dict[str, Any]]:
        """QQ 侧的会话列表——**不含本机第一方会话**（``local:*``）。

        两种记录分开存是产品口径（维护者 2026-11-25）：「消息」页只该看到 QQ 那边的
        会话。排除落在**服务层**、并且用白名单：``social_api`` 与旧 SSR 页
        ``identity.py`` 共用这一对函数，只堵 API 会漏掉旧页那一扇；``NOT LIKE
        'local:%'`` 对以后新增的通道默认放行，又回到同一个洞（审计 2026-11-26）。
        第一方历史由 ``/api/v1/chat/first-party`` 提供。
        """
        if not self.bot.database or self.bot.database._conn is None:
            return []
        rows = await self.bot.database.fetchall(
            """SELECT session_id, COUNT(*) AS messages, MAX(created_at) AS last_at
               FROM conversations
               WHERE (session_id LIKE 'private:%' OR session_id LIKE 'group:%')
               GROUP BY session_id ORDER BY last_at DESC LIMIT 100"""
        )
        sessions = [dict(row) for row in rows]
        for session in sessions:
            session["type"] = "group" if session["session_id"].startswith("group:") else "private"
        return sessions

    async def session_context(self, session_id: str) -> list[dict[str, Any]]:
        """单会话正文（只读）；只要不是 QQ 两侧的会话就回空，一行都不出。

        API 层对同一个 id 抛 404（只回空列表等于"什么都不说"，负控过不去）；
        这一层回空是为了让旧 SSR 页与任何直接调用者都读不到本机那段。
        """
        session = str(session_id or "")
        if not is_qq_session(session):
            return []
        rows = await self.bot.database.fetchall(
            "SELECT id, role, content, created_at FROM conversations"
            " WHERE session_id = ? ORDER BY id ASC LIMIT 200",
            (session,),
        )
        return [dict(row) for row in rows]

    async def clear_session(self, session_id: str) -> dict[str, Any]:
        """Clear one session's context **and** drop its words from the replay buffer.

        R-24：整段清会话却把回放留着，等于"删了还在"——回放视图照样读得到刚清掉的原话。
        这里两条路一起走：上下文清空 → 该会话对应群的回放缓冲整段失效（墓碑挡住重投）。

        通道白名单：**本机 ``local:`` 一律拒掉**（``SessionChannelNotAllowed``），要清就
        走 ``/chat/first-party/clear``——那一路的会话 id 由服务端按当前主人算出来，
        调用方指定不了。其余通道维持既有「宽进」契约：不是 ``group:`` 的会话一律回
        ``skipped_reason`` 而不是抛错（``test_r24_session_clear_invalidates_replay``
        四条锁着这个行为，改成只认 ``private:``/``group:`` 会把它们转红）。
        真正的严格白名单在两条路由入口（``domain.py`` / ``identity.py``）。
        """
        session = str(session_id or "")
        if is_local_session(session):
            raise SessionChannelNotAllowed(
                "session.channel_not_allowed",
                "这一段对话不在「消息」里：本机那段请到「聊天」页里清空",
            )
        await self.bot.ai.conversations.clear_context(session)
        return await self.invalidate_session_replay(session, reason="session_cleared")

    async def invalidate_session_replay(self, session_id: str, *, reason: str) -> dict[str, Any]:
        """Drop every buffered message of one session from the replay surface (R-24).

        产品可见面只有群会话有回放缓冲；私聊与沙盒会话没有这一面，如实记 ``skipped_reason``，
        不假装"已经失效过了"。返回**不含正文**的计数与标记。
        """
        session = str(session_id or "")
        result: dict[str, Any] = {
            "session_id": session,
            "group_id": "",
            "message_ids": 0,
            "invalidated": 0,
            "replay_pending": False,
        }
        if not session.startswith("group:"):
            result["skipped_reason"] = "no_replay_surface_for_this_session"
            return result
        group_id = session[len("group:") :]
        result["group_id"] = group_id
        from app.conversation.topic_context import active_web_group_inbox

        assembler = active_web_group_inbox(self.bot)
        if assembler is not None and group_id:
            assembler.web_forget(group_id)
        if not group_id:
            # 空群号不是"某个群"，按畸形会话拒掉，绝不去动任何缓冲
            result["skipped_reason"] = "malformed_group_session"
            return result
        monitor = getattr(getattr(self.bot, "social", None), "monitor", None)
        if monitor is None:
            result["skipped_reason"] = "monitor_unavailable"
            return result
        ids = sorted(
            {message.message_id for message in monitor.recent(group_id) if message.message_id}
        )
        if not ids:
            result["skipped_reason"] = "nothing_buffered"
            return result
        removed = monitor.invalidate(group_id, ids, reason=reason)
        result["message_ids"] = len(ids)
        result["invalidated"] = removed
        result["replay_pending"] = monitor.replay_pending(group_id)
        if removed < 0:
            self._log.warning(
                "Replay invalidation failed for session=%s reason=%s — replay withheld",
                session,
                reason,
            )
        return result

    # ------------------------------------------------------ message deletion

    @staticmethod
    def _purge_one(
        conn: Any,
        *,
        session_id: str,
        row_id: int,
        turn_id: str,
        transport_id: str,
        group_id: str,
        actor: str,
        now: float,
        content: str = "",
        role: str = "",
    ) -> dict[str, Any]:
        """One SQLite transaction: the row, the turn, the literal copies and the audit.

        R-24（Chief 2026-11-08 定）：**要么都删、要么都不动**。任何一句没打中目标行
        就整条抛错回滚——"行删了、turns 原话还在"正是这次要消灭的半截状态。
        `content` 只用来算切片，**绝不落库、绝不进审计**。
        """
        deleted = conn.execute(
            "DELETE FROM conversations WHERE session_id = ? AND id = ?", (session_id, int(row_id))
        )
        if int(deleted.rowcount or 0) != 1:
            raise RuntimeError(f"conversations row {row_id} could not be deleted")
        purged = conn.execute(
            "UPDATE conversation_turns SET text = '', status = 'purged',"
            " silence_reason = 'deleted_by_user', message_ids = '[]'"
            " WHERE turn_id = ?",
            (turn_id,),
        )
        if int(purged.rowcount or 0) != 1:
            raise RuntimeError(f"turn {turn_id} could not be purged")
        # 字面副本：continuity 状态 JSON + 真表 + 口癖样本，同一事务里一起清
        derived: dict[str, int] = {}
        if content:
            slices = literal_copies.slices_for(content)
            derived = literal_copies.merge_counts(
                literal_copies.purge_continuity_row(
                    conn, slices=slices, turn_id=turn_id, message_ids=[transport_id], role=role
                ),
                literal_copies.purge_tables(conn, slices=slices, message_ids=[transport_id]),
                literal_copies.purge_commitments(conn, slices=slices),
            )
        copies = sum(derived.values())
        # 审计只记 id 与角色，绝不记正文
        conn.execute(
            "INSERT INTO behavior_events"
            " (type, scope_key, user_id, group_id, reason, detail, status, created_at)"
            " VALUES ('message_deleted', ?, ?, ?, 'user_request', ?, 'done', ?)",
            (
                session_id,
                str(actor or "webui"),
                str(group_id or ""),
                json.dumps(
                    {
                        "deleted_id": int(row_id),
                        "transport_id": str(transport_id),
                        "turn_id": str(turn_id),
                        "derived_purged": int(copies),
                        "derived_by_field": derived,
                    },
                    ensure_ascii=False,
                ),
                int(now),
            ),
        )
        return {
            "deleted": 1,
            "purged_turns": 1,
            "derived_purged": copies,
            "derived_by_field": derived,
        }

    async def delete_session_message(
        self, session_id: str, row_id: Any, *, actor: str = "webui"
    ) -> dict[str, Any]:
        """R-24④：按**行 id** 删除一条消息，连同该条的 turns 原话一起清。

        定位规则（甲，fail closed）：``session_id + created_at`` 必须落在**唯一一个**
        turn 的时间窗里，且该 turn 恰好只带 **1 条** transport id；否则整条拒绝并回报
        原因与候选条数。不用正文匹配、不猜、不先删一半。

        返回的每个字段都**不含正文**：只给 id、计数与失效结果。
        """
        session = str(session_id or "")
        result: dict[str, Any] = {
            "status": "refused",
            "session_id": session,
            "deleted_id": None,
            "transport_id": "",
            "turn_id": "",
            "candidates": 0,
            "reason": "",
            "remaining": None,
            "derived_purged": 0,
            "derived_by_field": {},
            "replay": {},
            "audit": {},
        }
        # 通道门：本机 ``local:*`` 一律不删（走 ``/chat/first-party/clear``）。今天
        # ``first_party`` 不写 turns，按行定位本来就打不中本机那几行——那是巧合不是
        # 保护：口径一变（本机也写 turns）这扇门立刻打开（审计 2026-11-26）。
        # 其余通道维持既有"先取证、再拒"的返回风格（``status=refused`` + ``reason``）。
        if is_local_session(session):
            result["reason"] = "session_channel_not_allowed"
            return result
        database = getattr(self.bot, "database", None)
        if database is None or getattr(database, "_conn", None) is None:
            result["reason"] = "database_unavailable"
            return result
        # 只认行 id：整型或纯数字串。`int(1.5)` 会静默截成 1 去删错行，所以显式拒掉。
        if isinstance(row_id, bool) or not isinstance(row_id, (int, str)):
            result["reason"] = "row_id_must_be_an_integer"
            return result
        if isinstance(row_id, str):
            text = row_id.strip()
            if not text.isdigit():
                result["reason"] = "row_id_must_be_an_integer"
                return result
            wanted = int(text)
        else:
            wanted = int(row_id)
        if wanted <= 0:
            result["reason"] = "row_id_must_be_an_integer"
            return result

        row = await database.fetchone(
            "SELECT id, created_at, content, role FROM conversations WHERE session_id "
            "= ? AND id = ?",
            (session, wanted),
        )
        if row is None:
            result["status"] = "not_found"
            result["reason"] = "no_such_message_in_this_session"
            return result
        created_at = float(row["created_at"])
        # 只在内存里用来算切片；不写库、不进审计、不进回执
        original_text = str(row["content"] or "")
        original_role = str(row["role"] or "")

        candidates = await database.fetchall(
            "SELECT turn_id, message_ids, started_at, ended_at FROM conversation_turns"
            " WHERE session_id = ? AND started_at <= ? AND (ended_at IS NULL OR ended_at >= ?)",
            (session, created_at, created_at),
        )
        result["candidates"] = len(candidates)
        if not candidates:
            result["reason"] = "no_turn_covers_this_message"
            return result
        if len(candidates) > 1:
            result["reason"] = "several_turns_cover_this_message"
            return result
        turn = candidates[0]
        try:
            transport_ids = [str(item) for item in json.loads(turn["message_ids"] or "[]")]
        except (TypeError, ValueError):
            transport_ids = []
        if len(transport_ids) != 1:
            result["reason"] = "turn_carries_several_messages"
            result["status"] = "multi_id_turn"
            result["turn_id"] = str(turn["turn_id"])
            return result

        turn_id = str(turn["turn_id"])
        transport_id = transport_ids[0]
        group_id = session[len("group:") :] if session.startswith("group:") else ""
        result.update({"transport_id": transport_id, "turn_id": turn_id})

        try:
            outcome = await database.run_in_transaction(
                lambda conn: self._purge_one(
                    conn,
                    session_id=session,
                    row_id=wanted,
                    turn_id=turn_id,
                    transport_id=transport_id,
                    group_id=group_id,
                    actor=actor,
                    now=time.time(),
                    content=original_text,
                    role=original_role,
                )
            )
        except Exception:  # noqa: BLE001 - 半截状态必须可见，且什么都没删
            self._log.exception(
                "Message deletion rolled back session=%s row=%s turn=%s",
                session,
                wanted,
                turn_id,
            )
            result["status"] = "rolled_back"
            result["reason"] = "transaction_failed_nothing_deleted"
            return result

        result["status"] = "deleted"
        result["deleted_id"] = wanted
        result["derived_purged"] = int((outcome or {}).get("derived_purged") or 0)
        result["derived_by_field"] = dict((outcome or {}).get("derived_by_field") or {})
        result["audit"] = {"who": str(actor or "webui"), "when": int(time.time()), "id": wanted}

        # 内存里的 continuity 状态要跟着库里那份一起收敛，否则下一次 save_state 会把它写回来
        continuity = getattr(self.bot, "continuity", None)
        if continuity is not None and hasattr(continuity, "reload"):
            try:
                await continuity.reload()
            except Exception:  # noqa: BLE001 - 库已清干净；这里失败只影响本进程缓存
                self._log.exception("Continuity reload failed after deleting row %s", wanted)

        # 内存上下文整段重载（删除走的是裸 SQL 事务）
        conversations = getattr(getattr(self.bot, "ai", None), "conversations", None)
        if conversations is not None:
            try:
                await conversations.reload_session(session)
            except Exception:  # noqa: BLE001 - 库已删干净，缓存重载失败只影响本进程
                self._log.exception("Context reload failed after deleting row %s", wanted)
            try:
                result["remaining"] = await conversations.count_messages(session)
            except Exception:  # noqa: BLE001
                result["remaining"] = None

        # 沙盒内存里的承诺也要把 time_hint 拿掉，否则下一次落盘会把它写回来
        sandbox = getattr(self.bot, "sandbox", None)
        manager = getattr(sandbox, "commitments", None)
        if manager is not None and original_text:
            wanted_hint = literal_copies.slices_for(original_text).get("time_hint") or ""
            if wanted_hint:
                cleared = 0
                try:
                    for item in manager.all():
                        if str(getattr(item, "time_hint", "") or "") == wanted_hint:
                            item.time_hint = ""
                            cleared += 1
                except Exception:  # noqa: BLE001 - 内存同步失败不影响已提交的清理
                    self._log.exception(
                        "Commitment memory sync failed after deleting row %s", wanted
                    )
                if cleared:
                    result["derived_by_field"]["time_hint_in_memory"] = cleared

        # R-28：内存事件总线里的 80 字原话切片也要摘掉（只动命中那条 payload，其余事件不动）
        bus = getattr(sandbox, "events", None)
        if bus is not None and original_text:
            try:
                purged = bus.purge_payload_content(
                    literal_copies.event_content_slice(original_text),
                    source_event_id=f"qq_{transport_id}",
                )
            except Exception:  # noqa: BLE001 - 已提交的清理不回滚，但失败必须可见
                purged = 0
                self._log.exception("Event bus purge failed after deleting row %s", wanted)
            if purged:
                result["derived_by_field"]["event_bus"] = purged

        # 回放面主动失效：删掉的消息不许再从缓冲里被读出来
        from app.conversation.topic_context import active_web_group_inbox

        assembler = active_web_group_inbox(self.bot)
        if assembler is not None and group_id:
            assembler.web_forget(group_id, transport_id)
        monitor = getattr(getattr(self.bot, "social", None), "monitor", None)
        if group_id and monitor is not None:
            removed = monitor.invalidate(group_id, [transport_id], reason="message_deleted")
            result["replay"] = {
                "group_id": group_id,
                "invalidated": removed,
                "replay_pending": monitor.replay_pending(group_id),
            }
        else:
            result["replay"] = {"skipped_reason": "no_replay_surface_for_this_message"}
        return result

    # ---------------------------------------------------------------- models

    async def model_overrides(self) -> dict[str, Any]:
        data = (
            await self.bot.database.get_setting_json("model_overrides")
            if self.bot.database
            else None
        )
        return data if isinstance(data, dict) else {}

    async def apply_model_override(self, name: str, **changes: Any) -> bool:
        """Enable/disable, edit provider/model, or reorder — hot + persisted."""
        router = self.bot.ai.router
        if "enabled" in changes and not router.set_enabled(name, bool(changes["enabled"])):
            return False
        if (changes.get("model") or changes.get("provider")) and not router.update_spec(
            name, provider=changes.get("provider"), model=changes.get("model")
        ):
            return False
        if "priority" in changes:
            names = [s["name"] for s in router.snapshot()]
            names.remove(name)
            names.insert(max(0, int(changes["priority"])), name)
            if not router.reorder(names):
                return False
        overrides = await self.model_overrides()
        overrides[name] = {**overrides.get(name, {}), **changes}
        await self.bot.database.set_setting_json("model_overrides", overrides, int(time.time()))
        return True

    async def restore_model_overrides(self) -> None:
        """Re-apply persisted overrides after a restart."""
        try:
            overrides = await self.model_overrides()
            for name, changes in overrides.items():
                if "enabled" in changes:
                    self.bot.ai.router.set_enabled(name, bool(changes["enabled"]))
                if changes.get("model") or changes.get("provider"):
                    self.bot.ai.router.update_spec(
                        name, provider=changes.get("provider"), model=changes.get("model")
                    )
            if overrides:
                self._log.info("Restored %d model override(s)", len(overrides))
        except Exception:  # noqa: BLE001
            self._log.exception("Failed to restore model overrides")

    # --------------------------------------------------------------- prompts

    async def get_prompts(self) -> dict[str, str]:
        overrides = (
            await self.bot.database.get_setting_json("prompt_overrides")
            if self.bot.database
            else None
        ) or {}
        return {
            "persona_system_prompt": self.bot.personas.persona.system_prompt,
            "memory_extraction_prompt": str(overrides.get("memory_extraction_prompt", "")),
        }

    async def save_prompts(self, data: dict[str, str]) -> None:
        if "persona_system_prompt" in data:
            persona = self.bot.personas.persona.model_copy(
                update={"system_prompt": str(data["persona_system_prompt"])}
            )
            await self.bot.personas.save(persona)
        overrides: dict[str, Any] = {}
        if "memory_extraction_prompt" in data:
            overrides["memory_extraction_prompt"] = str(data["memory_extraction_prompt"])
        if overrides and self.bot.database:
            await self.bot.database.set_setting_json(
                "prompt_overrides", overrides, int(time.time())
            )
        # 立即生效：提取器持有的是提示词本身，不重新读库
        extractor = getattr(self.bot, "extractor", None)
        if extractor is not None and "memory_extraction_prompt" in data:
            extractor.set_system_prompt(str(data["memory_extraction_prompt"]))

    # ------------------------------------------------------------------ logs

    async def logs(self, level: str = "", keyword: str = "", lines: int = 200) -> list[str]:
        path = project_path(self.bot.config.logging.log_dir)
        path = path / "catoobot.log"
        if not path.exists():
            return []

        def read_tail() -> list[str]:
            with path.open("r", encoding="utf-8", errors="replace") as fp:
                return fp.readlines()[-LOG_TAIL_LINES:]

        try:
            tail = await asyncio.to_thread(read_tail)
        except OSError:
            return []
        wanted = level.upper() if level else ""
        result = []
        for line in reversed(tail):
            text = line.rstrip("\n")
            if wanted and f"[{wanted}]" not in text:
                continue
            if keyword and keyword.lower() not in text.lower():
                continue
            result.append(text)
            if len(result) >= lines:
                break
        return result

    # --------------------------------------------------------------- runtime

    async def runtime_action(self, action: str) -> dict[str, Any]:
        bot = self.bot
        if action == "reload_persona":
            persona = await bot.character.reload_persona()
            return {"ok": True, "detail": f"persona={persona.name}"}
        if action == "reload_models":
            await bot.database.set_setting_json("model_overrides", {}, int(time.time()))
            return {"ok": True, "detail": "model overrides cleared"}
        if action == "reload_plugins":
            await bot.plugins.unload_all()
            await bot.plugins.load_all()
            return {
                "ok": True,
                "detail": f"{len(bot.plugins.loaded)} plugin(s)",
            }
        if action == "restore_model_overrides":
            await self.restore_model_overrides()
            return {"ok": True, "detail": "overrides restored"}
        return {"ok": False, "detail": f"unknown action: {action}"}

    # ---------------------------------------------------------- data transfer

    async def export_character(self) -> dict[str, Any]:
        """The whole character domain as one export document (Task 24 M1)."""
        from app.sandbox.transfer import CharacterDataTransfer

        return await CharacterDataTransfer(self.bot.database).export()

    async def import_character_preview(self, path: str) -> dict[str, Any]:
        """Dry-run an import: report what it would overwrite, never writes."""
        from app.sandbox.transfer import CharacterDataTransfer

        return await CharacterDataTransfer(self.bot.database).import_character(
            path, confirm=False, dry_run=True
        )

    async def import_character_confirm(self, path: str) -> dict[str, Any]:
        """Import with backup + a single transaction (overwrites character data)."""
        from app.sandbox.transfer import CharacterDataTransfer

        return await CharacterDataTransfer(self.bot.database).import_character(
            path, confirm=True, dry_run=False
        )
