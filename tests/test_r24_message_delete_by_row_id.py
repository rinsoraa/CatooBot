"""R-24④（甲）：按行 id 删一条消息，conversations 行与 turns 原话**同一事务**。

定位规则只认 `session_id + created_at` 落在唯一 turn、且该 turn 只带 1 条 transport id；
否则整条拒绝（返回原因与候选条数，不含正文）。全程不打印正文，只用 id 与计数。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from aiohttp import web

from app.ai.context import ConversationManager
from app.config.settings import AIContextConfig, DatabaseConfig
from app.database.database import Database
from app.social.monitor import GroupConversationMonitor
from app.web.routes.identity import IdentityRoutes
from app.web.services.admin import AdminService

GROUP = "851667169"
SESSION = f"group:{GROUP}"
ORIGINAL = "这句就是必须消失的原话"


class FakeRequest:
    """Just enough of ``aiohttp.web.Request`` for these two handlers."""

    def __init__(
        self, *, query: dict[str, str] | None = None, form: dict[str, str] | None = None
    ) -> None:
        self.query = query or {}
        self._form = form or {}

    async def post(self) -> dict[str, str]:
        return dict(self._form)


async def make_env(tmp_path):
    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'r24.db'}"))
    await db.connect()
    manager = ConversationManager(AIContextConfig(), db)
    monitor = GroupConversationMonitor(max_messages=30)
    bot = SimpleNamespace(
        database=db,
        ai=SimpleNamespace(conversations=manager),
        social=SimpleNamespace(monitor=monitor),
    )
    return AdminService(bot), db, manager, monitor, bot  # type: ignore[arg-type]


async def seed_message(db: Database, *, created_at: int = 1000, content: str = ORIGINAL) -> int:
    await db.execute(
        "INSERT INTO conversations (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (SESSION, "user", content, created_at),
    )
    row = await db.fetchone(
        "SELECT id FROM conversations WHERE session_id = ? ORDER BY id DESC LIMIT 1", (SESSION,)
    )
    return int(row["id"])


async def seed_turn(
    db: Database,
    *,
    turn_id: str = "turn-1",
    message_ids: list[str] | None = None,
    text: str = ORIGINAL,
    started_at: float = 995,
    ended_at: float | None = 1005,
) -> str:
    await db.execute(
        """INSERT INTO conversation_turns (turn_id, generation_id, session_id, user_id, group_id,
               classification, status, text, silence_reason, message_ids, started_at, ended_at)
           VALUES (?, 0, ?, '7001', ?, 'single', 'open', ?, '', ?, ?, ?)""",
        (turn_id, SESSION, GROUP, text, json.dumps(message_ids or ["111"]), started_at, ended_at),
    )
    return turn_id


async def test_one_row_one_turn_deletes_the_row_and_the_turn_text(tmp_path) -> None:
    admin, db, manager, monitor, _ = await make_env(tmp_path)
    try:
        row_id = await seed_message(db)
        await seed_turn(db, message_ids=["111"])
        monitor.record(
            GROUP,
            message_id="111",
            user_id="7001",
            nickname="杏仁罐头",
            content=ORIGINAL,
            timestamp=1000.0,
        )

        result = await admin.delete_session_message(SESSION, row_id, actor="webui")

        assert result["status"] == "deleted"
        assert result["deleted_id"] == row_id
        assert result["transport_id"] == "111"
        assert result["turn_id"] == "turn-1"
        assert result["remaining"] == 0
        assert await db.fetchone("SELECT id FROM conversations WHERE id = ?", (row_id,)) is None
        turn = await db.fetchone(
            "SELECT text, status, silence_reason, message_ids FROM conversation_turns "
            "WHERE turn_id = 'turn-1'"
        )
        assert turn["text"] == ""
        assert turn["status"] == "purged"
        assert turn["silence_reason"] == "deleted_by_user"
        assert json.loads(turn["message_ids"]) == []
        assert result["replay"]["invalidated"] == 1
        assert monitor.recent(GROUP) == []
        # 回执里不许出现正文
        assert ORIGINAL not in json.dumps(result, ensure_ascii=False)
    finally:
        await db.close()


async def test_the_audit_row_records_ids_only(tmp_path) -> None:
    admin, db, _, _, _ = await make_env(tmp_path)
    try:
        row_id = await seed_message(db)
        await seed_turn(db, message_ids=["111"])
        await admin.delete_session_message(SESSION, row_id, actor="webui:admin")

        event = await db.fetchone(
            "SELECT type, scope_key, user_id, group_id, reason, detail, status FROM behavior_events"
            " WHERE type = 'message_deleted'"
        )
        assert event is not None
        assert event["scope_key"] == SESSION
        assert event["user_id"] == "webui:admin"
        assert event["group_id"] == GROUP
        assert event["reason"] == "user_request"
        detail = json.loads(event["detail"])
        assert detail["deleted_id"] == row_id
        assert detail["transport_id"] == "111"
        assert detail["turn_id"] == "turn-1"
        # 只允许 id 与计数，不许出现任何正文字段
        assert set(detail) <= {
            "deleted_id",
            "transport_id",
            "turn_id",
            "derived_purged",
            "derived_by_field",
        }
        assert isinstance(detail["derived_by_field"], dict)
        assert ORIGINAL not in event["detail"]
    finally:
        await db.close()


async def test_no_turn_covering_the_row_refuses_and_deletes_nothing(tmp_path) -> None:
    admin, db, _, _, _ = await make_env(tmp_path)
    try:
        row_id = await seed_message(db)
        await seed_turn(db, started_at=2000, ended_at=2010)  # 窗口不含 1000

        result = await admin.delete_session_message(SESSION, row_id)

        assert result["status"] == "refused"
        assert result["reason"] == "no_turn_covers_this_message"
        assert result["candidates"] == 0
        assert result["deleted_id"] is None
        assert await db.fetchone("SELECT id FROM conversations WHERE id = ?", (row_id,)) is not None
        turn = await db.fetchone("SELECT text FROM conversation_turns WHERE turn_id = 'turn-1'")
        assert turn["text"] == ORIGINAL
    finally:
        await db.close()


async def test_two_turns_covering_the_row_refuse_with_the_candidate_count(tmp_path) -> None:
    admin, db, _, _, _ = await make_env(tmp_path)
    try:
        row_id = await seed_message(db)
        await seed_turn(db, turn_id="turn-a", message_ids=["111"], started_at=995, ended_at=1005)
        await seed_turn(db, turn_id="turn-b", message_ids=["222"], started_at=998, ended_at=1002)

        result = await admin.delete_session_message(SESSION, row_id)

        assert result["status"] == "refused"
        assert result["reason"] == "several_turns_cover_this_message"
        assert result["candidates"] == 2
        assert await db.fetchone("SELECT id FROM conversations WHERE id = ?", (row_id,)) is not None
        assert ORIGINAL not in json.dumps(result, ensure_ascii=False)
    finally:
        await db.close()


async def test_a_turn_carrying_several_messages_is_refused_not_trimmed(tmp_path) -> None:
    admin, db, _, _, _ = await make_env(tmp_path)
    try:
        row_id = await seed_message(db)
        await seed_turn(db, message_ids=["111", "222"])

        result = await admin.delete_session_message(SESSION, row_id)

        assert result["status"] == "multi_id_turn"
        assert result["reason"] == "turn_carries_several_messages"
        assert result["candidates"] == 1
        assert await db.fetchone("SELECT id FROM conversations WHERE id = ?", (row_id,)) is not None
        turn = await db.fetchone(
            "SELECT text, message_ids FROM conversation_turns WHERE turn_id = 'turn-1'"
        )
        assert turn["text"] == ORIGINAL
        assert json.loads(turn["message_ids"]) == ["111", "222"]
    finally:
        await db.close()


async def test_an_unknown_row_never_touches_anything(tmp_path) -> None:
    admin, db, _, _, _ = await make_env(tmp_path)
    try:
        await seed_turn(db)
        result = await admin.delete_session_message(SESSION, 999999)
        assert result["status"] == "not_found"
        assert result["reason"] == "no_such_message_in_this_session"
        turn = await db.fetchone("SELECT text FROM conversation_turns WHERE turn_id = 'turn-1'")
        assert turn["text"] == ORIGINAL
    finally:
        await db.close()


@pytest.mark.parametrize("bad", ["", "abc", None, 1.5])
async def test_a_row_id_that_is_not_an_integer_is_refused(tmp_path, bad) -> None:
    admin, db, _, _, _ = await make_env(tmp_path)
    try:
        await seed_message(db)
        await seed_turn(db)
        result = await admin.delete_session_message(SESSION, bad)
        assert result["status"] == "refused"
        assert result["reason"] == "row_id_must_be_an_integer"
        assert result["deleted_id"] is None
    finally:
        await db.close()


async def test_a_failing_second_statement_rolls_the_row_back(tmp_path) -> None:
    """半截状态就是要消灭的形态：turns 打不中就整条回滚，行不能先删掉。"""
    admin, db, _, _, _ = await make_env(tmp_path)
    try:
        row_id = await seed_message(db)
        turn_id = await seed_turn(db)
        with pytest.raises(RuntimeError):
            await db.run_in_transaction(
                lambda conn: admin._purge_one(  # noqa: SLF001 - 直接验事务体
                    conn,
                    session_id=SESSION,
                    row_id=row_id,
                    turn_id="turn-does-not-exist",
                    transport_id=transport_ids_first(conn, turn_id),
                    group_id=GROUP,
                    actor="webui",
                    now=1000.0,
                )
            )
        assert await db.fetchone("SELECT id FROM conversations WHERE id = ?", (row_id,)) is not None
        turn = await db.fetchone(
            "SELECT text, status FROM conversation_turns WHERE turn_id = ?", (turn_id,)
        )
        assert turn["text"] == ORIGINAL
        assert turn["status"] == "open"
        audit = await db.fetchone(
            "SELECT COUNT(*) AS n FROM behavior_events WHERE type = 'message_deleted'"
        )
        assert int(audit["n"]) == 0
    finally:
        await db.close()


def transport_ids_first(conn, turn_id: str) -> str:
    row = conn.execute(
        "SELECT message_ids FROM conversation_turns WHERE turn_id = ?", (turn_id,)
    ).fetchone()
    return json.loads(row["message_ids"])[0]


async def test_the_sessions_page_offers_one_delete_form_per_message(tmp_path) -> None:
    admin, db, _, _, _ = await make_env(tmp_path)
    try:
        row_id = await seed_message(db)
        await seed_turn(db)
        routes = IdentityRoutes()
        routes._admin = admin  # type: ignore[attr-defined]

        response = await routes._sessions_page(FakeRequest(query={"id": SESSION}))  # noqa: SLF001
        html = response.text

        assert 'action="/api/sessions/messages/delete"' in html
        assert f'name="message_id" value="{row_id}"' in html
        assert 'name="confirm" value="delete"' in html
        assert "confirm(" in html  # 二次确认对话框
        assert html.count('action="/api/sessions/messages/delete"') == 1
    finally:
        await db.close()


async def test_the_web_entry_needs_a_second_confirmation(tmp_path) -> None:
    admin, db, _, _, bot = await make_env(tmp_path)
    try:
        row_id = await seed_message(db)
        await seed_turn(db)
        routes = IdentityRoutes()
        routes._admin = admin  # type: ignore[attr-defined]

        without = await routes._api_session_message_delete(  # noqa: SLF001
            FakeRequest(form={"session_id": SESSION, "message_id": str(row_id)})
        )
        assert without.status == 400
        assert await db.fetchone("SELECT id FROM conversations WHERE id = ?", (row_id,)) is not None

        with pytest.raises(web.HTTPFound) as redirected:
            await routes._api_session_message_delete(  # noqa: SLF001
                FakeRequest(
                    form={"session_id": SESSION, "message_id": str(row_id), "confirm": "delete"}
                )
            )
        assert "deleted_status=deleted" in redirected.value.location
        assert await db.fetchone("SELECT id FROM conversations WHERE id = ?", (row_id,)) is None
    finally:
        await db.close()
