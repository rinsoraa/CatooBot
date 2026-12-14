"""DEV01B2 reply-delivery consistency (delivery + turn lifecycle), all fake.

Snapshot: written against the DEV01B2 production surface as landed at the time of
writing — app.conversation.models.ConfirmedDelivery/DeliveryResult/DeliveryCancelled,
MessageDelivery.deliver_result, ResponsePlan(steps/chunks), ChatPlugin turn flow.

Invariants asserted here (spec DEV-01B-2):
* the ACK is the only evidence: history, feedback, extraction and continuity may
  only use CONFIRMED content, never the generated plan;
* an unacknowledged / exception / cancelled send stays UNKNOWN and is never retried;
* a confirmed prefix is factual history but is NOT learning;
* a send success whose history persistence fails is a separate UNKNOWN and is
  never re-sent;
* generation cleanup happens on every path, so wait_idle is always bounded and
  the next turn is normal.

Fake-only: FakeAdapter subclasses + MockAIProvider + temp SQLite; no network, no
real QQ/Provider, no .env/config/data reads, no real sleeps (barriers/events).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.ai.errors import RateLimitError
from app.behavior.models import ResponsePlan, ResponseStep
from app.conversation.models import DeliveryCancelled, DeliveryResult
from app.response.delivery import DeliveryTarget, MessageDelivery
from tests.ai_mocks import MockAIProvider
from tests.conftest import FakeAdapter, make_bot
from tests.test_chat_integration import attach_ai

USER = 111111111
GROUP = 333333333
SESSION_PRIVATE = f"private:{USER}"


# --------------------------------------------------------------------------
# fake senders
# --------------------------------------------------------------------------
class ScriptedAdapter(FakeAdapter):
    """FakeAdapter whose send outcomes are scripted; counts only real ACKs.

    Script items: int (message_id), "raise:<name>" (connection error), "block"
    (waits for release, used by the cancellation case), or a dict returned by
    the fake OneBot layer verbatim.
    """

    def __init__(self, script: list[Any] | None = None, *, self_id: int = 10001) -> None:
        super().__init__(self_id=self_id)
        self.script: list[Any] = list(script or [])
        self.accepted: list[str] = []  # texts actually acknowledged
        self.attempts = 0
        self.release = asyncio.Event()

    def _next(self) -> Any:
        self.attempts += 1
        if not self.script:
            return 4200 + self.attempts
        return self.script.pop(0)

    @staticmethod
    def _text_of(params: dict[str, Any] | None) -> str:
        message = (params or {}).get("message")
        if isinstance(message, str):
            return message
        if isinstance(message, list):
            return "".join(
                str(seg.get("data", {}).get("text", "")) for seg in message if isinstance(seg, dict)
            )
        return ""

    async def call_api(
        self, action: str, params: dict[str, Any] | None = None, timeout: float | None = None
    ) -> Any:
        if action not in ("send_private_msg", "send_group_msg"):
            return await super().call_api(action, params, timeout)
        outcome = self._next()
        if outcome == "block":
            await self.release.wait()  # released by teardown only
            return {"message_id": -1}
        if isinstance(outcome, str) and outcome.startswith("raise:"):
            raise RuntimeError(outcome.split(":", 1)[1])
        if isinstance(outcome, dict):
            return outcome
        if isinstance(outcome, int) and outcome > 0:
            self.accepted.append(self._text_of(params))
        return {"message_id": outcome}


class FakeMedia:
    """Minimal MediaRuntime stand-in: one attachment always builds one message."""

    def __init__(self, *, build: bool = True) -> None:
        self._build = build

    def build_message(self, attachment: Any):
        from app.message.message import Message

        return Message.from_onebot([{"type": "image", "data": {}}] if self._build else [])


class SpyExtractor:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    async def schedule(self, *args: Any, **kwargs: Any) -> None:
        # plugins/chat/plugin.py passes parent_trace_id= as a keyword (traceability);
        # the spy must accept keywords or the post-reply callback raises.
        self.calls.append(tuple(str(a) for a in args))


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def delivery(bot, *, sleep=None) -> MessageDelivery:
    return MessageDelivery(bot, sleep=sleep)


def private() -> DeliveryTarget:
    return DeliveryTarget(user_id=USER)


def plan_of(*texts: str, delay: float = 0.0) -> ResponsePlan:
    return ResponsePlan(chunks=list(texts), delay=delay)


def plan_steps(*steps: ResponseStep) -> ResponsePlan:
    return ResponsePlan(steps=list(steps))


def current_sequence(*values: bool):
    queue = list(values)

    def is_current() -> bool:
        if queue:
            return queue.pop(0)
        return values[-1] if values else True

    return is_current


async def plugin_bot(tmp_path, adapter: FakeAdapter, provider: MockAIProvider):
    """Same wiring as make_character_bot, but with an injected fake adapter."""
    bot = make_bot(tmp_path, adapter)
    attach_ai(bot, provider, ["A"])
    await bot.database.connect()
    bot.event_bus.on("message", bot.core_router.on_message)
    await bot.plugins.load_all()
    await bot.continuity.start()
    bot.config.conversation.debounce.direct_message_ms = 20
    bot.config.conversation.debounce.group_message_ms = 30
    bot.character.extractor = None
    return bot


class HistorySpy:
    def __init__(self, bot) -> None:
        self.user: list[str] = []
        self.assistant: list[str] = []
        conversations = bot.ai.conversations
        self._u = conversations.append_user_message
        self._a = conversations.append_assistant_message

        async def user_message(session_id: str, text: str) -> None:
            self.user.append(text)
            await self._u(session_id, text)

        async def assistant_message(session_id: str, text: str) -> None:
            self.assistant.append(text)
            await self._a(session_id, text)

        conversations.append_user_message = user_message
        conversations.append_assistant_message = assistant_message


def spy_learning(bot) -> dict[str, list]:
    """Watch feedback / extraction / continuity; they must only see ACKed text."""
    seen: dict[str, list] = {"feedback": [], "extractor": [], "continuity": []}
    if getattr(bot, "reply_feedback", None) is not None:
        original_feedback = bot.reply_feedback.record_turn

        async def record_turn(**kwargs: Any) -> Any:
            seen["feedback"].append(kwargs)
            return await original_feedback(**kwargs)

        bot.reply_feedback.record_turn = record_turn
    extractor = SpyExtractor()
    bot.character.extractor = extractor
    if getattr(bot, "continuity", None) is not None:
        original_continuity = bot.continuity.schedule_update_after_reply

        def schedule(turn: Any, decision: Any, reply: str) -> None:
            seen["continuity"].append(reply)
            return original_continuity(turn, decision, reply)

        bot.continuity.schedule_update_after_reply = schedule
    seen["extractor"] = extractor.calls
    return seen


def active_generations(bot) -> list[Any]:
    sessions = getattr(bot.conversation, "_sessions", {})
    return [s.active_generation for s in sessions.values() if s.active_generation is not None]


async def run_turn(bot, text: str = "你好") -> None:
    from tests.conftest import private_event

    await bot.event_bus.emit(private_event(text, user_id=USER))
    await asyncio.wait_for(bot.conversation.wait_idle(), timeout=15)


# --------------------------------------------------------------------------
# delivery-level: the ACK is the only evidence
# --------------------------------------------------------------------------
async def test_delivery_complete_records_each_ack_once(tmp_path):
    adapter = ScriptedAdapter([5001, 5002])
    bot = make_bot(tmp_path, adapter)
    result = await delivery(bot).deliver_result(private(), plan_of("a", "b"))

    assert result.status == "delivered" and result.complete is True
    assert result.confirmed_texts == ("a", "b")
    assert result.confirmed_text == "a\nb"
    assert result.message_ids == (5001, 5002)
    assert result.any_confirmed is True and result.uncertain is False
    assert adapter.accepted == ["a", "b"] and adapter.attempts == 2


async def test_delivery_empty_plan_sends_nothing(tmp_path):
    adapter = ScriptedAdapter([])
    bot = make_bot(tmp_path, adapter)
    result = await delivery(bot).deliver_result(private(), ResponsePlan())

    assert result.status == "not_sent" and result.any_confirmed is False
    assert adapter.attempts == 0
    assert result.as_summary()["confirmed_texts"] == []


async def test_delivery_first_send_exception_is_unknown_and_unretried(tmp_path):
    adapter = ScriptedAdapter(["raise:boom"])
    bot = make_bot(tmp_path, adapter)
    result = await delivery(bot).deliver_result(private(), plan_of("a", "b"))

    assert result.uncertain is True and result.status == "unknown"
    assert result.any_confirmed is False and result.confirmed_texts == ()
    assert adapter.attempts == 1  # never retried


async def test_delivery_second_send_failure_keeps_only_the_confirmed_prefix(tmp_path):
    adapter = ScriptedAdapter([5001, "raise:boom"])
    bot = make_bot(tmp_path, adapter)
    result = await delivery(bot).deliver_result(private(), plan_of("a", "b"))

    assert result.confirmed_texts == ("a",)
    assert result.message_ids == (5001,)
    assert result.uncertain is True and result.complete is False
    assert result.status in ("unknown", "partial")
    assert adapter.attempts == 2 and adapter.accepted == ["a"]


@pytest.mark.parametrize("ack", [-1, 0, {"message_id": -1}, {}])
async def test_delivery_unconfirmed_ack_never_counts_as_sent(tmp_path, ack):
    adapter = ScriptedAdapter([ack])
    bot = make_bot(tmp_path, adapter)
    result = await delivery(bot).deliver_result(private(), plan_of("a"))

    assert result.any_confirmed is False
    assert result.uncertain is True
    assert result.confirmed_texts == ()
    assert adapter.accepted == []


async def test_delivery_hard_split_joins_parts_and_keeps_a_transcript_prefix(tmp_path):
    long_text = "x" * 4500
    adapter = ScriptedAdapter([6001, 6002, 6003])
    bot = make_bot(tmp_path, adapter)
    full = await delivery(bot).deliver_result(private(), plan_of(long_text))
    assert full.complete is True
    assert full.confirmed_texts == (long_text,)  # contiguous hard-split parts
    assert len(full.message_ids) >= 2  # it really was split physically

    adapter2 = ScriptedAdapter([7001, "raise:boom"])
    bot2 = make_bot(tmp_path, adapter2)
    partial = await delivery(bot2).deliver_result(private(), plan_of(long_text))
    assert len(partial.confirmed_texts) == 1
    first_part = partial.confirmed_texts[0]
    assert first_part and long_text.startswith(first_part)
    assert len(first_part) < len(long_text)  # the failed suffix is not claimed
    assert partial.uncertain is True


async def test_delivery_stale_before_first_and_between_parts(tmp_path):
    adapter = ScriptedAdapter([8001, 8002])
    bot = make_bot(tmp_path, adapter)
    stale_all = await delivery(bot).deliver_result(
        private(), plan_of("a", "b"), is_current=current_sequence(False)
    )
    assert stale_all.status == "stale" and adapter.attempts == 0

    between = await delivery(bot).deliver_result(
        private(), plan_of("a", "b"), is_current=lambda: not adapter.accepted
    )
    assert between.status == "stale"
    assert between.confirmed_texts == ("a",)  # the sent prefix stays factual
    assert adapter.attempts == 1


async def test_delivery_cancellation_carries_the_confirmed_prefix(tmp_path):
    adapter = ScriptedAdapter([9001])
    bot = make_bot(tmp_path, adapter)

    pause_entered = asyncio.Event()

    async def blocking_sleep(_seconds: float) -> None:
        pause_entered.set()
        await asyncio.Event().wait()  # released only by cancellation

    task = asyncio.create_task(
        delivery(bot, sleep=blocking_sleep).deliver_result(
            private(),
            plan_steps(
                ResponseStep(type="text", text="a"),
                ResponseStep(type="pause", duration=5),
            ),
        )
    )
    await asyncio.wait_for(pause_entered.wait(), timeout=10)
    task.cancel()
    with pytest.raises(DeliveryCancelled) as caught:
        await task
    assert caught.value.result.status == "cancelled"
    assert caught.value.result.confirmed_texts == ("a",)


async def test_delivery_attachment_ack_and_unknown(tmp_path):
    adapter = ScriptedAdapter([9101, 9102])
    bot = make_bot(tmp_path, adapter)
    bot.media = FakeMedia()
    ok = await delivery(bot).deliver_result(
        private(),
        plan_steps(
            ResponseStep(type="text", text="look"),
            ResponseStep(type="sticker", attachment=object()),
        ),
    )
    assert ok.complete is True and len(ok.confirmed_attachments) == 1

    unknown = ScriptedAdapter([9201, -1])
    bot2 = make_bot(tmp_path, unknown)
    bot2.media = FakeMedia()
    result = await delivery(bot2).deliver_result(
        private(),
        plan_steps(
            ResponseStep(type="text", text="look"),
            ResponseStep(type="sticker", attachment=object()),
        ),
    )
    assert result.confirmed_texts == ("look",)
    assert result.uncertain is True and result.complete is False
    assert result.confirmed_attachments == ()


async def test_delivery_legacy_projection_stays_a_confirmed_text_list(tmp_path):
    adapter = ScriptedAdapter([9301, 9302])
    bot = make_bot(tmp_path, adapter)
    texts = await delivery(bot).deliver(private(), plan_of("a", "b"))

    assert texts == ["a", "b"]
    assert all(isinstance(item, str) for item in texts)


# --------------------------------------------------------------------------
# turn lifecycle: only confirmed content becomes history / learning
# --------------------------------------------------------------------------
async def test_turn_complete_commits_user_and_assistant_once_and_cleans_up(tmp_path):
    adapter = ScriptedAdapter([9401])
    provider = MockAIProvider(behaviors={"A": ["回一句"]})
    bot = await plugin_bot(tmp_path, adapter, provider)
    try:
        history = HistorySpy(bot)
        learning = spy_learning(bot)
        await run_turn(bot)

        assert adapter.accepted == ["回一句"]
        assert history.user.count("你好") == 1
        assert history.assistant == ["回一句"]
        assert len(learning["feedback"]) == 1
        assert len(learning["extractor"]) == 1
        assert learning["continuity"] == ["回一句"]
        assert active_generations(bot) == []
    finally:
        adapter.release.set()
        await bot.shutdown()


async def test_turn_send_exception_keeps_user_only_and_no_learning(tmp_path):
    adapter = ScriptedAdapter(["raise:boom"])
    provider = MockAIProvider(behaviors={"A": ["回一句"]})
    bot = await plugin_bot(tmp_path, adapter, provider)
    try:
        history = HistorySpy(bot)
        learning = spy_learning(bot)
        await run_turn(bot)

        assert adapter.accepted == []
        assert history.user.count("你好") == 1
        assert history.assistant == []  # first-send exception: 0 assistant
        assert learning["extractor"] == []
        assert learning["continuity"] == []
        assert learning["feedback"] == []
        assert active_generations(bot) == []  # bounded cleanup

        adapter.script = [9501]
        await run_turn(bot, "再来一次")  # the next turn is normal
        assert history.assistant == ["回一句"]
    finally:
        adapter.release.set()
        await bot.shutdown()


async def test_turn_second_message_failure_keeps_only_confirmed_prefix(tmp_path):
    adapter = ScriptedAdapter([9601, "raise:boom"])
    provider = MockAIProvider(behaviors={"A": ["ignored"]})
    bot = await plugin_bot(tmp_path, adapter, provider)
    try:
        bot.response_planner.plan_reply = lambda *_a, **_k: plan_of("FIRST", "SECOND")
        history = HistorySpy(bot)
        learning = spy_learning(bot)
        await run_turn(bot)

        assert adapter.accepted == ["FIRST"]
        assert history.user.count("你好") == 1
        assert history.assistant == ["FIRST"]  # confirmed prefix only
        assert learning["extractor"] == []  # no learning from a partial send
        assert learning["continuity"] == []
    finally:
        adapter.release.set()
        await bot.shutdown()


async def test_turn_delivery_cancelled_keeps_prefix_without_learning(tmp_path):
    adapter = ScriptedAdapter([9701])
    provider = MockAIProvider(behaviors={"A": ["ignored"]})
    bot = await plugin_bot(tmp_path, adapter, provider)
    try:
        bot.response_planner.plan_reply = lambda *_a, **_k: plan_of("ONLY")

        async def cancelled(*_a: Any, **_k: Any) -> Any:
            raise DeliveryCancelled(DeliveryResult("cancelled", (), "user_correction"))

        bot.response_delivery.deliver_result = cancelled
        history = HistorySpy(bot)
        learning = spy_learning(bot)
        await run_turn(bot)

        assert history.user.count("你好") == 1
        assert history.assistant == []
        assert learning["extractor"] == []
        assert learning["continuity"] == []
        assert active_generations(bot) == []
    finally:
        adapter.release.set()
        await bot.shutdown()


async def test_turn_history_persistence_failure_is_unknown_and_never_resent(tmp_path):
    adapter = ScriptedAdapter([9801])
    provider = MockAIProvider(behaviors={"A": ["已发送"]})
    bot = await plugin_bot(tmp_path, adapter, provider)
    try:
        original = bot.ai.conversations.append_assistant_message

        async def broken(_session_id: str, _text: str) -> None:
            raise RuntimeError("db mirror failed")

        bot.ai.conversations.append_assistant_message = broken
        learning = spy_learning(bot)
        await run_turn(bot)

        assert adapter.accepted == ["已发送"]  # exactly one physical send
        assert adapter.attempts == 1  # never re-sent
        assert learning["extractor"] == []  # conservatively stops learning
        assert learning["continuity"] == []
        bot.ai.conversations.append_assistant_message = original
    finally:
        adapter.release.set()
        await bot.shutdown()


async def test_turn_429_fallback_still_replies_and_next_turn_normal(tmp_path):
    adapter = ScriptedAdapter([9901, 9902])
    provider = MockAIProvider(behaviors={"A": [RateLimitError("mock", model="A"), "正常回复"]})
    bot = await plugin_bot(tmp_path, adapter, provider)
    try:
        history = HistorySpy(bot)
        await run_turn(bot)
        assert len(adapter.accepted) == 1  # degraded fallback still delivers
        # Simulate cooldown expiry using the existing injectable router clock;
        # do not remove production cooldowns or wait real seconds.
        later = bot.ai.router.states["A"].cooldown_until + 1
        bot.ai.router._clock = lambda: later  # noqa: SLF001
        await run_turn(bot, "第二次")
        assert adapter.accepted[-1] == "正常回复"
        assert history.user.count("第二次") == 1
        assert active_generations(bot) == []
    finally:
        adapter.release.set()
        await bot.shutdown()
