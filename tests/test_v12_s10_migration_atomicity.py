"""V12：迁移必须「一个版本 = 一个事务」（审计 2026-12-12 提的中断风险）。

原实现先 ``executescript(script)`` 再单独插 ``schema_migrations``。``executescript``
会先隐式 COMMIT，脚本里的每条 DDL 自己落地，于是可以留下**加了一半的列 + 未登记的
版本**：下次启动这段迁移被当成没跑过再执行一遍，撞 duplicate column，库再也起不来。

修后：``BEGIN IMMEDIATE`` + 脚本 + 版本登记 + ``COMMIT`` 是同一段脚本，中途任何一步
失败都整版回滚。本文件测的就是「失败后不留半套 schema，重启后能完整升级且旧数据对得上」。
"""

from __future__ import annotations

import sqlite3

import pytest

import app.database.database as db_module
from app.config.settings import DatabaseConfig
from app.database.database import Database

FULL_MIGRATIONS = list(db_module._MIGRATIONS)
UP_TO_38 = [item for item in FULL_MIGRATIONS if item[0] <= 38]

#: 故意在四条加列**之后**才炸：只有这样才验得出"前面已经落地的 DDL 有没有被回滚"
BROKEN_39 = """ALTER TABLE sticker_assets ADD COLUMN display_name TEXT NOT NULL DEFAULT '';
ALTER TABLE sticker_assets ADD COLUMN usage_scenes TEXT NOT NULL DEFAULT '[]';
ALTER TABLE sticker_assets ADD COLUMN name_source TEXT NOT NULL DEFAULT '';
ALTER TABLE sticker_assets ADD COLUMN named_at INTEGER NOT NULL DEFAULT 0;
INSERT INTO this_table_does_not_exist VALUES (1);"""


async def _open(path) -> Database:
    database = Database(DatabaseConfig(url=f"sqlite:///{path}"))
    await database.connect()
    return database


def _columns(path, table: str = "sticker_assets") -> set[str]:
    conn = sqlite3.connect(str(path))
    try:
        return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
    finally:
        conn.close()


def _versions(path) -> list[int]:
    conn = sqlite3.connect(str(path))
    try:
        return [
            row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")
        ]
    finally:
        conn.close()


async def test_a_failed_migration_leaves_no_half_schema_and_restart_completes(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "v38.db"

    # 1) 造一个真的 38 版库，并留两条"升级前就有"的表情记录
    monkeypatch.setattr(db_module, "_MIGRATIONS", UP_TO_38)
    first = await _open(path)
    try:
        assert _versions(path) == list(range(1, 39))
        await first.execute(
            "INSERT INTO sticker_assets (id, file_name) VALUES (?, ?)",
            ("stk_old_1", "legacy.gif"),
        )
        await first.execute(
            "INSERT INTO sticker_assets (id, file_name) VALUES (?, ?)",
            ("stk_old_2", "legacy2.png"),
        )
    finally:
        await first.close()

    # 2) 让 39 号迁移在第 4 条加列之后失败
    broken = list(FULL_MIGRATIONS)
    broken[-1] = (39, "sticker display name + usage scenes (V12-S10 表情详情)", BROKEN_39)
    monkeypatch.setattr(db_module, "_MIGRATIONS", broken)
    with pytest.raises(sqlite3.Error):
        await _open(path)

    # 3) 关键判据：四条列**一条都不能留下**，版本仍是 38
    columns = _columns(path)
    assert "display_name" not in columns, "半套 schema 被留下来了（DDL 没进事务）"
    assert "usage_scenes" not in columns
    assert "name_source" not in columns
    assert "named_at" not in columns
    assert _versions(path) == list(range(1, 39)), "失败的版本不该被登记"

    # 4) 修好后重开：一次升到 39，旧数据逐条对得上
    monkeypatch.setattr(db_module, "_MIGRATIONS", FULL_MIGRATIONS)
    fixed = await _open(path)
    try:
        assert _versions(path) == list(range(1, 40))
        columns = _columns(path)
        assert {"display_name", "usage_scenes", "name_source", "named_at"} <= columns

        rows = await fixed.fetchall(
            "SELECT id, file_name, display_name, name_source FROM sticker_assets ORDER BY id"
        )
        assert [(row["id"], row["file_name"]) for row in rows] == [
            ("stk_old_1", "legacy.gif"),
            ("stk_old_2", "legacy2.png"),
        ]
        # 老行新列是空值（不是 NULL），界面靠 label 兜底成文件名
        assert all(row["display_name"] == "" for row in rows)
        assert all(row["name_source"] == "" for row in rows)
    finally:
        await fixed.close()


async def test_second_startup_does_not_rerun_a_migration(tmp_path, monkeypatch) -> None:
    path = tmp_path / "twice.db"
    monkeypatch.setattr(db_module, "_MIGRATIONS", FULL_MIGRATIONS)

    first = await _open(path)
    await first.close()
    assert _versions(path) == list(range(1, 40))

    # 再开一次：不重复迁移、不改版本
    second = await _open(path)
    try:
        assert _versions(path) == list(range(1, 40))
        columns = _columns(path)
        # 41 列（migration 11）+ scope（21）= 42，再加 v39 的 4 列
        assert len(columns) == 46, sorted(columns)
    finally:
        await second.close()


async def test_version_insert_failure_rolls_the_ddl_back(tmp_path, monkeypatch) -> None:
    """版本登记那一步失败时，同事务里已经执行过的 DDL 也必须回滚。

    做法：让 39 号迁移先把 ``schema_migrations`` 自己删掉，于是紧随其后的版本登记
    必然失败（no such table）。整版回滚后：新列不在、``schema_migrations`` 还在、
    版本仍是 1..39。
    """
    path = tmp_path / "same_commit.db"
    monkeypatch.setattr(db_module, "_MIGRATIONS", UP_TO_38)
    seed = await _open(path)
    await seed.close()
    assert _versions(path) == list(range(1, 39))

    sabotaged = list(FULL_MIGRATIONS)
    sabotaged[-1] = (
        39,
        "sabotaged 39",
        "ALTER TABLE sticker_assets ADD COLUMN replay_probe TEXT NOT NULL DEFAULT '';\n"
        "DROP TABLE schema_migrations;",
    )
    monkeypatch.setattr(db_module, "_MIGRATIONS", sabotaged)
    with pytest.raises(sqlite3.Error):
        await _open(path)

    assert "replay_probe" not in _columns(path), "版本登记失败时，同事务的加列必须回滚"
    assert _versions(path) == list(range(1, 39)), "被回滚的 DROP 不该真的把登记表删掉"
