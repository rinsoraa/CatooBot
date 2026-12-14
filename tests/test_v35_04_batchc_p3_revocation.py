"""P3：承诺撤销与关系遗忘的**状态迁移轨迹**。

只验轨迹与边界：本人未了结的承诺被撤销、别人的与终态的不动；
关系遗忘是硬删（重启不回魂）。不验证"从自然语言判定用户反悔"——交互事实层
目前没有取消类 fact，那是显式缺口，不在本文件假装通过。
"""

from __future__ import annotations

from app.sandbox.commitments import (
    CommitmentKind,
    CommitmentStatus,
    CommitmentStrength,
    TimeWindow,
)


class _Dyn:
    """Minimal stand-in for the bible-label lookup."""

    def initial_for_person(self, person_id: str):
        return None


class _Events:
    def __init__(self) -> None:
        self.published: list[object] = []

    def publish(self, *args, **kwargs):
        self.published.append((args, kwargs))
        return None


class FakeRuntime:
    """Minimal runtime the commitment manager needs (no world, no database)."""

    character_id = "char-1"

    def __init__(self) -> None:
        from app.sandbox.mutations import MutationLog

        self._now = 1_700_000_000.0
        self.events = _Events()
        self.relationships_dyn = _Dyn()
        self.mutations = MutationLog()
        self.facts: list[object] = []
        self.background: list[object] = []

    def clock(self) -> float:
        return self._now

    async def apply_social_interaction(self, fact, **kwargs) -> None:
        self.facts.append(fact)

    def _track_background(self, task) -> None:
        self.background.append(task)

    def note_cognitive_change(self, *, reason: str) -> None:
        self.cognitive_notes = getattr(self, "cognitive_notes", [])
        self.cognitive_notes.append(reason)


def make_manager():
    from app.sandbox.commitments import CommitmentManager

    runtime = FakeRuntime()
    return CommitmentManager(runtime, clock=runtime.clock), runtime


def window(due_in: float = 3600.0) -> TimeWindow:
    base = 1_700_000_000.0
    return TimeWindow(
        hint="一小时后",
        earliest_at=base + 600,
        latest_at=base + due_in + 600,
        due_at=base + due_in,
    )


def seed(manager, person_id: str, *, due_in: float = 3600.0):
    return manager.create(
        person_id=person_id,
        kind=CommitmentKind.appointment,
        window=window(due_in),
        target_activity="喝咖啡",
        strength=CommitmentStrength.explicit,
    )


async def test_revoke_cancels_only_that_persons_open_commitments() -> None:
    manager, _runtime = make_manager()
    mine = seed(manager, "person:alice")
    other = seed(manager, "person:bob")
    records = manager.revoke_for_person("person:alice", reason="user_revoked")
    assert len(records) == 1
    entry = records[0]
    assert entry["commitment_id"] == mine.commitment_id
    assert entry["before"] == CommitmentStatus.pending.value
    assert entry["after"] == CommitmentStatus.cancelled.value
    assert entry["by"] == "other_party_cancelled" and entry["reason"] == "user_revoked"
    assert entry["at"]
    assert other.status == CommitmentStatus.pending, "别人的承诺不许被顺手撤销"
    assert manager.get(mine.commitment_id).status is CommitmentStatus.cancelled


async def test_revoked_commitment_leaves_the_open_set_and_prompt_surface() -> None:
    manager, _runtime = make_manager()
    commitment = seed(manager, "person:alice")
    assert any(item.commitment_id == commitment.commitment_id for item in manager.open())
    manager.revoke_for_person("person:alice")
    assert all(item.commitment_id != commitment.commitment_id for item in manager.open())
    assert (
        all(
            item.commitment_id != commitment.commitment_id
            for item in manager.all(statuses={CommitmentStatus.cancelled})
        )
        is False
    )  # 终态仍可查（历史不删），但不在 open 里


async def test_second_revoke_is_a_noop_not_a_rewrite() -> None:
    manager, _runtime = make_manager()
    seed(manager, "person:alice")
    first = manager.revoke_for_person("person:alice")
    second = manager.revoke_for_person("person:alice")
    assert len(first) == 1 and second == [], "终态不许被再改一次"


def test_revoke_unknown_person_returns_empty() -> None:
    manager, _runtime = make_manager()
    seed(manager, "person:alice")
    assert manager.revoke_for_person("person:nobody") == []


async def test_relationship_forget_is_a_hard_delete(tmp_path) -> None:
    """关系遗忘：库里那行真的没了，重启也不会回来。"""
    from app.sandbox.relations import RelationshipState, RelationshipStore

    class Store:
        def __init__(self, db):
            self.database = db

    class Runtime:
        character_id = "char-1"
        _clock = staticmethod(lambda: 1_700_000_000.0)

        def __init__(self, db):
            self.store = Store(db)

    from app.config.settings import DatabaseConfig
    from app.database.database import Database

    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'rel.db'}"))
    await db.connect()
    try:
        runtime = Runtime(db)
        store = RelationshipStore(runtime)
        state = RelationshipState(person_id="person:alice", character_id="char-1")
        assert await store.save(state)
        assert await store.get("person:alice") is not None

        record = await store.forget("person:alice", reason="user_revoked")
        assert record["existed"] is True and record["deleted"] is True
        assert len(record["before_digest"]) == 64
        assert await store.get("person:alice") is None
        row = await db.fetchone(
            "SELECT person_id FROM sandbox_relationships WHERE character_id = ? AND person_id = ?",
            ("char-1", "person:alice"),
        )
        assert row is None, "只清缓存不算遗忘"
    finally:
        await db.close()


async def test_relationship_forget_leaves_other_people(tmp_path) -> None:
    from app.sandbox.relations import RelationshipState, RelationshipStore

    class Store:
        def __init__(self, db):
            self.database = db

    class Runtime:
        character_id = "char-1"
        _clock = staticmethod(lambda: 1_700_000_000.0)

        def __init__(self, db):
            self.store = Store(db)

    from app.config.settings import DatabaseConfig
    from app.database.database import Database

    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'rel2.db'}"))
    await db.connect()
    try:
        runtime = Runtime(db)
        store = RelationshipStore(runtime)
        await store.save(RelationshipState(person_id="person:alice", character_id="char-1"))
        await store.save(RelationshipState(person_id="person:bob", character_id="char-1"))
        await store.forget("person:alice")
        assert await store.get("person:alice") is None
        assert await store.get("person:bob") is not None
    finally:
        await db.close()


async def test_forget_missing_person_reports_honestly(tmp_path) -> None:
    from app.sandbox.relations import RelationshipStore

    class Store:
        def __init__(self, db):
            self.database = db

    class Runtime:
        character_id = "char-1"
        _clock = staticmethod(lambda: 1_700_000_000.0)

        def __init__(self, db):
            self.store = Store(db)

    from app.config.settings import DatabaseConfig
    from app.database.database import Database

    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'rel3.db'}"))
    await db.connect()
    try:
        record = await RelationshipStore(Runtime(db)).forget("person:nobody")
        assert record == {
            "person_id": "person:nobody",
            "reason": "user_revoked",
            "existed": False,
            "before_digest": "",
            "deleted": False,
        }
    finally:
        await db.close()
