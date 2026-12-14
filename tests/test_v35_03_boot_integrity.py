"""V35-03 D19 / D21 —— 启动路径必须 fail-closed，世界不许被静默重开。

D19（首启必挂 / 不该自动清库）
    空库首启本来就该允许初始化；但**有数据却版本对不上**时，旧实现会直接把她的
    世界清掉（`reset_on_bible_change` 默认 true，而 `_admission()` 又拒绝 reset，
    于是表现成「全新装完起不来」）。契约：只有「库里完全没有角色数据」才允许自动
    reset，其余明确失败并给人话提示。

D21（快照读不出来 = 静默 reseed）
    `latest_snapshot()` 把「一行都没有」和「有行但解析不出来」压成同一个 `None`，
    `_restore()` 于是把它当新世界：`world_revision=0`、零日志重开——比崩更糟。
    契约：① 空表 ≠ 该 reseed（还要看 `sandbox_state` 有没有世界痕迹）；
    ② 最新行读不出来时按 id 降序扫最多 K 条、取第一条可读的，并留
    `RESTORE_FALLBACK` 痕迹（used / scanned / k / 坏行 id）；
    ③ 全坏 → 抛 `SnapshotCorrupted` 拒绝启动，坏行不删；
    ④ 只有显式开关（`reseed_on_unreadable_snapshot`）才允许顶着坏数据重开。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.config.settings import SandboxConfig
from app.sandbox.bible import BibleCompiler
from app.sandbox.lifecycle import CharacterLifecycleManager
from app.sandbox.runtime import SandboxRuntime
from app.sandbox.store import SandboxStore, SnapshotCorrupted
from tests.conftest import BIBLE_PATH
from tests.test_sandbox_memory_foundation import Clock, make_db

REPO_ROOT = Path(__file__).resolve().parents[1]
STEP_MINUTES = 10
BROKEN_JSON = "{ this is not a snapshot"


def _bible():
    return BibleCompiler(BIBLE_PATH).compile()


async def _boot(db, clock, *, config: SandboxConfig | None = None) -> SandboxRuntime:
    runtime = SandboxRuntime(
        config or SandboxConfig(enabled=True, tick_seconds=600, simulation_seed=7),
        SandboxStore(db, clock=clock),
        bible=_bible(),
        clock=clock,
    )
    await runtime.start()
    return runtime


async def _world_with_snapshots(db, clock) -> list[int]:
    """Boot a world, advance it, and return its snapshot row ids (oldest first)."""
    runtime = await _boot(db, clock)
    for _ in range(3):
        clock.advance(STEP_MINUTES * 60)
        await runtime.tick(minutes=float(STEP_MINUTES))
        await runtime._snapshot()
    await runtime.shutdown()
    rows = await db.fetchall("SELECT id FROM sandbox_snapshots ORDER BY id")
    return [int(row["id"]) for row in rows]


async def _corrupt(db, ids: list[int], payload: str = BROKEN_JSON) -> None:
    for row_id in ids:
        await db.execute("UPDATE sandbox_snapshots SET data = ? WHERE id = ?", (payload, row_id))


# ---------------------------------------------------------------- D21: 回退


async def test_unreadable_newest_falls_back_to_the_previous_snapshot(tmp_path) -> None:  # type: ignore[no-untyped-def]
    db = await make_db(tmp_path)
    clock = Clock()
    try:
        ids = await _world_with_snapshots(db, clock)
        assert len(ids) >= 3, ids
        await _corrupt(db, ids[-2:])  # newest two are unreadable

        runtime = await _boot(db, clock)
        try:
            marker = json.loads(await runtime.store.state_get("restore_fallback"))
            assert marker["used_snapshot"] == ids[-3], "must use the first readable row"
            assert marker["dropped_snapshots"] == 2
            assert marker["k"] == 5
            assert marker["scanned"] >= 3
            assert runtime._restored is True
            assert runtime.world_revision >= 0
        finally:
            await runtime.shutdown()
    finally:
        await db.close()


async def test_structurally_broken_newest_snapshot_is_treated_as_damage(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """合法 JSON 但结构坏（QA 的 `newest_incomplete`）也必须算损坏、回退。"""
    db = await make_db(tmp_path)
    clock = Clock()
    try:
        ids = await _world_with_snapshots(db, clock)
        newest = ids[-1]
        row = await db.fetchone("SELECT data FROM sandbox_snapshots WHERE id = ?", (newest,))
        payload = json.loads(row["data"])
        payload["objects"] = "not-a-list"
        await db.execute(
            "UPDATE sandbox_snapshots SET data = ? WHERE id = ?",
            (json.dumps(payload), newest),
        )

        runtime = await _boot(db, clock)
        try:
            marker = json.loads(await runtime.store.state_get("restore_fallback"))
            assert marker["used_snapshot"] == ids[-2]
            assert newest in marker["damaged_ids"]
            # the world really came back, not an empty shell
            assert runtime.objects.get("trash_bag") is not None
            assert len(runtime.spaces.all()) >= 9
        finally:
            await runtime.shutdown()
    finally:
        await db.close()


async def test_all_snapshots_unreadable_refuses_to_boot(tmp_path) -> None:  # type: ignore[no-untyped-def]
    db = await make_db(tmp_path)
    clock = Clock()
    try:
        ids = await _world_with_snapshots(db, clock)
        await _corrupt(db, ids)
        with pytest.raises(SnapshotCorrupted) as caught:
            await _boot(db, clock)
        assert caught.value.damaged_ids, "the refusal must name the damaged rows"
        # 坏行不许删：这是取证材料
        kept = await db.fetchone("SELECT COUNT(*) AS n FROM sandbox_snapshots")
        assert int(kept["n"]) == len(ids)
        marker = json.loads(await SandboxStore(db, clock=clock).state_get("snapshot_damaged"))
        assert marker["ids"] == ids[-1:-6:-1] or set(marker["ids"]).issubset(set(ids))
    finally:
        await db.close()


async def test_no_snapshots_but_world_state_refuses_to_boot(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """有人清空快照表 ≠ 新世界：库里还留着世界痕迹就必须拒绝。"""
    db = await make_db(tmp_path)
    clock = Clock()
    try:
        await _world_with_snapshots(db, clock)
        await db.execute("DELETE FROM sandbox_snapshots")
        state = await SandboxStore(db, clock=clock).state_get("bible_version")
        assert state, "the world traces must still be there for this test to mean anything"
        with pytest.raises(SnapshotCorrupted):
            await _boot(db, clock)
    finally:
        await db.close()


async def test_no_snapshots_and_no_world_state_seeds_a_new_world(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """只有「表空 + 状态也空」才是合法的新世界。"""
    db = await make_db(tmp_path)
    clock = Clock()
    try:
        await db.execute("DELETE FROM sandbox_snapshots")
        await db.execute("DELETE FROM sandbox_state")
        runtime = await _boot(db, clock)
        try:
            assert runtime._restored is False
            assert await runtime.store.state_get("bible_version")
            # 新世界一出生就写第一条快照，第二次启动才有得可恢复
            rows = await db.fetchone("SELECT COUNT(*) AS n FROM sandbox_snapshots")
            assert int(rows["n"]) >= 1
        finally:
            await runtime.shutdown()
    finally:
        await db.close()


async def test_explicit_reseed_switch_allows_reseeding(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """只有显式开关才允许顶着坏数据重开——默认绝不允许。"""
    db = await make_db(tmp_path)
    clock = Clock()
    try:
        ids = await _world_with_snapshots(db, clock)
        await _corrupt(db, ids)
        config = SandboxConfig(
            enabled=True, tick_seconds=600, simulation_seed=7, reseed_on_unreadable_snapshot=True
        )
        runtime = await _boot(db, clock, config=config)
        try:
            assert runtime._restored is False  # reseeded on purpose, not silently
        finally:
            await runtime.shutdown()
    finally:
        await db.close()


# ---------------------------------------------------------------- D19: 首启


async def test_character_data_probe_is_honest(tmp_path) -> None:  # type: ignore[no-untyped-def]
    db = await make_db(tmp_path)
    clock = Clock()
    try:
        # R-18c：备份目录必须显式落在 tmp_path，默认值会写仓库 data/（私人数据目录）
        manager = CharacterLifecycleManager(db, clock=clock, backup_dir=tmp_path / "reset-backup")
        assert await manager.character_data_is_empty() is True
        await _world_with_snapshots(db, clock)
        assert await manager.character_data_is_empty() is False
    finally:
        await db.close()


def _bot_factory(tmp_path: Path):
    from app.config.settings import AppConfig
    from app.core.bot import Bot
    from tests.conftest import FakeAdapter

    config = AppConfig(
        bot={"name": "BootProbe", "debug": False},
        database={"url": f"sqlite:///{tmp_path / 'data' / 'boot.db'}"},
        logging={"log_dir": str(tmp_path / "logs")},
        behavior={"reply": {"enabled": False}},
        media={"sticker_dir": str(tmp_path / "st"), "media_dir": str(tmp_path / "md")},
        sandbox={"enabled": True, "bible_path": str(BIBLE_PATH)},
    )
    bot = Bot(config, FakeAdapter())
    # R-18c：启动路径会用 lifecycle_manager 做首启/版本重置，它的默认备份目录在
    # 仓库 data/character_reset_backup（私人数据目录）。测试必须落在 tmp_path。
    from app.sandbox import CharacterLifecycleManager

    bot.lifecycle_manager = CharacterLifecycleManager(
        bot.database, clock=bot._clock, backup_dir=tmp_path / "reset-backup"
    )
    return bot


async def test_first_boot_initializes_an_empty_database(tmp_path) -> None:  # type: ignore[no-untyped-def]
    bot = _bot_factory(tmp_path)
    try:
        await bot.database.connect()
        await bot._boot_sandbox()
        assert await bot.sandbox.store.state_get("bible_version")
        assert await bot.sandbox.store.state_get("phase") == "running"
    finally:
        await bot.database.close()


async def test_stale_bible_on_populated_database_refuses_instead_of_wiping(tmp_path) -> None:  # type: ignore[no-untyped-def]
    bot = _bot_factory(tmp_path)
    try:
        await bot.database.connect()
        await bot._boot_sandbox()
        await bot.sandbox.shutdown()
        await bot.sandbox.store.state_set("bible_version", "bible-STALE")
        with pytest.raises(RuntimeError, match="sandbox_reset_requires_offline_maintenance"):
            await bot._boot_sandbox()
        # 世界还在：拒绝启动不等于清库
        assert await bot.sandbox.store.state_get("bible_version") == "bible-STALE"
    finally:
        await bot.database.close()


# ------------------------------------------------- D19 + D21: 真进程首启


_CHILD_BOOT = """
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, r"{repo}")

from app.config.settings import AppConfig
from app.core.bot import Bot
from tests.conftest import FakeAdapter


async def main() -> None:
    root = Path(sys.argv[1])
    config = AppConfig(
        bot={{"name": "BootProbe", "debug": False}},
        database={{"url": "sqlite:///" + str(root / "data" / "boot.db")}},
        logging={{"log_dir": str(root / "logs")}},
        behavior={{"reply": {{"enabled": False}}}},
        media={{"sticker_dir": str(root / "st"), "media_dir": str(root / "md")}},
        sandbox={{"enabled": True, "bible_path": r"{bible}"}},
    )
    bot = Bot(config, FakeAdapter())
    # R-18c: this child process runs the real boot path, whose default backup dir
    # is the repo data/ tree. Keep the probe's writes inside its own temp root.
    from app.sandbox import CharacterLifecycleManager

    bot.lifecycle_manager = CharacterLifecycleManager(
        bot.database, clock=bot._clock, backup_dir=root / "reset-backup"
    )
    await bot.database.connect()
    try:
        await bot._boot_sandbox()
        rows = await bot.database.fetchall("SELECT COUNT(*) AS n FROM sandbox_snapshots")
        result = {{
            "restored": bool(bot.sandbox._restored),
            "bible_version": await bot.sandbox.store.state_get("bible_version"),
            "phase": await bot.sandbox.store.state_get("phase"),
            "snapshots": int(rows[0]["n"]),
            "fallback": await bot.sandbox.store.state_get("restore_fallback"),
        }}
        print("BOOT_RESULT " + json.dumps(result))
    finally:
        await bot.database.close()


asyncio.run(main())
"""


def test_first_boot_in_a_real_process_and_restart_restores(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """空 `data/` 真进程首启 → 建世界；再起一次 → restored 而不是再 seed。"""
    script = tmp_path / "boot_probe.py"
    script.write_text(
        _CHILD_BOOT.format(repo=str(REPO_ROOT), bible=str(BIBLE_PATH)), encoding="utf-8"
    )
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    def run() -> dict:
        done = subprocess.run(
            [sys.executable, str(script), str(tmp_path)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert done.returncode == 0, done.stderr[-2000:]
        line = [row for row in done.stdout.splitlines() if row.startswith("BOOT_RESULT ")]
        assert line, done.stdout[-2000:]
        return json.loads(line[-1][len("BOOT_RESULT ") :])

    first = run()
    assert first["restored"] is False, first
    assert first["bible_version"]
    assert first["snapshots"] >= 1, "a seeded world must write its first snapshot at once"

    second = run()
    assert second["restored"] is True, second
    assert second["bible_version"] == first["bible_version"]
    assert second["fallback"] in ("", None)
