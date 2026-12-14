"""TXT01..08: opt-in Gateway passive text profile; all identities synthetic.
No Bot services/real adapters/providers. Reviewed isolation runner only.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config.settings import AppConfig
from app.integrations.onebot.baseline import TextBaselinePolicy, validate_text_baseline_config
from app.integrations.onebot.gateway import OneBotGateway
from app.integrations.onebot.transport import ServerTransport
from app.message.message import Message
from tests.test_onebot_gateway import proposal
from tests.test_shared_qq_context import environment

DISABLED = (
    "media.enabled",
    "media.background_vision_enabled",
    "media.auto_collect",
    "media.expression_enabled",
    "media.indexer_enabled",
    "tools.enabled",
    "agent.enabled",
    "behavior.initiative.enabled",
    "behavior.initiative.core_friend.enabled",
    "behavior.group.participation_enabled",
    "runtime.enabled",
    "minecraft.enabled",
    "agent_plans.enabled",
    "skills.enabled",
    "world.activity.enabled",
    "world.initiative.enabled",
    "world.proposals.enabled",
    "expression.enabled",
    "logging.watchdog_enabled",
    "logging.watch_config_enabled",
    "web.enabled",
    "memory.consolidation.enabled",
    "memory.extraction.enabled",
    "memory.semantic.enabled",
)


def profile_data(tmp_path):
    data = {}
    for dotted in DISABLED:
        node = data
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = False
    data["onebot"] = {
        "enabled": True,
        "gateway_enabled": True,
        "self_ids": ["10000"],
        "text_baseline": {"enabled": True, "audience_user_id": "20001"},
    }
    data["sandbox"] = {"enabled": True, "bible_path": "tests/fixtures/public_character_bible.md"}
    data["database"] = {"url": f"sqlite:///{tmp_path / 'synthetic.db'}"}
    data["logging"].update(log_dir=str(tmp_path / "logs"))
    data["media"].update(
        sticker_dir=str(tmp_path / "stickers"),
        media_dir=str(tmp_path / "media"),
        background_vision_max_per_hour=0,
        max_stickers_per_turn=0,
    )
    return data


def event(**changes):
    values = dict(
        post_type="message",
        message_type="private",
        user_id="20001",
        self_id="10000",
        message_id=9001,
        group_id=None,
        raw_message="SYNTHETIC_TEXT",
        message=Message.text_message("SYNTHETIC_TEXT"),
        raw_event={},
        time=1700000000,
        sender=SimpleNamespace(nickname="SYNTHETIC"),
    )
    values.update(changes)
    # A typed event is admitted only with its raw payload (that is how the sender
    # is verified), so the fixture must mirror the final typed identity instead of
    # handing over an empty raw_event the policy correctly refuses.
    values["raw_event"] = {
        "post_type": values["post_type"],
        "message_type": values["message_type"],
        "user_id": values["user_id"],
        "self_id": values["self_id"],
        "group_id": values["group_id"],
        "message_id": values["message_id"],
        "raw_message": values["raw_message"],
        "time": values["time"],
        "message": [{"type": "text", "data": {"text": "SYNTHETIC_TEXT"}}],
    }
    return SimpleNamespace(**values)


class Server:
    connected = True
    self_id = 10000

    def __init__(self):
        self.calls = []
        self.handler = None

    def set_event_handler(self, handler):
        self.handler = handler

    def set_lifecycle_handler(self, handler):
        self.lifecycle = handler

    async def call_api(self, action, params=None, timeout=None):
        self.calls.append({"action": action, "params": params})
        return {"message_id": 90000 + len(self.calls)}


@pytest.mark.parametrize(
    "case",
    [
        "stranger",
        "group",
        "self",
        "wrong-self",
        "notice",
        "meta",
        "request",
        "bad-bool-id",
        "leading-zero-id",
    ],
)
async def test_txt02_non_target_and_fallback_have_zero_calls(tmp_path, case):
    gateway = AsyncMock()
    fallback = AsyncMock()
    server = Server()
    transport = ServerTransport(
        server, fallback=fallback, baseline=TextBaselinePolicy("20001", "10000")
    )
    await transport.start(gateway)
    variants = {
        "stranger": {"user_id": "20002"},
        "group": {"message_type": "group", "group_id": "30001"},
        "self": {"user_id": "10000"},
        "wrong-self": {"self_id": "10001"},
        "notice": {"post_type": "notice", "notice_type": "notify", "sub_type": "poke"},
        "meta": {"post_type": "meta_event"},
        "request": {"post_type": "request"},
        "bad-bool-id": {"user_id": True},
        "leading-zero-id": {"user_id": "020001"},
    }
    await server.handler(event(**variants[case]))
    assert gateway.await_count == fallback.await_count == 0
    assert server.calls == []
    await server.handler(event())
    assert gateway.await_count == 1
    assert fallback.await_count == 0


@pytest.mark.parametrize(
    "segment",
    [
        "image",
        "video",
        "mface",
        "face",
        "file",
        "json",
        "xml",
        "unknown",
        "CQ",
        "escaped-CQ",
        "empty",
    ],
)
async def test_txt03_mixed_media_rejected_before_any_consumer(tmp_path, segment):
    gateway = AsyncMock()
    fallback = AsyncMock()
    server = Server()
    transport = ServerTransport(
        server, fallback=fallback, baseline=TextBaselinePolicy("20001", "10000")
    )
    await transport.start(gateway)
    if segment in ("CQ", "escaped-CQ", "empty"):
        text = {
            "CQ": "[CQ:image,file=synthetic]",
            "escaped-CQ": "&#91;CQ:image,file=synthetic&#93;",
            "empty": "   ",
        }[segment]
        message = Message.text_message(text)
    else:
        message = SimpleNamespace(
            to_onebot=lambda: [
                {"type": "text", "data": {"text": "SYNTHETIC"}},
                {"type": segment, "data": {"url": "https://synthetic.invalid/no-fetch"}},
            ]
        )
    await server.handler(event(message=message))
    assert gateway.await_count == fallback.await_count == 0
    assert server.calls == []


@pytest.mark.parametrize("case", ["stranger", "group", "self", "media", "CQ", "empty", "bool-id"])
async def test_txt01_outbound_is_target_text_only(tmp_path, case):
    server = Server()
    transport = ServerTransport(server, baseline=TextBaselinePolicy("20001", "10000"))
    payload = {
        "message_type": "private",
        "user_id": "20001",
        "message": Message.text_message("SYNTHETIC_REPLY").to_onebot(),
    }
    invalid = copy.deepcopy(payload)
    if case == "stranger":
        invalid["user_id"] = "20002"
    if case == "group":
        invalid.update(message_type="group", group_id="30001")
    if case == "self":
        invalid["user_id"] = "10000"
    if case == "bool-id":
        invalid["user_id"] = True
    if case == "media":
        invalid["message"].append({"type": "image", "data": {"file": "synthetic.png"}})
    if case == "CQ":
        invalid["message"] = Message.text_message("[CQ:face,id=1]").to_onebot()
    if case == "empty":
        invalid["message"] = []
    with pytest.raises(PermissionError):
        await transport.send(invalid)
    assert server.calls == []
    assert int(await transport.send(payload)) not in (0, -1)
    assert len(server.calls) == 1
    assert server.calls[0]["params"]["user_id"] == 20001


@pytest.mark.parametrize("path", DISABLED)
def test_txt07_unsafe_profile_flags_fail_before_start(tmp_path, path):
    data = profile_data(tmp_path)
    config = AppConfig.model_validate(data)
    assert validate_text_baseline_config(config) is not None
    node = data
    parts = path.split(".")
    for part in parts[:-1]:
        node = node[part]
    node[parts[-1]] = True
    with pytest.raises(ValueError):
        AppConfig.model_validate(data)


@pytest.mark.parametrize("audience", ["empty", "020001", "10000", "abc"])
def test_txt07_missing_or_ambiguous_identity_rejected(tmp_path, audience):
    data = profile_data(tmp_path)
    data["onebot"]["text_baseline"]["audience_user_id"] = "" if audience == "empty" else audience
    with pytest.raises(ValueError):
        AppConfig.model_validate(data)


async def test_txt09_normal_boot_initializes_a_first_install_and_stays_local(tmp_path, caplog):
    """TXT09 按 V35-03 D19/D21 契约改写（原断言是 V35-01 之前的旧口径）。

    现在的事实：空库 + 合成 bible 的正常启动**会**初始化一个首装世界（有日志、有
    快照、只对空库）；同一份代码对**非空库**的版本变化仍然拒绝启动且不清库，由
    `test_v35_03_boot_integrity` 的
    `test_stale_bible_on_populated_database_refuses_instead_of_wiping` 钉住。
    """
    import logging

    from tests.conftest import make_bot

    bot = make_bot(
        tmp_path,
        sandbox={"enabled": True, "bible_path": "tests/fixtures/public_character_bible.md"},
    )
    try:
        with caplog.at_level(logging.INFO):
            await bot.start()
        evidence = {
            "web": bot.web is not None,
            "bible_version": await bot.database.fetchone(
                "SELECT value FROM sandbox_state WHERE key='bible_version'"
            ),
            "phase": await bot.database.fetchone(
                "SELECT value FROM sandbox_state WHERE key='phase'"
            ),
            "lifecycle_offline": getattr(bot.lifecycle_manager, "_offline_maintenance", None),
            "gateway": bot.onebot_gateway is not None,
        }
        (tmp_path / "txt09-first-install.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        # 首装初始化必须**说出来**，不能静默 seed
        assert any(
            "initializing a new world on an empty database" in (r.getMessage() or "")
            for r in caplog.records
        )
        assert evidence["bible_version"] is not None
        assert str(evidence["bible_version"]["value"]).startswith("bible-")
        assert str(evidence["phase"]["value"]) == "running"
        # 首装不向外连、也不留常开的离线维护门
        assert evidence["web"] is False
        assert evidence["gateway"] is False
        assert evidence["lifecycle_offline"] is False
        # 首装必须真的建出世界对象，不只是写了个版本号
        objects = await bot.database.fetchone("SELECT COUNT(*) AS n FROM sandbox_objects")
        assert int(objects["n"]) > 0
    finally:
        await bot.shutdown()


async def test_txt10_profile_refuses_uninitialized_world_without_faking_it(tmp_path):
    """Admission check 2b: the passive profile must reject a fresh TEMP world.

    普通 Boot 会在**空库**上做首装（V35-03 D19/D21，`bot.py:563-618`），但被动
    profile 入口不会初始化世界；所以这里必须 fail closed，而不是自己写
    `bible_version` 冒充"已初始化"（那正是 Owner 禁止的伪造）。
    """
    data = profile_data(tmp_path)
    config = AppConfig.model_validate(data)
    server = Server()
    transport = ServerTransport(server, baseline=TextBaselinePolicy("20001", "10000"))
    from tests.ai_mocks import MockAIProvider
    from tests.conftest import make_bot
    from tests.test_chat_integration import attach_ai

    # The chat fixture disables the sandbox, but this gate needs a *real* sandbox
    # object with a *fresh* world, so build the bot with the sandbox section on.
    bot = make_bot(
        tmp_path,
        sandbox={"enabled": True, "bible_path": "tests/fixtures/public_character_bible.md"},
    )
    attach_ai(bot, MockAIProvider(), ["A"])
    await bot.database.connect()
    bot.event_bus.on("message", bot.core_router.on_message)
    await bot.plugins.load_all()
    if bot.continuity is not None:
        await bot.continuity.start()
    sandbox = bot.sandbox
    assert sandbox is not None, "sandbox must exist for the uninitialized-world gate"
    from app.sandbox import BibleCompiler, CharacterLifecycleManager

    sandbox.bible = BibleCompiler(
        Path(__file__).resolve().parent / "fixtures" / "public_character_bible.md"
    ).compile()
    # R-18c：显式备份目录，默认值会写仓库 data/character_reset_backup
    bot.lifecycle_manager = CharacterLifecycleManager(
        bot.database, backup_dir=tmp_path / "reset-backup"
    )
    bot.onebot_gateway = OneBotGateway(
        sandbox,
        transport=transport,
        config=config.onebot,
        clock=bot._clock,
        context_service=bot.qq_context,
        baseline=TextBaselinePolicy("20001", "10000"),
    )
    bot._text_baseline = TextBaselinePolicy("20001", "10000")
    error = None
    try:
        await bot.start()
    except RuntimeError as exc:
        error = str(exc)
    evidence = {
        "error": error,
        "adapter_starts": getattr(bot.adapter, "starts", None),
        "gateway_state": str(getattr(bot.onebot_gateway.state, "value", "")),
        "web": bot.web is not None,
        "bible_version": await bot.database.fetchone(
            "SELECT value FROM sandbox_state WHERE key='bible_version'"
        ),
        "offline_flag": getattr(bot.lifecycle_manager, "_offline_maintenance", None),
    }
    (tmp_path / "txt10-profile-refusal.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    assert error is not None, "profile must fail closed on an uninitialized world"
    assert evidence["bible_version"] is None, "profile must never stamp a version"
    assert evidence["offline_flag"] is False
    assert evidence["web"] is False
    await bot.shutdown()


CASES = {
    "no-sandbox": "sandbox subsystem",
    "no-bible-version": "compiled synthetic bible",
    "no-stored": "uninitialized or changed world",
    "stored-mismatch": "uninitialized or changed world",
    "no-snapshot": "existing synthetic snapshot",
    "snapshot-mismatch": "snapshot/book version mismatch",
    "restore-false": "read-only snapshot restore failed",
    "activity": "activity in progress",
    "goal-active": "active or blocked goal",
    "goal-blocked": "active or blocked goal",
    "goal-unknown": "unknown goal status",
    "goal-executed": "already executed",
    "goal-late": "outside the seed window",
    "goal-ancient": "outside the seed window",
    "commitment-open": "open commitments",
    "commitment-unknown": "unknown commitment status",
    "unfinished-action": "unfinished action",
    "unfinished-task": "unfinished task",
    "task-unknown": "unknown task state",
    "phase": "non-idle world phase",
    "queue-unreadable": "unreadable external queue",
    "pending-events": "pending external events",
}


def _pending_goal(**overrides):
    row = {
        "goal_id": "goal_synthetic",
        "status": "pending",
        "source": "project_milestone",
        "created_at": 1000.0,
        "progress": 0.0,
        "current_step": {},
        "retry_count": 0,
        "last_attempt_at": 0.0,
        "next_eligible_at": 0.0,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("case", list(CASES))
async def test_txt12_readonly_restore_rejects_each_unsafe_state(tmp_path, case):
    """Each fail-closed condition is reached for the *specific* documented reason."""
    from app.core.bot import Bot

    class Store:
        def __init__(self):
            self.state_set_calls = []
            self.values = {
                "bible_version": "SYNTHETIC-V1",
                "phase": "running",
                "external_queue_state": None,
            }
            self.snapshot = SimpleNamespace(bible_version="SYNTHETIC-V1", created_at=1000.5)
            self.goals = []
            self.commitments = []

        async def state_get(self, key):
            return self.values.get(key)

        async def state_set(self, key, value):
            self.state_set_calls.append((key, value))

        async def latest_snapshot(self):
            return None if case == "no-snapshot" else self.snapshot

        async def list_goals(self, character_id=""):
            return self.goals

        async def list_commitments(self, character_id=""):
            return self.commitments

    class Database:
        async def fetchone(self, sql, params=()):
            if "sandbox_actions" in sql:
                return {"n": 1 if case == "unfinished-action" else 0}
            return {"n": 0}

        async def fetchall(self, sql, params=()):
            if "agent_task_runs" in sql:
                if case == "unfinished-task":
                    return [{"state": "RUNNING"}]
                if case == "task-unknown":
                    return [{"state": "NOT_A_TASK_STATE"}]
            return []

    store = Store()
    if case == "no-stored":
        store.values["bible_version"] = None
    if case == "stored-mismatch":
        store.values["bible_version"] = "OTHER-V1"
    if case == "snapshot-mismatch":
        store.snapshot = SimpleNamespace(bible_version="OTHER-V1", created_at=1000.5)
    if case == "goal-active":
        store.goals = [_pending_goal(status="active")]
    if case == "goal-blocked":
        store.goals = [_pending_goal(status="blocked")]
    if case == "goal-unknown":
        store.goals = [_pending_goal(status="NOT_A_GOAL_STATUS")]
    if case == "goal-executed":
        store.goals = [_pending_goal(progress=0.5)]
    if case == "goal-late":
        store.goals = [_pending_goal(created_at=1006.0)]
    if case == "goal-ancient":
        store.goals = [_pending_goal(created_at=900.0)]
    if case == "commitment-open":
        store.commitments = [{"status": "in_progress"}]
    if case == "commitment-unknown":
        store.commitments = [{"status": "NOT_A_COMMITMENT_STATUS"}]
    if case == "phase":
        store.values["phase"] = "initializing"
    if case == "queue-unreadable":
        store.values["external_queue_state"] = "{not json"
    if case == "pending-events":
        store.values["external_queue_state"] = json.dumps({"pending": [{"id": "x"}]})
    sandbox = SimpleNamespace(
        store=store,
        bible=SimpleNamespace(version="" if case == "no-bible-version" else "SYNTHETIC-V1"),
        _restore=(lambda: asyncio.sleep(0, result=(case != "restore-false"))),
        current_action=None,
        character_id="synthetic",
    )
    if case == "activity":
        sandbox.current_action = SimpleNamespace(definition_id="idle")
    fake = SimpleNamespace(sandbox=None if case == "no-sandbox" else sandbox, database=Database())
    error = None
    try:
        await Bot._restore_baseline_world_readonly(fake)
    except RuntimeError as exc:
        error = str(exc)
    evidence = {
        "case": case,
        "error": error,
        "expected_reason": CASES[case],
        "state_writes": store.state_set_calls,
    }
    (tmp_path / ("txt12-" + case + ".json")).write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    assert error is not None, f"{case} must be refused"
    assert CASES[case] in error, f"{case}: expected reason {CASES[case]!r}, got {error!r}"
    assert store.state_set_calls == [], "read-only proof must never write a version"


async def test_txt11_profile_lane_never_wakes_world_and_dropped_turn_is_silent(tmp_path):
    from app.integrations.onebot.gateway import _LaneItem
    from app.integrations.onebot.normalize import normalize_message_event
    from tests.fake_onebot import qq_message

    bot, sandbox, old, transport_fixture, provider = await environment(
        tmp_path, [proposal(text="SYNTHETIC_MUST_NOT_SEND")]
    )
    await old.stop()
    server = Server()
    baseline = TextBaselinePolicy("20001", "10000")
    transport = ServerTransport(server, baseline=baseline)
    config = AppConfig.model_validate(profile_data(tmp_path))
    sandbox.submit_external = AsyncMock(side_effect=AssertionError("no world ingest"))
    sandbox.wakeup = AsyncMock(side_effect=AssertionError("no world wake"))
    gateway = OneBotGateway(
        sandbox,
        transport=transport,
        config=config.onebot,
        clock=sandbox._clock,
        context_service=bot.qq_context,
        baseline=baseline,
    )
    try:
        await gateway.start()
        # A real normalized event needs a raw protocol dict, not the typed stub,
        # and the local name must not shadow the module-level ``event()`` factory.
        normalized = normalize_message_event(
            qq_message(user_id="20001", text="SYNTHETIC_TEXT"),
            ingest_time=float(sandbox._clock()),
        )
        assert normalized is not None, "the fixture must normalize into a real event"
        # Lane accounting (processed/degraded) is incremented by the lane worker,
        # so the item must go through the same lane the entry point uses; a direct
        # _handle_lane_item call would bypass it and prove nothing about §3.
        lane = gateway._lane_for(normalized.lane_id)
        lane.submit(_LaneItem(event=normalized, respond=False))
        await gateway.drain(timeout=2)
        evidence = {
            "sends": server.calls,
            "provider": provider.requests,
            "submit": sandbox.submit_external.await_count,
            "wake": sandbox.wakeup.await_count,
            "lane_processed": {k: lane.processed for k, lane in gateway._lanes.items()},
            "lane_degraded": {k: lane.degraded for k, lane in gateway._lanes.items()},
        }
        (tmp_path / "txt11-profile-lane.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        assert server.calls == [] and provider.requests == []
        assert sandbox.submit_external.await_count == 0 and sandbox.wakeup.await_count == 0
        assert evidence["lane_processed"] == {"private:20001": 1}, (
            "event accepted but reply traded away"
        )
        assert evidence["lane_degraded"] == {"private:20001": 1}
    finally:
        await gateway.stop()
        await bot.shutdown()


async def test_txt13_profile_shutdown_and_start_never_touch_world_or_task_entry(tmp_path):
    from app.core.bot import Bot

    calls = []

    class Recorder:
        def __init__(self, name):
            self.name = name

        async def stop(self):
            calls.append(self.name)

        async def shutdown(self):
            calls.append(self.name)

        async def close(self):
            calls.append(self.name)

    class Sandbox:
        async def shutdown(self):
            calls.append("sandbox.shutdown")

        async def start(self):
            calls.append("sandbox.start")

        async def reinitialize(self):
            calls.append("sandbox.reinitialize")

    fake = SimpleNamespace(
        _text_baseline=TextBaselinePolicy("20001", "10000"),
        onebot_gateway=Recorder("gateway"),
        adapter=Recorder("adapter"),
        conversation=Recorder("conversation"),
        ai=Recorder("ai"),
        database=Recorder("database"),
        sandbox=Sandbox(),
        tasks=None,
        task_entry=None,
        scheduler=Recorder("scheduler"),
        plugins=Recorder("plugins"),
        web=None,
        log=SimpleNamespace(
            info=lambda *a, **k: None, exception=lambda *a, **k: None, warning=lambda *a, **k: None
        ),
    )
    await Bot._shutdown_text_baseline(fake)
    (tmp_path / "txt13-shutdown.json").write_text(json.dumps(calls), encoding="utf-8")
    assert calls == ["gateway", "adapter", "conversation", "ai", "database"]
    assert "sandbox.shutdown" not in calls and "scheduler" not in calls and "plugins" not in calls
    assert fake.tasks is None and fake.task_entry is None


@pytest.mark.parametrize("case", ["raw-stranger", "normalized-no-provenance", "default-mode-legit"])
async def test_txt15_direct_gateway_entry_cannot_bypass_transport_whitelist(tmp_path, case):
    """Chief ruling: the direct gateway entry needs the same admission rules.

    - raw stranger payload → denied before dedupe/lane/Provider
    - already-normalized event without verifiable raw provenance → denied
    - baseline disabled → the legacy behaviour is unchanged (legit message queued)
    """
    from app.integrations.onebot.normalize import normalize_message_event
    from tests.fake_onebot import qq_message

    bot, sandbox, old, _fake, provider = await environment(
        tmp_path, [proposal(text="MUST_NOT_RUN")]
    )
    await old.stop()
    server = Server()
    baseline = None if case == "default-mode-legit" else TextBaselinePolicy("20001", "10000")
    transport = ServerTransport(server, baseline=baseline)
    config = AppConfig.model_validate(profile_data(tmp_path))
    sandbox.submit_external = AsyncMock(side_effect=AssertionError("no world ingest"))
    sandbox.wakeup = AsyncMock(side_effect=AssertionError("no world wake"))
    gateway = OneBotGateway(
        sandbox,
        transport=transport,
        config=config.onebot,
        clock=sandbox._clock,
        context_service=bot.qq_context,
        baseline=baseline,
    )
    try:
        await gateway.start()
        if case == "raw-stranger":
            payload = qq_message(user_id="20002", text="SYNTHETIC_STRANGER")
        elif case == "normalized-no-provenance":
            # A constructed NormalizedMessageEvent carries no verifiable source:
            # the gateway must refuse it before dedupe/lane/model.
            payload = normalize_message_event(
                qq_message(user_id="20001", text="SYNTHETIC_NORMALIZED"),
                ingest_time=float(sandbox._clock()),
            )
            assert payload is not None, "fixture must normalize before provenance is dropped"
        else:
            payload = qq_message(user_id="20001", text="SYNTHETIC_LEGIT_DEFAULT")
        before = {"dropped": gateway.dropped, "accepted": gateway.accepted}
        report = await gateway.handle_transport_event(payload)
        await gateway.drain(timeout=1)
        evidence = {
            "case": case,
            "report": report,
            "sends": server.calls,
            "provider_calls": provider.requests,
            "dropped": gateway.dropped,
            "accepted": gateway.accepted,
            "lanes": {key: lane.pending for key, lane in gateway._lanes.items()},
        }
        (tmp_path / ("txt15-" + case + ".json")).write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if case == "default-mode-legit":
            assert report.get("accepted") is True, "disabled baseline must keep the legacy path"
            assert gateway.accepted == before["accepted"] + 1
        else:
            assert report.get("accepted") is False, "direct entry must reject without provenance"
            expected = (
                "baseline_requires_raw_provenance"
                if case == "normalized-no-provenance"
                else "baseline_denied"
            )
            assert report.get("reason") == expected, f"expected reason {expected}, got {report}"
            assert server.calls == [] and provider.requests == []
            assert gateway.dropped > before["dropped"], "rejection must be counted as dropped"
            assert all(pending == 0 for pending in evidence["lanes"].values()) or not gateway._lanes
    finally:
        await gateway.stop()
        await bot.shutdown()


def _goal(**overrides):
    # SandboxStore.list_goals parses current_step JSON into a dict before the
    # profile sees it, so the parsed shape is the contract this stub must mirror.
    row = {
        "goal_id": "goal_synthetic",
        "status": "pending",
        "source": "project_milestone",
        "created_at": 1000.0,
        "progress": 0.0,
        "current_step": {},
        "retry_count": 0,
        "last_attempt_at": 0.0,
        "next_eligible_at": 0.0,
    }
    row.update(overrides)
    return row


class _GoalStore:
    """Minimal store stub for the read-only profile proof (no writes recorded)."""

    def __init__(self, goals, snapshot_created=1000.5):
        self.state_set_calls = []
        self.goals = goals
        self.snapshot = SimpleNamespace(bible_version="SYNTHETIC-V1", created_at=snapshot_created)
        self.values = {
            "bible_version": "SYNTHETIC-V1",
            "phase": "running",
            "external_queue_state": None,
        }

    async def state_get(self, key):
        return self.values.get(key)

    async def state_set(self, key, value):
        self.state_set_calls.append((key, value))

    async def latest_snapshot(self):
        return self.snapshot

    async def list_goals(self, character_id=""):
        return self.goals

    async def list_commitments(self, character_id=""):
        return []


class _EmptyDatabase:
    """The profile's read-only in-flight queries, answered with 'nothing running'."""

    async def fetchone(self, sql, params=()):
        return {"n": 0}

    async def fetchall(self, sql, params=()):
        return []


@pytest.mark.parametrize(
    "case",
    [
        "prepared-seed-goal",
        "extra-late-goal",
        "active-goal",
        "blocked-goal",
        "current-step-set",
        "progress-nonzero",
        "retry-count-set",
        "seed-window-early",
        "boundary-late-goal-ok",
    ],
)
async def test_txt14_prepared_world_goal_contract(tmp_path, case):
    """Layer 2: only goals that provably never ran and predate the snapshot pass.

    Layer 1 (the manifest's exact goal set) is recorded by the preparation tool
    (`goal_rows`/`goal_set_sha256`); this test proves the profile side of the
    same split: the seed goal passes, any executed or later goal is refused.
    """
    from app.core.bot import Bot

    goals = [_goal()]
    if case == "extra-late-goal":
        # strictly later than snapshot+1s (1001.5): the only refusing side.
        goals.append(_goal(goal_id="goal_late", created_at=1001.6))
    if case == "boundary-late-goal-ok":
        # exactly snapshot+1s stays allowed: "not later than" is pinned here so
        # the boundary cannot drift back into a negative-case-only assertion.
        goals.append(_goal(goal_id="goal_boundary", created_at=1001.5))
    if case == "active-goal":
        goals[0] = _goal(status="active")
    if case == "blocked-goal":
        goals[0] = _goal(status="blocked")
    if case == "current-step-set":
        goals[0] = _goal(current_step={"step": "synthetic"})
    if case == "progress-nonzero":
        goals[0] = _goal(progress=0.5)
    if case == "retry-count-set":
        goals[0] = _goal(retry_count=1, last_attempt_at=1000.2)
    if case == "seed-window-early":
        goals[0] = _goal(created_at=939.5)  # snapshot 1000.5 - 61s
    store = _GoalStore(goals)
    sandbox = SimpleNamespace(
        store=store,
        bible=SimpleNamespace(version="SYNTHETIC-V1"),
        _restore=lambda: asyncio.sleep(0, result=True),
        current_action=None,
        character_id="synthetic",
    )
    fake = SimpleNamespace(sandbox=sandbox)
    fake.database = _EmptyDatabase()
    error = None
    try:
        await Bot._restore_baseline_world_readonly(fake)
    except RuntimeError as exc:
        error = str(exc)
    evidence = {"case": case, "error": error, "state_writes": store.state_set_calls, "goals": goals}
    (tmp_path / ("txt14-" + case + ".json")).write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if case in ("prepared-seed-goal", "boundary-late-goal-ok"):
        assert error is None, f"{case} must be accepted: {error}"
    else:
        assert error is not None, "an executed or later goal must be refused"
    assert store.state_set_calls == [], "the read-only proof must never write a version"


def _prepared_descriptor(tmp_path):
    """The runner writes this into the owned TEMP root; tests never read EV."""
    for parent in tmp_path.parents:
        candidate = parent / "prepared-db.json"
        if candidate.is_file():
            return json.loads(candidate.read_text(encoding="utf-8"))
    pytest.skip("runner did not inject a prepared world (option A not enabled)")


async def test_txt16_prepared_world_integrity_and_goal_set(tmp_path):
    """Layer 1: the injected prepared world is the one the manifest recorded.

    This proves the artifact identity (copy SHA, snapshot row identity, stored
    version, goal set hash, migrations) — not that the profile ran against it.
    """
    descriptor = _prepared_descriptor(tmp_path)
    copy = Path(descriptor["copy"])
    assert hashlib.sha256(copy.read_bytes()).hexdigest() == descriptor["sha256"]
    connection = sqlite3.connect(f"file:{copy}?mode=ro&immutable=1", uri=True)
    try:
        snapshots = connection.execute(
            "SELECT id, created_at FROM sandbox_snapshots ORDER BY id"
        ).fetchall()
        state = dict(connection.execute("SELECT key, value FROM sandbox_state").fetchall())
        goals = [
            dict(
                zip(
                    (
                        "goal_id",
                        "status",
                        "source",
                        "created_at",
                        "progress",
                        "current_step",
                        "retry_count",
                        "last_attempt_at",
                        "next_eligible_at",
                    ),
                    row,
                    strict=True,
                )
            )
            for row in connection.execute(
                "SELECT goal_id, status, source, created_at, progress, current_step,"
                " retry_count, last_attempt_at, next_eligible_at"
                " FROM sandbox_goals ORDER BY goal_id"
            ).fetchall()
        ]
        tasks = [
            row[0]
            for row in connection.execute(
                "SELECT state FROM agent_task_runs ORDER BY rowid"
            ).fetchall()
        ]
        migrations = [
            row[0]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
    finally:
        connection.close()
    goal_set = hashlib.sha256(
        json.dumps(goals, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    evidence = {
        "descriptor": descriptor,
        "snapshot_rows": snapshots,
        "stored_bible_version": state.get("bible_version"),
        "phase": state.get("phase"),
        "goal_set_sha256": goal_set,
        "tasks": tasks,
        "migrations": len(migrations),
    }
    (tmp_path / "txt16-prepared.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    assert descriptor["snapshot_count"] == 1
    assert len(snapshots) == 1, "prepared world must keep exactly one snapshot row"
    assert [{"id": snapshots[0][0], "created_at": snapshots[0][1]}] == descriptor["snapshot_rows"]
    assert state.get("bible_version") == descriptor["bible_version"]
    assert goal_set == descriptor["goal_set_sha256"], "goal set differs from the manifest"
    assert migrations == list(range(1, 37))
    from app.tasks.models import TaskState

    assert all(TaskState(str(item)).terminal for item in tasks), "task runs must be terminal"


async def test_txt08_real_gateway_two_turns_and_world_producers_unused(tmp_path):
    # Existing fixture builds synthetic stores and MockProvider only. Stop its
    # fake gateway before attaching the real gated ServerTransport: never two routes.
    bot, sandbox, old, _fake, provider = await environment(
        tmp_path, [proposal(text="SYNTHETIC_FIRST_REPLY"), proposal(text="SYNTHETIC_SECOND_REPLY")]
    )
    await old.stop()
    server = Server()
    fallback = AsyncMock(side_effect=AssertionError("Legacy fallback must not run"))
    transport = ServerTransport(
        server, fallback=fallback, baseline=TextBaselinePolicy("20001", "10000")
    )
    config = AppConfig.model_validate(profile_data(tmp_path))
    sandbox.submit_external = AsyncMock(
        side_effect=AssertionError("profile must not ingest world events")
    )
    sandbox.wakeup = AsyncMock(side_effect=AssertionError("profile must not advance world"))
    gateway = OneBotGateway(
        sandbox,
        transport=transport,
        config=config.onebot,
        clock=sandbox._clock,
        context_service=bot.qq_context,
        baseline=TextBaselinePolicy("20001", "10000"),
    )
    try:
        await gateway.start()
        # D1: drive the *production* shape — raw JSON → parse_payload → typed event
        # with raw_event — not a hand-made dict or a bare namespace.
        from app.adapters.onebot_v11.parser import parse_payload
        from tests.fake_onebot import qq_message

        first_raw = qq_message(user_id="20001", text="SYNTHETIC_OPENING", message_id="91001")
        first_typed = parse_payload(first_raw)
        assert first_typed is not None, "parser must accept the synthetic raw event"
        assert not isinstance(first_typed, dict)
        assert getattr(first_typed, "raw_event", None), "typed event must carry raw provenance"
        await server.handler(first_typed)
        assert await gateway.drain(timeout=3)
        second_typed = parse_payload(
            qq_message(user_id="20001", text="SYNTHETIC_FOLLOWUP", message_id="91002")
        )
        assert second_typed is not None and getattr(second_typed, "raw_event", None)
        await server.handler(second_typed)
        assert await gateway.drain(timeout=3)
        history = await bot.ai.conversations.get_context("private:20001")
        evidence = {
            "payload_type": type(first_typed).__name__,
            "raw_event_present": bool(getattr(first_typed, "raw_event", None)),
            "requests": provider.requests,
            "sends": server.calls,
            "history": [m.model_dump(mode="json") for m in history],
            "fallback_calls": fallback.await_count,
            "world_submit": sandbox.submit_external.await_count,
            "world_wakeup": sandbox.wakeup.await_count,
        }
        (tmp_path / "text-two-turns.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        assert len(server.calls) == 2
        assert len(provider.requests) == 2
        assert "SYNTHETIC_FIRST_REPLY" in json.dumps(provider.requests[1], ensure_ascii=False)
        assert [m.content for m in history if m.role == "assistant"] == [
            "SYNTHETIC_FIRST_REPLY",
            "SYNTHETIC_SECOND_REPLY",
        ]
        assert (
            fallback.await_count
            == sandbox.submit_external.await_count
            == sandbox.wakeup.await_count
            == 0
        )
    finally:
        await gateway.stop()
        await bot.shutdown()


def _world_copy(source, destination_dir):
    """Copy the SQLite trio so the runner can hash a stable, closed snapshot."""
    destination_dir.mkdir(parents=True, exist_ok=True)
    base = destination_dir / "world.db"
    for suffix in ("", "-wal", "-shm"):
        sibling = Path(str(source) + suffix)
        if suffix and not sibling.is_file():
            continue
        Path(str(base) + suffix).write_bytes(sibling.read_bytes())
    return base


A2_GROUP_ID = "30001"
A2_UNAUTHORIZED_GROUP = "39999"


def _snapshot_live(database, destination):
    """Consistent backup of the open profile database (never a torn file copy)."""
    connection = getattr(database, "_conn", None)
    assert connection is not None, "profile database must be open for a snapshot"
    destination.parent.mkdir(parents=True, exist_ok=True)
    target = sqlite3.connect(str(destination))
    try:
        connection.backup(target)
    finally:
        target.close()
    return destination


def _a2_reply(text):
    """The sandbox conversation parses a strict JSON object, never plain text."""
    return json.dumps(
        {
            "mode": "reply",
            "text": text,
            "memory_refs": [],
            "experience_refs": [],
            "action_candidate_id": "",
            "confidence": 0.9,
        },
        ensure_ascii=False,
    )


async def _a2_session(
    tmp_path,
    world_path,
    reply_texts=("SYNTHETIC_A2_REPLY_ONE", "SYNTHETIC_A2_REPLY_TWO", "SYNTHETIC_A2_REPLY_GROUP"),
):
    """One real passive-profile start, two delivered turns, three live snapshots.

    Life §6.12: the second interaction is what drives relationship/social updates
    and second-round conversation rows, so both turns are mandatory; a snapshot is
    taken before the first delivery (row1) and after each turn (row2, row3).
    """
    from app.adapters.onebot_v11.parser import parse_payload
    from app.core.bot import Bot
    from tests.ai_mocks import MockAIProvider
    from tests.conftest import FakeAdapter
    from tests.fake_onebot import qq_message
    from tests.test_chat_integration import attach_ai

    workspace = tmp_path / "session"
    workspace.mkdir(parents=True, exist_ok=True)
    # Start from the reviewed plain-text profile fixture: it already disables the
    # 24 subsystems the baseline refuses to run with, and only then point it at
    # the prepared world and the optional group.
    data = profile_data(workspace)
    data["database"] = {"url": f"sqlite:///{world_path}"}
    data["onebot"]["text_baseline"] = {
        "enabled": True,
        "audience_user_id": "20001",
        "audience_group_id": A2_GROUP_ID,
    }
    config = AppConfig.model_validate(data)
    bot = Bot(config, FakeAdapter())
    provider = MockAIProvider(behaviors={"A": [_a2_reply(text) for text in reply_texts]})
    attach_ai(bot, provider, ["A"])
    assert bot.sandbox is not None, "the prepared world needs the sandbox subsystem"
    # The sandbox was built with the pre-mock engine; point it at the mock so a
    # real turn is driven without any network.
    bot.sandbox.ai_engine = bot.ai
    policy = TextBaselinePolicy("20001", "10000", audience_group_id=A2_GROUP_ID)
    server = Server()
    transport = ServerTransport(server, baseline=policy)
    gateway = OneBotGateway(
        bot.sandbox,
        transport=transport,
        config=config.onebot,
        clock=bot.sandbox._clock,
        context_service=bot.qq_context,
        baseline=policy,
    )
    bot.onebot_gateway = gateway
    bot._text_baseline = policy
    result = {"started": False}
    try:
        await bot.start()
        result["started"] = True
        await gateway.drain(timeout=5)  # never snapshot a half-written world
        result["row1"] = str(_snapshot_live(bot.database, workspace / "row1.db"))
        for message_id, fields, row_key in (
            ("92001", dict(user_id="20001", text="SYNTHETIC_A2_TURN_ONE"), "row2"),
            ("92002", dict(user_id="20001", text="SYNTHETIC_A2_TURN_TWO"), "row3"),
            (
                "92003",
                dict(user_id="20001", group_id=A2_GROUP_ID, text="SYNTHETIC_A2_GROUP_TURN"),
                "row4",
            ),
        ):
            typed = parse_payload(qq_message(message_id=message_id, **fields))
            assert typed is not None, "parser must accept the synthetic raw event"
            assert getattr(typed, "raw_event", None), "typed event must carry raw provenance"
            await server.handler(typed)
            await gateway.drain(timeout=5)
            result[row_key] = str(_snapshot_live(bot.database, workspace / (row_key + ".db")))
        # row5: an unauthorised group from the same audience must be dropped and
        # must change nothing in the world (no provider, no delivery, no write).
        unauthorized = parse_payload(
            qq_message(
                user_id="20001",
                group_id=A2_UNAUTHORIZED_GROUP,
                text="SYNTHETIC_A2_UNAUTHORIZED",
                message_id="92004",
            )
        )
        assert unauthorized is not None
        provider_before, sends_before = len(provider.calls), len(server.calls)
        accepted_before = gateway.accepted
        await server.handler(unauthorized)
        await gateway.drain(timeout=5)
        result["row5"] = str(_snapshot_live(bot.database, workspace / "row5.db"))
        result["unauthorized_attempts"] = 1
        result["unauthorized_accepted"] = gateway.accepted - accepted_before
        result["unauthorized_provider_calls"] = len(provider.calls) - provider_before
        result["unauthorized_send_attempts"] = len(server.calls) - sends_before
        result["provider_calls"] = len(provider.calls)
        result["replies"] = gateway.responses
        result["send_attempts"] = len(server.calls)
        result["accepted"] = gateway.accepted
        result["deduped"] = gateway.deduped
        result["sent"] = server.calls
    finally:
        await bot.shutdown()
    assert result["started"], "the passive profile must start on the prepared world"
    assert result["provider_calls"] >= 3, "all three turns must reach the provider"
    assert result["replies"] >= 3, "each turn must produce a committed reply"
    assert result["send_attempts"] >= 3, "each turn must attempt a delivery"
    assert result["accepted"] == 3, "the three authorised messages must be accepted"
    assert result["deduped"] == 0, "the messages must not be deduplicated"
    assert result["unauthorized_attempts"] == 1
    assert result["unauthorized_accepted"] == 0, "an unauthorised group must be refused"
    assert result["unauthorized_provider_calls"] == 0, "refusal must not reach the model"
    assert result["unauthorized_send_attempts"] == 0, "refusal must not deliver anything"
    sent = json.dumps(result["sent"], ensure_ascii=False)
    for reply in reply_texts:
        assert reply in sent, "the committed reply never reached the transport: " + reply
    assert any(
        call.get("action") == "send_group_msg"
        and str((call.get("params") or {}).get("group_id")) == A2_GROUP_ID
        for call in result["sent"]
    ), "the group reply must target the profile group"
    return result


async def test_txt17_a2_two_round_world_tables(tmp_path):
    """One real profile start + one delivered turn, on the reviewed world.

    Three snapshots go to the runner: row0 (the prepared world as-is), row1
    (profile up, before delivery) and row2 (conversation done). The runner — not
    this test — decides what changed, and only row1→row2 may feed a whitelist.
    """
    descriptor = _prepared_descriptor(tmp_path)
    prepared = Path(descriptor["copy"])
    assert prepared.is_file(), "runner must inject the prepared world copy"
    live = _world_copy(prepared, tmp_path / "live")
    session = await _a2_session(tmp_path, live)
    result = {
        "prepared": str(prepared),
        "rounds": [
            str(prepared),
            session.pop("row1"),
            session.pop("row2"),
            session.pop("row3"),
            session.pop("row4"),
            session.pop("row5"),
        ],
        "sessions": [session],
    }
    (tmp_path / "a2-world.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )


@pytest.mark.parametrize(
    "case",
    [
        "group-audience-forward",
        "group-other-member",
        "other-group-audience",
        "outbound-profile-group",
        "group-default-disabled",
    ],
)
async def test_txt18_group_extension_policy(tmp_path, case):
    """Chief §3.5: one optional group may carry the same audience, nothing else.

    ``audience_group_id`` defaults to "" (every group refused). When set, only
    that group AND the configured audience are admitted, and outbound traffic is
    limited to the same pair. The ordinary group-participation engine stays off.
    """
    from app.adapters.onebot_v11.parser import parse_payload
    from tests.fake_onebot import qq_message

    if case == "outbound-profile-group":
        policy = TextBaselinePolicy("20001", "10000", audience_group_id=A2_GROUP_ID)
        allowed = {
            "message_type": "group",
            "group_id": A2_GROUP_ID,
            "message": [{"type": "text", "data": {"text": "SYNTHETIC"}}],
        }
        policy.check_outbound(dict(allowed))
        policy.check_outbound(dict(allowed, user_id="20001"))
        denied = (
            dict(allowed, group_id=A2_UNAUTHORIZED_GROUP),
            {
                "message_type": "group",
                "group_id": A2_GROUP_ID,
                "message": [{"type": "image", "data": {"url": "https://synthetic.invalid/x"}}],
            },
            {
                "message_type": "private",
                "user_id": "20002",
                "message": [{"type": "text", "data": {"text": "SYNTHETIC"}}],
            },
        )
        for payload in denied:
            with pytest.raises(PermissionError):
                policy.check_outbound(payload)
        with pytest.raises(PermissionError):
            TextBaselinePolicy("20001", "10000").check_outbound(dict(allowed))
        with pytest.raises(ValueError):
            TextBaselinePolicy("20001", "10000", audience_group_id="10000")
        (tmp_path / "txt18-outbound.json").write_text(
            json.dumps(
                {"case": case, "allowed": "profile group only"}, ensure_ascii=False, indent=2
            ),
            encoding="utf-8",
        )
        return

    bot, sandbox, old, _fake, provider = await environment(
        tmp_path, [proposal(text="SYNTHETIC_GROUP_REPLY")]
    )
    await old.stop()
    server = Server()
    baseline = TextBaselinePolicy(
        "20001", "10000", audience_group_id="" if case == "group-default-disabled" else A2_GROUP_ID
    )
    transport = ServerTransport(server, baseline=baseline)
    config = AppConfig.model_validate(profile_data(tmp_path))
    gateway = OneBotGateway(
        sandbox,
        transport=transport,
        config=config.onebot,
        clock=sandbox._clock,
        context_service=bot.qq_context,
        baseline=baseline,
    )
    try:
        await gateway.start()
        sender = "20002" if case == "group-other-member" else "20001"
        group = A2_UNAUTHORIZED_GROUP if case == "other-group-audience" else A2_GROUP_ID
        typed = parse_payload(
            qq_message(user_id=sender, group_id=group, text="SYNTHETIC_GROUP_PROBE")
        )
        assert typed is not None, "parser must accept the synthetic raw event"
        await server.handler(typed)
        await gateway.drain(timeout=3)
        evidence = {
            "case": case,
            "accepted": gateway.accepted,
            "responses": gateway.responses,
            "dropped": gateway.dropped,
            "provider_calls": len(provider.requests),
            "sends": server.calls,
        }
        (tmp_path / ("txt18-" + case + ".json")).write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if case == "group-audience-forward":
            assert gateway.accepted == 1, "the profile group must be admitted"
            assert gateway.responses >= 1, "the group turn must produce a reply"
            assert len(provider.requests) >= 1, "the group turn must reach the model"
            assert any(
                call.get("action") == "send_group_msg"
                and str((call.get("params") or {}).get("group_id")) == A2_GROUP_ID
                for call in server.calls
            ), "the reply must target the profile group"
        else:
            assert gateway.accepted == 0, "only the profile group and audience pass"
            assert gateway.responses == 0
            assert provider.requests == [], "a refused group must never reach the model"
            assert server.calls == []
    finally:
        await gateway.stop()
        await bot.shutdown()
