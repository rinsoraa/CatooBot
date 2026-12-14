"""Shared pytest fixtures for CatooBot tests."""

from __future__ import annotations

import builtins as _builtins
import hashlib as _hashlib
import io as _io
import itertools
import os as _os
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from app.config.settings import AppConfig
from app.core.bot import Bot
from app.message.event import GroupMessageEvent, PrivateMessageEvent

#: Repository root — tests must never depend on the current working directory.
REPO_ROOT = Path(__file__).resolve().parents[1]

#: The character bible used by tests: a self-contained fixture under
#: tests/fixtures (the operator's real config/character_bible.md is private
#: and never required by the suite).
BIBLE_PATH = REPO_ROOT / "tests" / "fixtures" / "public_character_bible.md"


# ---------------------------------------------------------------------------
# Live-data guard: the suite must never open the operator's real database.
# Tests once reached production data through default paths (junk files in the
# live sticker library); opening data/*.db from a test now fails loudly instead
# of silently reading or writing the live world.
# ---------------------------------------------------------------------------
_LIVE_DATA_DIR = (REPO_ROOT / "data").resolve()
_STDLIB_SQLITE_CONNECT = sqlite3.connect


def _live_db_target(database: Any) -> Path | None:
    """Best-effort live-path detection for a sqlite3.connect() argument."""
    try:
        raw = str(database)
    except Exception:  # noqa: BLE001 - the guard itself must never explode
        return None
    if raw.startswith("file:"):
        raw = raw[5:].split("?", 1)[0]
    candidates: set[Path] = set()
    for base in (Path(), REPO_ROOT):
        try:
            candidates.add((base / raw).resolve())
        except (OSError, ValueError):
            continue
    for candidate in candidates:
        if candidate == _LIVE_DATA_DIR or _LIVE_DATA_DIR in candidate.parents:
            return candidate
    return None


def is_live_db_path(database: Any) -> bool:
    """True when *database* points into the project's own data/ directory."""
    return _live_db_target(database) is not None


def _guarded_sqlite_connect(database: Any, *args: Any, **kwargs: Any) -> Any:
    target = _live_db_target(database)
    if target is not None:
        raise RuntimeError(
            f"refusing to open the live database in tests: {database!r} -> {target}; "
            "point DatabaseConfig at tmp_path instead"
        )
    return _STDLIB_SQLITE_CONNECT(database, *args, **kwargs)


# Installed at import time (before test modules are collected) so no test can
# slip past it.
sqlite3.connect = _guarded_sqlite_connect  # type: ignore[assignment]


class FakeAdapter:
    """Records API calls, returns canned responses; no network involved."""

    def __init__(self, self_id: int = 10001) -> None:
        self._self_id = self_id
        self.calls: list[tuple[str, dict[str, Any] | None, float | None]] = []
        self.responses: dict[str, Any] = {}
        self.fail_on: set[str] = set()

    @property
    def connected(self) -> bool:
        return True

    @property
    def self_id(self) -> int | None:
        return self._self_id

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def call_api(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        self.calls.append((action, params, timeout))
        if action in self.fail_on:
            raise RuntimeError(f"simulated failure for {action}")
        if action in self.responses:
            value = self.responses[action]
            if isinstance(value, Exception):
                raise value
            return value
        return {"message_id": 42}

    def sent_texts(self) -> list[str]:
        texts = []
        for _, params, _ in self.calls:
            message = (params or {}).get("message")
            if isinstance(message, list):
                joined = "".join(
                    seg.get("data", {}).get("text", "")
                    for seg in message
                    if isinstance(seg, dict) and seg.get("type") == "text"
                )
                texts.append(joined)
            elif isinstance(message, str):
                texts.append(message)
        return texts


def make_bot(tmp_path, adapter: FakeAdapter | None = None, *, sandbox: dict | None = None) -> Bot:
    """Test bot with reply delays off so tests never really wait.

    Behaviour tests that care about timing build their own components with an
    injected sleep/RNG; ``tests/test_timing.py`` covers the delay model.
    ``sandbox`` overrides the sandbox section (e.g. core-friend identities)
    without turning the persistent world on.
    """
    config = AppConfig(
        bot={"name": "TestBot", "debug": False},
        database={"url": f"sqlite:///{tmp_path / 'test.db'}"},
        logging={"log_dir": str(tmp_path / "logs")},
        behavior={"reply": {"enabled": False}},
        # Media acquisition writes real files — a test must never touch the
        # live data/stickers (that is how junk PNGs once reached production).
        media={
            "sticker_dir": str(tmp_path / "stickers"),
            "media_dir": str(tmp_path / "media"),
        },
        # v2.0: the sandbox has its own dedicated tests; generic tests run the
        # legacy wiring unchanged.
        sandbox=sandbox if sandbox is not None else {"enabled": False},
    )
    adapter = adapter or FakeAdapter()
    bot = Bot(config, adapter)
    # R-18c: the real boot path uses lifecycle_manager for first-boot/version
    # resets, whose default backup dir is the repo data/character_reset_backup
    # (private data: character snapshots). Tests must land in tmp_path instead.
    if getattr(bot, "lifecycle_manager", None) is not None:
        from app.sandbox import CharacterLifecycleManager

        bot.lifecycle_manager = CharacterLifecycleManager(
            bot.database, clock=bot._clock, backup_dir=tmp_path / "reset-backup"
        )
    # v1.2: turn runtime replies are async — keep the debounce tiny in tests.
    bot.config.conversation.debounce.direct_message_ms = 20
    bot.config.conversation.debounce.group_message_ms = 30
    return bot


async def make_ready_bot(tmp_path, adapter: FakeAdapter | None = None) -> Bot:
    """A Bot with plugins loaded but the (fake) adapter not started.

    Mirrors Bot.start wiring: message recording only — QQ has no command
    surface since v0.3.
    """
    bot = make_bot(tmp_path, adapter)
    await bot.database.connect()
    bot.event_bus.on("message", bot.core_router.on_message)
    await bot.plugins.load_all()
    return bot


# R-29：真实 QQ 每条消息的 message_id 都不同；夹具原先恒定 9/10，
# 让“同一条消息重投”与“两条不同消息”在夹具里无法区分。
_MESSAGE_IDS = itertools.count(1000)


def _next_message_id() -> int:
    return next(_MESSAGE_IDS)


def group_event(
    text: str = "/ping",
    *,
    user_id: int = 123,
    group_id: int = 456,
    self_id: int = 10001,
    at_bot: bool = False,
    role: str | None = None,
) -> GroupMessageEvent:
    segments: list[dict[str, Any]] = []
    if at_bot:
        segments.append({"type": "at", "data": {"qq": str(self_id)}})
    segments.append({"type": "text", "data": {"text": text}})
    raw = {
        "post_type": "message",
        "self_id": self_id,
        "time": 1700000000,
        "message_type": "group",
        "sub_type": "normal",
        "message_id": _next_message_id(),
        "user_id": user_id,
        "group_id": group_id,
        "message": segments,
        "raw_message": text,
        "sender": {"user_id": user_id, "nickname": "Alice", "role": role},
    }
    return GroupMessageEvent.model_validate(raw)


def private_event(
    text: str = "/ping",
    *,
    user_id: int = 123,
    self_id: int = 10001,
) -> PrivateMessageEvent:
    raw = {
        "post_type": "message",
        "self_id": self_id,
        "time": 1700000000,
        "message_type": "private",
        "sub_type": "friend",
        "message_id": _next_message_id(),
        "user_id": user_id,
        "message": [{"type": "text", "data": {"text": text}}],
        "raw_message": text,
        "sender": {"user_id": user_id, "nickname": "Alice"},
    }
    return PrivateMessageEvent.model_validate(raw)


@pytest.fixture
def fake_adapter() -> FakeAdapter:
    return FakeAdapter()


@pytest.fixture
async def ready_bot(tmp_path, fake_adapter) -> Bot:
    bot = await make_ready_bot(tmp_path, fake_adapter)
    yield bot
    await bot.shutdown()


@pytest.fixture
def group_message_event() -> GroupMessageEvent:
    return group_event()


@pytest.fixture
def private_message_event() -> PrivateMessageEvent:
    return private_event()


@pytest.fixture(scope="session", autouse=True)
def _real_env_untouched() -> Iterator[None]:
    """整套测试不得改动操作者的真实 ``.env``（W6 隔离护栏）。

    历史事故：一个测试把 ``CATOOBOT_ONEBOT_ACCESS_TOKEN`` 写进真实 .env，
    使 OneBot WS 服务器开始强制校验 Token，NapCat 全部连接 401。
    """
    from app.config.settings import PROJECT_ROOT

    env_file = PROJECT_ROOT / ".env"
    before = env_file.read_bytes() if env_file.exists() else None
    yield
    after = env_file.read_bytes() if env_file.exists() else None
    assert before == after, (
        "测试改动了真实 .env：请让测试显式传入临时路径"
        "（monkeypatch app.config.env_store.env_path 或 "
        "app.web.services.config_admin.env_path）"
    )


# ---------------------------------------------------------------------------
# Timing headroom for the real-node / real-HTTP integration harness.
#
# Those tests start a real Node runtime, a flying-squid test server, HMAC servers
# and aiohttp proxies, and a small shared CI runner needs noticeably longer to
# reach READY than a development machine.
#
# There is deliberately NO global patch here: an earlier version replaced
# asyncio.wait_for process-wide when CATOOBOT_HARNESS_TIMEOUT_SCALE > 1. That also
# stretched *production* deadlines (runtime-client budgets, the STOP budget, the
# bounded-shutdown budget) because the product code itself calls asyncio.wait_for,
# so assertions such as "shutdown must be bounded when runtime is gone" observed a
# different deadline than the one under test. The scale now applies only to
# explicit fixture-readiness helpers:
#
#   tests/test_vnx_p0_gate_a_real_http.py::_harness_timeout / _wait
#
# and every production deadline stays a real, unscaled value.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Repo ``data/`` write gate (R-18c).
#
# Why: the private tree's ``data/`` directory holds real memories, real backups
# and character snapshots. Several tests once wrote into it through a default
# ``backup_dir`` (``app/sandbox/lifecycle.py``), so months of "test residue"
# accumulated next to production data. A test that needs a directory must take
# ``tmp_path`` (or pass an explicit path).
#
# Two guards, deliberately different in cost:
#   * a cheap open()-hook that attributes *which test* opened a file for writing
#     under ``data/`` (JSON/backup writers go through Python I/O);
#   * an authoritative before/after snapshot (file list + size + sha256 digest)
#     of the whole directory, which also catches writes that bypass Python I/O
#     (SQLite and friends).
#
# ``CATOOBOT_DATA_WRITE_GATE=record`` collects offenders without failing — used
# only to discover them; the default mode fails the session.
# ---------------------------------------------------------------------------


_REPO_DATA = (REPO_ROOT / "data").resolve()
_DATA_WRITE_MODE = tuple("wax+")
_DATA_GATE_MODE = _os.environ.get("CATOOBOT_DATA_WRITE_GATE", "enforce")
_data_open_writes: list[dict[str, str]] = []
_data_current_test = {"id": ""}


def _repo_data_path(target: object) -> str:
    """The resolved posix path when *target* lands under the repo ``data/``."""
    try:
        raw = _os.fspath(target)  # type: ignore[arg-type]
    except TypeError:
        return ""
    if isinstance(raw, bytes):
        return ""
    try:
        path = Path(raw)
        resolved = (path if path.is_absolute() else Path(_os.getcwd()) / path).resolve()
    except (OSError, ValueError):
        return ""
    if resolved == _REPO_DATA or _REPO_DATA in resolved.parents:
        return resolved.as_posix()
    return ""


def _note_data_write(target: object) -> None:
    where = _repo_data_path(target)
    if not where:
        return
    entry = {"path": where, "test": _data_current_test["id"] or "<import/collection>"}
    if entry not in _data_open_writes:
        _data_open_writes.append(entry)


def _is_write_mode(mode: object) -> bool:
    if not isinstance(mode, str):
        return False
    return any(flag in mode for flag in _DATA_WRITE_MODE)


_REAL_OPEN = _builtins.open
_REAL_IO_OPEN = _io.open


def _guarded_open(file, mode="r", *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
    if _is_write_mode(mode):
        _note_data_write(file)
    return _REAL_OPEN(file, mode, *args, **kwargs)


def _guarded_io_open(file, mode="r", *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
    if _is_write_mode(mode):
        _note_data_write(file)
    return _REAL_IO_OPEN(file, mode, *args, **kwargs)


_OS_WRITE_FLAGS = _os.O_WRONLY | _os.O_RDWR | _os.O_CREAT | _os.O_APPEND | _os.O_TRUNC
_REAL_OS_OPEN = _os.open


def _guarded_os_open(path, flags, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
    if flags & _OS_WRITE_FLAGS:
        _note_data_write(path)
    return _REAL_OS_OPEN(path, flags, *args, **kwargs)


_builtins.open = _guarded_open  # type: ignore[assignment]
_io.open = _guarded_io_open  # type: ignore[assignment]
_os.open = _guarded_os_open  # type: ignore[assignment]


def repo_data_snapshot() -> dict[str, object]:
    """File list + sizes + digest of the repo ``data/`` tree (missing = empty)."""
    entries: list[tuple[str, int, str]] = []
    if _REPO_DATA.is_dir():
        for path in _REPO_DATA.rglob("*"):
            if not path.is_file():
                continue
            data = path.read_bytes()
            entries.append(
                (
                    path.relative_to(_REPO_DATA).as_posix(),
                    len(data),
                    _hashlib.sha256(data).hexdigest(),
                )
            )
    entries.sort()
    digest = _hashlib.sha256(
        "".join(f"{name}\t{size}\t{digest}\n" for name, size, digest in entries).encode("utf-8")
    ).hexdigest()
    return {
        "files": len(entries),
        "bytes": sum(size for _name, size, _digest in entries),
        "sha256": digest,
        "entries": {name: (size, digest) for name, size, digest in entries},
    }


@pytest.fixture(autouse=True)
def _repo_data_test_attribution(request) -> Iterator[None]:
    """Cheap per-test label used by the open-hook above."""
    previous = _data_current_test["id"]
    _data_current_test["id"] = request.node.nodeid
    try:
        yield
    finally:
        _data_current_test["id"] = previous


@pytest.fixture(scope="session", autouse=True)
def _repo_data_untouched() -> Iterator[dict[str, object]]:
    """The gate: the repo ``data/`` tree must look exactly the same after the run."""
    before = repo_data_snapshot()
    yield before
    after = repo_data_snapshot()
    opens = list(_data_open_writes)
    if _DATA_GATE_MODE == "record":
        report = REPO_ROOT / "r18c-data-write-report.json"
        import json as _json

        report.write_text(
            _json.dumps(
                {
                    "mode": "record",
                    "open_writes": opens,
                    "files_before": before["files"],
                    "files_after": after["files"],
                    "bytes_before": before["bytes"],
                    "bytes_after": after["bytes"],
                    "digest_before": before["sha256"],
                    "digest_after": after["sha256"],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return
    added = sorted(set(after["entries"]) - set(before["entries"]))  # type: ignore[arg-type]
    removed = sorted(set(before["entries"]) - set(after["entries"]))  # type: ignore[arg-type]
    changed = sorted(
        name
        for name in set(before["entries"]) & set(after["entries"])  # type: ignore[arg-type]
        if before["entries"][name] != after["entries"][name]  # type: ignore[index]
    )
    assert not opens, "测试往仓库 data/ 目录写文件了；请改用 tmp_path 或显式目录：\n" + "\n".join(
        f"  {item['test']} -> {item['path']}" for item in opens[:20]
    )
    assert not (added or removed or changed), (
        "测试改动了仓库 data/ 目录（清单/大小/哈希必须与跑前一致）：\n"
        + "\n".join(
            [f"  新增 {name}" for name in added[:20]]
            + [f"  删除 {name}" for name in removed[:20]]
            + [f"  变化 {name}" for name in changed[:20]]
        )
    )
