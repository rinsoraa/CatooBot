"""batch C.4：记忆冲突四键（§15 r2，app/memory/manager.py）。

I-09 的正题：同一件事换个说法，她两条都当真。修法不是调 bigram 阈值，而是给记忆标上
「这条讲的是谁、哪类属性、哪个对象、正反极性」，由**型**决定合并语义：

* 互斥族（residence / occupation / …）：只能有一个当前值 → 时间新者 supersede；
* 可叠加族（preference.* / interest.* / …）：不同对象**并存**；同对象反极性 = **改主意**，
  后者 supersede；
* 任一键缺失 → **不可比、并存**，并计数（fail-open 到这里的意思：宁可两条都在，
  也不许误合并把对的那条删掉）；
* 来源次序在"要覆盖别人"那一步裁决（C.3 已实现）。

关键点是 §15.7 的**成对反例**：
`喜欢猫 → 也喜欢狗` 必须并存；`喜欢猫 → 现在不喜欢猫了` 必须 supersede。
只过其中一条等于没修。
"""

from __future__ import annotations

from app.config.settings import DatabaseConfig, MemoryConfig
from app.database.database import Database
from app.memory.manager import (
    ADDITIVE_PREDICATE_PREFIXES,
    EXCLUSIVE_PREDICATES,
    MemoryManager,
    normalize_object,
    predicate_kind,
)

SCOPE, REF = "user", "7"


async def make_manager(tmp_path, *, name: str = "keys.db"):
    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / name}"))
    await db.connect()
    manager = MemoryManager(MemoryConfig(semantic={"enabled": False}), db)
    return manager, db


async def rows(db):  # type: ignore[no-untyped-def]
    return await db.fetchall(
        "SELECT id, status, content, subject_key, predicate, object, polarity,"
        " supersedes_id, conflicts_with_id FROM memories"
        " WHERE scope_key = ? ORDER BY id",
        (f"{SCOPE}:{REF}",),
    )


async def remember(manager, content: str, **keys):  # type: ignore[no-untyped-def]
    params = {
        "subject_key": "user:7",
        "predicate": "preference.item",
        "object": "猫",
        "polarity": "positive",
    }
    params.update(keys)
    return await manager.remember(SCOPE, REF, content, source="conversation", **params)


# ------------------------------------------------------------- 纯函数/词表


def test_predicate_vocabulary_is_closed() -> None:
    """封闭词表 v1：互斥族写死；可叠加族只认前缀；词表外一律 None（= 不可比）。"""
    assert {
        "residence",
        "occupation",
        "name_pref",
        "relationship.stage",
        "location.current",
        "schedule.one_off",
    } == EXCLUSIVE_PREDICATES
    assert ADDITIVE_PREDICATE_PREFIXES == (
        "preference.",
        "interest.",
        "habit.",
        "possession.",
        "trait.",
    )
    assert predicate_kind("residence") == "exclusive"
    assert predicate_kind("preference.item") == "additive"
    assert predicate_kind("mood") is None, "词表外不许有兜底谓词"
    assert predicate_kind("") is None
    assert predicate_kind("OTHER") is None


def test_object_normalisation_does_not_merge_synonyms() -> None:
    """最小归一：去空白/标点/大小写；**不合并同义词**（猫 ≠ 小猫）。"""
    assert normalize_object(" 可乐 ") == "可乐"
    assert normalize_object("Cat") == "cat"
    assert normalize_object("猫，") == "猫"
    assert normalize_object("小猫") != normalize_object("猫")


# ------------------------------------------------------- §15.7 关键反例


async def test_residence_flip_supersedes_despite_low_text_overlap(tmp_path) -> None:
    """反例 1：`我住在北方` → `我现在住在南方`（bigram 重叠只有 0.556）必须 supersede。

    这条**不靠**文本相似度：四个键给出同一个 (subject, predicate) 的互斥族，
    所以重叠再低也判得对。
    """
    manager, db = await make_manager(tmp_path)
    try:
        old = await manager.remember(
            SCOPE,
            REF,
            "用户住在北方",
            source="conversation",
            subject_key="user:7",
            predicate="residence",
            object="",
            polarity="unknown",
        )
        new = await manager.remember(
            SCOPE,
            REF,
            "用户现在住在南方",
            source="conversation",
            subject_key="user:7",
            predicate="residence",
            object="",
            polarity="unknown",
        )
        assert old is not None and new is not None
        by_id = {row["id"]: row for row in await rows(db)}
        assert by_id[old.id]["status"] == "superseded", by_id[old.id]
        assert by_id[new.id]["status"] == "active"
        assert by_id[new.id]["supersedes_id"] == old.id
        assert manager.conflict_counts.get("superseded_exclusive") == 1
    finally:
        await db.close()


async def test_preference_new_object_coexists(tmp_path) -> None:
    """反例 3：`喜欢猫` → `也喜欢狗` → **必须并存**（多一个喜好，不是冲突）。"""
    manager, db = await make_manager(tmp_path)
    try:
        cat = await remember(manager, "用户喜欢猫", object="猫")
        dog = await remember(manager, "用户也喜欢狗", object="狗")
        assert cat is not None and dog is not None
        statuses = [row["status"] for row in await rows(db)]
        assert statuses == ["active", "active"], statuses
        assert manager.conflict_counts.get("kept_additive") == 1
    finally:
        await db.close()


async def test_preference_polarity_flip_supersedes(tmp_path) -> None:
    """反例 4：`喜欢猫` → `现在不喜欢猫了` → **必须 supersede**（这是改主意）。"""
    manager, db = await make_manager(tmp_path)
    try:
        liked = await remember(manager, "用户喜欢猫", object="猫", polarity="positive")
        disliked = await remember(manager, "用户现在不喜欢猫了", object="猫", polarity="negative")
        assert liked is not None and disliked is not None
        by_id = {row["id"]: row for row in await rows(db)}
        assert by_id[liked.id]["status"] == "superseded", by_id[liked.id]
        assert by_id[disliked.id]["status"] == "active"
        assert by_id[disliked.id]["supersedes_id"] == liked.id
        assert manager.conflict_counts.get("flip") == 1
    finally:
        await db.close()


async def test_pair_criteria_hold_together(tmp_path) -> None:
    """两条反例必须**同时**成立——只过一条等于没修。"""
    manager, db = await make_manager(tmp_path)
    try:
        await remember(manager, "用户喜欢猫", object="猫", polarity="positive")
        await remember(manager, "用户也喜欢狗", object="狗", polarity="positive")
        await remember(manager, "用户现在不喜欢猫了", object="猫", polarity="negative")
        rows_now = await rows(db)
        statuses = {row["content"]: row["status"] for row in rows_now}
        assert statuses["用户也喜欢狗"] == "active", "多一个喜好被误合并了"
        assert statuses["用户喜欢猫"] == "superseded", "改主意没生效"
        assert statuses["用户现在不喜欢猫了"] == "active"
    finally:
        await db.close()


# ------------------------------------------------------------- 兜底与计数


async def test_missing_subject_coexists_and_counts(tmp_path) -> None:
    """缺主体 → 不可比、并存，并计 unkeyed。"""
    manager, db = await make_manager(tmp_path)
    try:
        first = await remember(manager, "用户喜欢猫", subject_key="", object="猫")
        second = await remember(
            manager, "用户现在不喜欢猫了", subject_key="", object="猫", polarity="negative"
        )
        assert first is not None and second is not None
        assert [row["status"] for row in await rows(db)] == ["active", "active"]
        assert manager.conflict_counts.get("unkeyed") == 2
    finally:
        await db.close()


async def test_unknown_predicate_is_treated_as_unkeyed(tmp_path) -> None:
    """词表外谓词 → 不猜、不合并，计 predicate_unknown。"""
    manager, db = await make_manager(tmp_path)
    try:
        await remember(manager, "用户心情不错", predicate="mood")
        await remember(manager, "用户心情很差", predicate="mood")
        assert [row["status"] for row in await rows(db)] == ["active", "active"]
        assert manager.conflict_counts.get("predicate_unknown") == 2
    finally:
        await db.close()


async def test_missing_object_coexists_and_counts(tmp_path) -> None:
    """可叠加族缺 object → 不可比、并存，计 object_unknown。"""
    manager, db = await make_manager(tmp_path)
    try:
        await remember(manager, "用户喜欢某种东西", object="")
        await remember(manager, "用户现在不喜欢那种东西了", object="", polarity="negative")
        assert [row["status"] for row in await rows(db)] == ["active", "active"]
        assert manager.conflict_counts.get("object_unknown") == 1, "只有第二次写入才有可比的旧行"
    finally:
        await db.close()


async def test_missing_polarity_coexists_and_counts(tmp_path) -> None:
    """可叠加族缺 polarity → 不可比、并存，计 polarity_unknown。"""
    manager, db = await make_manager(tmp_path)
    try:
        await remember(manager, "用户喜欢猫", object="猫", polarity="unknown")
        await remember(manager, "用户不喜欢猫", object="猫", polarity="unknown")
        assert [row["status"] for row in await rows(db)] == ["active", "active"]
        assert manager.conflict_counts.get("polarity_unknown") == 1, "第一次写入没有可比的旧行"
    finally:
        await db.close()


async def test_legacy_row_polarity_unknown_blocks_flip(tmp_path) -> None:
    """旧行没标极性时不许被"看起来相反"的新说法删掉（不可比 → 并存）。"""
    manager, db = await make_manager(tmp_path)
    try:
        old = await remember(manager, "用户喜欢猫", object="猫", polarity="unknown")
        new = await remember(manager, "用户现在不喜欢猫了", object="猫", polarity="negative")
        assert old is not None and new is not None
        statuses = [row["status"] for row in await rows(db)]
        assert statuses == ["active", "active"], statuses
        assert manager.conflict_counts.get("polarity_unknown") == 1
    finally:
        await db.close()


async def test_other_person_is_a_different_audience(tmp_path) -> None:
    """不同受众（另一个人）永不合并：他的 residence 不受我这条影响。"""
    manager, db = await make_manager(tmp_path)
    try:
        mine = await manager.remember(
            SCOPE, REF, "用户住在北方", subject_key="user:7", predicate="residence"
        )
        theirs = await manager.remember(
            SCOPE, "9", "另一个人住在南方", subject_key="user:9", predicate="residence"
        )
        assert mine is not None and theirs is not None
        statuses = [
            row["status"] for row in await db.fetchall("SELECT status FROM memories ORDER BY id")
        ]
        assert statuses == ["active", "active"], statuses
    finally:
        await db.close()


async def test_keys_are_persisted_on_the_row(tmp_path) -> None:
    """四键要真的落库（schema 只加列，不回填）。"""
    manager, db = await make_manager(tmp_path)
    try:
        memory = await remember(manager, "用户喜欢猫", object=" 猫，", polarity="POSITIVE")
        assert memory is not None
        row = (await rows(db))[0]
        assert row["subject_key"] == "user:7"
        assert row["predicate"] == "preference.item"
        assert row["object"] == "猫", "object 没做最小归一"
        assert row["polarity"] == "positive", "极性没有归一/校验"
    finally:
        await db.close()
