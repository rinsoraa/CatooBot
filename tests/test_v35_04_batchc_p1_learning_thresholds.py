"""batch C.1：学习阈值真的能被够到 + 淘汰用的是同一套价值口径。

三条阈值用例来自 Chief 的裁定，一条淘汰用例来自 Life 的 D-01：
- 同一说话人连发 3 条 → sample_count 到 3、进 active；
- 两个不同说话人各 1 条 → speaker_count 到 2、进 active；
- 同一条消息里同一短语出现两次 → 只 +1（幂等，靠消息内去重 + DB 唯一索引）；
- 淘汰归档**低**价值、保留高价值，且与 ``active_patterns`` 用同一个 ``decayed_weight``。
"""

from __future__ import annotations

from app.config.settings import DatabaseConfig, ExpressionConfig
from app.database.database import Database
from app.expression.learner import ExpressionLearner
from app.expression.store import ExpressionStore

NOW = 1_700_000_000
GROUP = "91001"


async def make(tmp_path, **overrides):
    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'expr.db'}"))
    await db.connect()
    config = ExpressionConfig(enabled=True, groups=[GROUP], **overrides)
    store = ExpressionStore(db, config, clock=lambda: NOW)
    learner = ExpressionLearner(store, config, clock=lambda: NOW)
    return store, learner, db


async def pattern_row(db, pattern: str):
    return await db.fetchone(
        "SELECT * FROM expression_patterns WHERE scope_key = ? AND pattern = ?",
        (f"group:{GROUP}", pattern),
    )


async def test_same_speaker_three_messages_reaches_sample_threshold(tmp_path) -> None:
    store, learner, db = await make(tmp_path)
    try:
        for index in range(3):
            await learner.learn_message(
                group_id=GROUP,
                user_id="u1",
                message_id=f"m{index}",
                text="好耶 今天也一起玩",
            )
        row = await pattern_row(db, "好耶")
        assert row is not None
        assert int(row["sample_count"]) == 3, "同一说话人三条消息必须累计到 3"
        assert int(row["speaker_count"]) == 1
        active = await store.active_patterns(f"group:{GROUP}", now=NOW)
        assert any(item.pattern == "好耶" for item in active), "达到 occurrences 就该进 active"
    finally:
        await db.close()


async def test_two_speakers_reach_speaker_threshold(tmp_path) -> None:
    store, learner, db = await make(tmp_path)
    try:
        await learner.learn_message(
            group_id=GROUP, user_id="u1", message_id="a", text="好家伙 这也行"
        )
        await learner.learn_message(
            group_id=GROUP, user_id="u2", message_id="b", text="好家伙 真离谱"
        )
        row = await pattern_row(db, "好家伙")
        assert row is not None
        assert int(row["speaker_count"]) == 2, "两个不同说话人必须累计到 2"
        active = await store.active_patterns(f"group:{GROUP}", now=NOW)
        assert any(item.pattern == "好家伙" for item in active), "达到 speakers 就该进 active"
    finally:
        await db.close()


async def test_repeat_inside_one_message_counts_once(tmp_path) -> None:
    store, learner, db = await make(tmp_path)
    try:
        await learner.learn_message(
            group_id=GROUP, user_id="u1", message_id="same", text="好耶 好耶 好耶"
        )
        row = await pattern_row(db, "好耶")
        assert row is not None and int(row["sample_count"]) == 1, "同一条消息内只算一次"
        results = await learner.learn_message(
            group_id=GROUP, user_id="u1", message_id="same", text="好耶 好耶"
        )
        row = await pattern_row(db, "好耶")
        assert int(row["sample_count"]) == 1, "同一 message_id 重投必须幂等"
        assert results, "重投仍会报告学习结果，但不得新增样本"
        samples = await db.fetchall(
            "SELECT id FROM expression_samples WHERE pattern_id = ? AND message_id = ?",
            (int(row["id"]), "same"),
        )
        assert len(samples) == 1, "同一条消息只能留一行样本"
    finally:
        await db.close()


async def test_evict_archives_low_value_and_keeps_high_value(tmp_path) -> None:
    """D-01：旧实现把最高价值的归档了；现在归档的是衰减后最不值的那批。"""
    store, learner, db = await make(tmp_path, max_patterns_per_group=2)
    try:
        # 高价值：两个说话人、三次出现
        for index, user in enumerate(["u1", "u2", "u1"]):
            await learner.learn_message(
                group_id=GROUP, user_id=user, message_id=f"hi{index}", text="好家伙 真离谱"
            )
        # 中价值：两个说话人、两次出现
        for index, user in enumerate(["u1", "u2"]):
            await learner.learn_message(
                group_id=GROUP, user_id=user, message_id=f"mid{index}", text="行吧 随便你"
            )
        # 低价值：一个说话人、一次出现
        await learner.learn_message(
            group_id=GROUP, user_id="u1", message_id="low", text="啊这 无语"
        )
        # 学习链路自身可能已经在超限时做过一次淘汰，所以这里以**最终状态**为准。
        await store.evict(f"group:{GROUP}")
        rows = {
            row["pattern"]: row["status"]
            for row in await db.fetchall(
                "SELECT pattern, status FROM expression_patterns WHERE scope_key = ?",
                (f"group:{GROUP}",),
            )
        }
        assert rows["好家伙"] == "active", "最高价值的必须留下"
        assert "archived" in rows.values(), "必须真的归档了某一条"
        archived = [name for name, status in rows.items() if status == "archived"]
        assert "啊这" in archived, f"应归档最低价值的候选，实际归档 {archived}"
    finally:
        await db.close()


async def test_eviction_and_injection_share_one_value_function(tmp_path) -> None:
    """同一个候选不能在注入里靠前、在淘汰里被判为低价值。"""
    from app.expression.store import decay_weight

    store, learner, db = await make(tmp_path, max_patterns_per_group=1)
    try:
        await learner.learn_message(
            group_id=GROUP, user_id="u1", message_id="a", text="新口癖 好用"
        )
        await learner.learn_message(
            group_id=GROUP, user_id="u2", message_id="b", text="新口癖 真香"
        )
        active = await store.active_patterns(f"group:{GROUP}", now=NOW)
        top = active[0]
        expected = decay_weight(use_count=top.use_count, last_seen_at=top.last_seen_at, now=NOW)
        assert top.decayed_weight(NOW) == expected, "注入排序用的就是 decay_weight"

        await store.evict(f"group:{GROUP}")
        row = await pattern_row(db, top.pattern)
        assert row is not None and row["status"] == "active", "top1 不该被淘汰"
    finally:
        await db.close()
