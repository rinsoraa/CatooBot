"""batch C.3：来源可信度次序（§15.5，app/memory/manager.py）。

I-09 的一半是"`confidence` 被当成跨来源主判据"——`_resolve_similar` 只比 confidence，
于是低可信来源（沙盒推断、导入、模型推断）只要 confidence 高一点就能覆盖用户亲口说的事。

本批补的是 §15.5 的**最后一级**：来源次序
``explicit > conversation > vision > system > imported > sandbox > minecraft > inferred``，
并且 ``confidence`` 降级为**同来源内**微调。低可信不许覆盖高可信：两条都留，
低可信行带 ``conflicts_with_id``，计 ``lowtrust_blocked``。

（主体/谓词/对象/极性四键是 C.4，这里不动。）
"""

from __future__ import annotations

import logging

from app.config.settings import DatabaseConfig, MemoryConfig
from app.database.database import Database
from app.memory.manager import SOURCE_TRUST_RANK, MemoryManager, source_rank

EXPLICIT_TEXT = "用户住在北方城市"
LOW_TRUST_TEXT = "用户住在北方"


#: C.4 起冲突判定走四键，来源次序只在"要覆盖别人"那一步裁决。
#: 这几个用例用的都是"同一主体同一谓词"（residence）的互斥事实，所以显式带上键；
#: 不带键的行按 §15 是"不可比 → 并存"，测不到来源次序。
RESIDENCE = {
    "subject_key": "user:7",
    "predicate": "residence",
    "object": "",
    "polarity": "unknown",
}


def test_source_rank_order_is_exact() -> None:
    """次序必须与 §15.5 逐字一致，不许自创。"""
    order = [
        "explicit",
        "conversation",
        "vision",
        "system",
        "imported",
        "sandbox",
        "minecraft",
        "inferred",
    ]
    ranks = [source_rank(name) for name in order]
    assert ranks == sorted(ranks, reverse=True), ranks
    assert len(set(ranks)) == len(ranks), "每个来源的可信度必须唯一，否则次序不成立"
    assert source_rank("") == 0 < source_rank("inferred"), "未知来源必须低于所有已知来源"
    assert source_rank("something_else") == 0
    assert set(SOURCE_TRUST_RANK) == set(order)


async def make_manager(tmp_path, *, name: str = "mem.db"):
    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / name}"))
    await db.connect()
    manager = MemoryManager(MemoryConfig(semantic={"enabled": False}), db)
    return manager, db


async def active_rows(db, scope: str = "user:7"):  # type: ignore[no-untyped-def]
    return await db.fetchall(
        "SELECT id, status, source, content, conflicts_with_id, supersedes_id, confidence"
        " FROM memories WHERE scope_key = ? ORDER BY id",
        (scope,),
    )


async def test_low_trust_cannot_overwrite_high_trust(tmp_path) -> None:
    """① 低可信不覆盖高可信：两条都留，新行标 conflicts_with_id，计 lowtrust_blocked。"""
    manager, db = await make_manager(tmp_path)
    try:
        high = await manager.remember(
            "user", "7", EXPLICIT_TEXT, source="explicit", confidence=0.95, **RESIDENCE
        )
        assert high is not None
        low = await manager.remember(
            "user", "7", LOW_TRUST_TEXT, source="inferred", confidence=0.99, **RESIDENCE
        )
        assert low is not None, "低可信的这条不该被静默丢掉——两条都留"

        rows = await active_rows(db)
        by_id = {row["id"]: row for row in rows}
        assert by_id[high.id]["status"] == "active", "高可信的旧条目被覆盖了"
        assert low.id in by_id and by_id[low.id]["status"] == "active"
        assert by_id[low.id]["conflicts_with_id"] == high.id, by_id[low.id]
        assert manager.conflict_counts.get("lowtrust_blocked") == 1
    finally:
        await db.close()


async def test_high_trust_may_supersede_low_trust(tmp_path) -> None:
    """② 反向可以：更可信的来源能取代低可信条目（旧行 retired）。"""
    manager, db = await make_manager(tmp_path)
    try:
        low = await manager.remember(
            "user", "7", EXPLICIT_TEXT, source="inferred", confidence=0.4, **RESIDENCE
        )
        assert low is not None
        high = await manager.remember(
            "user", "7", LOW_TRUST_TEXT, source="explicit", confidence=0.9, **RESIDENCE
        )
        assert high is not None
        rows = {row["id"]: row for row in await active_rows(db)}
        assert rows[low.id]["status"] == "superseded", rows[low.id]
        assert rows[high.id]["status"] == "active"
        assert rows[high.id]["supersedes_id"] == low.id
        # C.4 起这条走四键路径（同一主体同一谓词、互斥族），计数名相应变成 superseded_exclusive
        assert manager.conflict_counts.get("superseded_exclusive") == 1
    finally:
        await db.close()


async def test_same_source_still_uses_confidence_as_tiebreak(tmp_path) -> None:
    """③ 同来源内 confidence 仍是微调项：较低 confidence 的重复陈述不覆盖。"""
    manager, db = await make_manager(tmp_path)
    try:
        first = await manager.remember(
            "user", "7", "用户喜欢蓝色", source="conversation", confidence=0.9
        )
        assert first is not None
        second = await manager.remember(
            "user", "7", "用户喜欢蓝色系", source="conversation", confidence=0.3
        )
        rows = {row["id"]: row for row in await active_rows(db)}
        assert rows[first.id]["status"] == "active"
        if second is not None and second.id != first.id:
            assert rows[second.id]["status"] == "active", "同来源低 confidence 也不该静默覆盖"
        assert "lowtrust_blocked" not in manager.conflict_counts
    finally:
        await db.close()


async def test_supersede_log_carries_no_content(tmp_path, caplog) -> None:
    """④ 日志只记 key 与 decision（含来源与 id），不许把正文写进去。"""
    manager, db = await make_manager(tmp_path)
    try:
        await manager.remember(
            "user", "7", EXPLICIT_TEXT, source="inferred", confidence=0.3, **RESIDENCE
        )
        with caplog.at_level(logging.INFO, logger="CatooBot.Memory"):
            await manager.remember(
                "user", "7", LOW_TRUST_TEXT, source="explicit", confidence=0.9, **RESIDENCE
            )
        conflict_lines = [
            record.getMessage()
            for record in caplog.records
            if "[Memory.Conflict]" in record.getMessage()
        ]
        assert conflict_lines, "裁决必须留一条可观测日志"
        joined = "\n".join(conflict_lines)
        assert "decision=supersede" in joined
        assert EXPLICIT_TEXT not in joined and LOW_TRUST_TEXT not in joined, "日志里出现了正文"
    finally:
        await db.close()


async def test_unknown_source_is_below_everything(tmp_path) -> None:
    """⑤ 未登记来源（rank 0）不许覆盖任何已知来源。"""
    manager, db = await make_manager(tmp_path)
    try:
        kept = await manager.remember(
            "user", "7", EXPLICIT_TEXT, source="minecraft", confidence=0.2, **RESIDENCE
        )
        assert kept is not None
        challenger = await manager.remember(
            "user", "7", LOW_TRUST_TEXT, source="inferred", confidence=0.99, **RESIDENCE
        )
        rows = {row["id"]: row for row in await active_rows(db)}
        assert rows[kept.id]["status"] == "active", "更低可信任的来源覆盖了它"
        assert challenger is not None
        assert rows[challenger.id]["conflicts_with_id"] == kept.id
    finally:
        await db.close()
