"""R-24 字面副本清理：continuity 状态 JSON + 真表 + 口癖样本，同一事务。

覆盖 Life 的判据 A（删完逐表 0 命中）、B（下一回合 system 无该前缀）、
C（前缀撞车不过删）、D（删 assistant 行才清 last_response_context）。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from app.ai.context import ConversationManager
from app.config.settings import AIContextConfig, DatabaseConfig
from app.database.database import Database
from app.maintenance.literal_copies import slices_for
from app.social.monitor import GroupConversationMonitor
from app.web.services.admin import AdminService

GROUP = "851667169"
SESSION = f"group:{GROUP}"
SHORT = "周末要不要一起去吃火锅然后顺便看电影呢"
LONG = SHORT + "，之后再去逛夜市买点东西回来"
REPLY = "好呀，那就说定了，晚上七点出发别迟到哦"


async def make_env(tmp_path):
    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'lit.db'}"))
    await db.connect()
    manager = ConversationManager(AIContextConfig(), db)
    monitor = GroupConversationMonitor(max_messages=30)
    bot = SimpleNamespace(
        database=db,
        ai=SimpleNamespace(conversations=manager),
        social=SimpleNamespace(monitor=monitor),
        continuity=None,
    )
    return AdminService(bot), db, monitor


async def seed_message(
    db: Database, content: str, *, role: str = "user", created_at: int = 1000
) -> int:
    await db.execute(
        "INSERT INTO conversations (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (SESSION, role, content, created_at),
    )
    row = await db.fetchone(
        "SELECT id FROM conversations WHERE session_id = ? ORDER BY id DESC LIMIT 1", (SESSION,)
    )
    return int(row["id"])


async def seed_turn(
    db: Database, message_ids: list[str], *, text: str, turn_id: str = "turn-1"
) -> str:
    await db.execute(
        """INSERT INTO conversation_turns (turn_id, generation_id, session_id, user_id, group_id,
               classification, status, text, silence_reason, message_ids, started_at, ended_at)
           VALUES (?, 0, ?, '7001', ?, 'single', 'open', ?, '', ?, 995, 1005)""",
        (turn_id, SESSION, GROUP, text, json.dumps(message_ids)),
    )
    return turn_id


async def seed_continuity(db: Database, state: dict) -> None:
    await db.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES ('character_continuity', ?, 1)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (json.dumps(state, ensure_ascii=False),),
    )


def continuity_state_for(text: str, *, reply: str = "", provenance: dict | None = None) -> dict:
    s = slices_for(text)
    entry = {
        "field": "current_interest",
        "value": s["current_interest"],
        "visibility": "PUBLIC_CHARACTER_STATE",
        "scopes": [],
        "source": "conversation_topic",
        "updated_at": 1000.0,
        "expires_at": 9999999999.0,
    }
    if provenance:
        entry["provenance"] = provenance
    state = {
        "current_interest": s["current_interest"],
        "last_response_context": str(reply or "")[:200],
        "recent_events": [s["micro_events"], "完全无关的世界事件"],
        "open_loops": [
            {"id": "loop_1", "type": "plan", "summary": s["open_loops"], "status": "open"}
        ],
        "context_entries": [entry],
    }
    return state


async def seed_tables(db: Database, text: str) -> None:
    s = slices_for(text)
    await db.execute(
        "INSERT INTO open_loops (id, type, summary, detail, status, scope_key, progress, source,"
        " confidence, created_at, updated_at) VALUES ('loop_db', 'plan', ?, '', 'open', 'k', 0,"
        " 'user_mentioned_unfinished', 0.5, 1, 1)",
        (s["open_loops"],),
    )
    await db.execute(
        "INSERT INTO shared_experiences (id, user_id, type, summary, detail, keywords,"
        " times_referenced, confidence, source, created_at, updated_at)"
        " VALUES ('shx_db', 'u', 'shared_topic', ?, '', '[]', 1, 0.6, 'conversation_cue', 1, 1)",
        (s["shared_experiences"],),
    )
    await db.execute(
        "INSERT INTO micro_events (id, summary, kind, related_activity, reason_code, created_at)"
        " VALUES ('mic_db', ?, 'ambient', '', 'world_tick', 1)",
        (s["micro_events"],),
    )
    await db.execute(
        "INSERT INTO expression_samples (pattern_id, message_id, user_id, text, seen_at)"
        " VALUES (1, '111', 'u', ?, 1)",
        (text[:80],),
    )


async def survivors(db: Database, text: str) -> list[str]:
    s = slices_for(text)
    found: list[str] = []
    row = await db.fetchone("SELECT value FROM settings WHERE key = 'character_continuity'")
    blob = str(row["value"] or "") if row else ""
    if any(value and value in blob for value in s.values()):
        found.append("settings")
    for table, column, field in (
        ("open_loops", "summary", "open_loops"),
        ("shared_experiences", "summary", "shared_experiences"),
        ("micro_events", "summary", "micro_events"),
    ):
        hit = await db.fetchone(f"SELECT 1 AS n FROM {table} WHERE {column} = ?", (s[field],))
        if hit:
            found.append(table)
    if await db.fetchone("SELECT 1 AS n FROM expression_samples WHERE message_id = ?", ("111",)):
        found.append("expression_samples")
    return found


async def test_delete_clears_every_literal_copy_and_counts_by_field(tmp_path) -> None:
    admin, db, monitor = await make_env(tmp_path)
    try:
        row_id = await seed_message(db, SHORT)
        await seed_turn(db, ["111"], text=SHORT)
        await seed_continuity(db, continuity_state_for(SHORT, reply=REPLY))
        await seed_tables(db, SHORT)
        monitor.record(
            GROUP,
            message_id="111",
            user_id="7001",
            nickname="杏仁罐头",
            content=SHORT,
            timestamp=1000.0,
        )
        assert await survivors(db, SHORT) == [
            "settings",
            "open_loops",
            "shared_experiences",
            "micro_events",
            "expression_samples",
        ]

        result = await admin.delete_session_message(SESSION, row_id, actor="webui")

        assert result["status"] == "deleted"
        by_field = result["derived_by_field"]
        assert by_field["current_interest"] == 2  # 顶层一格 + context_entries 一条
        assert by_field["open_loops"] == 2  # 状态列表 + 真表
        assert by_field["shared_experiences"] == 1
        assert by_field["micro_events"] == 1  # 真表
        assert by_field["recent_events"] == 1  # 状态里那条"最近发生"
        assert by_field["expression_samples"] == 1
        assert result["derived_purged"] == sum(by_field.values()) == 8
        assert "last_response_context" not in by_field  # 判据 D：删 user 行不动她的回复副本
        assert await survivors(db, SHORT) == []
        state = json.loads(
            (await db.fetchone("SELECT value FROM settings WHERE key='character_continuity'"))[
                "value"
            ]
        )
        assert state["current_interest"] == ""
        assert state["last_response_context"] == REPLY[:200]  # 保留
        assert state["context_entries"] == []
        assert state["recent_events"] == ["完全无关的世界事件"]
        assert state["open_loops"] == []
        assert SHORT not in json.dumps(result, ensure_ascii=False)
    finally:
        await db.close()


async def test_deleting_an_assistant_row_also_clears_its_reply_copy(tmp_path) -> None:
    """判据 D：删她的那条回复时，last_response_context 必须一起清。"""
    admin, db, _ = await make_env(tmp_path)
    try:
        row_id = await seed_message(db, REPLY, role="assistant")
        await seed_turn(db, ["222"], text=REPLY)
        await seed_continuity(db, continuity_state_for(REPLY, reply=REPLY))

        result = await admin.delete_session_message(SESSION, row_id, actor="webui")

        assert result["status"] == "deleted"
        assert result["derived_by_field"].get("last_response_context") == 1
        state = json.loads(
            (await db.fetchone("SELECT value FROM settings WHERE key='character_continuity'"))[
                "value"
            ]
        )
        assert state["last_response_context"] == ""
        # 判据 D3：用户那条消息还在，它的 current_interest 副本不许被顺手清掉
        assert state["current_interest"] == slices_for(REPLY)["current_interest"]
    finally:
        await db.close()


async def test_the_same_turn_clears_only_the_field_that_row_could_have_produced(tmp_path) -> None:
    """D1/D3：同一 turn 的两条派生条目各带 provenance，删 user 行只清用户那一半。"""
    admin, db, _ = await make_env(tmp_path)
    try:
        user_slices = slices_for(SHORT)
        reply_slices = slices_for(REPLY)
        row_id = await seed_message(db, SHORT, role="user")
        await seed_turn(db, ["111"], text=SHORT)
        state = {
            "current_interest": user_slices["current_interest"],
            "last_response_context": reply_slices["last_response_context"],
            "recent_events": [],
            "open_loops": [],
            "context_entries": [
                {
                    "field": "current_interest",
                    "value": user_slices["current_interest"],
                    "visibility": "PUBLIC_CHARACTER_STATE",
                    "scopes": [],
                    "source": "conversation_topic",
                    "updated_at": 1000.0,
                    "expires_at": 9999999999.0,
                    "provenance": {"turn_id": "turn-1", "message_ids": "111"},
                },
                {
                    "field": "last_response_context",
                    "value": reply_slices["last_response_context"],
                    "visibility": "PUBLIC_CHARACTER_STATE",
                    "scopes": [],
                    "source": "post_reply_observation",
                    "updated_at": 1000.0,
                    "expires_at": 9999999999.0,
                    # 同一条 turn 的 provenance：以前它会让这条也被删掉（D1）
                    "provenance": {"turn_id": "turn-1", "message_ids": "111"},
                },
            ],
        }
        await seed_continuity(db, state)

        result = await admin.delete_session_message(SESSION, row_id, actor="webui")

        assert result["status"] == "deleted"
        by_field = result["derived_by_field"]
        assert by_field["current_interest"] == 2  # 顶层 + 条目
        assert "last_response_context" not in by_field
        fresh = json.loads(
            (await db.fetchone("SELECT value FROM settings WHERE key='character_continuity'"))[
                "value"
            ]
        )
        assert [e["field"] for e in fresh["context_entries"]] == ["last_response_context"]
        assert fresh["last_response_context"] == reply_slices["last_response_context"]
    finally:
        await db.close()


async def test_a_colliding_longer_message_keeps_its_own_copies(tmp_path) -> None:
    """判据 C：短消息是长消息的前缀时，删短的不能连带删长的副本。"""
    admin, db, _ = await make_env(tmp_path)
    try:
        short_slices = slices_for(SHORT)
        long_slices = slices_for(LONG)
        row_id = await seed_message(db, SHORT)
        await seed_turn(db, ["111"], text=SHORT)
        await seed_continuity(db, continuity_state_for(SHORT))
        await seed_tables(db, SHORT)
        await db.execute(
            "INSERT INTO shared_experiences (id, user_id, type, summary, detail, keywords,"
            " times_referenced, confidence, source, created_at, updated_at)"
            " VALUES ('shx_long', 'u', 'shared_topic', ?, '', '[]', 1, 0.6, "
            "'conversation_cue', 1, 1)",
            (long_slices["shared_experiences"],),
        )
        await db.execute(
            "INSERT INTO micro_events (id, summary, kind, related_activity, "
            "reason_code, created_at)"
            " VALUES ('mic_long', ?, 'ambient', '', 'world_tick', 1)",
            (long_slices["micro_events"],),
        )

        await admin.delete_session_message(SESSION, row_id, actor="webui")

        assert await db.fetchone("SELECT 1 AS n FROM shared_experiences WHERE id='shx_long'")
        assert await db.fetchone("SELECT 1 AS n FROM micro_events WHERE id='mic_long'")
        assert not await db.fetchone(
            "SELECT 1 AS n FROM shared_experiences WHERE summary = ?",
            (short_slices["shared_experiences"],),
        )
    finally:
        await db.close()


async def test_provenance_clears_an_entry_even_when_the_text_differs(tmp_path) -> None:
    """新写入带 provenance：值对不上也按 turn_id 清掉。"""
    admin, db, _ = await make_env(tmp_path)
    try:
        row_id = await seed_message(db, SHORT)
        await seed_turn(db, ["111"], text=SHORT)
        state = continuity_state_for(SHORT, provenance={"turn_id": "turn-1", "message_ids": "111"})
        state["context_entries"][0]["value"] = "被改写成别的字了"
        await seed_continuity(db, state)

        result = await admin.delete_session_message(SESSION, row_id, actor="webui")

        assert result["status"] == "deleted"
        fresh = json.loads(
            (await db.fetchone("SELECT value FROM settings WHERE key='character_continuity'"))[
                "value"
            ]
        )
        assert fresh["context_entries"] == []
    finally:
        await db.close()


async def test_a_promise_keeps_but_its_verbatim_hint_is_blanked(tmp_path) -> None:
    """L7：承诺本身不能消失，但"这句原话"要从 time_hint 里拿掉。"""
    admin, db, _ = await make_env(tmp_path)
    try:
        row_id = await seed_message(db, SHORT)
        await seed_turn(db, ["111"], text=SHORT)
        hint = slices_for(SHORT)["time_hint"]
        await db.execute(
            "INSERT INTO sandbox_commitments (commitment_id, character_id, person_id, kind,"
            " status, strength, description, time_hint, created_at, updated_at)"
            " VALUES ('cmt_1', 'c1', 'p1', 'shared_activity', 'pending', 'explicit',"
            " '与杏仁罐头的约定：gaming', ?, 1, 1)",
            (hint,),
        )

        result = await admin.delete_session_message(SESSION, row_id, actor="webui")

        assert result["status"] == "deleted"
        assert result["derived_by_field"]["time_hint"] == 1
        row = await db.fetchone(
            "SELECT time_hint, description, status FROM sandbox_commitments WHERE "
            "commitment_id='cmt_1'"
        )
        assert row["time_hint"] == ""
        assert row["description"] == "与杏仁罐头的约定：gaming"  # 中性一行不动
        assert row["status"] == "pending"  # 承诺还在
    finally:
        await db.close()


async def test_a_sandbox_style_micro_event_copy_is_cleared_too(tmp_path) -> None:
    """L12 口径（QA 更正）：`micro_events` 在 QQ 回合不可达、沙盒可达。

    这条不假装 QQ 回合会写它，只验"只要那张表里出现被删消息的等值切片，清理就生效"；
    QQ 回合的绿例判据反过来——**不该出现 `micro_events` 命中**，出现即说明有新写入路径。
    """
    admin, db, _ = await make_env(tmp_path)
    try:
        row_id = await seed_message(db, SHORT)
        await seed_turn(db, ["111"], text=SHORT)
        slice_120 = slices_for(SHORT)["micro_events"]
        await db.execute(
            "INSERT INTO micro_events (id, summary, kind, related_activity, "
            "reason_code, created_at)"
            " VALUES ('mic_sandbox', ?, 'world', 'gaming', 'world_event', 1)",
            (slice_120,),
        )

        result = await admin.delete_session_message(SESSION, row_id, actor="webui")

        assert result["status"] == "deleted"
        assert result["derived_by_field"]["micro_events"] == 1
        assert not await db.fetchone("SELECT 1 AS n FROM micro_events WHERE id='mic_sandbox'")
    finally:
        await db.close()


async def test_a_failed_purge_rolls_everything_back(tmp_path) -> None:
    """清理失败整条回滚：行、turn、副本、审计一起不动。"""
    admin, db, _ = await make_env(tmp_path)
    try:
        row_id = await seed_message(db, SHORT)
        await seed_turn(db, ["111"], text=SHORT)
        await seed_continuity(db, continuity_state_for(SHORT, reply=REPLY))
        await seed_tables(db, SHORT)
        original = await db.fetchone("SELECT value FROM settings WHERE key='character_continuity'")

        try:
            await db.run_in_transaction(
                lambda conn: admin._purge_one(  # noqa: SLF001
                    conn,
                    session_id=SESSION,
                    row_id=row_id,
                    turn_id="turn-does-not-exist",
                    transport_id="111",
                    group_id=GROUP,
                    actor="webui",
                    now=1000.0,
                    content=SHORT,
                    role="user",
                )
            )
        except RuntimeError:
            pass

        assert await db.fetchone("SELECT id FROM conversations WHERE id = ?", (row_id,)) is not None
        after = await db.fetchone("SELECT value FROM settings WHERE key='character_continuity'")
        assert after["value"] == original["value"]
        assert await survivors(db, SHORT) == [
            "settings",
            "open_loops",
            "shared_experiences",
            "micro_events",
            "expression_samples",
        ]
        audit = await db.fetchone(
            "SELECT COUNT(*) AS n FROM behavior_events WHERE type='message_deleted'"
        )
        assert int(audit["n"]) == 0
    finally:
        await db.close()
