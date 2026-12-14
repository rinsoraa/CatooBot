"""Version 1 prepare-only migration. It never replaces the source or activates a clone."""

from __future__ import annotations

import json
import sqlite3
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import mkdtemp

from app.config.settings import AppConfig, _resolve_models, _validate_model_refs
from app.database.database import _MIGRATIONS, Database

MANIFEST_VERSION = 1
_PRESERVE = (
    "settings",
    "memories",
    "memory_relations",
    "memory_embeddings",
    "embedding_cache",
    "personas",
    "character_bible",
    "character_states",
    "sandbox_state",
    "sandbox_snapshots",
    "sandbox_experiences",
    "desktop_operations",
    "capability_actions",
    "desktop_chat",
    "conversations",
    "expression_patterns",
    "expression_samples",
    "expression_vectors",
    "sticker_library",
    "sticker_usage",
)


class MigrationRejected(Exception):
    pass


def preview_config(legacy: dict) -> dict:
    """Validate copied values locally without reading environment or credential files."""
    try:
        translated = _resolve_models(deepcopy(legacy))
        config = AppConfig.model_validate(translated)
        _validate_model_refs(config)
    except (ValueError, TypeError, AttributeError):
        raise MigrationRejected("legacy_config_invalid") from None
    if config.minecraft.enabled:
        raise MigrationRejected("minecraft_stage0_required")
    if config.conversation.d2.enabled or config.conversation.d2.role_context_enabled:
        raise MigrationRejected("staged_d2_flags_must_be_off")
    return {
        "manifest_version": MANIFEST_VERSION,
        "d2_default_off": True,
        "minecraft_frozen": True,
        "embedding": "separate_namespace_required",
    }


def _versions(conn) -> list[int]:
    rows = conn.execute("SELECT version FROM schema_migrations ORDER BY version")
    return [row[0] for row in rows]


def _inventory(conn) -> dict:
    names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {
        name: tuple(row[1] for row in conn.execute(f'PRAGMA table_info("{name}")'))
        for name in _PRESERVE
        if name in names
    }


def _projection(conn, columns_by_table: dict) -> dict:
    evidence = {}
    for name, columns in columns_by_table.items():
        fields = ",".join('"' + col.replace('"', '""') + '"' for col in columns)
        digest = sha256()
        count = 0
        for row in conn.execute(f'SELECT {fields} FROM "{name}" ORDER BY {fields}'):
            values = [
                {"bytes_sha256": sha256(item).hexdigest()} if isinstance(item, bytes) else item
                for item in row
            ]
            digest.update(
                json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
            )
            count += 1
        evidence[name] = {"rows": count, "sha256": digest.hexdigest()}
    return evidence


def prepare_clone(source: Path, scratch: Path, legacy_config: dict) -> dict:
    """Run a stopped-source rehearsal in a new private scratch directory."""
    preview = preview_config(legacy_config)
    allowed = Path(__file__).resolve().parents[2]
    # This entry point is for the candidate rehearsal, not an admin production command.
    if (
        not source.resolve().is_relative_to(allowed)
        or not scratch.resolve().is_relative_to(allowed)
        or not source.is_file()
        or not scratch.is_dir()
    ):
        raise MigrationRejected("isolated_paths_required")
    directory = Path(mkdtemp(prefix="migration-v1-", dir=scratch))
    staged = directory / "staged.sqlite"
    before = after = None
    try:
        before = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
        after = sqlite3.connect(staged)
        before.backup(after)
        versions = _versions(after)
        known = [row[0] for row in _MIGRATIONS]
        if not versions or versions != known[: len(versions)]:
            raise MigrationRejected("unsupported_source_schema")
        inventory = _inventory(after)
        proof = _projection(after, inventory)
        Database._migrate(after)
        if _projection(after, inventory) != proof:
            raise MigrationRejected("preserved_projection_changed")
        if after.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise MigrationRejected("sqlite_integrity_failed")
        if after.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise MigrationRejected("sqlite_foreign_keys_failed")
    except sqlite3.Error:
        raise MigrationRejected("staged_sqlite_failed") from None
    finally:
        if before is not None:
            before.close()
        if after is not None:
            after.close()
    record = {
        **preview,
        "source_versions": versions,
        "target_versions": known,
        "tables": proof,
        "activation": "quarantined_pending_authority_and_owner",
    }
    (directory / "prepared-v1.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    return {**record, "staged": staged}
