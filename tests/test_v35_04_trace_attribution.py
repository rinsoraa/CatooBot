"""R-10/R-11：受众值必须可读、派生调用必须可关联（Life §14 口径）。

判据来自 Life 的语义文 §14，不是本条实现自己发明的：
- R-10：``audience_scope`` 与 ``scope_hash`` 出自同一计算点；空白只能带
  ``no_audience_context`` / ``maintenance_offline``；只认 ``user:`` / ``group:``，
  ``private:`` 不合格；QQ 回合永远有受众，所以 QQ 链路上的空就是缺陷。
- R-11：抽取行继承该 turn 的 ``trace_id``，或新 id + ``parent_trace_id``；
  确无父回合才允许空，且带 ``trace_id_absent_reason`` + ``job_id``。
"""

from __future__ import annotations

import json
import logging

import pytest

from app.sandbox.prompt_trace import (
    AUDIENCE_ABSENT_REASONS,
    detail_scope,
    record_from_detail,
)
from tests.ai_mocks import MockAIProvider
from tests.conftest import private_event
from tests.test_chat_integration import make_character_bot

TRACE = "[PromptTrace] prompt_trace"


def _lines(caplog) -> list[dict]:
    out = []
    for record in caplog.records:
        message = record.getMessage()
        if TRACE in message:
            out.append(json.loads(message[message.index("{") :]))
    return out


# ------------------------------------------------------- R-10 unit contract


def test_group_audience_is_derived_from_the_same_ids_as_the_hash() -> None:
    record = record_from_detail({"group_id": "91001", "sections": {"user": "hi"}})
    assert record["audience_scope"] == "group:91001"
    assert record["scope_hash"], "受众在场时必须有指纹"
    assert "audience_scope_violation" not in record


def test_private_prefix_is_not_accepted_as_an_audience() -> None:
    """R-10-d：``private:<id>`` 一律不合格——记忆层会把它翻成 ``user:``。"""
    scope = detail_scope({"audience_scope": "private:777"})
    assert (scope.user_id, scope.group_id) == ("", "")
    record = record_from_detail({"audience_scope": "private:777", "sections": {"user": "hi"}})
    assert record["audience_scope"] == ""
    assert record["scope_hash"] == "", "没有受众就不该给出一个像样的指纹"
    assert record["audience_scope_violation"] == "private_prefix_not_accepted"


@pytest.mark.parametrize("reason", sorted(AUDIENCE_ABSENT_REASONS))
def test_blank_audience_with_a_legal_reason_is_recorded_not_flagged(reason: str) -> None:
    record = record_from_detail(
        {"sections": {"user": "hi"}, "audience_scope_absent_reason": reason}
    )
    assert record["audience_scope"] == ""
    assert record["audience_scope_absent_reason"] == reason
    assert "audience_scope_violation" not in record


def test_blank_audience_without_a_reason_is_a_named_defect() -> None:
    """QQ 回合永远有受众：空着又没理由，就是缺陷，不能当成“可解释的空白”。"""
    record = record_from_detail({"sections": {"user": "hi"}})
    assert record["audience_scope"] == ""
    assert record["audience_scope_violation"] == "missing_audience_scope_without_reason"


# ------------------------------------------------------- R-11 unit contract


def test_parent_trace_id_is_kept_and_not_invented() -> None:
    record = record_from_detail(
        {"sections": {"user": "hi"}, "group_id": "1"},
        purpose="extraction",
        turn_id="rt_parent",
    )
    assert record["turn_id"] == "rt_parent"
    assert "trace_id_violation" not in record


def test_absent_trace_requires_reason_and_job_id() -> None:
    record = record_from_detail(
        {
            "sections": {"user": "hi"},
            "group_id": "1",
            "trace_id_absent_reason": "no_parent_turn_reference",
            "job_id": "job-abc",
        },
        purpose="extraction",
    )
    assert record["turn_id"] == ""
    assert record["trace_id_absent_reason"] == "no_parent_turn_reference"
    assert record["job_id"] == "job-abc"
    assert "trace_id_violation" not in record


def test_completely_blank_trace_is_a_named_violation() -> None:
    """Chief 的 bare_no_ids：以前什么都不记，等于“空着也算过”。"""
    record = record_from_detail({"sections": {"user": "hi"}, "group_id": "1"})
    assert record["turn_id"] == ""
    assert record["trace_id_violation"] == "trace_id_absent_without_reason"
    assert "trace_id_absent_reason" not in record


def test_reason_outside_the_whitelist_is_a_violation() -> None:
    """Chief 的 bad_reason_only：白名单定义了就必须真的拿它校验。"""
    record = record_from_detail(
        {
            "sections": {"user": "hi"},
            "group_id": "1",
            "trace_id_absent_reason": "because",
            "job_id": "job-1",
        },
        purpose="extraction",
    )
    assert record["trace_id_absent_reason"] == "because"
    assert record["trace_id_violation"] == "trace_id_absent_reason_invalid"


def test_legal_reason_without_job_id_is_a_violation() -> None:
    """Chief 的 good_reason_no_job：R-11 要的是 reason + job_id，缺一个都不算。"""
    record = record_from_detail(
        {
            "sections": {"user": "hi"},
            "group_id": "1",
            "trace_id_absent_reason": "scheduler_without_turn",
        },
        purpose="extraction",
    )
    assert record["trace_id_absent_reason"] == "scheduler_without_turn"
    assert record["trace_id_violation"] == "trace_id_absent_without_job_id"


def test_parent_without_any_trace_id_is_a_violation() -> None:
    """Chief 的 parent_only：有父回合就说明归属可得，空 trace_id 不算合理空白。"""
    record = record_from_detail(
        {"sections": {"user": "hi"}, "group_id": "1", "parent_trace_id": "rt_1"},
        purpose="extraction",
    )
    assert record["parent_trace_id"] == "rt_1"
    assert record["trace_id_violation"] == "trace_id_missing_despite_parent"


# --------------------------------------------------- real QQ path (behavior)


async def test_real_turn_shows_audience_and_inherits_into_extraction(tmp_path, caplog) -> None:
    """真实回话路径：受众必须出现在日志面，抽取行必须对得上同一回合。"""
    provider = MockAIProvider(behaviors={"A": ["在的呀"]})
    bot = await make_character_bot(tmp_path, provider, models=["A"])
    try:
        with caplog.at_level(logging.INFO):
            await bot.event_bus.emit(private_event("在吗", user_id=777))
            await bot.conversation.wait_idle()
            if bot.character.extractor is not None:
                await bot.character.extractor.wait_idle()
    finally:
        await bot.shutdown()

    lines = _lines(caplog)
    assert lines, "真实回话路径必须有 trace 行"
    character = [line for line in lines if line.get("purpose") == "character_turn"]
    assert character, [line.get("purpose") for line in lines]
    turn = character[0]
    assert turn["audience_scope"] == "user:777", "受众必须可读，不能只剩一个 hash"
    assert turn["scope_hash"], "受众在场时指纹也要在"
    assert "audience_scope_violation" not in turn

    extractions = [line for line in lines if line.get("purpose") == "extraction"]
    assert extractions, (
        f"本回合应产生抽取行，实际 purpose 列表：{[line.get('purpose') for line in lines]}"
    )
    for line in extractions:
        assert line["audience_scope"] == "user:777", "抽取行同样要有可读受众"
        inherited = line["turn_id"] == turn["turn_id"]
        parented = line.get("parent_trace_id") == turn["turn_id"] or inherited
        assert inherited or parented, f"抽取行必须可关联到本回合：{line}"
        assert not (not line["turn_id"] and "trace_id_absent_reason" not in line)
        assert "trace_id_violation" not in line, f"真实链路上不该出现归属违规：{line}"


async def test_tool_turn_carries_the_same_audience(tmp_path, caplog) -> None:
    """工具回合以前只带 purpose/trace_id，受众为空而 hash 还在——这是 R-10 的现场。"""
    from app.ai.engine import AIEngine
    from app.config.settings import AIConfig, ToolsConfig
    from app.tools.builtins import TimeTool
    from app.tools.executor import ToolExecutor
    from app.tools.models import RouteTrace
    from app.tools.policy import ToolPolicy
    from app.tools.registry import ToolRegistry
    from app.tools.router import ToolOrchestrator, ToolRouter
    from tests.test_tool_runtime import make_context, make_db

    database = make_db(tmp_path)
    await database.connect()
    config = ToolsConfig(enabled=True, decision_mode="json", candidate_tools=1)
    registry = ToolRegistry()
    registry.register(TimeTool())
    policy = ToolPolicy(config)
    executor = ToolExecutor(config, registry, policy, database, clock=lambda: 0.0)
    router = ToolRouter(config, registry)
    orchestrator = ToolOrchestrator(config, registry, router, executor, policy)
    engine = AIEngine(
        AIConfig(enabled=True, models=[{"name": "A", "provider": "mock", "model": "A"}]),
        database,
        providers={"mock": MockAIProvider(behaviors={"A": ["晚上八点多吧"]})},
    )
    context = make_context()
    context.user_id = "777"
    context.group_id = "91001"
    route = RouteTrace(route_id="rt_tool_audience", source="selfcheck", turn_origin="user")
    try:
        with caplog.at_level(logging.INFO):
            await orchestrator.run(engine, [], context=context, query="现在几点了", route=route)
    finally:
        await engine.close()
        await database.close()

    tool_lines = [line for line in _lines(caplog) if line.get("purpose") == "tool_turn"]
    assert tool_lines, "工具回合必须落一行"
    line = tool_lines[0]
    assert line["audience_scope"] == "group:91001"
    assert line["scope_hash"], "有受众就必须有指纹，且两者同源"
    assert "audience_scope_violation" not in line
