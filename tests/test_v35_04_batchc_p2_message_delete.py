"""P2：对话按条删除（app/ai/context.py）。

之前只有会话级删除。这里验四件事：只删一条、其余不动、缓存收敛、定位方式明确。
全程不打印正文，只用 id 与计数。
"""

from __future__ import annotations

import hashlib

from app.ai.context import ConversationManager
from app.config.settings import AIContextConfig, DatabaseConfig
from app.database.database import Database


async def make_manager(tmp_path):
    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'conv.db'}"))
    await db.connect()
    return ConversationManager(AIContextConfig(), db, logger=None), db


async def seed(manager: ConversationManager, session: str, pairs: int) -> None:
    for index in range(pairs):
        await manager.append_user_message(session, f"问题{index}")
        await manager.append_assistant_message(session, f"回答{index}")


async def test_delete_one_message_keeps_the_rest(tmp_path) -> None:
    manager, db = await make_manager(tmp_path)
    try:
        await seed(manager, "private:1", 3)
        before = await manager.count_messages("private:1")
        assert before == 6
        row = await db.fetchone(
            "SELECT id FROM conversations WHERE session_id = ? ORDER BY id ASC LIMIT 1",
            ("private:1",),
        )
        record = await manager.delete_message("private:1", message_id=int(row["id"]))
        assert record["deleted"] == 1 and record["matched_by"] == "id"
        assert record["remaining"] == before - 1
        assert record["cache_reloaded"] is True
        history = await manager.get_context("private:1")
        assert len(history) == before - 1
        assert all(message.content != "问题0" for message in history), "被删的那条不该还在缓存里"
    finally:
        await db.close()


async def test_delete_by_content_hash_hits_only_the_newest_match(tmp_path) -> None:
    manager, db = await make_manager(tmp_path)
    try:
        await manager.append_user_message("private:1", "同一句")
        await manager.append_user_message("private:1", "别的")
        await manager.append_user_message("private:1", "同一句")
        digest = hashlib.sha256("同一句".encode()).hexdigest()
        record = await manager.delete_message("private:1", content_hash=digest)
        assert record["deleted"] == 1 and record["matched_by"] == "content_sha256"
        assert record["remaining"] == 2, "只删最近那一条，不许批量删"
        history = await manager.get_context("private:1")
        assert [m.content for m in history] == ["同一句", "别的"]
    finally:
        await db.close()


async def test_unknown_target_is_a_noop_not_an_error(tmp_path) -> None:
    manager, db = await make_manager(tmp_path)
    try:
        await seed(manager, "private:1", 1)
        missing = await manager.delete_message("private:1", message_id=999999)
        assert missing["deleted"] == 0 and missing["remaining"] == 2
        empty = await manager.delete_message("private:1")
        assert empty["deleted"] == 0 and empty["matched_by"] == ""
    finally:
        await db.close()


async def test_other_sessions_are_untouched(tmp_path) -> None:
    manager, db = await make_manager(tmp_path)
    try:
        await seed(manager, "private:1", 2)
        await seed(manager, "private:2", 2)
        row = await db.fetchone(
            "SELECT id FROM conversations WHERE session_id = ? LIMIT 1", ("private:1",)
        )
        await manager.delete_message("private:1", message_id=int(row["id"]))
        assert await manager.count_messages("private:2") == 4
        assert len(await manager.get_context("private:2")) == 4
    finally:
        await db.close()


async def test_session_level_clear_still_works(tmp_path) -> None:
    manager, db = await make_manager(tmp_path)
    try:
        await seed(manager, "private:1", 2)
        await manager.clear_context("private:1")
        assert await manager.count_messages("private:1") == 0
        assert await manager.get_context("private:1") == []
    finally:
        await db.close()
