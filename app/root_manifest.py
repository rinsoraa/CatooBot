"""Stable hashes for the closed set of root-level startup inputs."""

import hashlib
from pathlib import Path

ROOT_RECIPE = "SHA-256 over ordered ROOT_ENTRIES relative paths and content SHA-256 values"
ROOT_ENTRIES = (
    "run.py",
    "pyproject.toml",
    "uv.lock",
    "Dockerfile",
    "docker-compose.yml",
    ".env.example",
    "config/config.example.yaml",
    "webui/index.html",
    "webui/package.json",
    "webui/package-lock.json",
    "webui/vite.config.ts",
    "webui/tsconfig.json",
    "scripts/backup_db.py",
    "scripts/migrate_db.py",
    "scripts/start_bot_visible.ps1",
    "scripts/stop_catoobot.ps1",
)


def root_manifest(root: Path) -> tuple[str, int, dict[str, str]]:
    entries = {
        name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in ROOT_ENTRIES
    }
    encoded = "".join(f"{name} {digest}\n" for name, digest in entries.items()).encode()
    return hashlib.sha256(encoded).hexdigest(), len(entries), entries


def verify_root_entries(root: Path, expected: dict[str, str]) -> list[dict[str, str]]:
    problems = []
    for name in ROOT_ENTRIES:
        known = expected.get(name)
        if known is None:
            problems.append({"path": name, "problem": "unrecorded"})
            continue
        try:
            digest = hashlib.sha256((root / name).read_bytes()).hexdigest()
        except FileNotFoundError:
            problems.append({"path": name, "problem": "missing"})
            continue
        if digest != known:
            problems.append(
                {"path": name, "problem": "changed", "expected": known, "actual": digest}
            )
    return problems
