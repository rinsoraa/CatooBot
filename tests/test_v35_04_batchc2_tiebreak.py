"""batch C.2：候选淘汰的**并列次序**（expression/store.py）。

QA 在 batch C.1 冻结字节上复现到的红基线：三个候选的**衰减权重完全相等**（都是 2.0），
但信息量差得很远（rich 20 样本/8 说话人、mid 10/4、thin 3/2），cap=2。

- thin 先插入 → 归档的是 **rich**（错）；
- rich 先插入 → 归档 thin（对）。

所以"权重并列时归档谁"只取决于物理行序，与"谁最受用"无关。修复把排序键定成
``(decayed_weight DESC, sample_count DESC, speaker_count DESC, last_seen_at DESC, id ASC)``，
末尾的 ``id ASC`` 让结果与插入顺序、与换库都无关。

三条用例对应用户/Chief 的验收口径：
① thin 先插入 → rich 必须留下；
② rich 先插入 → 同一结果；
③ 权重、样本、说话人数全相同 → 按 ``id`` 升序，且两次运行一致。
"""

from __future__ import annotations

import pytest

from app.config.settings import DatabaseConfig, ExpressionConfig
from app.database.database import Database
from app.expression.store import ExpressionStore, candidate_order_key

DAY = 86400
NOW = 1_700_000_000


async def make_store(tmp_path, *, cap: int = 2, name: str = "expr.db"):
    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / name}"))
    await db.connect()
    store = ExpressionStore(db, ExpressionConfig(max_patterns_per_group=cap), clock=lambda: NOW)
    return store, db


async def seed(
    store: ExpressionStore,
    pattern: str,
    *,
    seen_at: int,
    samples: int,
    speakers: int,
    use_count: int,
) -> int:
    """Insert one threshold-met active pattern with explicit value signals."""
    await store._db.execute(  # noqa: SLF001 - fixture scaffolding, not product path
        "INSERT INTO expression_patterns"
        " (scope_key, pattern, kind, sample_count, speaker_count,"
        "  first_seen_at, last_seen_at, status, created_at, updated_at, use_count,"
        "  last_used_at)"
        " VALUES (?, ?, 'phrase', ?, ?, ?, ?, 'active', ?, ?, ?, ?)",
        (
            "group:g1",
            pattern,
            samples,
            speakers,
            seen_at,
            seen_at,
            NOW,
            NOW,
            use_count,
            None,
        ),
    )
    row = await store._db.fetchone(  # noqa: SLF001
        "SELECT id FROM expression_patterns WHERE pattern = ? AND scope_key = 'group:g1'",
        (pattern,),
    )
    return int(row["id"])


async def statuses(store: ExpressionStore) -> dict[str, str]:
    rows = await store.list_patterns("group:g1")
    return {str(r["pattern"]): str(r["status"]) for r in rows}


async def seed_qa_tie(store: ExpressionStore, order: list[str]) -> dict[str, int]:
    """QA 的并列场景：三条权重都精确等于 2.0，只有信息量不同。

    rich ``use=3 / 14d``  → (1+3) × 0.5¹  = 2.0，20 样本 / 8 说话人
    mid  ``use=1 / 0d``   → (1+1) × 0.5⁰  = 2.0，10 样本 / 4 说话人
    thin ``use=7 / 28d``  → (1+7) × 0.5²  = 2.0， 3 样本 / 2 说话人
    """
    spec = {
        "rich": dict(seen_at=NOW - 14 * DAY, samples=20, speakers=8, use_count=3),
        "mid": dict(seen_at=NOW, samples=10, speakers=4, use_count=1),
        "thin": dict(seen_at=NOW - 28 * DAY, samples=3, speakers=2, use_count=7),
    }
    ids: dict[str, int] = {}
    for name in order:
        ids[name] = await seed(store, name, **spec[name])
    return ids


async def test_tie_weights_are_exactly_equal(tmp_path) -> None:
    """先把"这确实是并列"钉住：否则后面的断言等于没验并列。"""
    store, db = await make_store(tmp_path)
    try:
        await seed_qa_tie(store, ["rich", "mid", "thin"])
        patterns = {p.pattern: p for p in await store.active_patterns("group:g1", now=NOW)}
        weights = {name: p.decayed_weight(NOW) for name, p in patterns.items()}
        assert weights == {"rich": 2.0, "mid": 2.0, "thin": 2.0}, weights
        # 并列但信息量不同——这正是 QA 的用例，不是三个人权重都不同的那种。
        assert patterns["rich"].sample_count == 20
        assert patterns["thin"].sample_count == 3
    finally:
        await db.close()


async def test_1_thin_first_keeps_rich(tmp_path) -> None:
    """① thin 先插入 → 归档 thin，rich（20/8）必须留下。"""
    store, db = await make_store(tmp_path)
    try:
        await seed_qa_tie(store, ["thin", "mid", "rich"])
        evicted = await store.evict("group:g1")
        final = await statuses(store)
        assert evicted == 1, evicted
        assert final["thin"] == "archived", final
        assert final["rich"] == "active", f"最受用的口癖被归档了：{final}"
        assert final["mid"] == "active", final
    finally:
        await db.close()


async def test_2_rich_first_gives_same_answer(tmp_path) -> None:
    """② rich 先插入 → 与①同一结果（结果不许随插入顺序变）。"""
    store, db = await make_store(tmp_path)
    try:
        await seed_qa_tie(store, ["rich", "mid", "thin"])
        evicted = await store.evict("group:g1")
        final = await statuses(store)
        assert evicted == 1, evicted
        assert final["thin"] == "archived", final
        assert final["rich"] == "active", final
        assert final["mid"] == "active", final
    finally:
        await db.close()


async def test_3_all_equal_ties_break_on_id_and_repeat(tmp_path) -> None:
    """③ 权重/样本/说话人数全相同 → 按 id 升序，且两次运行一致。"""
    seen: list[dict[str, str]] = []
    for run in range(2):
        store, db = await make_store(tmp_path, name=f"tie-{run}.db")
        try:
            ids = []
            for name in ("alpha", "beta", "gamma"):
                ids.append(
                    await seed(
                        store,
                        name,
                        seen_at=NOW,
                        samples=3,
                        speakers=2,
                        use_count=0,
                    )
                )
            # 全键相同 → 只剩 id 兜底：升序在前，末尾（最大 id）被归档。
            order = [p.pattern for p in await store.active_patterns("group:g1", now=NOW)]
            assert order == ["alpha", "beta", "gamma"], order
            ids_by_name = dict(zip(order, ids, strict=True))
            assert ids_by_name["alpha"] < ids_by_name["gamma"], ids

            evicted = await store.evict("group:g1")
            final = await statuses(store)
            assert evicted == 1, evicted
            assert final["gamma"] == "archived", f"应归档最大 id，实际 {final}"
            assert final["alpha"] == "active", final
            assert final["beta"] == "active", final
            seen.append(final)
        finally:
            await db.close()
    assert seen[0] == seen[1], "同一输入两次运行结果必须相同"


async def test_4_evict_and_injection_share_one_key(tmp_path) -> None:
    """淘汰与注入同一个键：active_patterns 的顺序就是 evict 的保留优先级。"""
    store, db = await make_store(tmp_path, cap=2)
    try:
        await seed_qa_tie(store, ["thin", "rich", "mid"])
        before = await store.active_patterns("group:g1", now=NOW)
        keys = [candidate_order_key(p, NOW) for p in before]
        assert keys == sorted(keys), f"注入顺序必须是同一个键的升序：{keys}"
        await store.evict("group:g1")
        after = await store.active_patterns("group:g1", now=NOW)
        assert [p.pattern for p in after] == [p.pattern for p in before][:2], (
            "被淘汰的必须正好是键排序末尾的那些"
        )
    finally:
        await db.close()


async def test_5_evict_is_repeatable_on_the_same_db(tmp_path) -> None:
    """同一份数据上重复淘汰不应再多归档（幂等）。"""
    store, db = await make_store(tmp_path)
    try:
        await seed_qa_tie(store, ["thin", "mid", "rich"])
        assert await store.evict("group:g1") == 1
        assert await store.evict("group:g1") == 0
    finally:
        await db.close()


# ------------------------------------------------------------------ R-12 池一致


async def test_6_life_case_high_evidence_survives_at_cap_1(tmp_path) -> None:
    """Life 的最小复现（C.1 上是红的）：cap=1，两条权重全等。

    `啊这` 1 样本 / 1 说话人、`好家伙` 5 样本 / 3 说话人，同 `use_count=0`、
    同 `last_seen_at` → 权重都是 1.0。期望归档 `啊这`；C.1 上归档的是 `好家伙`。
    """
    seen = []
    for run in range(2):
        store, db = await make_store(tmp_path, cap=1, name=f"life-{run}.db")
        try:
            await seed(store, "啊这", seen_at=NOW, samples=1, speakers=1, use_count=0)
            await seed(store, "好家伙", seen_at=NOW, samples=5, speakers=3, use_count=0)
            rows = {p.pattern: p for p in await store._active_rows("group:g1")}  # noqa: SLF001
            assert rows["啊这"].decayed_weight(NOW) == 1.0
            assert rows["好家伙"].decayed_weight(NOW) == 1.0, "这两条必须真并列"

            assert await store.evict("group:g1") == 1
            final = await statuses(store)
            assert final["啊这"] == "archived", f"低证据的没被归档：{final}"
            assert final["好家伙"] == "active", f"高证据的被归档了：{final}"
            seen.append(final)
        finally:
            await db.close()
    assert seen[0] == seen[1], "连跑两次必须一致"


async def test_7_young_pattern_is_not_evicted_before_stale_zero_use(tmp_path) -> None:
    """① 年轻低门槛候选不得先于"陈旧零使用"的行被淘汰（阈值可达性不被淘汰拆掉）。

    刚学的新行大多是 ``use=0``、低于门槛；如果淘汰把它排在末尾、一过 cap 先拿它开刀，
    "同一句话被多次听到"就永远发生不了。衰减权重本身已经保护它：新行权重≈1.0，
    陈旧零使用行权重趋近 0。
    """
    store, db = await make_store(tmp_path, cap=1)
    try:
        young = await seed(store, "刚学的", seen_at=NOW, samples=1, speakers=1, use_count=0)
        stale = await seed(
            store,
            "陈旧的",
            seen_at=NOW - 180 * DAY,
            samples=3,
            speakers=2,
            use_count=0,
        )
        rows = {p.id: p for p in await store._active_rows("group:g1")}  # noqa: SLF001
        assert rows[young].decayed_weight(NOW) == pytest.approx(1.0)
        assert rows[stale].decayed_weight(NOW) < 0.01, "陈旧的零使用行权重必须趋近 0"

        assert await store.evict("group:g1") == 1
        final = await statuses(store)
        assert final["陈旧的"] == "archived", f"陈旧零使用行应先走：{final}"
        assert final["刚学的"] == "active", f"年轻候选被提前淘汰了：{final}"
    finally:
        await db.close()


async def test_7b_injectable_with_more_evidence_wins_same_weight(tmp_path) -> None:
    """② 同权重下 ``5/3`` 必须赢过 ``1/1``（即便 ``1/1`` 那条物理行序在前）。"""
    store, db = await make_store(tmp_path, cap=1)
    try:
        low = await seed(store, "啊这", seen_at=NOW, samples=1, speakers=1, use_count=0)
        high = await seed(store, "好家伙", seen_at=NOW, samples=5, speakers=3, use_count=0)
        rows = {p.id: p for p in await store._active_rows("group:g1")}  # noqa: SLF001
        assert rows[low].decayed_weight(NOW) == rows[high].decayed_weight(NOW)
        # 注入池只认 ``high``：``low`` 不过门槛（1 样本 / 1 说话人）。
        assert [p.pattern for p in await store.candidate_pool("group:g1")] == ["好家伙"]

        assert await store.evict("group:g1") == 1
        final = await statuses(store)
        assert final["啊这"] == "archived", f"低证据的没被归档：{final}"
        assert final["好家伙"] == "active", f"高证据的被归档了：{final}"
    finally:
        await db.close()


async def test_8_pool_uses_one_threshold_predicate(tmp_path) -> None:
    """门槛只有一处实现：``meets_threshold`` 与注入池逐条一致（不各写一遍）。"""
    from app.expression.store import meets_threshold

    store, db = await make_store(tmp_path, cap=10)
    try:
        await seed(store, "甲", seen_at=NOW, samples=3, speakers=1, use_count=0)
        await seed(store, "乙", seen_at=NOW, samples=1, speakers=2, use_count=0)
        await seed(store, "丙", seen_at=NOW, samples=2, speakers=1, use_count=0)
        cfg = store._config  # noqa: SLF001 - asserting the product predicate itself
        rows = await store._active_rows("group:g1")  # noqa: SLF001
        expected = {
            p.pattern
            for p in rows
            if meets_threshold(
                p, min_speakers=cfg.min_speakers, min_occurrences=cfg.min_occurrences
            )
        }
        actual = {p.pattern for p in await store.candidate_pool("group:g1")}
        assert actual == expected == {"甲", "乙"}, (actual, expected)
        assert "丙" not in actual, "2 样本 / 1 说话人 不该过门槛"
    finally:
        await db.close()


# --------------------------------------------------------- duplicate 是死分支


async def test_9_duplicate_reason_is_unreachable(tmp_path) -> None:
    """``duplicate`` 是防御性死分支：候选在进循环前已按消息去重。

    同一消息里 `笑死` 出现三次 → 只返回一条 ``learned``，不出现 ``duplicate``；
    幂等由 ``expression_samples(pattern_id, message_id)`` 唯一索引保证（重投只 1 行）。
    所以「重复抑制」的 PASS 依据是**候选去重 + DB 唯一索引**，不是这个原因串。
    """
    from app.config.settings import ExpressionConfig
    from app.expression.learner import DUPLICATE_REASON, ExpressionLearner

    store, db = await make_store(tmp_path)
    try:
        cfg = ExpressionConfig(enabled=True)
        learner = ExpressionLearner(store, cfg, clock=lambda: NOW)
        first = await learner.learn_message(
            group_id="g1", user_id="u1", message_id="m1", text="笑死，笑死，笑死"
        )
        assert first == [("笑死", "learned")], first
        assert all(reason != DUPLICATE_REASON for _, reason in first)

        # 同一 message_id 重投：新 pattern 分支不会走，样本唯一索引挡住重复行。
        second = await learner.learn_message(
            group_id="g1", user_id="u1", message_id="m1", text="笑死，笑死，笑死"
        )
        assert second == [("笑死", "learned")], second
        rows = await store.list_patterns("group:g1")
        assert len(rows) == 1, rows
        samples = await store.samples(int(rows[0]["id"]))
        assert len(samples) == 1, f"同一 message_id 只能留 1 行样本：{samples}"
    finally:
        await db.close()
