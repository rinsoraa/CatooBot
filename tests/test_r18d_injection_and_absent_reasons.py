"""R-18d：R-20 注入登记 + R-21a/b/c 空白原因与漏传受众。

红例先行（frozen3 上 5/5 红），这里把它们钉成回归：

* R-20a 日志面必须打印 ``injected_items``（kind:id + 计数，无正文）；
* R-20b 工具回合（生产回话形状）必须把调用方的 detail 原样带给引擎；
* R-21a 沙盒 tick 的空白必须写具名原因，不是违规；
* R-21b 图片分析有受众就带、没有就具名声明；
* R-21c 观察器必须带它观察的那个群。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

TRACE_RE = re.compile(r"\[PromptTrace\][^\n]*?(\{.*\})\s*$")


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D401
        message = record.getMessage()
        if "prompt_trace" in message:
            self.lines.append(message)

    def last(self) -> dict[str, Any]:
        for line in reversed(self.lines):
            match = TRACE_RE.search(line)
            if match:
                return json.loads(match.group(1))
        return {}


def _logger() -> tuple[logging.Logger, _Capture]:
    logger = logging.getLogger("r18d.tests")
    logger.handlers.clear()
    logger.setLevel(logging.INFO)
    logger.propagate = False
    cap = _Capture()
    logger.addHandler(cap)
    return logger, cap


def _emit(request: Any, logger: logging.Logger) -> None:
    from app.ai.engine import AIEngine

    AIEngine._maybe_trace(type("Duck", (), {"log": logger})(), request)  # noqa: SLF001


def test_r20a_log_face_prints_injected_items() -> None:
    from app.sandbox.prompt_trace import record_from_detail, render

    record = record_from_detail(
        {
            "sections": {"system": "s", "user": "在吗"},
            "injected_items": [
                {"kind": "commitment", "id": "cm_1"},
                {"kind": "memory", "id": "mem_1"},
            ],
            "user_id": "777",
            "prompt_path": "character",
        },
        purpose="character_turn",
        turn_id="rt_1",
    )
    text = render(record)
    match = TRACE_RE.search(text)
    body = json.loads(match.group(1) if match else text)
    assert body["injected_items"]["total"] == 2
    assert "commitment:cm_1" in body["injected_items"]["items"]
    # 只记 id/kind：正文不许进日志面
    assert "在吗" not in json.dumps(body["injected_items"], ensure_ascii=False)


async def test_r20b_tool_loop_carries_the_detail() -> None:
    import inspect

    from app.ai.models import AIResponse, ChatMessage
    from app.config.settings import ToolsConfig
    from app.tools.router import ToolContext, ToolOrchestrator

    captured: list[Any] = []

    class _Engine:
        enabled = True
        config = type("C", (), {"default_temperature": 0.2})()

        async def chat(self, request: Any) -> Any:
            captured.append(request)
            return AIResponse(content="在的呀")

    orchestrator = ToolOrchestrator(
        config=ToolsConfig(enabled=True),
        registry=type(
            "Reg", (), {"__len__": lambda self: 1, "candidates": lambda self, q, allowed=None: []}
        )(),
        router=type(
            "R",
            (),
            {
                "build_instruction": lambda self, names: "",
                "candidates": lambda self, q, allowed=None: [],
            },
        )(),
        executor=type("E", (), {})(),
        policy=type("P", (), {})(),
    )
    detail = {
        "sections": {"system": "s", "user": "在吗"},
        "injected_items": [{"kind": "commitment", "id": "cm_1"}],
        "user_id": "777",
        "prompt_path": "character",
    }
    assert "trace_detail" in inspect.signature(orchestrator.run).parameters
    await orchestrator.run(
        _Engine(),
        [ChatMessage.user("在吗")],
        context=ToolContext(user_id="777", group_id="", session_id="private:777"),
        query="在吗",
        trace_detail=detail,
    )
    metadata = dict(getattr(captured[0], "metadata", None) or {})
    carried = metadata["prompt_trace_detail"]
    assert carried["injected_items"][0]["id"] == "cm_1"
    assert carried["sections"]["user"] == "在吗"
    # 受众仍以 router 那组为准（同一个回合，不造第二真值）
    assert metadata["user_id"] == "777"


async def test_r21a_sandbox_blank_has_reasons_not_violations() -> None:
    from app.ai.models import AIResponse
    from app.sandbox.ai import SandboxAIDecider

    captured: list[Any] = []

    class _Engine:
        enabled = True
        config = type("C", (), {"default_temperature": 0.2})()

        async def chat(self, request: Any) -> Any:
            captured.append(request)
            return AIResponse(content='{"action_id": "rest", "reason": "歇一下"}')

    decider = SandboxAIDecider(_Engine(), timeout=1.0)
    await decider({"options": ["rest", "eat"], "current": "", "space": "livingroom"})
    logger, cap = _logger()
    _emit(captured[0], logger)
    body = cap.last()
    assert body["audience_scope"] == ""
    assert body["audience_scope_absent_reason"] == "no_audience_context"
    assert "audience_scope_violation" not in body
    assert body["trace_id_absent_reason"] == "scheduler_without_turn"
    assert "trace_id_violation" not in body
    assert body["job_id"]  # 替代关联键在场


async def test_r21b_vision_carries_audience_or_declares_reason() -> None:
    from app.ai.models import AIResponse
    from app.media.vision import ImageUnderstandingRuntime

    captured: list[Any] = []

    class _Engine:
        enabled = True
        config = type("C", (), {"default_temperature": 0.2})()

        async def chat(self, request: Any) -> Any:
            captured.append(request)
            return AIResponse(content='{"summary": "一张图", "objects": []}')

    vision = ImageUnderstandingRuntime(engine=_Engine())
    logger, cap = _logger()
    await vision.analyze(
        "data:image/png;base64,iVBORw0KGgo=", sha256_hash="", audience_scope="user:777"
    )
    _emit(captured[-1], logger)
    assert cap.last()["audience_scope"] == "user:777"
    captured.clear()
    await vision.analyze("data:image/png;base64,iVBORw0KGgo=", sha256_hash="")
    _emit(captured[-1], logger)
    body = cap.last()
    assert body["audience_scope_absent_reason"] == "no_audience_context"
    assert "audience_scope_violation" not in body


async def test_r41_vision_trace_id_reason_is_unconditional() -> None:
    """R-41：带受众的 vision 也要无条件挂 trace_id 替代关联键，不被误标违规。

    之前 trace_id_absent_reason + job_id 错放在「无受众」分支里，带受众走另一分支时
    这两键缺失，被 R-11 判成 trace_id_absent_without_reason（frozen11 红）。
    """
    from app.ai.models import AIResponse
    from app.media.vision import ImageUnderstandingRuntime

    captured: list[Any] = []

    class _Engine:
        enabled = True
        config = type("C", (), {"default_temperature": 0.2})()

        async def chat(self, request: Any) -> Any:
            captured.append(request)
            return AIResponse(content='{"summary": "一张图"}')

    vision = ImageUnderstandingRuntime(engine=_Engine())
    logger, cap = _logger()
    # 带受众（真实 QQ 图片路径）
    await vision.analyze(
        "data:image/png;base64,iVBORw0KGgo=", sha256_hash="", audience_scope="group:91001"
    )
    _emit(captured[-1], logger)
    body = cap.last()
    assert body["audience_scope"] == "group:91001"
    assert body["trace_id_absent_reason"] == "scheduler_without_turn"
    assert body["job_id"]
    assert "trace_id_violation" not in body
    # 无受众同样挂（不回归 R-21b 的受众声明）
    captured.clear()
    await vision.analyze("data:image/png;base64,iVBORw0KGgo=", sha256_hash="")
    _emit(captured[-1], logger)
    body2 = cap.last()
    assert body2["audience_scope_absent_reason"] == "no_audience_context"
    assert body2["trace_id_absent_reason"] == "scheduler_without_turn"
    assert body2["job_id"]
    assert "trace_id_violation" not in body2


async def test_r21c_observer_carries_the_group() -> None:
    from app.ai.models import AIResponse
    from app.config.settings import SocialConfig
    from app.social.observer import GroupObserver

    captured: list[Any] = []

    class _Engine:
        enabled = True
        config = type("C", (), {"default_temperature": 0.2})()

        async def chat(self, request: Any) -> Any:
            captured.append(request)
            return AIResponse(content='{"participate": false, "reason": "not_relevant"}')

    logger, cap = _logger()
    observer = GroupObserver(config=SocialConfig(), engine=_Engine(), logger=logger)
    await observer._model_decision(  # noqa: SLF001 - 被测产品调用
        group_id="851667169",
        batch=[],
        recent_context=[],
        character_block="角色",
        topic="今天",
    )
    _emit(captured[0], logger)
    body = cap.last()
    assert body["audience_scope"] == "group:851667169"
    assert "audience_scope_violation" not in body


# ------------------------------------------------------------------- A 决策（原话不进检索）
async def test_a_raw_conversation_text_is_not_retrievable(tmp_path) -> None:
    """用户裁定 A：进检索的只有已提取记忆，原始对话文本不进关键词/向量索引。"""
    from app.continuity.scope import ContinuityScope
    from tests.ai_mocks import MockAIProvider
    from tests.test_chat_integration import make_character_bot

    raw_marker, mem_marker, user = "ZQ7RAWONLY41", "ZQ7EXTRACTED42", "91002"
    bot = await make_character_bot(tmp_path, MockAIProvider(behaviors={"A": ["嗯"]}), models=["A"])
    try:
        scope = ContinuityScope.resolve(f"private:{user}", user)
        assert scope is not None
        await bot.ai.conversations.append_user_message(
            scope.session_id, f"我随口提过 {raw_marker} 这件小事"
        )
        await bot.memory.remember(
            "user", user, f"她记得：钥匙在抽屉里 {mem_marker}", importance=1.0, category="fact"
        )
        assert await bot.memory.retrieve_for_scope(scope, raw_marker) == []
        assert (
            await bot.memory.retrieve_for_session(scope.session_id, raw_marker, character_id="")
            == []
        )
        assert (
            await bot.memory.repository.search(
                scope_key=f"user:{user}", keyword=raw_marker, limit=20
            )
            == []
        )
        assert await bot.memory.retrieve_for_scope(scope, mem_marker)
        assert await bot.memory.repository.search(
            scope_key=f"user:{user}", keyword=mem_marker, limit=20
        )
    finally:
        await bot.shutdown()
