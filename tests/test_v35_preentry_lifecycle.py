"""PREENTRY lifecycle gates: new tests, original LP probes remain immutable.
Run only in reviewed isolated pytest source copy. All data is synthetic.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import json
import logging
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config.settings import DatabaseConfig
from app.database.database import Database
from app.sandbox.lifecycle import CharacterLifecycleManager


def canonical(value):
    if isinstance(value, bytes):
        return {"bytes_hex": value.hex()}
    if isinstance(value, dict):
        return {k: canonical(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [canonical(v) for v in value]
    return value


async def snapshot(db):
    names = await db.fetchall(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE "
        "'sqlite_%' ORDER BY name"
    )
    # FTS shadow tables derive from memories; record separately through MATCH.
    return {
        r["name"]: canonical(await db.fetchall('SELECT * FROM "' + r["name"] + '" ORDER BY rowid'))
        for r in names
        if not r["name"].startswith("memories_fts")
    }


async def save(tmp_path, name, **payload):
    (tmp_path / (name + ".json")).write_text(
        json.dumps(canonical(payload), ensure_ascii=False, indent=2), encoding="utf-8"
    )


async def make_db(tmp_path, count=3):
    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'source.db'}"))
    await db.connect()

    def seed(conn):
        conn.executemany(
            "INSERT INTO "
            "memories(scope_key,category,content,content_hash,created_at,updated_at,search_text) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                (
                    "character:synthetic",
                    "fact",
                    f"SYNTHETIC_UNIQUE_WORD_{i:05}",
                    f"HASH-{i}",
                    1,
                    2,
                    f"SYNTHETIC_UNIQUE_WORD_{i:05}",
                )
                for i in range(count)
            ],
        )
        conn.execute(
            "INSERT INTO users(user_id,nickname,updated_at) VALUES ('synthetic-platform','KEEP',77)"
        )
        conn.execute("INSERT INTO settings VALUES ('active_persona','SYNTHETIC',12345)")
        conn.execute("INSERT INTO settings VALUES ('platform-preserved','KEEP',67890)")

    await db.run_in_transaction(seed, immediate=True)
    return db


def manager(db, tmp_path, *, offline=True):
    return CharacterLifecycleManager(
        db, backup_dir=tmp_path / "backups", clock=lambda: 1700000000, offline_maintenance=offline
    )


def boot_method():
    path = Path(__file__).resolve().parents[1] / "app/core/bot.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Bot")
    node = next(
        n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_boot_sandbox"
    )
    namespace = {"narrate": lambda: SimpleNamespace(world=lambda *a, **k: None)}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), namespace)
    return namespace["_boot_sandbox"]


def fake_bot(lifecycle, version, *, reset_enabled=True):
    events = []

    class Store:
        async def state_get(self, key):
            events.append(["get", key, version])
            return version

        async def state_set(self, key, value):
            events.append(["set", key, value])

    async def start():
        events.append(["start"])

    async def reload():
        events.append(["reload"])

    sandbox = SimpleNamespace(
        store=Store(),
        bible=SimpleNamespace(version="NEW"),
        start=start,
        status_line=lambda: "synthetic",
        modes=SimpleNamespace(ids=lambda: []),
    )
    bot = SimpleNamespace(
        sandbox=sandbox,
        lifecycle_manager=lifecycle,
        continuity=SimpleNamespace(reload=reload),
        log=logging.getLogger("synthetic.boot"),
        config=SimpleNamespace(
            sandbox=SimpleNamespace(
                reset_on_bible_change=reset_enabled, sync_persona_from_bible=False
            )
        ),
    )
    return bot, events


@pytest.mark.parametrize("case", ["no-confirm", "no-db", "default-mode", "no-transaction"])
async def test_lp01_refusal_has_zero_mutation(tmp_path, case):
    db = await make_db(tmp_path)
    before = await snapshot(db)
    try:
        target = manager(db, tmp_path, offline=case != "default-mode")
        if case == "no-db":
            target = manager(None, tmp_path)
        if case == "no-transaction":
            target = manager(SimpleNamespace(), tmp_path)
        result = await target.reset_character(confirm=case != "no-confirm")
        after = await snapshot(db)
        await save(tmp_path, "lp01", case=case, result=result, before=before, after=after)
        assert result["ok"] is False
        assert before == after
    finally:
        await db.close()


@pytest.mark.parametrize("fault", ["write", "read"])
async def test_lp02_backup_failure_is_zero_delete(tmp_path, fault):
    db = await make_db(tmp_path)
    before = await snapshot(db)
    target = manager(db, tmp_path)
    try:
        if fault == "write":
            blocker = tmp_path / "not-directory"
            blocker.write_text("SYNTHETIC")
            target._backup_dir = blocker
        else:

            def authorizer(action, table, column, database, source):
                return (
                    sqlite3.SQLITE_DENY
                    if action == sqlite3.SQLITE_READ and table == "memories"
                    else sqlite3.SQLITE_OK
                )

            db._conn.set_authorizer(authorizer)
        result = await target.reset_character(confirm=True)
        db._conn.set_authorizer(None)
        after = await snapshot(db)
        await save(tmp_path, "lp02", fault=fault, result=result, before=before, after=after)
        assert result["ok"] is False
        assert before == after
    finally:
        db._conn.set_authorizer(None)
        await db.close()


async def test_lp03_full_schema_5001_blob_settings_fts_recovery(tmp_path):
    db = await make_db(tmp_path, count=5001)
    try:
        # Explicit single-character provenance and binary embedding with no JSON vector fallback.
        assert (await db.fetchone("SELECT COUNT(*) n FROM memories WHERE character_id<>''"))[
            "n"
        ] == 0
        row = await db.fetchone("SELECT id FROM memories ORDER BY id LIMIT 1")
        columns = {r["name"] for r in await db.fetchall("PRAGMA table_info(memory_embeddings)")}
        # Minimal schema-specific insert values are supplied after reading actual migration columns.
        await db.execute(
            "INSERT INTO "
            "memory_embeddings(memory_id,model,dimensions,created_at,updated_at,vector_blob,norm) "
            "VALUES (?,?,?,?,?,?,?)",
            (row["id"], "synthetic-embedding", 1, 1, 2, b"\x00\xff\x01\x80", 1.0),
        )
        before = await snapshot(db)
        target = manager(db, tmp_path)
        result = await target.reset_character(confirm=True)
        await save(
            tmp_path, "lp03-result", result=result, before=before, embedding_columns=sorted(columns)
        )
        assert result["ok"] is True, result
        envelope = json.loads(Path(result["backup"]).read_text(encoding="utf-8"))
        archive = envelope["payload"]
        await save(tmp_path, "lp03-archive", archive=archive)
        rows = archive["tables"]["memories"]
        assert len(rows) == 5001
        assert archive["tables"]["settings"][0].keys() >= {"key", "value", "updated_at"}
        # Archive decoder follows the frozen implementation contract, not str(bytes).
        encoded = archive["tables"]["memory_embeddings"][0]["vector_blob"]
        assert encoded != str(b"\x00\xff\x01\x80")
        assert await db.fetchone("SELECT COUNT(*) n FROM memories") == {"n": 0}
        assert (
            await db.fetchall(
                "SELECT rowid FROM memories_fts WHERE memories_fts MATCH "
                "'SYNTHETIC_UNIQUE_WORD_00000'"
            )
            == []
        )
        assert (
            await db.fetchone("SELECT updated_at FROM settings WHERE key='platform-preserved'")
        )["updated_at"] == 67890
        # Restore into an independently migrated test database.
        restore = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'restore.db'}"))
        await restore.connect()
        try:

            def decode(value):
                if isinstance(value, dict) and set(value) == {"$bytes"}:
                    return base64.b64decode(value["$bytes"], validate=True)
                return value

            def replay(conn):
                for table, table_rows in archive["tables"].items():
                    for original in table_rows:
                        keys = list(original)
                        sql = (
                            'INSERT INTO "'
                            + table
                            + '" ('
                            + ",".join('"' + k + '"' for k in keys)
                            + ") VALUES ("
                            + ",".join("?" for _ in keys)
                            + ")"
                        )
                        conn.execute(sql, tuple(decode(original[k]) for k in keys))
                # settings full columns are already replayed from payload.tables above.

            await restore.run_in_transaction(replay, immediate=True)
            restored = await snapshot(restore)
            await save(tmp_path, "lp03-restore", restored=restored)
            for table in archive["tables"]:
                expected = before[table]
                if table == "settings":
                    expected = [r for r in expected if r["key"] == "active_persona"]
                assert restored[table] == expected, table
            assert await restore.fetchall(
                "SELECT rowid FROM memories_fts WHERE memories_fts MATCH "
                "'SYNTHETIC_UNIQUE_WORD_00000'"
            ) == [{"rowid": row["id"]}]
        finally:
            await restore.close()
    finally:
        await db.close()


@pytest.mark.parametrize("fault", ["delete", "commit-unknown"])
async def test_lp04_transaction_failure_is_not_success(tmp_path, fault):
    db = await make_db(tmp_path)
    before = await snapshot(db)
    original = db.run_in_transaction
    try:
        if fault == "delete":

            def authorizer(action, table, column, database, source):
                return (
                    sqlite3.SQLITE_DENY
                    if action == sqlite3.SQLITE_DELETE and table == "memories"
                    else sqlite3.SQLITE_OK
                )

            db._conn.set_authorizer(authorizer)
        else:

            async def uncertain(fn, *, immediate=False):
                await original(fn, immediate=immediate)
                raise OSError("SYNTHETIC_COMMIT_ACK_UNKNOWN")

            db.run_in_transaction = uncertain
        result = await manager(db, tmp_path).reset_character(confirm=True)
        db._conn.set_authorizer(None)
        after = await snapshot(db)
        await save(tmp_path, "lp04", fault=fault, result=result, before=before, after=after)
        assert result["ok"] is False
        if fault == "delete":
            assert before == after
        else:
            assert (
                "UNKNOWN" in json.dumps(result).upper()
                or "RECOVERY_REQUIRED" in json.dumps(result).upper()
            )
    finally:
        db._conn.set_authorizer(None)
        await db.close()


async def test_lp05_same_second_archives_immutable(tmp_path):
    db = await make_db(tmp_path)
    try:
        target = manager(db, tmp_path)
        first = await target.backup()
        assert first is not None
        original = first.read_bytes()
        await db.execute("UPDATE memories SET content='CHANGED' WHERE id=1")
        second = await target.backup()
        await save(
            tmp_path,
            "lp05",
            first=str(first),
            second=str(second),
            first_hash=hashlib.sha256(original).hexdigest(),
            after_hash=hashlib.sha256(first.read_bytes()).hexdigest(),
        )
        assert second is not None and first != second
        assert first.read_bytes() == original
    finally:
        await db.close()


@pytest.mark.parametrize(
    "case", ["metadata-only", "metadata-usage", "local-file", "unknown-table", "unknown-ownership"]
)
async def test_lp06_asset_boundaries_and_unknown_closure(tmp_path, case):
    db = await make_db(tmp_path)
    try:
        await db.execute(
            "INSERT INTO sticker_assets(id,scope,emoji_id) VALUES ('C','character','synthetic-C')"
        )
        await db.execute(
            "INSERT INTO sticker_assets(id,scope,emoji_id) VALUES ('G','global','synthetic-G')"
        )
        if case == "metadata-usage":
            await db.execute(
                "INSERT INTO sticker_usage(sticker_id,scope_key,created_at) VALUES "
                "('C','private:synthetic',1)"
            )
        await db.execute(
            "INSERT INTO sticker_usage(sticker_id,scope_key,created_at) VALUES "
            "('G','private:synthetic',2)"
        )
        if case == "local-file":
            asset = tmp_path / "owned-synthetic.png"
            asset.write_bytes(b"SYNTHETIC_FILE")
            await db.execute("UPDATE sticker_assets SET file_path=? WHERE id='C'", (str(asset),))
        if case == "unknown-table":
            await db.execute("CREATE TABLE unknown_character_data(id TEXT)")
            await db.execute("INSERT INTO unknown_character_data VALUES ('SENTINEL')")
        if case == "unknown-ownership":
            await db.execute(
                "INSERT INTO "
                "sandbox_relationships(character_id,person_id,data,updated_at) VALUES "
                "('synthetic','p','{}',1)"
            )
        before = await snapshot(db)
        result = await manager(db, tmp_path).reset_character(confirm=True)
        after = await snapshot(db)
        await save(tmp_path, "lp06", case=case, result=result, before=before, after=after)
        if case == "metadata-only":
            assert result["ok"] is True, result
            archive = json.loads(Path(result["backup"]).read_text(encoding="utf-8"))["payload"]
            assert any(r["id"] == "C" for r in archive["tables"]["sticker_assets"])
            assert not any(
                r["sticker_id"] == "C" for r in archive["tables"].get("sticker_usage", [])
            )
            assert [r["id"] for r in after["sticker_assets"]] == ["G"]
            assert [r["sticker_id"] for r in after["sticker_usage"]] == ["G"]
        else:
            assert result["ok"] is False
            assert before == after
        assert before["users"] == after["users"]
    finally:
        await db.close()


@pytest.mark.parametrize(
    ("version", "outcome"),
    [(None, "false"), (None, "raise"), ("OLD", "false"), ("OLD", "raise")],
    ids=["first-boot-false", "first-boot-raise", "changed-false", "changed-raise"],
)
async def test_lp07_boot_failure_never_stamp_start_reload(tmp_path, version, outcome):
    class Broken:
        async def character_data_is_empty(self):
            return version is None

        async def reset_character(self, **kwargs):
            assert version is None, "a populated old world must never auto-reset"
            if outcome == "raise":
                raise OSError("SYNTHETIC_RESET_EXCEPTION")
            return {"ok": False, "reason": "SYNTHETIC_REJECT"}

    bot, events = fake_bot(Broken(), version)
    error = None
    try:
        await boot_method()(bot)
    except (RuntimeError, OSError) as exc:
        error = type(exc).__name__
    await save(tmp_path, "lp07", version=version, outcome=outcome, events=events, error=error)
    assert error is not None
    assert not any(e[0] in ("set", "start", "reload") for e in events)


async def test_boot_same_version_still_starts(tmp_path):
    class NeverReset:
        async def reset_character(self, **kwargs):
            raise AssertionError("same-version must not reset")

    bot, events = fake_bot(NeverReset(), "NEW")
    await boot_method()(bot)
    await save(tmp_path, "same-version", events=events)
    assert [e[0] for e in events] == ["get", "start"]


@pytest.mark.parametrize("entry", ["reset", "boot"])
async def test_cancelled_real_transaction_keeps_lock_until_thread_finishes(tmp_path, entry):
    db = (
        Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'empty-boot.db'}"))
        if entry == "boot"
        else await make_db(tmp_path)
    )
    if entry == "boot":
        await db.connect()
    original = db.run_in_transaction
    entered = threading.Event()
    release = threading.Event()
    active = 0
    max_active = 0
    count = 0
    tracking = threading.Lock()

    async def barrier(fn, *, immediate=False):
        # Boot first does a read-only emptiness probe. Exercise cancellation
        # of the destructive transaction, not cancellation of that probe.
        if entry == "boot" and fn.__name__ == "count":
            return await original(fn, immediate=immediate)

        def callback(conn):
            nonlocal active, max_active, count
            with tracking:
                active += 1
                max_active = max(max_active, active)
                count += 1
                index = count
            try:
                if index == 1:
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError("SYNTHETIC_BARRIER_TIMEOUT")
                return fn(conn)
            finally:
                with tracking:
                    active -= 1

        return await original(callback, immediate=immediate)

    db.run_in_transaction = barrier
    target = manager(db, tmp_path)
    bot, boot_events = fake_bot(target, "OLD")
    operation = boot_method()(bot) if entry == "boot" else target.reset_character(confirm=True)
    first = asyncio.create_task(operation)
    second = None
    try:
        for _ in range(200):
            if entered.is_set():
                break
            await asyncio.sleep(0.005)
        assert entered.is_set(), "must enter actual worker-thread callback"
        first.cancel()
        await asyncio.sleep(0.03)
        lock_before_second = db._lock.locked()
        second = asyncio.create_task(target.reset_character(confirm=True))
        await asyncio.sleep(0.03)
        early_done = second.done()
        release.set()
        outcomes = await asyncio.gather(first, second, return_exceptions=True)
        await save(
            tmp_path,
            "cancel",
            lock_before_second=lock_before_second,
            second_done_before_release=early_done,
            max_active=max_active,
            callbacks=count,
            boot_events=boot_events,
            outcomes=[canonical(v) if isinstance(v, dict) else type(v).__name__ for v in outcomes],
        )
        assert lock_before_second
        assert not early_done
        assert max_active == 1
        assert count == 1, "latched recovery-required must prevent second destructive callback"
        assert isinstance(outcomes[1], dict) and outcomes[1]["ok"] is False
        assert isinstance(outcomes[0], asyncio.CancelledError) or (
            isinstance(outcomes[0], dict) and outcomes[0]["ok"] is False
        )
        if entry == "boot":
            assert not any(e[0] in ("set", "start", "reload") for e in boot_events)
    finally:
        release.set()
        tasks = [t for t in (first, second) if t is not None]
        await asyncio.gather(*tasks, return_exceptions=True)
        await db.close()
