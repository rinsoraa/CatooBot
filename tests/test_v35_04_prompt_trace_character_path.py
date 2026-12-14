"""V35-04 批次 B / OI-01：``prompt_trace`` 接到**真实 QQ 回话路径**。

背景：生产那一轮 @ 她时，`prompt_trace`/`scope_hash`/`social_observer`/`audience_projection`
全是 0。查清后分成两类原因：

* observer 三项是**硬优先**（``social/cognition.py`` 的 ``if mentioned:`` 直接返回）——
  属设计，@ 轮永远不进 observer；
* ``prompt_trace`` 是**观测点挂错地方**：它只挂在沙盒对话（``sandbox/conversation.py``），
  而生产回话走 ``plugins/chat`` → ``CharacterRuntime.respond`` → ``builder.build`` →
  ``engine.chat(AIRequest)``，从不经过沙盒那条路。

本文件钉住修好之后的三件事：

1. 真实一轮（走 chat 插件，不是直接调函数）会落一行
   ``[PromptTrace] prompt_trace trace_id=… segments_sha256=…``；
2. **一个 AIRequest 一行**（行数 == provider 收到的请求数），不靠各分支自觉；
3. 追踪失败不许打断对话。
"""

from __future__ import annotations

import logging
import re

from app.character.runtime import _turn_sections
from tests.ai_mocks import MockAIProvider
from tests.conftest import private_event
from tests.test_chat_integration import make_character_bot

TRACE_RE = re.compile(r"\[PromptTrace\] prompt_trace trace_id=(\S+) segments_sha256=(\S+)")
#: 与 M2 双面扫描器的 ``prompt_trace`` 模式逐字一致
M2_PATTERN = r"prompt_trace|prompt_sections|三段|system prompt"


def _trace_lines(caplog) -> list[str]:
    """只有真正的 trace 行才算——``[PromptTrace] failed to emit`` 是 WARNING，不是证据行。"""
    return [r.getMessage() for r in caplog.records if TRACE_RE.search(r.getMessage() or "")]


class TestTurnSections:
    def test_reports_what_was_actually_sent(self) -> None:
        from app.ai.models import ChatMessage

        messages = [ChatMessage.system("系统提示"), ChatMessage.user("在吗")]
        sections = _turn_sections(messages[:1], [ChatMessage.user("上一句")], "在吗", "（图）")
        assert sections["system"] == "系统提示"
        assert sections["history"] == "上一句"
        assert sections["user"] == "在吗"
        assert sections["media"] == "（图）"

    def test_omits_absent_optional_segments(self) -> None:
        sections = _turn_sections([], None, "在吗", "")
        assert set(sections) == {"user"}


class TestRealTurnIsTraced:
    async def test_one_trace_line_per_request(self, tmp_path, caplog, monkeypatch) -> None:
        import app.sandbox.prompt_trace as prompt_trace

        records: list[dict] = []
        original = prompt_trace.record_prompt_trace

        def spy(*args, **kwargs):
            record = original(*args, **kwargs)
            records.append(record)
            return record

        monkeypatch.setattr(prompt_trace, "record_prompt_trace", spy)

        provider = MockAIProvider(behaviors={"A": ["在的呀"]})
        bot = await make_character_bot(tmp_path, provider, models=["A"])
        try:
            with caplog.at_level(logging.INFO):
                await bot.event_bus.emit(private_event("在吗", user_id=777))
                await bot.conversation.wait_idle()
                calls = provider.call_count()
        finally:
            await bot.shutdown()

        lines = _trace_lines(caplog)
        assert lines, "真实回话路径必须落一行 prompt trace"
        # 默认发射（opt-out）：**一个 provider 请求一行**，旁路调用（记忆抽取等）也走引擎，
        # 所以不能再拿“一轮只该有一行”当判据——那正是 opt-in 时代的假设。
        assert len(lines) == calls, f"请求 {calls} 次却落了 {len(lines)} 行"
        character = [r for r in records if r.get("prompt_path") == "character"]
        assert len(character) == 1, f"一轮回话应恰有一行 character 路径，实际 {len(character)}"
        record = character[0]
        assert "coarse" in record["segment_attribution"]
        assert record["audience_scope"] == "user:777"
        assert record["sections"], "至少要有 system/user 段"
        assert any(s["name"] == "user" for s in record["sections"])
        assert record["scope_hash"], "受众在场时 scope_hash 不该为空"

        line = next(line for line in lines if record["segments_sha256"] in line)
        match = TRACE_RE.search(line)
        assert match is not None, line[:200]
        trace_id, segments_sha = match.group(1), match.group(2)
        assert trace_id and trace_id != "-", "trace_id 不能缺（它就是这一轮的 route_id）"
        assert segments_sha == record["segments_sha256"]
        assert re.search(M2_PATTERN, line) is not None

    async def test_trace_failure_never_breaks_the_turn(self, tmp_path, caplog, monkeypatch) -> None:
        import app.sandbox.prompt_trace as prompt_trace

        def boom(*args, **kwargs):
            raise RuntimeError("trace boom")

        monkeypatch.setattr(prompt_trace, "record_prompt_trace", boom)
        provider = MockAIProvider(behaviors={"A": ["照样回"]})
        bot = await make_character_bot(tmp_path, provider, models=["A"])
        try:
            with caplog.at_level(logging.INFO):
                await bot.event_bus.emit(private_event("在吗", user_id=778))
                await bot.conversation.wait_idle()
            assert bot.adapter.sent_texts() == ["照样回"]  # type: ignore[attr-defined]
        finally:
            await bot.shutdown()
        assert _trace_lines(caplog) == [], "追踪失败时不该半行输出"
        # 但**不许静默**：失败必须至少 WARNING 并带原因（之前它藏在 debug 里）。
        warnings = [
            r.getMessage()
            for r in caplog.records
            if "failed to emit trace" in (r.getMessage() or "")
        ]
        assert warnings, "追踪失败必须留下 WARNING"
        assert all(
            r.levelno >= logging.WARNING
            for r in caplog.records
            if "failed to emit trace" in (r.getMessage() or "")
        )


class TestSandboxPathUnchanged:
    async def test_conversation_log_uses_the_shared_format(self, tmp_path, caplog) -> None:
        """沙盒路径也走同一个 ``log_record``：两面格式漂移正是 M2 恒 0 命中的由来。"""
        from tests.test_sandbox_conversation import make_engine, make_sandbox, proposal, turn
        from tests.test_sandbox_memory_foundation import Clock, make_db

        db = await make_db(tmp_path)
        engine, _provider = make_engine([proposal(text="在的。")])
        runtime = await make_sandbox(db=db, clock=Clock(), engine=engine)
        try:
            with caplog.at_level(logging.INFO):
                await turn(runtime, message="在吗", actor_id="2001")
        finally:
            await runtime.shutdown()
            await db.close()

        lines = _trace_lines(caplog)
        assert lines
        assert TRACE_RE.search(lines[-1]) is not None, lines[-1][:200]
