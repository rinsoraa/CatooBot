"""P1：候选层时间衰减（expression/store.py）。

判别三件事：一是权重是**数值且可复算**，二是排序会随年龄变化而不只随计数，
三是衰减轨迹能在同一个 now 下被任何人重算出一致结果。
不拿 character/state、continuity、social/attention 的衰减顶替——那是别的对象。
"""

from __future__ import annotations

import pytest

from app.config.settings import DatabaseConfig, ExpressionConfig
from app.database.database import Database
from app.expression.store import (
    CANDIDATE_HALF_LIFE_DAYS,
    ExpressionStore,
    decay_weight,
)

DAY = 86400


async def make_store(tmp_path):
    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'expr.db'}"))
    await db.connect()
    store = ExpressionStore(db, ExpressionConfig(), clock=lambda: 1_700_000_000)
    return store, db


async def seed(
    store: ExpressionStore,
    pattern: str,
    *,
    seen_at: int,
    samples: int = 3,
    speakers: int = 2,
    use_count: int = 0,
) -> int:
    """Insert one threshold-met pattern with a chosen age and usage."""
    now = 1_700_000_000
    await store._db.execute(  # noqa: SLF001 - fixture scaffolding, not product path
        "INSERT INTO expression_patterns"
        " (scope_key, pattern, kind, sample_count, speaker_count,"
        "  first_seen_at, last_seen_at, status, created_at, updated_at, use_count,"
        "  last_used_at)"
        " VALUES (?, ?, 'phrase', ?, ?, ?, ?, 'active', ?, ?, ?, ?)",
        ("group:g1", pattern, samples, speakers, seen_at, seen_at, now, now, use_count, None),
    )
    row = await store._db.fetchone(  # noqa: SLF001
        "SELECT id FROM expression_patterns WHERE pattern = ? AND scope_key = 'group:g1'",
        (pattern,),
    )
    return int(row["id"])


def test_weight_halves_every_half_life() -> None:
    now = 1_700_000_000
    fresh = decay_weight(use_count=1, last_seen_at=now, now=now)
    one = decay_weight(use_count=1, last_seen_at=now - int(CANDIDATE_HALF_LIFE_DAYS * DAY), now=now)
    two = decay_weight(
        use_count=1, last_seen_at=now - int(2 * CANDIDATE_HALF_LIFE_DAYS * DAY), now=now
    )
    assert fresh == pytest.approx(2.0)
    assert one == pytest.approx(1.0)
    assert two == pytest.approx(0.5)
    assert fresh > one > two


def test_weight_is_pure_and_recomputable() -> None:
    """同一输入必须给同一结果——证据件才可能被别人复算。"""
    args = {"use_count": 3, "last_seen_at": 1_699_000_000, "now": 1_700_000_000}
    assert decay_weight(**args) == decay_weight(**args)


async def test_ordering_prefers_recent_over_merely_old_frequent(tmp_path) -> None:
    store, db = await make_store(tmp_path)
    try:
        now = 1_700_000_000
        ancient = await seed(store, "老口癖", seen_at=now - 120 * DAY, use_count=8)
        recent = await seed(store, "新口癖", seen_at=now - 1 * DAY, use_count=1)
        patterns = await store.active_patterns("group:g1", now=now)
        ids = [p.id for p in patterns]
        assert ids[0] == recent, f"最近的候选应排前面，实际 {ids}"
        assert ancient in ids, "老候选不该被直接删掉，只是权重更低"
    finally:
        await db.close()


async def test_decay_trace_is_a_numeric_trajectory(tmp_path) -> None:
    store, db = await make_store(tmp_path)
    try:
        now = 1_700_000_000
        await seed(store, "甲", seen_at=now - 30 * DAY, use_count=2)
        first = await store.decay_trace("group:g1", now=now)
        second = await store.decay_trace("group:g1", now=now)
        assert first and first == second, "同一 now 下轨迹必须完全一致"
        entry = first[0]
        assert set(entry) >= {"id", "pattern", "age_days", "weight", "half_life_days"}
        assert entry["half_life_days"] == CANDIDATE_HALF_LIFE_DAYS
        assert entry["age_days"] == pytest.approx(30.0, abs=0.01)
        assert 0 < entry["weight"] < 3

    finally:
        await db.close()


async def test_injection_order_follows_decay(tmp_path) -> None:
    """提示词注入顺序也走衰减，不只是 trace 里的数字。"""
    from app.expression.context import expression_context

    store, db = await make_store(tmp_path)
    try:
        now = 1_700_000_000
        await seed(store, "旧话术", seen_at=now - 200 * DAY, use_count=9)
        await seed(store, "新话术", seen_at=now - 2 * DAY, use_count=0)
        block, used = await expression_context(store, ExpressionConfig(enabled=True), "g1", now=now)
        assert "新话术" in block
        assert block.index("新话术") < block.index("旧话术"), "注入顺序应按衰减权重"
        assert len(used) >= 1
    finally:
        await db.close()


def test_decay_constants_are_not_borrowed_from_other_objects() -> None:
    """候选层衰减是它自己的常量；不许复用别的对象的衰减周期。"""
    assert CANDIDATE_HALF_LIFE_DAYS == 14.0
