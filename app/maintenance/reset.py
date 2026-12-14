"""离线维护：整库文件级重置（D26，Life §13.5 契约）。

为什么是“文件级”而不是“按表清空”
----------------------------------
``lifecycle.py:285-288`` 的 ``unsupported_nonempty`` 检查与离线开关无关：``topics`` /
``behavior_events`` / ``social_observations`` / ``reply_outcomes`` / ``shared_experiences`` /
``sandbox_state`` 任意一张非空，``reset_character`` 就抛
``ownership_or_runtime_closure_unresolved``——**离线也一样拒**。所以“传 allow 就能清”是错的。

把六张表加进列白名单同样是错的方向：那等于为一个入口撬开 fail-closed，而且“按表删”天生
有“删一半”的风险。正确做法是**在文件层面整体重置**：

    停 Bot 检查 → 备份并校验 sha → 打印各表条数（让人看清会失去什么）
    → 把 ``catoobot.db`` / ``-wal`` / ``-shm`` 三件整体移到 ``<数据目录>/reset-<时间戳>/``
    → 打印回滚命令 → 下次启动在空库上自动初始化

这样：① 全清，**按构造不可能部分清理**；② 回滚就是把文件移回来；③ ``reset_character``
的 preflight 一个字节都不用改，在线路径继续 fail-closed；④ 本入口**不调用**重置引擎。

三条硬约束（Life §13.5）
------------------------
1. **先备份并校验 sha，再移动文件**；备份失败时三件文件一件都不许动。
2. **三件一起移动**：只移 ``.db`` 会留下与它不匹配的 ``-wal``/``-shm``，等于制造半截状态。
3. **只允许全清或不动**：接口层没有表级选择；``selective_attempt()`` 是**拒绝守卫**
   （一旦出现选择性清空的环境变量就整体拒绝），不是执行器——它必须保持这个语义。

隐私：审计件只写库路径、表名、条数、备份 sha256、移动文件清单、时间与操作者标识，
**不写任何记忆正文**。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CST = timezone(timedelta(hours=8))

#: 确认串前缀。真正的串 = 前缀 + 目标库路径指纹（见 :func:`confirmation_token`）。
CONFIRM_PHRASE = "OFFLINE RESET CHARACTER DATA"

#: Bot 在线时会占用的端口（OneBot WS / WebUI）。任何一个通，就说明它还活着。
WATCHED_PORTS: tuple[tuple[str, int], ...] = (("127.0.0.1", 8080), ("127.0.0.1", 8500))

#: 出现即判定 Bot 可能仍在运行的文件。
LOCK_FILES = ("data/catoobot.pid", "data/catoobot.lock", "data/.bot.lock")

#: 必须**一起**移动的库文件后缀。只移主库会留下 wals/shm 的半截状态。
DB_SUFFIXES = ("", "-wal", "-shm")

#: 选择性清空在接口层不可表达：这些环境变量出现即整体拒绝（并且一个文件都不许移动）。
SELECTIVE_ENV = ("CATOOBOT_RESET_TABLES", "CATOOBOT_RESET_ONLY", "CATOOBOT_RESET_SCOPE")

KEEP_BACKUPS = 10

EXIT_OK = 0
EXIT_GUARD = 2
EXIT_CONFIRM = 3
EXIT_BACKUP = 4
EXIT_MOVE = 5
EXIT_VERIFY = 6


def _now() -> str:
    return datetime.now(CST).isoformat(timespec="seconds")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def db_fingerprint(db_path: Path) -> str:
    """目标库的路径指纹：确认串用它绑定**这一份库**，防“复制别人的命令”。"""
    return hashlib.sha256(str(db_path.resolve()).encode("utf-8")).hexdigest()[:12]


def confirmation_token(db_path: Path) -> str:
    return f"{CONFIRM_PHRASE} {db_fingerprint(db_path)}"


def _port_open(host: str, port: int, timeout: float = 0.35) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


def process_guard(root: Path) -> str:
    """Bot 还活着就返回原因（空串 = 可以继续）。"""
    for host, port in WATCHED_PORTS:
        if _port_open(host, port):
            return f"port {port} is listening; stop the bot first"
    for rel in LOCK_FILES:
        if (root / rel).exists():
            return f"{rel} exists; stop the bot first"
    return ""


def selective_attempt() -> str:
    """**拒绝守卫**：有人试图做选择性清空就返回原因（空串 = 没有）。

    这不是执行器，也不允许被改造成执行器：本入口只做“全清或不动”。
    """
    for name in SELECTIVE_ENV:
        if os.environ.get(name):
            return (
                f"{name} is set: selective clearing is not expressible in this entry point "
                "(all-or-nothing only); nothing will be moved"
            )
    return ""


def _db_counts(conn: sqlite3.Connection, tables: list[str], settings: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in tables:
        try:
            counts[table] = int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        except sqlite3.Error:
            counts[table] = -1
    if settings:
        placeholders = ",".join("?" for _ in settings)
        try:
            row = conn.execute(
                f"SELECT COUNT(*) FROM settings WHERE key IN ({placeholders})", list(settings)
            ).fetchone()
            counts["settings(character)"] = int(row[0])
        except sqlite3.Error:
            counts["settings(character)"] = -1
    return counts


def table_manifest(db_path: Path) -> dict[str, int]:
    """各表条数（只读展示，**不是删除对象**）。"""
    from app.sandbox.lifecycle import CHARACTER_SETTINGS, CHARACTER_TABLES

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return _db_counts(conn, list(CHARACTER_TABLES), list(CHARACTER_SETTINGS))
    finally:
        conn.close()


def backup_database(db_path: Path, backup_dir: Path) -> tuple[Path, str]:
    """一致性副本（SQLite backup API），随后**在门内校验** sha 与可打开性。"""
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(CST).strftime("%Y%m%d-%H%M%S")
    target = backup_dir / f"character-reset-{stamp}-pre-reset-{db_fingerprint(db_path)}.db"
    source = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        dest = sqlite3.connect(str(target))
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()
    digest = _sha256_file(target)
    if len(digest) != 64:
        raise RuntimeError("backup sha256 unavailable")
    # 备份必须“能打开且结构完好”，否则等于没有备份。
    check = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    try:
        row = check.execute("PRAGMA integrity_check").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise RuntimeError(f"backup integrity_check failed: {row}")
    finally:
        check.close()
    return target, digest


def prune_backups(backup_dir: Path, keep: int = KEEP_BACKUPS) -> list[str]:
    files = sorted(backup_dir.glob("character-reset-*.db"), key=lambda p: p.stat().st_mtime)
    removed: list[str] = []
    for path in files[:-keep] if len(files) > keep else []:
        removed.append(str(path))
        path.unlink(missing_ok=True)
    return removed


def write_audit(db_path: Path, payload: dict[str, Any]) -> Path:
    """审计件写到 ``<数据目录>/maintenance/audit/``（QA 的 B–F 门按此路径取数）。"""
    audit_dir = db_path.parent / "maintenance" / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(CST).strftime("%Y%m%d-%H%M%S")
    path = audit_dir / f"character-reset-{stamp}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def db_files(db_path: Path) -> list[Path]:
    """主库三件（存在才返回）：``.db``、``-wal``、``-shm``。"""
    files: list[Path] = []
    for suffix in DB_SUFFIXES:
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            files.append(candidate)
    return files


def move_files(db_path: Path, reset_dir: Path) -> list[dict[str, Any]]:
    """把三件一起移到 ``reset_dir``；移动前记录 sha，移动后校验目标 sha 一致。"""
    reset_dir.mkdir(parents=True, exist_ok=True)
    moved: list[dict[str, Any]] = []
    for path in db_files(db_path):
        digest = _sha256_file(path)
        target = reset_dir / path.name
        if target.exists():
            raise RuntimeError(f"reset target already exists: {target}")
        shutil.move(str(path), str(target))
        if _sha256_file(target) != digest:
            raise RuntimeError(f"sha mismatch after move: {target}")
        moved.append(
            {
                "name": path.name,
                "from": str(path),
                "to": str(target),
                "sha256": digest,
                "bytes": target.stat().st_size,
            }
        )
    return moved


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.maintenance.reset",
        description=("离线整库文件级重置（唯一可行路径）。只允许全清或不动，不接受任何表级选择。"),
    )
    parser.add_argument(
        "--offline-maintenance",
        action="store_true",
        help="显式声明这是离线维护（缺了它一律拒绝，防止被误当成普通脚本调用）",
    )
    parser.add_argument("--db", default="", help="目标库路径（默认取配置里的 database.url）")
    parser.add_argument(
        "--backup-dir", default="", help="备份目录（默认 <数据目录>/maintenance/backups）"
    )
    parser.add_argument(
        "--reset-dir", default="", help="移出目录（默认 <数据目录>/reset-<时间戳>）"
    )
    parser.add_argument("--confirm", default="", help="确认串（见本命令打印的 token）")
    parser.add_argument("--print-token", action="store_true", help="只打印确认串，不做任何改动")
    parser.add_argument("--operator", default="", help="操作者标识，写进审计件")
    return parser


def _resolve_db_path(root: Path, override: str) -> Path:
    if override:
        return Path(override).resolve()
    from app.config.settings import load_config

    config = load_config()
    url = str(getattr(config.database, "url", "") or "")
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise SystemExit(f"unsupported database url: {url}")
    raw = url[len(prefix) :]
    path = Path(raw)
    return (root / path).resolve() if not path.is_absolute() else path


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = Path(__file__).resolve().parents[2]
    db_path = _resolve_db_path(root, args.db)
    backup_dir = (
        Path(args.backup_dir).resolve()
        if args.backup_dir
        else (db_path.parent / "maintenance" / "backups")
    )
    reset_dir = (
        Path(args.reset_dir).resolve()
        if args.reset_dir
        else (db_path.parent / f"reset-{datetime.now(CST).strftime('%Y%m%d-%H%M%S')}")
    )
    token = confirmation_token(db_path)

    if args.print_token:
        print(f"db:    {db_path}")
        print(f"token: {token}")
        return EXIT_OK

    if not args.offline_maintenance:
        print("[FAIL] --offline-maintenance is required: this entry point only ever runs offline.")
        return EXIT_GUARD

    # 拒绝守卫：选择性清空在接口层不可表达；命中即整体拒绝，**一个文件都不移动**。
    reason = selective_attempt() or process_guard(root)
    if reason:
        print(f"[FAIL] {reason}")
        return EXIT_GUARD

    if not db_path.exists():
        print(f"[FAIL] database not found: {db_path}")
        return EXIT_GUARD

    # 1) 先让人看清会失去什么（条数只作展示，不是删除对象）
    before = table_manifest(db_path)
    print(f"[Maintenance.reset] db={db_path} fingerprint={db_fingerprint(db_path)}")
    print("[Maintenance.reset] this moves the WHOLE database aside (all-or-nothing):")
    for name, count in sorted(before.items()):
        print(f"  - {name}: {count}")
    total = sum(count for count in before.values() if count > 0)
    print(f"[Maintenance.reset] rows affected: {total}")
    print(f"[Maintenance.reset] files to move: {[p.name for p in db_files(db_path)]}")

    # 2) 确认串（固定短语 + 库路径指纹）：放在备份与移动之前
    if (args.confirm or "").strip() != token:
        print("[FAIL] confirmation token mismatch. Expected exactly:")
        print(f"  {token}")
        return EXIT_CONFIRM

    # 3) 先备份并校验：失败则三件一件都不许动
    try:
        backup_path, backup_sha = backup_database(db_path, backup_dir)
    except Exception as exc:  # noqa: BLE001 - 备份失败必须 fail-closed
        print(f"[FAIL] backup failed, NOTHING was moved: {type(exc).__name__}: {exc}")
        return EXIT_BACKUP
    print(f"[Maintenance.reset] backup={backup_path} sha256={backup_sha} integrity=ok")

    # 4) 三件一起移动
    started_at = _now()
    try:
        moved = move_files(db_path, reset_dir)
    except Exception as exc:  # noqa: BLE001 - 移动失败要如实记录
        print(f"[FAIL] move failed: {type(exc).__name__}: {exc}")
        print(f"[ROLLBACK] restore from backup if a file was partially moved: {backup_path}")
        return EXIT_MOVE
    finished_at = _now()
    pruned = prune_backups(backup_dir)

    # 5) 校验：三件都不在原位（只移主库会留下半截状态）
    leftovers = [str(p) for p in db_files(db_path)]
    verification_ok = not leftovers
    audit = {
        "kind": "CHARACTER_RESET_FILE_LEVEL",
        "at": finished_at,
        "started_at": started_at,
        "operator": args.operator or os.environ.get("USERNAME") or os.environ.get("USER") or "",
        "db": {"path": str(db_path), "fingerprint": db_fingerprint(db_path)},
        "backup": {"path": str(backup_path), "sha256": backup_sha, "integrity": "ok"},
        "reset_dir": str(reset_dir),
        "moved": moved,
        "before": before,
        "leftover_files": leftovers,
        "verification_ok": verification_ok,
        "pruned_backups": pruned,
        "confirm_token_used": token,
        "selective_clearing": "not expressible",
        "engine_called": False,
    }
    audit_path = write_audit(db_path, audit)
    print(
        "[Maintenance.reset] moved={} verification={} audit={}".format(
            len(moved), "PASS" if verification_ok else "FAIL", audit_path
        )
    )

    if not verification_ok:
        print(f"[FAIL] files still present after move: {leftovers}")
        print(f"[ROLLBACK] restore the backup: {backup_path}")
        return EXIT_VERIFY

    print("[Maintenance.reset] whole database moved aside; platform data untouched.")
    rollback = " ; ".join(f'move "{item["to"]}" back to "{item["from"]}"' for item in moved)
    print(f"[ROLLBACK] {rollback}")
    print(f"[ROLLBACK] backup copy (sha256 {backup_sha[:16]}…): {backup_path}")
    print("[NEXT] start the bot again; an empty database initializes a fresh world on boot.")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
