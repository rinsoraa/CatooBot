"""OI-01 根因修复 + manifest 扩面（2026-11-03 生产实测后）。

两个事实驱动本文件：

1. **生产那轮群 @ 消息没有 prompt trace 行**，根因是工具循环在 `app/tools/router.py` 里
   直接调 `engine.chat`，绕过了 `CharacterRuntime._traced_chat`。全仓 `engine.chat` 有二十
   多个调用点，靠逐个包必然再漏——所以埋点上移到 `AIEngine.chat`，**默认发射**：
   只有测试用 `request.metadata["prompt_trace"] = False` 关掉（opt-out）。opt-in 只是把
   漏洞从“调用点”搬到“标记”，新加一个调用点照样漏；
2. `app_manifest` 只遍历 `app/**/*.py`，**真实入口** `plugins/chat/plugin.py` 不在其中，
   所以“线上字节可复算”只覆盖了一半。新增 `source_manifest` 覆盖 `app/** + plugins/**`，
   旧 `app_manifest` 语义保持不变（避免旧证据件含义漂移）。
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from app.ai.engine import AIEngine
from app.ai.models import AIRequest, ChatMessage
from app.config.settings import AIConfig
from app.utils.manifest import app_manifest, source_manifest

ROOT = Path(__file__).resolve().parent.parent
TRACE_RE = re.compile(r"\[PromptTrace\] prompt_trace trace_id=(\S+) segments_sha256=(\S+)")


def _engine() -> AIEngine:
    return AIEngine(AIConfig(enabled=False, models=[]), providers={})


def _request(**metadata) -> AIRequest:
    return AIRequest(
        messages=[ChatMessage.system("系统提示"), ChatMessage.user("在吗")],
        temperature=0.1,
        metadata=metadata,
    )


def _trace_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "[PromptTrace]" in r.getMessage()]


class TestEngineLevelTrace:
    def test_emits_one_line_for_a_flagged_request(self, caplog) -> None:
        engine = _engine()
        with caplog.at_level(logging.INFO):
            engine._maybe_trace(  # noqa: SLF001
                _request(
                    prompt_trace=True,
                    purpose="tool_turn",
                    trace_id="rt_abc",
                )
            )
        lines = _trace_lines(caplog)
        assert len(lines) == 1
        match = TRACE_RE.search(lines[0])
        assert match is not None and match.group(1) == "rt_abc"
        assert '"purpose":"tool_turn"' in lines[0]
        assert '"prompt_path":"engine"' in lines[0]

    def test_emits_by_default_without_any_flag(self, caplog) -> None:
        """不设任何标记也必须发射——这正是 opt-in 会漏掉的那条路。"""
        engine = _engine()
        with caplog.at_level(logging.INFO):
            engine._maybe_trace(_request(purpose="memory_extraction"))  # noqa: SLF001
        lines = _trace_lines(caplog)
        assert len(lines) == 1, f"默认必须发射，实际 {len(lines)} 行"
        assert '"purpose":"memory_extraction"' in lines[0]

    def test_silent_only_when_explicitly_disabled(self, caplog) -> None:
        """唯一安静的情况：显式 ``prompt_trace=False``（只有测试会这么写）。"""
        engine = _engine()
        with caplog.at_level(logging.INFO):
            engine._maybe_trace(_request(prompt_trace=False, purpose="character_turn"))  # noqa: SLF001
        assert _trace_lines(caplog) == []

    def test_audience_scope_produces_a_scope_hash(self, caplog) -> None:
        engine = _engine()
        with caplog.at_level(logging.INFO):
            engine._maybe_trace(  # noqa: SLF001
                _request(
                    prompt_trace=True,
                    purpose="character_turn",
                    trace_id="rt_x",
                    audience_scope="group:91001",
                )
            )
        line = _trace_lines(caplog)[-1]
        assert '"audience_scope":"group:91001"' in line
        scope_hash = re.search(r'"scope_hash":"([0-9a-f]*)"', line)
        assert scope_hash is not None and scope_hash.group(1), "受众在场时 scope_hash 不该为空"

    def test_failure_is_warning_not_silent(self, caplog, monkeypatch) -> None:
        """观测失败必须至少 WARNING 并带原因——生产上它曾静默在 debug。"""
        import app.sandbox.prompt_trace as prompt_trace

        def boom(*args, **kwargs):
            raise RuntimeError("trace boom")

        monkeypatch.setattr(prompt_trace, "record_prompt_trace", boom)
        engine = _engine()
        with caplog.at_level(logging.WARNING):
            engine._maybe_trace(_request(prompt_trace=True, purpose="character_turn"))  # noqa: SLF001
        messages = [r.getMessage() for r in caplog.records]
        assert any("failed to emit trace" in m for m in messages), messages
        assert any("observability degraded" in m for m in messages)


class TestEngineIsTheOnlyRequestPath:
    def test_engine_internal_dispatch_exists_only_in_chat(self) -> None:
        """File-level allowlisting cannot hide another internal dispatch path."""
        import ast

        tree = ast.parse((ROOT / "app" / "ai" / "engine.py").read_text(encoding="utf-8"))
        engine = next(
            node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "AIEngine"
        )
        owners = []
        for method in engine.body:
            if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(method):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and ast.unparse(node.func) == "self.router.chat"
                ):
                    owners.append(method.name)
        assert owners == ["chat"], f"Untraced internal dispatch paths: {owners}"

    async def test_unmarked_session_uses_real_traced_entry(self, caplog) -> None:
        """Real session context + engine/router; only the provider is mocked."""
        from tests.ai_mocks import MockAIProvider

        provider = MockAIProvider(behaviors={"A": ["first reply", "second reply"]})
        engine = AIEngine(
            AIConfig(enabled=True, models=[{"name": "A", "provider": "mock", "model": "A"}]),
            providers={"mock": provider},
        )
        try:
            with caplog.at_level(logging.INFO):
                first = await engine.chat_in_session("synthetic-session", "first message")
                second = await engine.chat_in_session("synthetic-session", "second message")
            lines = [
                record.getMessage()
                for record in caplog.records
                if TRACE_RE.search(record.getMessage())
            ]
            assert first.content == "first reply" and second.content == "second reply"
            assert len(lines) == provider.call_count() == 2
            assert len(provider.calls[1]["messages"]) > len(provider.calls[0]["messages"])
            history = await engine.conversations.get_context("synthetic-session")
            assert [message.content for message in history] == [
                "first message",
                "first reply",
                "second message",
                "second reply",
            ]
        finally:
            await engine.close()

    def test_engine_default_is_opt_out(self) -> None:
        """默认必须发射；谁把默认改回 opt-in，这条就红（2026-11-03 裁定）。"""
        source = (ROOT / "app" / "ai" / "engine.py").read_text(encoding="utf-8")
        assert 'metadata.get("prompt_trace") is False' in source, "引擎必须只在显式 False 时关闭"
        assert 'if not metadata.get("prompt_trace")' not in source, (
            "不得退回 opt-in（靠调用方打标记）"
        )

    def test_tool_router_needs_no_flag(self) -> None:
        """工具循环不再自己打标记：它靠引擎默认发射（漏标记也不再漏证据）。"""
        source = (ROOT / "app" / "tools" / "router.py").read_text(encoding="utf-8")
        assert '"prompt_trace": True' not in source, "router 不该再用开关，默认发射就够了"
        calls = re.findall(r"engine\.chat\(\s*AIRequest\((.*?)\)\s*\)", source, re.S)
        assert calls, "没有找到 router 里的 engine.chat 调用"
        for call in calls:
            assert "metadata=" in call, f"这些调用必须带归属元数据（purpose/trace_id）：{call}"

    def test_no_second_private_request_path(self) -> None:
        """除引擎与真实分发层外，不得再有直接发请求的私路。

        两项豁免写明理由，不做无声放行：WebUI 的“测试这个模型/凭据自检”必须**打靶**
        到指定 provider，走引擎会被故障转移和冷却改写语义——那是诊断，不是对话回合。
        """
        allowed = {
            "app/ai/engine.py",  # 引擎入口本身
            "app/ai/router.py",  # 唯一真正发请求的地方（provider.chat）
            "app/web/api/credentials.py",  # 凭据自检：必须打靶，不走故障转移
            "app/web/services/ai_admin.py",  # WebUI「测试这个模型」按钮，同上
        }
        offenders = []
        for path in sorted((ROOT / "app").rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if rel in allowed:
                continue
            text = path.read_text(encoding="utf-8")
            if re.search(r"\.router\.chat\(", text) or re.search(r"\bprovider\.chat\(", text):
                offenders.append(rel)
        assert offenders == [], f"绕过引擎入口的私路：{offenders}"


class TestSourceManifestCoversPlugins:
    def test_counts_and_covers_plugins(self) -> None:
        app_digest, app_count = app_manifest()
        source_digest, source_count = source_manifest()
        plugins = list((ROOT / "plugins").rglob("*.py"))
        assert source_count == app_count + len(plugins)
        assert source_digest != app_digest

    def test_changing_a_plugin_changes_the_digest(self, tmp_path) -> None:
        tree = tmp_path / "tree"
        (tree / "app").mkdir(parents=True)
        (tree / "plugins").mkdir(parents=True)
        (tree / "app" / "a.py").write_text("x = 1\n", encoding="utf-8")
        plugin = tree / "plugins" / "p.py"
        plugin.write_text("y = 1\n", encoding="utf-8")
        before = source_manifest(tree)[0]
        plugin.write_text("y = 2\n", encoding="utf-8")
        assert source_manifest(tree)[0] != before

    def test_app_manifest_semantics_unchanged(self, tmp_path) -> None:
        """旧语义必须保持：`app_manifest` 只算 app/**，不因 plugins 变化而变。"""
        tree = tmp_path / "tree2"
        (tree / "app").mkdir(parents=True)
        (tree / "plugins").mkdir(parents=True)
        (tree / "app" / "a.py").write_text("x = 1\n", encoding="utf-8")
        (tree / "plugins" / "p.py").write_text("y = 1\n", encoding="utf-8")
        before = app_manifest(tree)[0]
        (tree / "plugins" / "p.py").write_text("y = 2\n", encoding="utf-8")
        assert app_manifest(tree)[0] == before
