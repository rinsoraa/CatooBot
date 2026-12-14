"""batch C.3：`save_experience` 的返回值语义（R-13，app/sandbox/store.py）。

红基线（Life 在 F1 里实测、Chief 核过代码）：

- 幂等靠 `ON CONFLICT DO NOTHING`（这点对），但**返回值**靠"事后读回的 id 是不是我这条"
  推断，于是同 id 重投必然报 `inserted`——那行根本没写进去；
- `episode_key` 为空的分支更是无条件报 `inserted`；
- 调用方 `runtime.flush_experiences` 只在 `existing` 时累加
  `duplicate_episodes_skipped`，所以**重放被记成新写入**，计数偏低。

修法：DB 层给真实影响行数（`Database.execute_rowcount`），两条分支同一判据——
写了 ≥1 行 = `inserted`，因冲突一行没写 = `existing`。

判据不是"更像对"，而是**同一行只有第一次算新写入**：重投多少次都不会让
`inserted` 再出现一次，且行数不变。
"""

from __future__ import annotations

from app.config.settings import SandboxConfig
from app.sandbox.bible import BibleCompiler
from app.sandbox.experience import ExperienceKind, ExperienceRecord
from app.sandbox.runtime import SandboxRuntime
from app.sandbox.store import SandboxStore
from tests.conftest import BIBLE_PATH as FIXTURE_BIBLE
from tests.test_sandbox_memory_foundation import Clock, make_db

NOW = 1_700_000_000.0


def record(
    *, rid: str = "exp_1", episode_key: str = "trip:t1", summary: str = "买蛋糕"
) -> ExperienceRecord:
    return ExperienceRecord(
        id=rid,
        character_id="char-1",
        timestamp=NOW,
        kind=ExperienceKind.errand_trip,
        summary=summary,
        importance=0.45,
        episode_key=episode_key,
    )


async def rows(db) -> list[dict]:  # type: ignore[no-untyped-def]
    return await db.fetchall("SELECT id, episode_key FROM sandbox_experiences")


async def test_same_id_replay_reports_existing(tmp_path) -> None:
    """① 同 id 重投 → `existing`（旧实现必报 `inserted`）。"""
    db = await make_db(tmp_path)
    try:
        store = SandboxStore(db)
        assert await store.save_experience(record()) == "inserted"
        assert await store.save_experience(record()) == "existing"
        assert len(await rows(db)) == 1, "幂等：重投不能多行"
    finally:
        await db.close()


async def test_same_id_replay_without_episode_key_reports_existing(tmp_path) -> None:
    """② `episode_key` 为空时同 id 重投 → 也是 `existing`（旧实现在这里无条件报 inserted）。"""
    db = await make_db(tmp_path)
    try:
        store = SandboxStore(db)
        blank = record(episode_key="", rid="exp_blank")
        assert await store.save_experience(blank) == "inserted"
        assert await store.save_experience(blank) == "existing"
        assert len(await rows(db)) == 1
    finally:
        await db.close()


async def test_different_id_same_episode_key_reports_existing(tmp_path) -> None:
    """③ 不同 id、同 `episode_key` → `existing`（数据库唯一索引挡住，报的必须是 existing）。"""
    db = await make_db(tmp_path)
    try:
        store = SandboxStore(db)
        assert await store.save_experience(record(rid="exp_a")) == "inserted"
        assert await store.save_experience(record(rid="exp_b")) == "existing"
        assert len(await rows(db)) == 1
    finally:
        await db.close()


async def test_genuinely_new_row_reports_inserted(tmp_path) -> None:
    """④ 真正的新行（新 id + 新 episode_key）→ `inserted`。"""
    db = await make_db(tmp_path)
    try:
        store = SandboxStore(db)
        assert await store.save_experience(record(rid="exp_1", episode_key="trip:t1")) == "inserted"
        assert await store.save_experience(record(rid="exp_2", episode_key="trip:t2")) == "inserted"
        assert len(await rows(db)) == 2
    finally:
        await db.close()


async def test_unavailable_store_reports_unavailable(tmp_path) -> None:
    """不可用时要如实报 `unavailable`，不能默认 `inserted`（否则计数又偏一次）。"""
    store = SandboxStore(None)  # available == (self._db is not None)
    assert store.available is False
    assert await store.save_experience(record()) == "unavailable"


class _StubBuffer:
    """只提供缓冲接口（`sample`/`emitted`/`pending`）的替身：让 `flush_experiences`
    与连续性快照走真实代码路径，而不是把被测逻辑抄一份到测试里。"""

    def __init__(self) -> None:
        self._queue: list[ExperienceRecord] = []
        self._all: list[ExperienceRecord] = []

    def push(self, rec: ExperienceRecord) -> None:
        self._queue.append(rec)
        self._all.append(rec)

    def sample(self, *, clear: bool = True) -> list[ExperienceRecord]:
        out = list(self._queue)
        if clear:
            self._queue.clear()
        return out

    def emitted(self, *, limit: int = 64) -> list[ExperienceRecord]:
        return self._all[-limit:]

    def pending(self) -> int:
        return len(self._queue)


class _StubBuffer:
    """只提供缓冲接口（`sample`/`emitted`/`pending`）的替身：让 `flush_experiences`
    与连续性快照走真实代码路径，而不是把被测逻辑抄一份到测试里。"""

    def __init__(self) -> None:
        self._queue: list[ExperienceRecord] = []
        self._all: list[ExperienceRecord] = []

    def push(self, rec: ExperienceRecord) -> None:
        self._queue.append(rec)
        self._all.append(rec)

    def sample(self, *, clear: bool = True) -> list[ExperienceRecord]:
        out = list(self._queue)
        if clear:
            self._queue.clear()
        return out

    def emitted(self, *, limit: int = 64) -> list[ExperienceRecord]:
        return self._all[-limit:]

    def pending(self) -> int:
        return len(self._queue)


async def make_runtime(tmp_path):  # type: ignore[no-untyped-def]
    db = await make_db(tmp_path)
    bible = BibleCompiler(FIXTURE_BIBLE).compile()
    runtime = SandboxRuntime(
        SandboxConfig(enabled=True, tick_seconds=600, simulation_seed=7),
        SandboxStore(db),
        bible=bible,
        clock=Clock(),
    )
    await runtime.start()
    return runtime, db


async def test_replay_bumps_duplicate_counter(tmp_path) -> None:
    """⑤ 计数口径：同 id 重放必须让 `duplicate_episodes_skipped` +1（旧实现恒 0）。"""
    runtime, db = await make_runtime(tmp_path)
    try:
        buffer = _StubBuffer()
        runtime.experiences = buffer  # type: ignore[assignment]

        buffer.push(record())
        first = await runtime.flush_experiences()
        assert len(first) == 1
        assert runtime.duplicate_episodes_skipped == 0, "第一次是新写入，不该算重复"

        buffer.push(record())
        second = await runtime.flush_experiences()
        assert len(second) == 1
        assert runtime.duplicate_episodes_skipped == 1, "同 id 重放必须计入跳过"

        buffer.push(record())
        await runtime.flush_experiences()
        assert runtime.duplicate_episodes_skipped == 2, "每次重放都算，不能只算一次"

        assert len(await rows(db)) == 1, "计数变了，行数不能变"
    finally:
        await runtime.shutdown()
        await db.close()


async def test_new_episode_does_not_bump_duplicate_counter(tmp_path) -> None:
    """⑥ 反例：真正的新经历不许被记成重复。"""
    runtime, db = await make_runtime(tmp_path)
    try:
        buffer = _StubBuffer()
        runtime.experiences = buffer  # type: ignore[assignment]
        buffer.push(record(rid="exp_1", episode_key="trip:t1"))
        buffer.push(record(rid="exp_2", episode_key="trip:t2"))
        await runtime.flush_experiences()
        assert runtime.duplicate_episodes_skipped == 0
        assert len(await rows(db)) == 2
    finally:
        await runtime.shutdown()
        await db.close()
