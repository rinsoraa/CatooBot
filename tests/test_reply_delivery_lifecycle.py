"""Deterministic unit checks for ACK envelopes and generation terminal paths."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.adapters.onebot_v11.api import BotApi
from app.adapters.onebot_v11.client import OneBotV11Connection
from app.adapters.onebot_v11.models import ApiResult
from app.behavior.models import ResponsePlan
from app.config.settings import ConversationConfig
from app.conversation.models import ConfirmedDelivery, DeliveryResult
from app.conversation.runtime import ConversationTurnRuntime
from app.response.delivery import DeliveryTarget, MessageDelivery

#: the scheduler's durable safety latch key (app/behavior/scheduler.py:403)
LATCH_PREFIX = "initiative_delivery_hold:v1:"
#: sentinel: "no explicit grant was given → give the test a claimable ARMED one"
_ARMED = object()


def _latch_database(scope_key: str, *, grant: str | None | object = _ARMED) -> SimpleNamespace:
    """A fake DB for the scheduler's durable safety latch.

    Default: one ``ARMED`` grant for ``scope_key`` (the state a real deployment
    reaches only after an owner review). ``grant=None`` models "never enrolled";
    a string is used verbatim (``"{not json"`` → corrupt, a v2 blob → old/wrong
    version).

    The scheduler refuses to **send** while the latch cannot be claimed (absent,
    corrupt, or DB unavailable) — that is the DEV-01C1 safety contract
    (``scheduler.py:448-450``), not an error path. A test that wants to observe
    what the delivery layer does must first hand the scheduler a claimable grant.
    """
    key = LATCH_PREFIX + scope_key
    value = (
        json.dumps({"version": 1, "token": "a" * 32, "state": "ARMED"})
        if grant is _ARMED
        else grant
    )

    class _Cursor:
        def __init__(self, row: tuple | None) -> None:
            self._row = row

        def fetchone(self) -> tuple | None:
            return self._row

    class _Connection:
        def execute(self, sql: str, params: tuple = ()) -> _Cursor:
            if sql.lstrip().upper().startswith("SELECT"):
                if value is None or not (params and params[0] == key):
                    return _Cursor(None)
                return _Cursor((value,))
            return _Cursor(None)

    async def run_in_transaction(callback, immediate: bool = False):  # noqa: ANN001
        return callback(_Connection())

    return SimpleNamespace(run_in_transaction=run_in_transaction)


@pytest.mark.parametrize(
    "status,retcode,confirmed",
    [
        ("ok", 0, True),
        ("async", 0, False),
        ("failed", 0, False),
        ("ok", 500, False),
    ],
)
async def test_send_requires_a_coherent_final_wire_ack(status, retcode, confirmed):
    connection = OneBotV11Connection(SimpleNamespace())
    future = asyncio.get_running_loop().create_future()
    connection._pending["test"] = (future, "send_private_msg")  # noqa: SLF001
    connection.handle_api_result(
        ApiResult(
            status=status,
            retcode=retcode,
            data={"message_id": 42},
            echo="test",
        )
    )
    data = await future
    assert data == {"message_id": 42}  # old call_api dict shape unchanged
    caller = SimpleNamespace(call_api=AsyncMock(return_value=data))
    bot = SimpleNamespace(api=BotApi(caller), metrics=SimpleNamespace(inc=lambda *_: None))
    result = await MessageDelivery(bot).deliver_result(
        DeliveryTarget(user_id=1),
        ResponsePlan(chunks=["ACK-only"]),
    )
    assert result.complete is confirmed and result.any_confirmed is confirmed
    assert result.uncertain is not confirmed
    assert caller.call_api.await_count == 1


def runtime_with_hooks(*, stage=None):
    entered = asyncio.Event()
    release = asyncio.Event()
    finished = []
    sent = []
    generations = []

    async def wait(stage_name):
        if stage == stage_name:
            entered.set()
            await release.wait()

    class Decision:
        async def decide(self, *_, **__):
            await wait("decision")
            return SimpleNamespace(respond=True, should_ask=False, intent="chat")

    async def respond(turn, decision, generation):
        generations.append(generation)
        await wait("respond")
        return ResponsePlan(chunks=[turn.text])

    async def deliver(plan, turn, is_current):
        await wait("deliver")
        if not is_current():
            return DeliveryResult("stale", reason="stale")
        sent.append(turn.text)
        return DeliveryResult("delivered", (ConfirmedDelivery("text", turn.text, 42),), "complete")

    async def post(turn, decision, reply):
        await wait("post")

    async def finish(turn):
        finished.append(turn)
        await wait("finish")
        return True

    rt = ConversationTurnRuntime(
        ConversationConfig(debounce={"direct_message_ms": 10}),
        Decision(),
        respond_callback=respond,
        deliver_callback=deliver,
        post_reply_callback=post,
    )
    rt.bind(turn_finished=finish)
    return rt, entered, release, finished, sent, generations


async def submit(rt, text, **extras):
    await rt.submit({"session_id": "private:1", "user_id": "1", "text": text, **extras})


@pytest.mark.parametrize("stage", ["decision", "respond", "deliver", "post", "finish"])
async def test_task_cancellation_closes_generation_and_finishes_once(stage):
    rt, entered, release, finished, sent, generations = runtime_with_hooks(stage=stage)
    try:
        await submit(rt, "合成生命周期请求")
        await asyncio.wait_for(entered.wait(), 2)
        worker = rt._sessions["private:1"].worker_task  # noqa: SLF001
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
        await rt.wait_idle(timeout=1)
        assert len(finished) == 1
        assert rt._sessions["private:1"].active_generation is None  # noqa: SLF001
        assert all(g.closed and not g.is_current() for g in generations)
        if stage in ("post", "finish"):
            assert finished[0].status.value == "delivered"
        else:
            assert not sent
            # An opaque cancelled sender cannot prove whether submission occurred.
            assert finished[0].status.value == ("unknown" if stage == "deliver" else "cancelled")
    finally:
        release.set()
        await rt.shutdown()


async def test_wait_idle_includes_terminal_persistence():
    rt, entered, release, finished, _, _ = runtime_with_hooks(stage="finish")
    try:
        await submit(rt, "合成持久化屏障")
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(TimeoutError):
            await rt.wait_idle(timeout=0.05)
        release.set()
        await rt.wait_idle(timeout=1)
        assert len(finished) == 1
    finally:
        release.set()
        await rt.shutdown()


async def test_shutdown_cancels_unflushed_buffer_and_rejects_late_intake():
    rt, _, release, finished, sent, _ = runtime_with_hooks()
    await submit(rt, "合成未flush请求")
    await rt.shutdown()
    await rt.shutdown()  # idempotent
    await rt.wait_idle(timeout=1)
    await submit(rt, "关闭后不得入队")
    assert not sent and len(finished) == 1
    assert finished[0].status.value == "cancelled"
    release.set()


async def test_shutdown_drains_already_queued_fifo_without_repeating():
    rt, entered, release, finished, sent, generations = runtime_with_hooks(stage="respond")
    shutdown_task = None
    try:
        await submit(rt, "合成第一轮请求")
        await asyncio.wait_for(entered.wait(), 2)
        queue = rt._sessions["private:1"].queue  # noqa: SLF001
        queued = asyncio.Event()
        sentinel = asyncio.Event()
        original = queue.put_nowait

        def marked(item):
            original(item)
            (sentinel if item is None else queued).set()

        queue.put_nowait = marked
        await submit(rt, "合成第二轮请求")
        await asyncio.wait_for(queued.wait(), 2)
        shutdown_task = asyncio.create_task(rt.shutdown())
        await asyncio.wait_for(sentinel.wait(), 2)
        release.set()
        await asyncio.wait_for(shutdown_task, 2)
        await rt.wait_idle(timeout=1)
        assert sent == ["合成第一轮请求", "合成第二轮请求"]
        assert len(finished) == 2 and all(g.closed for g in generations)
    finally:
        release.set()
        if shutdown_task is not None:
            await asyncio.gather(shutdown_task, return_exceptions=True)
        await rt.shutdown()


@pytest.mark.parametrize("cancelled", [False, True])
async def test_initiative_unknown_or_cancel_keeps_ack_prefix_and_never_replays(cancelled):
    from app.behavior.scheduler import BehaviorScheduler
    from app.conversation.models import DeliveryCancelled

    items = (ConfirmedDelivery("text", "ONLY-ACKED-PREFIX", 42),) if cancelled else ()
    outcome = DeliveryResult(
        "cancelled" if cancelled else "unknown",
        items,
        "cancelled" if cancelled else "unconfirmed_ack",
        not cancelled,
    )
    send = (
        AsyncMock(side_effect=DeliveryCancelled(outcome))
        if cancelled
        else AsyncMock(return_value=outcome)
    )
    initiative = SimpleNamespace(record_sent=AsyncMock(), mark_skipped=AsyncMock())
    behavior = SimpleNamespace(initiative=initiative, time_context=lambda: None)
    history = AsyncMock(return_value=True)
    bot = SimpleNamespace(
        character=SimpleNamespace(
            compose_initiative=AsyncMock(return_value="GENERATED-UNSENT-SUFFIX"),
            states=SimpleNamespace(load=AsyncMock()),
        ),
        relationships=SimpleNamespace(get=AsyncMock()),
        behavior=behavior,
        response_planner=SimpleNamespace(
            plan_reply=lambda *_a, **_k: ResponsePlan(chunks=["generated"])
        ),
        response_delivery=SimpleNamespace(
            deliver_result=send, target_for_user=MessageDelivery.target_for_user
        ),
        ai=SimpleNamespace(conversations=SimpleNamespace(append_assistant_message=history)),
        # DEV-01C1 latch: without a claimable grant the scheduler never reaches
        # the delivery layer, so this test must arm it first.
        database=_latch_database("private:1"),
    )
    scheduler = BehaviorScheduler(bot, behavior)
    scheduler._mark_moment_surfaced = AsyncMock()  # noqa: SLF001
    candidate = SimpleNamespace(reason="life_event", topic="synthetic")
    if cancelled:
        with pytest.raises(DeliveryCancelled):
            await scheduler._send_initiative("private:1", "1", candidate)  # noqa: SLF001
        history.assert_awaited_once_with("private:1", "ONLY-ACKED-PREFIX")
        assert initiative.record_sent.await_args.args[1] == "ONLY-ACKED-PREFIX"
    else:
        assert not await scheduler._send_initiative("private:1", "1", candidate)  # noqa: SLF001
        history.assert_not_awaited()
    assert not await scheduler._send_initiative("private:1", "1", candidate)  # noqa: SLF001
    assert send.await_count == 1 and bot.character.compose_initiative.await_count == 1
    scheduler._mark_moment_surfaced.assert_not_awaited()  # noqa: SLF001


@pytest.mark.parametrize(
    "database",
    [
        pytest.param(None, id="db_unavailable"),
        pytest.param(_latch_database("private:1", grant="{not json"), id="corrupt_grant"),
        pytest.param(_latch_database("private:1", grant=None), id="no_enrollment"),
        pytest.param(
            _latch_database(
                "private:1",
                grant=json.dumps({"version": 2, "token": "a" * 32, "state": "ARMED"}),
            ),
            id="wrong_version",
        ),
    ],
)
async def test_initiative_without_claimable_latch_is_blocked_not_cancelled(database):
    """DEV-01C1: the latch gates the *send*, so its absence is `blocked`.

    This is the semantic the two lifecycle regressions depend on: an unclaimable
    latch (no DB, corrupt, unenrolled, wrong version) must stop the turn **before**
    any generation or delivery and must never surface as ``DeliveryCancelled`` —
    that exception means "we tried to send and the outcome became uncertain".
    """
    from app.behavior.scheduler import BehaviorScheduler
    from app.conversation.models import DeliveryCancelled

    send = AsyncMock(return_value=DeliveryResult("ok", (), "confirmed", True))
    initiative = SimpleNamespace(record_sent=AsyncMock(), mark_skipped=AsyncMock())
    behavior = SimpleNamespace(initiative=initiative, time_context=lambda: None)
    history = AsyncMock(return_value=True)
    compose = AsyncMock(return_value="UNREACHABLE")
    fields = dict(
        character=SimpleNamespace(
            compose_initiative=compose, states=SimpleNamespace(load=AsyncMock())
        ),
        relationships=SimpleNamespace(get=AsyncMock()),
        behavior=behavior,
        response_planner=SimpleNamespace(
            plan_reply=lambda *_a, **_k: ResponsePlan(chunks=["generated"])
        ),
        response_delivery=SimpleNamespace(
            deliver_result=send, target_for_user=MessageDelivery.target_for_user
        ),
        ai=SimpleNamespace(conversations=SimpleNamespace(append_assistant_message=history)),
    )
    if database is not None:
        fields["database"] = database
    bot = SimpleNamespace(**fields)
    scheduler = BehaviorScheduler(bot, behavior)
    scheduler._mark_moment_surfaced = AsyncMock()  # noqa: SLF001
    candidate = SimpleNamespace(reason="life_event", topic="synthetic")

    try:
        result = await scheduler._send_initiative("private:1", "1", candidate)  # noqa: SLF001
    except DeliveryCancelled as exc:  # pragma: no cover - this is the regression
        pytest.fail(f"an unclaimable latch must block, not cancel: {exc!r}")

    assert result is False
    compose.assert_not_awaited()
    send.assert_not_awaited()
    history.assert_not_awaited()
    initiative.record_sent.assert_not_awaited()
    # The scope stays held: the conservative per-attempt gate needs owner review.
    assert "private:1" in scheduler._delivery_holds  # noqa: SLF001


async def test_user_history_unknown_does_not_learn_even_after_confirmed_reply(tmp_path):
    from tests.ai_mocks import MockAIProvider
    from tests.test_reply_delivery_consistency import (
        ScriptedAdapter,
        active_generations,
        plugin_bot,
        run_turn,
        spy_learning,
    )

    adapter = ScriptedAdapter([42])
    bot = await plugin_bot(tmp_path, adapter, MockAIProvider(behaviors={"A": ["ACKED-ONLY"]}))
    try:
        seen = spy_learning(bot)
        bot.ai.conversations.append_user_message = AsyncMock(return_value=False)
        await run_turn(bot)
        assert adapter.accepted == ["ACKED-ONLY"] and not active_generations(bot)
        assert seen == {"feedback": [], "extractor": [], "continuity": []}
        context = await bot.ai.conversations.get_context("private:111111111")
        assert [m.content for m in context if m.role == "assistant"] == ["ACKED-ONLY"]
    finally:
        await bot.shutdown()


@pytest.mark.parametrize("after_commit", [False, True])
async def test_actual_history_db_failure_before_or_after_commit_never_resends(
    tmp_path, after_commit
):
    from tests.ai_mocks import MockAIProvider
    from tests.test_reply_delivery_consistency import (
        SESSION_PRIVATE,
        ScriptedAdapter,
        active_generations,
        plugin_bot,
        run_turn,
        spy_learning,
    )

    adapter = ScriptedAdapter([42, 43])
    bot = await plugin_bot(
        tmp_path, adapter, MockAIProvider(behaviors={"A": ["FIRST-ACKED", "NEXT-ACKED"]})
    )
    original = bot.database.execute
    first = True

    async def failing_history(sql, params=()):
        nonlocal first
        if first and "INSERT INTO conversations" in sql and params[1] == "assistant":
            first = False
            if after_commit:
                await original(sql, params)
            raise RuntimeError("synthetic_history_commit_outcome_unknown")
        return await original(sql, params)

    try:
        seen = spy_learning(bot)
        bot.database.execute = failing_history
        await run_turn(bot)
        assert adapter.accepted == ["FIRST-ACKED"] and not active_generations(bot)
        assert seen == {"feedback": [], "extractor": [], "continuity": []}
        context = await bot.ai.conversations.get_context(SESSION_PRIVATE)
        assert [m.content for m in context if m.role == "assistant"] == ["FIRST-ACKED"]
        await run_turn(bot, "下一轮正常")
        assert adapter.accepted == ["FIRST-ACKED", "NEXT-ACKED"]
        rows = await bot.database.fetchall(
            "SELECT content FROM conversations WHERE session_id=? AND role='assistant' ORDER BY id",
            (SESSION_PRIVATE,),
        )
        expected = ["FIRST-ACKED", "NEXT-ACKED"] if after_commit else ["NEXT-ACKED"]
        assert [row["content"] for row in rows] == expected
        assert not active_generations(bot)
    finally:
        bot.database.execute = original
        await bot.shutdown()
