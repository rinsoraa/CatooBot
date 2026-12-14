"""V35-01 reply-chain repair (§53/§55): a rejected proposal is visible and gets one repair turn.

Real baseline shape: the model answered (HTTP 200, tokens spent, an ``ai_usage``
row written) but the private turn ended ``mode=silent reason=llm_unavailable_or_invalid``
and nothing reached the outbound queue. The cause was structural —
``_ask_model`` collapsed every ``_parse`` exit into one silent ``None``, so the
operator could not tell a fenced answer from a truncated prompt.

These tests pin the three repairs and the unchanged contract:

* every rejection leaves a stable code in a **structure-only** WARN (length,
  fence flag, decode message) — never the model's text, never the inbound text;
* one harder repair turn (temperature 0, explicit "one JSON object" instruction)
  may still produce a proposal; if it fails too, the turn stays silent;
* the prompt's context block is trimmed item-by-item and is always a complete
  JSON object — it is never sliced mid-structure;
* §15/§16 did not move: a chatty answer is still refused, never sent as text.
"""

from __future__ import annotations

import json
import logging

import pytest

from app.ai.models import AIRequest, AIResponse
from app.sandbox.conversation import (
    REPAIR_INSTRUCTION,
    ConversationRuntime,
    ConversationTurn,
)
from tests.test_sandbox_conversation import make_engine, make_sandbox, proposal, turn
from tests.test_sandbox_memory_foundation import Clock, make_db

LOG_NAME = "CatooBot.Sandbox"
REJECTED = "[Conversation] proposal rejected"


class Capturing:
    """A mock script item: answers with ``content`` and keeps the request it saw."""

    def __init__(self, content: str) -> None:
        self.content = content
        self.requests: list[AIRequest] = []

    def __call__(self, request: AIRequest) -> AIResponse:
        self.requests.append(request)
        return AIResponse(content=self.content, model=request.model or "A", provider="mock")


def rejections(caplog: pytest.LogCaptureFixture) -> list[dict]:
    """Every structure-only rejection payload this turn logged."""
    found: list[dict] = []
    for record in caplog.records:
        if record.name != LOG_NAME or not str(record.msg).startswith(REJECTED):
            continue
        # one ``%s`` with a dict makes logging keep the dict itself in ``args``
        payload = record.args
        if isinstance(payload, dict):
            found.append(payload)
        elif isinstance(payload, tuple) and payload and isinstance(payload[0], dict):
            found.append(payload[0])
    return found


def warn_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == LOG_NAME]


async def one_turn(tmp_path, scripts, *, message="在吗", actor_id="9901", **kwargs):  # type: ignore[no-untyped-def]
    """Run exactly one conversation turn against a scripted provider."""
    db = await make_db(tmp_path)
    clock = Clock()
    engine, provider = make_engine(scripts)
    runtime = await make_sandbox(db=db, clock=clock, engine=engine, **kwargs)
    try:
        response = await turn(runtime, message=message, actor_id=actor_id)
        return response, provider
    finally:
        await runtime.shutdown()
        await db.close()


FENCED = "```json\n" + proposal(text="在的。") + "\n```"
PREAMBLE = "好的，这是回复：" + proposal(text="在的。")
TRAILING = proposal(text="在的。") + " 就这些。"


# --------------------------------------------------------- the contract itself


class TestParseNamesItsReason:
    """``_parse_with_reason`` — one stable code per exit, contract unchanged."""

    @pytest.mark.parametrize(
        ("raw", "code"),
        [
            ("", "empty_output"),
            ("   \n\t ", "empty_output"),
            (FENCED, "not_single_object"),
            (PREAMBLE, "not_single_object"),
            (TRAILING, "not_single_object"),
            ('["reply"]', "not_single_object"),
            ('"reply"', "not_single_object"),
            ('{"mode": "reply", "text": "在的。", }', "decode_error"),
            ('{"mode": "reply", "text": "在的。", "confidence": NaN}', "decode_error"),
            ('{"confidence": "abc"}', "schema_invalid"),
        ],
    )
    def test_each_exit_has_a_code(self, raw: str, code: str) -> None:
        parsed, got = ConversationRuntime._parse_with_reason(raw)
        assert parsed is None
        assert got.startswith(code)

    def test_a_valid_object_has_no_code(self) -> None:
        parsed, got = ConversationRuntime._parse_with_reason(proposal(text="在的。"))
        assert parsed is not None and got == ""

    def test_the_compatibility_wrapper_still_refuses(self) -> None:
        assert ConversationRuntime._parse(FENCED) is None
        assert ConversationRuntime._parse(proposal()) is not None

    def test_a_decode_message_carries_no_model_text(self) -> None:
        raw = '{"mode": "reply", "text": "SECRET-MARKER", }'
        parsed, got = ConversationRuntime._parse_with_reason(raw)
        assert parsed is None
        assert got.startswith("decode_error")
        assert "SECRET-MARKER" not in got


# ------------------------------------------------------- the failure is visible


class TestRejectionIsVisible:
    async def test_an_unparseable_answer_warns_with_a_code(self, tmp_path, caplog) -> None:  # type: ignore[no-untyped-def]
        caplog.set_level(logging.WARNING)
        response, provider = await one_turn(tmp_path, [Capturing("好的没问题，我马上就来！")])
        assert response.mode == "silent" and response.source == "fallback"
        # the contract did not move: prose is still not a reply
        assert response.text == ""
        # one repair attempt was made (the script repeats its last item)
        assert provider.call_count() == 2
        logged = rejections(caplog)
        assert logged, "a rejected proposal must leave a WARN"
        first = logged[0]
        assert first["code"] == "not_single_object"
        assert first["len"] == len("好的没问题，我马上就来！")
        assert first["fenced"] is False
        assert first["starts_brace"] is False and first["ends_brace"] is False

    async def test_a_fenced_answer_names_the_fence(self, tmp_path, caplog) -> None:  # type: ignore[no-untyped-def]
        caplog.set_level(logging.WARNING)
        await one_turn(tmp_path, [Capturing(FENCED)])
        first = rejections(caplog)[0]
        assert first["code"] == "not_single_object"
        assert first["fenced"] is True

    async def test_a_decode_error_keeps_its_own_message(self, tmp_path, caplog) -> None:  # type: ignore[no-untyped-def]
        caplog.set_level(logging.WARNING)
        await one_turn(tmp_path, [Capturing('{"mode": "reply", "text": "在的。", }')])
        first = rejections(caplog)[0]
        assert first["code"].startswith("decode_error")
        assert first["starts_brace"] is True and first["ends_brace"] is True

    async def test_a_schema_mismatch_is_named(self, tmp_path, caplog) -> None:  # type: ignore[no-untyped-def]
        caplog.set_level(logging.WARNING)
        await one_turn(tmp_path, [Capturing('{"confidence": "abc"}')])
        assert rejections(caplog)[0]["code"] == "schema_invalid"

    async def test_the_warn_never_contains_the_model_or_user_text(self, tmp_path, caplog) -> None:  # type: ignore[no-untyped-def]
        """§53: structure only — length, fence flag, decode message, no bodies."""
        caplog.set_level(logging.WARNING)
        secret_answer = "SECRET-ANSWER-MARKER 在的呀"
        await one_turn(
            tmp_path,
            [Capturing(secret_answer)],
            message="SECRET-USER-MARKER 在吗",
        )
        text = caplog.text
        assert "SECRET-ANSWER-MARKER" not in text
        assert "SECRET-USER-MARKER" not in text
        assert rejections(caplog), "structure was logged"


# ------------------------------------------------------------- one repair turn


class TestOneRepairTurn:
    async def test_a_valid_first_answer_costs_exactly_one_call(self, tmp_path, caplog) -> None:  # type: ignore[no-untyped-def]
        """The happy path must not pay for the repair machinery."""
        caplog.set_level(logging.WARNING)
        response, provider = await one_turn(tmp_path, [Capturing(proposal(text="在的。"))])
        assert response.mode == "reply" and response.text == "在的。"
        assert provider.call_count() == 1
        assert rejections(caplog) == []
        assert "proposal repaired" not in " ".join(warn_messages(caplog))

    @pytest.mark.parametrize(
        ("bad", "name"),
        [(FENCED, "fenced"), (PREAMBLE, "preamble"), (TRAILING, "trailing")],
    )
    async def test_a_format_rejection_is_repaired(self, tmp_path, bad: str, name: str) -> None:  # type: ignore[no-untyped-def]
        broken, good = Capturing(bad), Capturing(proposal(text="在的呀。"))
        response, provider = await one_turn(tmp_path, [broken, good])
        assert response.mode == "reply", name
        assert response.text == "在的呀。"
        assert provider.call_count() == 2
        # the repair turn is a *harder ask*, not a relaxed contract
        assert len(broken.requests) == 1 and len(good.requests) == 1
        first, second = broken.requests[0], good.requests[0]
        assert first.temperature == pytest.approx(0.6)
        assert second.temperature == 0.0
        assert second.metadata["purpose"] == "conversation_response_repair"
        assert second.metadata["turn_id"] == first.metadata["turn_id"]
        assert second.messages[-1].content == REPAIR_INSTRUCTION
        assert second.messages[-2].role == "assistant"
        assert second.messages[-2].content == bad[:2000]
        assert len(second.messages) == len(first.messages) + 2

    async def test_an_empty_output_is_repaired_without_an_assistant_turn(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        empty, good = Capturing(""), Capturing(proposal(text="刚在呢。"))
        response, _provider = await one_turn(tmp_path, [empty, good])
        assert response.mode == "reply"
        first, second = empty.requests[0], good.requests[0]
        assert second.messages[-1].content == REPAIR_INSTRUCTION
        assert len(second.messages) == len(first.messages) + 1  # nothing to echo back

    async def test_two_failures_end_silent_with_two_codes(self, tmp_path, caplog) -> None:  # type: ignore[no-untyped-def]
        caplog.set_level(logging.WARNING)
        response, provider = await one_turn(tmp_path, [Capturing(FENCED), Capturing(PREAMBLE)])
        assert response.mode == "silent" and response.source == "fallback"
        assert response.text == ""
        assert provider.call_count() == 2
        logged = rejections(caplog)
        assert logged[0]["code"] == "not_single_object"
        assert logged[-1]["code"].startswith("repair_failed(")
        assert logged[-1]["first_code"] == "not_single_object"
        assert "proposal repaired" not in " ".join(warn_messages(caplog))

    async def test_a_repaired_answer_is_still_validated(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """The repair does not bypass §56: empty text is still rejected."""
        response, provider = await one_turn(
            tmp_path,
            [Capturing(FENCED), Capturing(proposal(text="   "))],
        )
        assert provider.call_count() == 2
        assert response.mode == "silent" and response.reason == "empty_text"

    async def test_prose_is_never_sent_as_a_reply(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        response, _provider = await one_turn(tmp_path, [Capturing("在的在的！我刚忙完。")])
        assert response.mode == "silent" and response.text == ""


# ---------------------------------------------------------- provider trouble


class TestProviderTrouble:
    async def test_a_first_call_exception_warns_once_and_does_not_repair(
        self, tmp_path, caplog
    ) -> None:  # type: ignore[no-untyped-def]
        caplog.set_level(logging.INFO)
        response, provider = await one_turn(tmp_path, [RuntimeError("provider down")])
        assert response.mode == "silent" and response.reason == "llm_unavailable_or_invalid"
        assert provider.call_count() == 1  # a network failure is not a format failure
        logged = rejections(caplog)
        assert logged and logged[0]["code"] == "model_exception"
        assert "model unavailable" in " ".join(warn_messages(caplog))

    async def test_a_repair_call_exception_warns_with_its_own_code(self, tmp_path, caplog) -> None:  # type: ignore[no-untyped-def]
        caplog.set_level(logging.WARNING)
        response, provider = await one_turn(tmp_path, [Capturing(FENCED), RuntimeError("boom")])
        assert response.mode == "silent"
        assert provider.call_count() == 2
        codes = [payload["code"] for payload in rejections(caplog)]
        assert codes == ["not_single_object", "model_exception_repair"]


# ------------------------------------------------------------- input-side trim

BUDGET = ConversationRuntime.PROMPT_CONTEXT_CHARS


def _conversation() -> ConversationRuntime:
    """No runtime needed: ``_fit_context`` / ``_build_prompt`` only read config."""
    return ConversationRuntime(None, clock=lambda: 0.0)


def _turn(message: str = "在吗") -> ConversationTurn:
    return ConversationTurn(
        turn_id="turn_budget",
        message_text=message,
        world_revision=3,
        cognitive_revision=5,
    )


class _FakeContext:
    """The three attributes ``_build_prompt`` reads off ``CognitiveContext``."""

    current_action = "idle"
    current_location = "家"

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def as_prompt_payload(self) -> dict:
        return self._payload


def _payload(*, memories=(), experiences=(), person=None, line="下午在家，刚打完一局") -> dict:
    return {
        "character_id": "char_test",
        "world_line": line,
        "current_world": {
            "world_revision": 3,
            "cognitive_revision": 5,
            "line": line,
            "action": "idle",
            "location": "家",
        },
        "person": person if person is not None else {"display_name": "杏仁罐头", "person_id": "p1"},
        "social_situation": {
            "relationship": {"relation_type": "friend", "closeness": 0.4},
            "open_commitments": [],
            "recent_shared_experiences": [],
            "relevant_shared_memories": [],
        },
        "memories": [{"memory_id": index, "text": text} for index, text in enumerate(memories)],
        "experiences": [
            {"id": f"exp_{index}", "text": text} for index, text in enumerate(experiences)
        ],
    }


def _blob_json(prompt: str) -> dict:
    """The context document the model actually receives — must always parse."""
    return json.loads(prompt.rsplit("当前上下文：", 1)[1])


class TestContextBudgetTrim:
    def test_a_small_context_is_untouched(self) -> None:
        shaped, meta = _conversation()._fit_context(
            {
                "current_world": {"line": "下午在家"},
                "person": {"display_name": "杏仁罐头"},
                "social_situation": {"relationship": {"closeness": 0.4}},
                "memories": [{"memory_id": 1, "text": "一起打过游戏"}],
                "experiences": [{"id": "exp_1", "text": "看了一场雨"}],
                "allowed_modes": ["reply"],
                "action_candidates": [],
            }
        )
        assert meta["truncated"] is False and meta["omitted"] == {}
        assert "context_budget" not in shaped
        assert len(json.dumps(shaped, ensure_ascii=False)) == meta["used"]

    def test_experiences_are_trimmed_before_memories(self) -> None:
        """TRIM_ORDER: the least-precious list goes first, whole items only."""
        blob = _payload(
            memories=["记" * 40] * 20,
            experiences=["事" * 100] * 40,
            person={"display_name": "杏仁罐头"},
        )
        shaped, meta = _conversation()._fit_context(blob)
        assert meta["truncated"] is True
        assert len(shaped["experiences"]) < 40
        assert meta["omitted"]["experiences"] == 40 - len(shaped["experiences"])
        assert len(shaped["memories"]) == 20  # untouched: experiences went first
        assert "memories" not in meta["omitted"]

    def test_memories_are_trimmed_from_the_tail_and_ordered(self) -> None:
        blob = _payload(memories=["记" * 300] * 10)
        shaped, meta = _conversation()._fit_context(blob)
        kept = [row["memory_id"] for row in shaped["memories"]]
        assert 0 < len(kept) < 10
        assert kept == list(range(len(kept)))  # best-first prefix survives
        assert len(json.dumps(shaped, ensure_ascii=False)) <= BUDGET
        assert shaped["context_budget"]["truncated"] is True
        assert shaped["context_budget"]["limit"] == BUDGET

    def test_the_social_situation_structure_survives(self) -> None:
        blob = _payload(memories=["记" * 300] * 10, experiences=["事" * 200] * 10)
        shaped, _meta = _conversation()._fit_context(blob)
        situation = shaped["social_situation"]
        assert set(situation) >= {
            "relationship",
            "open_commitments",
            "recent_shared_experiences",
            "relevant_shared_memories",
        }
        assert situation["relationship"] == {"relation_type": "friend", "closeness": 0.4}

    def test_the_person_is_dropped_when_lists_are_not_enough(self) -> None:
        blob = _payload(person={"display_name": "杏仁罐头", "bio": "x" * 3000})
        shaped, meta = _conversation()._fit_context(blob)
        assert shaped["person"] == {}
        assert meta["omitted"]["person"] == 1

    def test_a_huge_world_line_is_shortened_last(self) -> None:
        blob = _payload(line="雨" * 4000)
        shaped, meta = _conversation()._fit_context(blob)
        assert shaped["person"] == {}  # persona text goes before the world line
        assert len(shaped["current_world"]["line"]) == 200
        assert meta["omitted"]["current_world.line"] == 1

    def test_the_input_payload_is_never_mutated(self) -> None:
        blob = _payload(memories=["记" * 300] * 10)
        before = json.loads(json.dumps(blob))
        _conversation()._fit_context(blob)
        assert blob == before

    def test_the_prompt_context_is_always_one_json_object(self) -> None:
        """The old code sliced the serialized blob and cut the document in half."""
        blob = _payload(memories=["记" * 400] * 60, experiences=["事" * 200] * 40)
        prompt = _conversation()._build_prompt(_turn(), _FakeContext(blob), 3, ["play_gaming"])
        document = _blob_json(prompt)  # raises if the JSON was cut mid-structure
        assert document["context_budget"]["truncated"] is True
        assert len(json.dumps(document, ensure_ascii=False)) <= BUDGET
        assert "在吗" in prompt  # the message itself still reaches the model

    def test_a_small_prompt_carries_no_budget_banner(self) -> None:
        prompt = _conversation()._build_prompt(_turn(), _FakeContext(_payload()), 3, [])
        document = _blob_json(prompt)
        assert "context_budget" not in document

    def test_an_oversized_single_item_is_dropped_whole_never_cut(self) -> None:
        """Known limitation: whole-item trimming cannot shrink one giant item.

        A single memory longer than the whole budget is dropped *whole* — never
        cut in half — so the document stays valid and the budget holds, but that
        memory is lost apart from the omission count. A per-item text cap is the
        follow-up; recorded here so the gap is visible instead of silent.
        """
        blob = _payload(memories=["记" * 5000])
        prompt = _conversation()._build_prompt(_turn(), _FakeContext(blob), 3, [])
        document = _blob_json(prompt)
        assert document["memories"] == []
        assert document["context_budget"]["omitted"]["memories"] == 1
        assert len(json.dumps(document, ensure_ascii=False)) <= BUDGET
