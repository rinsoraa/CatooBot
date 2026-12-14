"""R-28：内存事件总线里的 80 字原话切片。

四条判据（Life 登记）：R28a 删除后 snapshot() 不含该原话；R28b 总线其余事件完好、顺序不乱；
R28c 同 message_id 重投不复活；R28d 删除回滚时不许提前摘。
Chief 补的两条（事件本身还在、定位只按稳定 id）也在这里验。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.ai.context import ConversationManager
from app.config.settings import AIContextConfig, DatabaseConfig
from app.database.database import Database
from app.maintenance.literal_copies import event_content_slice
from app.sandbox.events import EventBus, SandboxEventType
from app.social.monitor import GroupConversationMonitor
from app.web.services.admin import AdminService

GROUP = "851667169"
SESSION = f"group:{GROUP}"
LONG = "这条消息足够长，用来确认进总线的切片正好是八十个字而不是整段原话" * 3
OTHER = "完全无关的另一条消息内容"


def publish_event(
    bus: EventBus, *, transport_id: str, text: str, extra: dict | None = None
) -> dict:
    payload = {
        "content": text[:80],
        "source_event_id": f"qq_{transport_id}",
        "semantic_kind": "message",
        "urgency": "normal",
    }
    if extra:
        payload.update(extra)
    bus.publish(SandboxEventType.EXTERNAL_EVENT_RECEIVED, source="qq", payload=payload)
    return payload


def contents(bus: EventBus) -> list[str]:
    return [str(item["payload"].get("content") or "") for item in bus.snapshot(limit=50)]


def test_purge_masks_only_that_event_and_keeps_ids_and_order() -> None:
    """R28a + R28b：只把命中那条的 content 换掉，事件本身、条数、顺序都不动。"""
    bus = EventBus()
    publish_event(bus, transport_id="111", text=LONG)
    publish_event(bus, transport_id="222", text=OTHER)
    bus.publish(SandboxEventType.ACTION_STARTED, source="character", payload={"reason": "play"})

    before = bus.snapshot(limit=50)
    removed = bus.purge_payload_content(event_content_slice(LONG), source_event_id="qq_111")
    after = bus.snapshot(limit=50)

    assert removed == 1
    assert [item["event_id"] for item in after] == [item["event_id"] for item in before]
    assert [item["type"] for item in after] == [item["type"] for item in before]
    assert len(after) == len(before)
    assert after[0]["payload"]["content"].startswith("[purged:")
    assert after[0]["payload"]["source_event_id"] == "qq_111"
    assert after[0]["payload"]["semantic_kind"] == "message"  # 其余键保留
    assert after[1]["payload"]["content"] == OTHER[:80]  # 别人的原话没被碰
    assert after[2]["payload"] == before[2]["payload"]  # 无 content 的事件一字不变


def test_the_slice_entering_the_bus_is_exactly_eighty_chars() -> None:
    bus = EventBus()
    publish_event(bus, transport_id="111", text=LONG)
    content = contents(bus)[0]
    assert len(content) == 80
    assert content == event_content_slice(LONG)


def test_redelivery_of_the_same_id_does_not_bring_the_text_back() -> None:
    """R28c：同一条消息重投不许复活；但别人发同样的话不受影响（不按文本匹配）。"""
    bus = EventBus()
    publish_event(bus, transport_id="111", text=LONG)
    bus.purge_payload_content(event_content_slice(LONG), source_event_id="qq_111")

    publish_event(bus, transport_id="111", text=LONG)  # 重投同一条
    publish_event(bus, transport_id="333", text=LONG)  # 另一个人发了同样的字

    seen = contents(bus)
    assert seen[0].startswith("[purged:")
    assert seen[1].startswith("[purged:")  # 同 id 重投被挡住
    assert seen[2] == LONG[:80]  # 不同 id 的同样文字保留（说明不是按文本清）


async def make_env(tmp_path):
    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'r28.db'}"))
    await db.connect()
    manager = ConversationManager(AIContextConfig(), db)
    monitor = GroupConversationMonitor(max_messages=30)
    bus = EventBus()
    bot = SimpleNamespace(
        database=db,
        ai=SimpleNamespace(conversations=manager),
        social=SimpleNamespace(monitor=monitor),
        sandbox=SimpleNamespace(events=bus),
        continuity=None,
    )
    return AdminService(bot), db, bus  # type: ignore[arg-type]


async def seed(db: Database, *, text: str = LONG, transport_id: str = "111") -> int:
    await db.execute(
        "INSERT INTO conversations (session_id, role, content, created_at) VALUES (?, "
        "'user', ?, 1000)",
        (SESSION, text),
    )
    row = await db.fetchone(
        "SELECT id FROM conversations WHERE session_id = ? ORDER BY id DESC LIMIT 1", (SESSION,)
    )
    await db.execute(
        """INSERT INTO conversation_turns (turn_id, generation_id, session_id, user_id, group_id,
               classification, status, text, silence_reason, message_ids, started_at, ended_at)
           VALUES ('turn-1', 0, ?, '7001', ?, 'single', 'open', ?, '', ?, 995, 1005)""",
        (SESSION, GROUP, text, json.dumps([transport_id])),
    )
    return int(row["id"])


async def test_delete_committed_purges_the_bus_payload(tmp_path) -> None:
    admin, db, bus = await make_env(tmp_path)
    try:
        row_id = await seed(db)
        publish_event(bus, transport_id="111", text=LONG)

        result = await admin.delete_session_message(SESSION, row_id, actor="webui")

        assert result["status"] == "deleted"
        assert result["derived_by_field"]["event_bus"] == 1
        assert contents(bus)[0].startswith("[purged:")
        assert LONG[:80] not in json.dumps(bus.snapshot(limit=50), ensure_ascii=False)
        assert await db.fetchone("SELECT id FROM conversations WHERE id = ?", (row_id,)) is None
    finally:
        await db.close()


async def test_a_rolled_back_delete_never_touches_the_bus(tmp_path) -> None:
    """R28d：事务失败时不许提前摘（payload 原位、行还在）。"""
    admin, db, bus = await make_env(tmp_path)
    try:
        row_id = await seed(db)
        publish_event(bus, transport_id="111", text=LONG)

        with pytest.raises(RuntimeError):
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
                    content=LONG,
                    role="user",
                )
            )

        assert contents(bus)[0] == LONG[:80]
        assert await db.fetchone("SELECT id FROM conversations WHERE id = ?", (row_id,)) is not None
        audit = await db.fetchone(
            "SELECT COUNT(*) AS n FROM behavior_events WHERE type='message_deleted'"
        )
        assert int(audit["n"]) == 0
    finally:
        await db.close()
