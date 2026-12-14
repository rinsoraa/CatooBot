"""Scope-safe context through an actual bounded tool loop (Mock/Fake only)."""

import json

from app.ai.models import ChatMessage
from app.character.turn import TurnOrigin
from app.continuity.scope import ContinuityScope, ContinuityVisibility
from app.tools.builtins.time import TimeTool
from app.tools.models import ToolContext
from tests.test_chat_integration import make_character_bot
from tests.test_continuity_scope_security import CapturingProvider, request_text
from tests.test_tools import make_orchestrator


async def test_scoped_context_survives_actual_bounded_tool_round_trip(tmp_path):
    provider = CapturingProvider({"A": ["合成文本"]})
    bot = await make_character_bot(tmp_path, provider, models=["A"])
    bot.character.extractor = None
    engine = database = None
    try:
        a = ContinuityScope.resolve("private:111111111", 111111111)
        b = ContinuityScope.resolve("private:222222222", 222222222)
        assert a is not None and b is not None
        for scope, marker in ((a, "PRIVATE-A-TOOL-SECRET"), (b, "VALID-B-TOOL-CONTEXT")):
            assert await bot.continuity.record_context(
                "current_interest",
                marker,
                scope=scope,
                visibility=ContinuityVisibility.PRIVATE_CONVERSATION,
                source="synthetic_scope_test",
            )
        view = await bot.continuity.context_for(b)
        await bot.character.respond(
            b.session_id,
            b.user_id,
            "现在几点了",
            turn_origin=TurnOrigin.USER,
            continuity=view,
        )
        messages = [ChatMessage.model_validate(m) for m in provider.requests[-1]["messages"]]
        tool_path = tmp_path / "tools"
        tool_path.mkdir()
        orchestrator, engine, database, _ = await make_orchestrator(
            tool_path,
            [TimeTool()],
            [],
        )
        captured = CapturingProvider(
            {
                "A": [
                    json.dumps({"tool_call": {"name": "time", "arguments": {}}}),
                    "合成工具回合完成",
                ]
            }
        )
        engine._providers["mock"] = captured  # noqa: SLF001 - test-bound provider only
        text, results = await orchestrator.run(
            engine,
            messages,
            context=ToolContext(session_id=b.session_id, user_id=b.user_id),
            query="现在几点了",
        )
        assert text == "合成工具回合完成"
        assert len(results) == 1 and results[0].success
        assert len(captured.requests) == 2
        for request in captured.requests:
            whole = request_text(request)
            assert "PRIVATE-A-TOOL-SECRET" not in whole
            assert "VALID-B-TOOL-CONTEXT" in whole
        assert "time" in captured.all_text() and "arguments" in captured.all_text()
        (tmp_path / "scope_tool_request_snapshot.json").write_text(
            json.dumps(
                {
                    "level": "ACTUAL_BOUNDED_TOOL_LOOP_MOCK_PROVIDER",
                    "requests": captured.requests,
                    "foreign_marker_occurrences": 0,
                    "allowed_context_retained": True,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    finally:
        if engine is not None:
            await engine.close()
        if database is not None:
            await database.close()
        await bot.shutdown()
