"""batch C.3：关系变更的溯源与审计（R-14，app/sandbox/memory_foundation.py）。

Life 在 F2 里实测、Chief 核过代码的红基线：

- `RELATIONSHIP_CHANGED` → 经历 → 候选 → 1 条记忆行，`dedupe_key` 里有 person，
  但 **`provenance.person_id` 是空的** → 按人打分读空串，关系记忆"记得但调不出来"；
- identity 是 `relationship:<person>`（没有值段），同一 person 的第二次变更撞同一个
  `dedupe_key` → 被 dedupe 掉，而且 `_supersede_previous()` 只对
  `world_fact/semantic` 生效 —— 关系根本无法 supersede。关系表又是快照，
  于是**这次变更是没有任何审计痕迹的**。

修法：provenance 由 `_provenance()` 统一产出（关系带 `person_id`）；identity 变成
`relationship:<person>:<chain>`，让 `_supersede_previous()` 的前缀正好落在
`relationship:<person>`，同 person 的旧记忆 retired、新记忆 active。
`shared_activity` 不在此列——两次真实活动是两条记忆。
"""

from __future__ import annotations

from app.sandbox.experience import ExperienceKind, ExperienceRecord
from app.sandbox.memory_foundation import MemoryCandidateBuilder, SandboxMemoryStore
from tests.test_sandbox_memory_foundation import Clock, make_db

NOW = 1_700_000_000.0
CHAR = "char-1"
PERSON = "person_qq_1"
OTHER = "person_qq_2"


def change(
    person: str = PERSON,
    *,
    chain: str = "chain-1",
    name: str = "小喵",
    interaction_type: str = "trust_up",
    fields: tuple[str, ...] = ("trust",),
) -> ExperienceRecord:
    return ExperienceRecord(
        id=f"exp_{chain}",
        character_id=CHAR,
        timestamp=NOW,
        kind=ExperienceKind.relationship_changed,
        summary=f"与{name}的关系发生了变化（{interaction_type}）",
        importance=0.75,
        correlation_id=chain,
        metadata={
            "person_id": person,
            "name": name,
            "relation_type": "friend",
            "interaction_type": interaction_type,
            "fields": list(fields),
        },
    )


def shared(person: str, *, chain: str, name: str = "小喵") -> ExperienceRecord:
    return ExperienceRecord(
        id=f"exp_shared_{chain}",
        character_id=CHAR,
        timestamp=NOW,
        kind=ExperienceKind.shared_activity,
        summary=f"和{name}一起玩了游戏",
        importance=0.6,
        correlation_id=chain,
        metadata={"person_id": person, "name": name, "activity": "玩游戏"},
    )


def make_memory_store(db, clock):  # type: ignore[no-untyped-def]
    return SandboxMemoryStore(db, character_id=CHAR, clock=clock)


async def memories(db) -> list[dict]:  # type: ignore[no-untyped-def]
    return await db.fetchall(
        "SELECT id, status, dedupe_key, provenance FROM memories"
        " WHERE character_id = ? ORDER BY id",
        (CHAR,),
    )


async def test_candidate_carries_person_in_provenance(tmp_path) -> None:
    """① provenance 必须带 `person_id`（红基线里它是空的）。"""
    builder = MemoryCandidateBuilder()
    candidate = builder.from_experience(change(chain="c1"), now=NOW)[0]
    assert candidate.provenance.get("person_id") == PERSON
    assert candidate.provenance.get("interaction_type") == "trust_up"
    assert candidate.provenance.get("changed_fields") == ["trust"]
    assert PERSON in candidate.dedupe_key, candidate.dedupe_key
    assert candidate.dedupe_key.endswith(":c1"), candidate.dedupe_key


async def test_second_change_supersedes_first(tmp_path) -> None:
    """② 同一 person 两次变更 → 2 条记忆，旧的 `superseded`，新的 `active`。"""
    db = await make_db(tmp_path)
    clock = Clock()
    try:
        store = make_memory_store(db, clock)
        builder = MemoryCandidateBuilder()
        await store.ingest_all(builder.from_experience(change(chain="c1"), now=NOW))
        await store.ingest_all(builder.from_experience(change(chain="c2"), now=NOW + 60))

        rows = await memories(db)
        statuses = [row["status"] for row in rows]
        assert statuses == ["superseded", "active"], f"关系历史没留成链：{statuses}"
        assert store.promoted == 2, store.promoted
        assert store.duplicates == 0, "第二次变更不该被 dedupe 掉"
    finally:
        await db.close()


async def test_other_person_is_untouched(tmp_path) -> None:
    """③ 不影响另一个 person：B 的变更不退休 A。"""
    db = await make_db(tmp_path)
    clock = Clock()
    try:
        store = make_memory_store(db, clock)
        builder = MemoryCandidateBuilder()
        await store.ingest_all(builder.from_experience(change(PERSON, chain="a1"), now=NOW))
        await store.ingest_all(
            builder.from_experience(change(OTHER, chain="b1", name="小橘"), now=NOW)
        )
        await store.ingest_all(builder.from_experience(change(PERSON, chain="a2"), now=NOW + 60))

        rows = await memories(db)
        by_key = {row["dedupe_key"]: row for row in rows}
        assert by_key[f"{CHAR}|social|relationship:{PERSON}:a1"]["status"] == "superseded"
        assert by_key[f"{CHAR}|social|relationship:{PERSON}:a2"]["status"] == "active"
        assert by_key[f"{CHAR}|social|relationship:{OTHER}:b1"]["status"] == "active", (
            "别人的关系被牵连了"
        )
    finally:
        await db.close()


async def test_person_retrieval_scores_the_relationship_memory(tmp_path) -> None:
    """④ 按人检索能召回且 `person_match=1.0`（红基线里按人打分是 0 —— provenance 空）。"""
    db = await make_db(tmp_path)
    clock = Clock()
    try:
        store = make_memory_store(db, clock)
        builder = MemoryCandidateBuilder()
        await store.ingest_all(builder.from_experience(change(chain="c1"), now=NOW))

        picked, trace = await store.retrieve_relevant(
            query="小喵", entities=["小喵"], person_id=PERSON, require_evidence=True
        )
        assert picked, f"关系记忆没被召回：{trace}"
        assert any(item["person_match"] == 1.0 for item in picked), picked
        assert all(item["score"] > 0 for item in picked)

        # 反例：按**别人**检索时不许借用这项加成（不串人）
        other_picked, _ = await store.retrieve_relevant(
            query="小喵", entities=["小喵"], person_id=OTHER
        )
        assert all(item["person_match"] == 0.0 for item in other_picked), other_picked
    finally:
        await db.close()


async def test_replay_of_same_chain_is_idempotent(tmp_path) -> None:
    """⑤ 同一 chain 重放仍幂等（幂等靠 dedupe，不靠 chain 永远不同）。"""
    db = await make_db(tmp_path)
    clock = Clock()
    try:
        store = make_memory_store(db, clock)
        builder = MemoryCandidateBuilder()
        await store.ingest_all(builder.from_experience(change(chain="c1"), now=NOW))
        await store.ingest_all(builder.from_experience(change(chain="c1"), now=NOW))

        rows = await memories(db)
        assert len(rows) == 1, rows
        assert store.duplicates == 1, store.duplicates
    finally:
        await db.close()


async def test_shared_activity_never_supersedes(tmp_path) -> None:
    """⑥ 回归护栏：两次真实活动是两条记忆，不许被关系那条规则带成 supersede。"""
    db = await make_db(tmp_path)
    clock = Clock()
    try:
        store = make_memory_store(db, clock)
        builder = MemoryCandidateBuilder()
        await store.ingest_all(builder.from_experience(shared(PERSON, chain="s1"), now=NOW))
        await store.ingest_all(builder.from_experience(shared(PERSON, chain="s2"), now=NOW + 60))

        rows = await memories(db)
        assert [row["status"] for row in rows] == ["active", "active"], rows
    finally:
        await db.close()
