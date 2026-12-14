"""D26（V35-04 批次 B）：离线**整库文件级重置**入口。

契约来自 Life §13.5：不是“逐表清空”，而是
「停 Bot → 备份并校验 sha256 → 打印各表条数 → 三件整体移动 → 打印回滚 → 下次启动初始化」。

本文件对应 QA 的 A–H 判据里能机器断的部分：

* **C** 备份失败 → fail-closed，三件文件一件都不动；
* **D** 确认串由 ``db_path`` 派生，不是布尔开关；
* **B1** 备份 sha256 可校验、备份库能打开且 ``integrity_check=ok``；
* **B2** ``.db`` / ``-wal`` / ``-shm`` **三件同时**不在原位；
* **B3** 重置后在同一路径新建库是空的（“重启后空库自动初始化”的可测代理）；
* **E** 回滚后逐表行数与重置前**逐位相同**；
* **G** 入口**不调用**重置引擎（``reset_character``）；
* **H** 审计件零记忆正文；
* 选择性清空守卫：设置环境变量必须整体拒绝且三件一件都不移动。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.config.settings import DatabaseConfig
from app.database.database import Database
from app.maintenance import reset as reset_mod

MARKER = "这是一条绝不能出现在审计件里的记忆正文"


async def _run_main(argv: list[str]) -> int:
    """CLI 是独立进程（内部 ``asyncio.run``），测试里放到线程跑，别和外层循环打架。"""
    return await asyncio.to_thread(reset_mod.main, argv)


async def _make_db(tmp_path: Path) -> Database:
    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'catoobot.db'}"))
    await db.connect()
    return db


async def _seed(db: Database) -> None:
    await db.execute(
        "INSERT INTO social_observations (observation_id, group_id, created_at)"
        " VALUES ('obs1', 'g1', 1)"
    )
    await db.execute(
        "INSERT INTO memories (scope_key, user_id, category, content, content_hash,"
        " created_at, updated_at) VALUES ('user:1', '1', 'fact', ?, 'h', 1, 1)",
        (MARKER,),
    )


def _wal_files(db_path: Path) -> list[Path]:
    """制造 ``-wal``/``-shm``，用于断言“三件一起移动”。"""
    made: list[Path] = []
    for suffix in ("-wal", "-shm"):
        path = Path(str(db_path) + suffix)
        path.write_bytes(b"wal")
        made.append(path)
    return made


@pytest.fixture()
def guarded(monkeypatch):
    monkeypatch.setattr(reset_mod, "_port_open", lambda *a, **k: False)
    monkeypatch.setattr(reset_mod, "process_guard", lambda root: "")
    monkeypatch.delenv("CATOOBOT_RESET_TABLES", raising=False)


class TestGuards:
    async def test_offline_flag_is_required(self, tmp_path, guarded) -> None:
        assert await _run_main(["--db", str(tmp_path / "x.db")]) == reset_mod.EXIT_GUARD

    def test_open_port_blocks(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(reset_mod, "_port_open", lambda *a, **k: True)
        reason = reset_mod.process_guard(tmp_path)
        assert "port" in reason and "stop the bot" in reason

    def test_lockfile_blocks(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(reset_mod, "_port_open", lambda *a, **k: False)
        lock = tmp_path / "data" / "catoobot.pid"
        lock.parent.mkdir(parents=True)
        lock.write_text("123", encoding="utf-8")
        assert "catoobot.pid" in reset_mod.process_guard(tmp_path)

    async def test_selective_env_refuses_and_moves_nothing(
        self, tmp_path, guarded, monkeypatch
    ) -> None:
        """选择性清空在接口层不可表达：命中即整体拒绝，三件一件都不许移动。"""
        db = await _make_db(tmp_path)
        try:
            await _seed(db)
        finally:
            await db.close()
        db_path = tmp_path / "catoobot.db"
        made = _wal_files(db_path)
        before = {str(p) for p in [db_path, *made] if p.exists()}

        monkeypatch.setenv("CATOOBOT_RESET_TABLES", "memories")
        token = reset_mod.confirmation_token(db_path)
        code = await _run_main(["--offline-maintenance", "--db", str(db_path), "--confirm", token])
        assert code == reset_mod.EXIT_GUARD
        assert all(Path(path).exists() for path in before), "守卫命中时不许移动任何文件"
        assert not (tmp_path / "maintenance" / "backups").exists()

    def test_no_table_level_switch_exists(self) -> None:
        help_text = reset_mod.build_parser().format_help()
        assert "--tables" not in help_text and "--only" not in help_text


class TestConfirmation:
    def test_token_binds_the_database_path(self, tmp_path) -> None:
        a = reset_mod.confirmation_token(tmp_path / "a.db")
        b = reset_mod.confirmation_token(tmp_path / "b.db")
        assert a != b and a.startswith(reset_mod.CONFIRM_PHRASE)

    async def test_wrong_token_moves_nothing(self, tmp_path, guarded) -> None:
        db = await _make_db(tmp_path)
        try:
            await _seed(db)
        finally:
            await db.close()
        db_path = tmp_path / "catoobot.db"
        code = await _run_main(["--offline-maintenance", "--db", str(db_path), "--confirm", "nope"])
        assert code == reset_mod.EXIT_CONFIRM
        assert db_path.exists()
        assert not (tmp_path / "maintenance" / "backups").exists()


class TestBackupFailClosed:
    async def test_backup_failure_keeps_the_three_files(
        self, tmp_path, guarded, monkeypatch
    ) -> None:
        """C：备份没算完就不许动文件——半截状态比不清更糟。"""
        db = await _make_db(tmp_path)
        try:
            await _seed(db)
        finally:
            await db.close()
        db_path = tmp_path / "catoobot.db"
        _wal_files(db_path)

        def boom(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(reset_mod, "backup_database", boom)
        token = reset_mod.confirmation_token(db_path)
        code = await _run_main(
            [
                "--offline-maintenance",
                "--db",
                str(db_path),
                "--confirm",
                token,
                "--backup-dir",
                str(tmp_path / "backups"),
                "--reset-dir",
                str(tmp_path / "moved"),
            ]
        )
        assert code == reset_mod.EXIT_BACKUP
        for suffix in reset_mod.DB_SUFFIXES:
            assert Path(str(db_path) + suffix).exists(), f"{suffix or '.db'} 被移动了"
        assert not (tmp_path / "moved").exists()


class TestFileLevelReset:
    async def test_moves_three_files_and_leaves_a_usable_backup(self, tmp_path, guarded) -> None:
        db = await _make_db(tmp_path)
        try:
            await _seed(db)
        finally:
            await db.close()
        db_path = tmp_path / "catoobot.db"
        _wal_files(db_path)
        before_counts = reset_mod.table_manifest(db_path)
        assert before_counts["social_observations"] == 1

        token = reset_mod.confirmation_token(db_path)
        backup_dir = tmp_path / "backups"
        reset_dir = tmp_path / "moved"
        code = await _run_main(
            [
                "--offline-maintenance",
                "--db",
                str(db_path),
                "--confirm",
                token,
                "--backup-dir",
                str(backup_dir),
                "--reset-dir",
                str(reset_dir),
            ]
        )
        assert code == reset_mod.EXIT_OK

        # B2：三件同时不在原位
        for suffix in reset_mod.DB_SUFFIXES:
            assert not Path(str(db_path) + suffix).exists(), f"{suffix or '.db'} 还在原位"
        moved = sorted(p.name for p in reset_dir.iterdir())
        assert moved == ["catoobot.db", "catoobot.db-shm", "catoobot.db-wal"]

        # B1：备份可校验、可打开、结构完好；审计件字段齐全
        audit_path = next((tmp_path / "maintenance" / "audit").glob("character-reset-*.json"))
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        assert audit["kind"] == "CHARACTER_RESET_FILE_LEVEL"
        assert audit["engine_called"] is False
        assert audit["verification_ok"] is True
        assert audit["selective_clearing"] == "not expressible"
        backup = Path(audit["backup"]["path"])
        assert backup.exists() and len(audit["backup"]["sha256"]) == 64
        assert reset_mod._sha256_file(backup) == audit["backup"]["sha256"]
        assert audit["backup"]["integrity"] == "ok"

        # G：入口不调用重置引擎（用 AST 判“有没有调用”，而不是判“有没有出现这个词”——
        # 文档字符串里解释“为什么不用它”是正当的）。
        import ast

        source = Path(reset_mod.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        called: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            called.append(str(name))
        assert "reset_character" not in called, f"文件级入口不许调用逐表清空引擎：{called}"
        imported = [
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        ] + [
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        ]
        assert "CharacterLifecycleManager" not in imported, "入口不得依赖生命周期管理器"

        # H：审计件零记忆正文
        assert MARKER not in audit_path.read_text(encoding="utf-8")

        # B3：同一路径新建库是空的（“重启后空库初始化”的可测代理）
        fresh = await _make_db(tmp_path)
        try:
            fresh_counts = reset_mod.table_manifest(tmp_path / "catoobot.db")
            assert fresh_counts["social_observations"] == 0 and fresh_counts["memories"] == 0
        finally:
            await fresh.close()

        # E：回滚后逐表行数与重置前逐位相同
        for item in audit["moved"]:
            Path(item["to"]).replace(Path(item["from"]))
        after_counts = reset_mod.table_manifest(db_path)
        assert after_counts == before_counts, "回滚后逐表行数必须与重置前完全一致"
