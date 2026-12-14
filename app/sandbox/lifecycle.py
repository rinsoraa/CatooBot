"""Fail-closed lifecycle maintenance, not an online character migration API.

Destructive reset is disabled in normal Bot/Web assembly. An exclusive offline
maintenance caller may opt in for the explicitly supported v36 legacy subset.
Unknown ownership, local asset recovery and multi-character migration are NOT
silently inferred. No asset files are removed. Offline callers must have stopped
all runtime/queue producers before opening their maintenance connection.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import os
import time
import uuid
from pathlib import Path
from typing import Any

from app.config.settings import PROJECT_ROOT

logger = logging.getLogger("CatooBot.Sandbox.Lifecycle")

# Existing deletion scope. Do not add tables to make a reset appear complete.
CHARACTER_TABLES: tuple[str, ...] = (
    "memories",
    "memory_embeddings",
    "memory_relations",
    "relationships",
    "character_states",
    "interaction_profiles",
    "shared_experiences",
    "open_loops",
    "micro_events",
    "affective_events",
    "conversation_turns",
    "conversations",
    "topics",
    "behavior_events",
    "initiative_state",
    "social_observations",
    "reply_outcomes",
    "expression_patterns",
    "expression_samples",
    "expression_vectors",
    "agent_goals",
    "agent_tasks",
    "agent_plans",
    "agent_steps",
    "agent_observations",
    "agent_traces",
    "sandbox_entities",
    "sandbox_spaces",
    "sandbox_objects",
    "sandbox_inventories",
    "sandbox_actions",
    "sandbox_events",
    "sandbox_traces",
    "sandbox_snapshots",
    "sandbox_commissions",
    "sandbox_social_spaces",
    "sandbox_knowledge",
    "sandbox_state",
)
CHARACTER_SETTINGS: tuple[str, ...] = (
    "active_persona",
    "character_continuity",
    "behavior_overrides",
    "prompt_overrides",
    "model_overrides",
    "social_engagement",
)
PRESERVED_TABLES: tuple[str, ...] = (
    "users",
    "groups",
    "group_profiles",
    "user_profiles",
    "settings",
    "schema_migrations",
    "bot_state",
    "sticker_assets",
    "sticker_usage",
    "native_faces",
    "image_analysis",
    "tool_configs",
    "tool_executions",
    "tool_cache",
    "tool_permissions",
    "embedding_cache",
    "ai_usage",
    "web_users",
    # v38（V35-06 片 1）：QQ 社交动作执行账本（与 tool_executions 同为平台审计账本，重置保留）
    "social_actions",
)

# v36 tables outside the old reset contract. Recognised, NEVER implicitly deleted.
# Nonempty rows mean ownership/recovery needs a future migration, not guesswork.
DEFERRED_TABLES: tuple[str, ...] = (
    "personas",
    "character_bible",
    "sandbox_experiences",
    "sandbox_memory_candidates",
    "sandbox_goals",
    "sandbox_goal_steps",
    "sandbox_persons",
    "sandbox_relationships",
    "sandbox_commitments",
    "agent_task_runs",
    "agent_task_checkpoints",
    "minecraft_identity_links",
    "activity_episodes",
    "activity_transitions",
    "activity_plans",
    "activity_plan_items",
    "life_intents",
    "task_proposals",
    "task_agent_plans",
    "procedural_skills",
    "procedural_skill_evidence",
    "procedural_skill_bindings",
)
# These old tables can also carry in-flight actions or unversioned world state.
# Backing them up does not establish a safe new-character migration contract.
DEFERRED_NONEMPTY = (
    frozenset(DEFERRED_TABLES)
    | frozenset(
        name
        for name in CHARACTER_TABLES
        if name.startswith("sandbox_") or name.startswith("agent_")
    )
    | {"behavior_events", "initiative_state", "conversations", "conversation_turns"}
)
EXPECTED_TABLES = frozenset(CHARACTER_TABLES + PRESERVED_TABLES + DEFERRED_TABLES) | {
    "memories_fts"
}
FTS_SHADOWS = frozenset(f"memories_fts_{suffix}" for suffix in ("data", "idx", "docsize", "config"))
# Only this closed legacy data subset may be nonempty during maintenance.
# All other old deletion tables must be empty until their JSON/audit/runtime
# ownership is separately specified. This is deliberately narrower than reset.
SUPPORTED_COLUMNS: dict[str, frozenset[str]] = {
    "memories": frozenset(
        [
            "id",
            "scope_key",
            "user_id",
            "group_id",
            "category",
            "content",
            "content_hash",
            "importance",
            "confidence",
            "use_count",
            "created_at",
            "updated_at",
            "last_used_at",
            "layer",
            "summary",
            "source",
            "status",
            "supersedes_id",
            "conflicts_with_id",
            "valid_from",
            "valid_until",
            "event_at",
            "search_text",
            "character_id",
            "provenance",
            "dedupe_key",
            "subject_key",
            "predicate",
            "object",
            "polarity",
        ]
    ),
    "memory_embeddings": frozenset(
        [
            "memory_id",
            "model",
            "dimensions",
            "version",
            "created_at",
            "updated_at",
            "vector_blob",
            "norm",
        ]
    ),
    "memory_relations": frozenset(["id", "from_id", "to_id", "relation", "created_at"]),
    "character_states": frozenset(["id", "data", "updated_at"]),
    "relationships": frozenset(
        [
            "user_id",
            "stage",
            "preferred_tone",
            "notes",
            "interaction_count",
            "first_seen",
            "last_seen",
            "updated_at",
        ]
    ),
    "interaction_profiles": frozenset(["user_id", "patterns", "favorite_topics", "updated_at"]),
    "expression_patterns": frozenset(
        [
            "id",
            "scope_key",
            "pattern",
            "kind",
            "sample_count",
            "speaker_count",
            "first_seen_at",
            "last_seen_at",
            "last_used_at",
            "use_count",
            "status",
            "created_at",
            "updated_at",
        ]
    ),
    "expression_samples": frozenset(
        ["id", "pattern_id", "message_id", "user_id", "text", "seen_at"]
    ),
    "expression_vectors": frozenset(
        [
            "pattern_id",
            "model",
            "dimensions",
            "version",
            "vector_blob",
            "norm",
            "created_at",
            "updated_at",
        ]
    ),
    "settings": frozenset(["key", "value", "updated_at"]),
    "sticker_assets": frozenset(
        [
            "id",
            "file_path",
            "file_name",
            "mime_type",
            "file_size",
            "sha256",
            "phash",
            "width",
            "height",
            "is_animated",
            "origin",
            "origin_user_id",
            "origin_group_id",
            "origin_message_id",
            "emoji_id",
            "emoji_package_id",
            "emoji_key",
            "visual_summary",
            "ocr_text",
            "emotion_tags",
            "intent_tags",
            "scene_tags",
            "style_tags",
            "general_tags",
            "intensity",
            "humor",
            "expressiveness",
            "reusability",
            "novelty",
            "quality_score",
            "safety_status",
            "analysis_version",
            "analysis_model",
            "analyzed_at",
            "embedding_status",
            "usage_count",
            "last_used_at",
            "last_selected_at",
            "created_at",
            "updated_at",
            "status",
            "scope",
            "display_name",
            "usage_scenes",
            "name_source",
            "named_at",
        ]
    ),
    "sticker_usage": frozenset(["id", "sticker_id", "scope_key", "success", "created_at"]),
}
FTS_TRIGGERS = {
    "memories_fts_ai": """CREATE TRIGGER memories_fts_ai AFTER INSERT ON memories BEGIN
        INSERT INTO memories_fts(rowid, search_text) VALUES (new.id, new.search_text); END""",
    "memories_fts_ad": """CREATE TRIGGER memories_fts_ad AFTER DELETE ON memories BEGIN
        INSERT INTO memories_fts(memories_fts, rowid, search_text)
        VALUES ('delete', old.id, old.search_text); END""",
    "memories_fts_au": """CREATE TRIGGER memories_fts_au
        AFTER UPDATE OF content, summary, search_text ON memories BEGIN
        INSERT INTO memories_fts(memories_fts, rowid, search_text)
        VALUES ('delete', old.id, old.search_text);
        INSERT INTO memories_fts(rowid, search_text) VALUES (new.id, new.search_text); END""",
}


class _LifecycleRefusal(Exception):
    """A known pre-delete refusal; messages are fixed reason codes, not data."""


def _sql_normalized(text: str) -> str:
    return "".join(text.lower().split()).replace("ifnotexists", "").rstrip(";")


def _encode_cell(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"$bytes": base64.b64encode(value).decode("ascii")}
    if value is None or isinstance(value, str | int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise _LifecycleRefusal("unsupported_sqlite_value")


def decode_backup_cell(value: Any) -> Any:
    """Decode a v1 archive cell (not a restore/import or execution entry point)."""
    if isinstance(value, dict) and set(value) == {"$bytes"}:
        return base64.b64decode(value["$bytes"], validate=True)
    if value is None or isinstance(value, str | int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise ValueError("unsupported_backup_cell")


def _json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
    )


def default_backup_dir(database: Any) -> Path:
    """Where reset backups go when the caller passes no explicit dir (R-18c).

    默认值必须**跟着数据库走**：生产库是 ``data/catoobot.db``，所以生产备份仍在
    ``data/character_reset_backup``（行为不变）；而指向 tmp 的测试库、临时容器，
    备份就落在那个库旁边 —— 任何测试都不再写仓库 ``data/`` 目录。
    """
    config = getattr(database, "_config", None)
    path = getattr(config, "sqlite_path", None)
    if isinstance(path, Path) and str(path) not in ("", ":memory:"):
        base = path if path.is_absolute() else PROJECT_ROOT / path
        if str(base) != ":memory:":
            return base.parent / "character_reset_backup"
    return PROJECT_ROOT / "data" / "character_reset_backup"


class CharacterLifecycleManager:
    def __init__(
        self,
        database: Any,
        *,
        clock: Any = time.time,
        backup_dir: str | Path | None = None,
        offline_maintenance: bool = False,
    ) -> None:
        self._db = database
        self._clock = clock
        self._backup_dir = Path(backup_dir) if backup_dir else default_backup_dir(database)
        # Deliberately not exposed by Bot/Web. This is an exclusive maintenance
        # contract, NOT a claim that a bool can stop live producers or clear queues.
        self._offline_maintenance = offline_maintenance is True
        self._lock = asyncio.Lock()
        self._recovery_required = False
        self.last_result: dict[str, Any] = {}

    def _refused(
        self, reason: str, *, status: str = "REJECTED", stage: str = "preflight", backup: str = ""
    ) -> dict[str, Any]:
        result = {
            "ok": False,
            "reason": reason,
            "status": status,
            "stage": stage,
            "backup": backup,
            "removed": {},
            "at": int(self._clock()),
        }
        self.last_result = result
        return result

    def _admission(self, *, allow_offline_maintenance: bool = False) -> str:
        if self._recovery_required:
            return "recovery_required"
        if self._db is None:
            return "database_unavailable"
        if not (self._offline_maintenance or allow_offline_maintenance):
            return "offline_maintenance_required"
        if not asyncio.iscoroutinefunction(getattr(self._db, "run_in_transaction", None)):
            return "transaction_contract_required"
        return ""

    async def character_data_is_empty(self) -> bool:
        """True only when the database holds **no character data at all** (D19).

        This is the single case where the first-boot path may initialize a world
        by itself: a brand-new install has nothing to lose. Anything else — a
        stale bible version, a partially deleted world — must be an explicit,
        user-confirmed offline reset instead of an automatic wipe.

        Unreadable/counting failures answer ``False`` (fail closed): believing
        "empty" is what would delete someone's world.
        """
        if self._db is None:
            return False

        def count(conn: Any) -> int:
            total = 0
            for table in CHARACTER_TABLES:
                total += int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            settings = ",".join("?" for _ in CHARACTER_SETTINGS)
            total += int(
                conn.execute(
                    f"SELECT COUNT(*) FROM settings WHERE key IN ({settings})",
                    CHARACTER_SETTINGS,
                ).fetchone()[0]
            )
            assets = conn.execute(
                "SELECT COUNT(*) FROM sticker_assets WHERE scope = 'character'"
            ).fetchone()[0]
            return total + int(assets)

        try:
            return int(await self._transaction(count)) == 0
        except Exception:  # noqa: BLE001 - unreadable is not empty
            logger.exception("[Lifecycle] character-data probe failed; treating as non-empty")
            return False

    async def _transaction(self, callback: Any) -> Any:
        """Keep the DB-owned transaction coroutine alive until its thread settles.

        Database.run_in_transaction awaits to_thread while holding its own lock.
        Cancelling that coroutine would release its lock before the thread stops.
        Shield a separately owned task and drain it even under repeated caller
        cancellation; the lifecycle lock remains held by our caller throughout.
        """
        task = asyncio.create_task(self._db.run_in_transaction(callback, immediate=True))
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
                self._recovery_required = True
            except BaseException:
                # The independent task is done (or finishing); retrieve below.
                break
        if cancelled:
            # Retrieve any exception so there is no orphaned background failure.
            if not task.cancelled():
                task.exception()
            self._refused(
                "caller_cancelled_after_transaction_admission",
                status="RECOVERY_REQUIRED",
                stage="UNKNOWN",
            )
            raise asyncio.CancelledError
        return task.result()

    @staticmethod
    def _rows(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cursor = conn.execute(sql, params)
        columns = [item[0] for item in cursor.description]
        return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]

    def _collect(self, conn: Any) -> dict[str, Any]:
        schema = self._rows(
            conn,
            "SELECT type, name, tbl_name, sql FROM sqlite_master"
            " WHERE type IN ('table','index','trigger') ORDER BY type, name",
        )
        tables = {row["name"]: row for row in schema if row["type"] == "table"}
        names = set(tables) - {"sqlite_sequence"} - FTS_SHADOWS
        if names != EXPECTED_TABLES:
            raise _LifecycleRefusal("unsupported_schema_tables")
        versions = self._rows(conn, "SELECT version FROM schema_migrations ORDER BY version")
        # 必须与 app/database/database.py 的 _MIGRATIONS 同批前进：加一条迁移而忘了这里，
        # 沙箱首启就会以 unsupported_schema_version 被 fail-closed 拒掉（迁移 37/38 踩过两次）。
        if [row["version"] for row in versions] != list(range(1, 40)):
            raise _LifecycleRefusal("unsupported_schema_version")
        triggers = {row["name"]: row["sql"] for row in schema if row["type"] == "trigger"}
        if set(triggers) != set(FTS_TRIGGERS) or any(
            _sql_normalized(triggers[name] or "") != _sql_normalized(sql)
            for name, sql in FTS_TRIGGERS.items()
        ):
            raise _LifecycleRefusal("unsupported_schema_triggers")
        fts_sql = _sql_normalized(tables["memories_fts"]["sql"] or "")
        if "usingfts5(" not in fts_sql or "content='memories'" not in fts_sql:
            raise _LifecycleRefusal("unsupported_fts_schema")
        unsupported_nonempty = DEFERRED_NONEMPTY | (set(CHARACTER_TABLES) - set(SUPPORTED_COLUMNS))
        for table in sorted(unsupported_nonempty):
            if conn.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone() is not None:
                raise _LifecycleRefusal("ownership_or_runtime_closure_unresolved")
        for table, expected in SUPPORTED_COLUMNS.items():
            columns = {row["name"] for row in self._rows(conn, f'PRAGMA table_info("{table}")')}
            if columns != expected:
                raise _LifecycleRefusal("unsupported_schema_columns")
        # The reviewed v36 schema has no declared foreign keys. An unexpected
        # cascade into preserved data cannot be admitted by table-name matching.
        for table in sorted(EXPECTED_TABLES - {"memories_fts"}):
            if conn.execute(f'PRAGMA foreign_key_list("{table}")').fetchone() is not None:
                raise _LifecycleRefusal("unsupported_schema_foreign_keys")
        rows = {table: self._rows(conn, f'SELECT * FROM "{table}"') for table in CHARACTER_TABLES}
        if any(row["character_id"] for row in rows["memories"]):
            raise _LifecycleRefusal("character_migration_unresolved")
        rows["settings"] = self._rows(
            conn,
            "SELECT * FROM settings WHERE key IN ("
            + ",".join("?" for _ in CHARACTER_SETTINGS)
            + ")",
            CHARACTER_SETTINGS,
        )
        assets = self._rows(conn, "SELECT * FROM sticker_assets WHERE scope = 'character'")
        if (
            conn.execute(
                "SELECT 1 FROM sticker_assets WHERE scope NOT IN ('global','character')"
                " OR scope IS NULL LIMIT 1"
            ).fetchone()
            is not None
        ):
            raise _LifecycleRefusal("asset_scope_unresolved")
        if any(row["file_path"] for row in assets):
            # Metadata-only migration cannot prove arbitrary file ownership or
            # file restoration. No file open/unlink/GC, even in maintenance mode.
            raise _LifecycleRefusal("local_asset_recovery_unresolved")
        usages = self._rows(
            conn,
            "SELECT u.* FROM sticker_usage u JOIN sticker_assets a ON a.id=u.sticker_id"
            " WHERE a.scope='character'",
        )
        if usages:
            raise _LifecycleRefusal("asset_usage_ownership_unresolved")
        rows["sticker_assets"] = assets
        rows["sticker_usage"] = usages  # Explicit empty association closure.
        self._check_references(rows)
        encoded = {
            table: [{key: _encode_cell(value) for key, value in row.items()} for row in data]
            for table, data in rows.items()
        }
        # Validate reversible cell encoding, including BLOB vs TEXT and NULL.
        if any(
            [
                {key: decode_backup_cell(value) for key, value in row.items()}
                for row in encoded[table]
            ]
            != rows[table]
            for table in rows
        ):
            raise _LifecycleRefusal("type_roundtrip_failed")
        return {
            "format_version": 1,
            "mode": "offline_v36_legacy_subset",
            "created_at": int(self._clock()),
            "backup_id": uuid.uuid4().hex,
            "complete": True,
            "tables": encoded,
            "counts": {table: len(data) for table, data in rows.items()},
            "schema": schema,
            "deleted_tables": list(CHARACTER_TABLES),
            "file_recovery": "NO_LOCAL_CHARACTER_FILES_SUPPORTED",
        }

    @staticmethod
    def _check_references(rows: dict[str, Any]) -> None:
        memory_ids = {row["id"] for row in rows["memories"]}
        pattern_ids = {row["id"] for row in rows["expression_patterns"]}
        for row in rows["character_states"]:
            state = json.loads(row["data"])
            if not isinstance(state, dict) or any(
                state.get(key)
                for key in (
                    "current_activity_episode_id",
                    "current_goal",
                    "current_project",
                    "activity",
                )
            ):
                raise _LifecycleRefusal("character_state_closure_unresolved")
        for table, field, targets in (
            ("memory_embeddings", "memory_id", memory_ids),
            ("memory_relations", "from_id", memory_ids),
            ("memory_relations", "to_id", memory_ids),
            ("expression_samples", "pattern_id", pattern_ids),
            ("expression_vectors", "pattern_id", pattern_ids),
        ):
            if any(row[field] not in targets for row in rows[table]):
                raise _LifecycleRefusal("recovery_reference_unresolved")
        for row in rows["memories"]:
            if any(
                row[field] is not None and row[field] not in memory_ids
                for field in ("supersedes_id", "conflicts_with_id")
            ):
                raise _LifecycleRefusal("recovery_reference_unresolved")
            # A provenance root outside the supported closed subset cannot be
            # made restorable merely by copying its JSON string.
            if row["provenance"] not in ("{}", "", None):
                raise _LifecycleRefusal("memory_provenance_closure_unresolved")

    def _write_backup(self, payload: dict[str, Any]) -> Path:
        self._backup_dir.mkdir(parents=True, exist_ok=True)
        target = self._backup_dir / f"reset_{payload['created_at']}_{payload['backup_id']}.json"
        content = _json(payload)
        envelope = {
            "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "payload": payload,
        }
        # Exclusive creation: even a UUID collision must fail, never overwrite.
        with target.open("x", encoding="utf-8") as handle:
            handle.write(_json(envelope))
            handle.flush()
            os.fsync(handle.fileno())
        archived = json.loads(target.read_text(encoding="utf-8"))
        if (
            archived != envelope
            or hashlib.sha256(_json(archived["payload"]).encode("utf-8")).hexdigest()
            != archived["sha256"]
        ):
            raise _LifecycleRefusal("backup_verification_failed")
        for data in archived["payload"]["tables"].values():
            for row in data:
                for value in row.values():
                    decode_backup_cell(value)
        return target

    async def reset_character(
        self, *, confirm: bool = False, allow_offline_maintenance: bool = False
    ) -> dict[str, Any]:
        """Wipe character data into a verified archive.

        ``allow_offline_maintenance`` is the *only* door for an automatic reset and
        is meant for one caller: the first-boot path on a database that has no
        character data at all (D19). Everything else keeps the offline gate.
        """
        if confirm is not True:
            return self._refused("confirmation_required")
        async with self._lock:
            reason = self._admission(allow_offline_maintenance=allow_offline_maintenance)
            if reason:
                return self._refused(
                    reason, status="RECOVERY_REQUIRED" if self._recovery_required else "REJECTED"
                )
            progress: dict[str, Any] = {"stage": "preflight", "backup": ""}
            receipt: dict[str, Any] = {}

            def reset(conn: Any) -> dict[str, Any]:
                payload = self._collect(conn)
                progress["stage"] = "backup"
                target = self._write_backup(payload)
                progress["backup"] = str(target)
                progress["stage"] = "delete"
                removed: dict[str, int] = {}
                for table in CHARACTER_TABLES:
                    count = conn.execute(f'DELETE FROM "{table}"').rowcount
                    if count != payload["counts"][table]:
                        raise RuntimeError("delete_count_mismatch")
                    if count:
                        removed[table] = count
                count = conn.execute(
                    "DELETE FROM settings WHERE key IN ("
                    + ",".join("?" for _ in CHARACTER_SETTINGS)
                    + ")",
                    CHARACTER_SETTINGS,
                ).rowcount
                if count != payload["counts"]["settings"]:
                    raise RuntimeError("settings_delete_count_mismatch")
                if count:
                    removed["settings"] = count
                count = conn.execute(
                    "DELETE FROM sticker_assets WHERE scope = 'character'"
                ).rowcount
                if count != payload["counts"]["sticker_assets"]:
                    raise RuntimeError("assets_delete_count_mismatch")
                if count:
                    removed["sticker_assets(character)"] = count
                receipt.update(
                    ok=True,
                    status="COMMITTED",
                    removed=removed,
                    backup=str(target),
                    backup_id=payload["backup_id"],
                    verified=True,
                    preserved=list(PRESERVED_TABLES),
                    at=int(self._clock()),
                )
                progress["stage"] = "await_commit"
                return receipt

            try:
                result = await self._transaction(reset)
                if progress["stage"] != "await_commit" or result != receipt or not receipt:
                    raise RuntimeError("transaction_receipt_unavailable")
            except asyncio.CancelledError:
                # _transaction drained the DB-owned task before releasing our lock.
                self._recovery_required = True
                self._refused(
                    "caller_cancelled",
                    status="RECOVERY_REQUIRED",
                    stage="UNKNOWN",
                    backup=progress["backup"],
                )
                raise
            except Exception as exc:  # noqa: BLE001 - honest unknown, not silent success
                if progress["stage"] in ("delete", "await_commit"):
                    self._recovery_required = True
                    return self._refused(
                        "transaction_outcome_unknown",
                        status="RECOVERY_REQUIRED",
                        stage="UNKNOWN",
                        backup=progress["backup"],
                    )
                reason = (
                    str(exc) if isinstance(exc, _LifecycleRefusal) else "backup_or_preflight_failed"
                )
                return self._refused(reason, stage=progress["stage"], backup=progress["backup"])
            self.last_result = receipt
            return receipt

    async def backup(self) -> Path | None:
        """Verified supported-scope archive, or None; never a full-database export."""
        async with self._lock:
            reason = self._admission()
            if reason:
                self._refused(reason)
                return None
            try:
                return await self._transaction(lambda conn: self._write_backup(self._collect(conn)))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - caller must honour unavailable archive
                self._refused("backup_failed")
                return None

    async def initialize_character_from_bible(self, bible: Any, sandbox: Any) -> dict[str, Any]:
        # The old helper could reseed despite an incomplete reset and stamp a new
        # version. Full world ownership/initialisation is deliberately not inferred.
        return self._refused("initialization_contract_unresolved")

    async def rebuild_character_runtime(self, sandbox: Any) -> dict[str, Any]:
        if self._recovery_required:
            return self._refused("recovery_required", status="RECOVERY_REQUIRED")
        await sandbox.start()
        return {"ok": True, "phase": str(getattr(sandbox.phase, "value", sandbox.phase))}

    async def reset_report(self) -> dict[str, Any]:
        """Read-only footprint; no counts are treated as an ownership grant."""
        footprint: dict[str, int] = {}
        preserved: dict[str, int] = {}
        if self._db is not None:
            for target, tables in ((footprint, CHARACTER_TABLES), (preserved, PRESERVED_TABLES)):
                for table in tables:
                    try:
                        row = await self._db.fetchone(f'SELECT COUNT(*) AS n FROM "{table}"')
                        if row and int(row["n"]):
                            target[table] = int(row["n"])
                    except Exception:  # noqa: BLE001 - informational only, never deletion admission
                        continue
        return {
            "character": footprint,
            "preserved": preserved,
            "reset_supported": False,
            "reason": "offline_maintenance_only",
            "recovery_required": self._recovery_required,
        }
