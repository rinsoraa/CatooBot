"""C1 offline gates: real sender stack, simulated wire, owned SQLite."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.adapters.onebot_v11.client import OneBotV11Connection
from app.adapters.onebot_v11.models import ApiResult
from app.behavior.models import ResponsePlan
from app.behavior.scheduler import BehaviorScheduler
from app.conversation.models import ConfirmedDelivery, DeliveryResult
from app.integrations.onebot.transport import ServerTransport
from app.response.delivery import MessageDelivery
from tests.fake_onebot import qq_message
from tests.test_onebot_gateway import proposal, settle
from tests.test_sandbox_memory_foundation import make_db
from tests.test_shared_qq_context import environment


@pytest.mark.parametrize("kind", ["task", "operation"])
async def test_t1_t2_cancel_prefix_then_next_message_same_gateway(tmp_path, kind):
    text = "合成" * 1500
    bot, sandbox, gateway, transport, provider = await environment(
        tmp_path,
        [proposal(text=text), proposal(text="SECOND-ACK")],
    )
    sandbox.config.conversation_max_response_chars = 4000
    entered, release = asyncio.Event(), asyncio.Event()
    original = transport.send
    count = 0

    async def send(payload):
        nonlocal count
        count += 1
        if count == 2:
            entered.set()
            await release.wait()
            raise asyncio.CancelledError
        return await original(payload)

    try:
        transport.send = send
        await transport.receive(qq_message(user_id="20001", text="长回复", message_id="91001"))
        await asyncio.wait_for(entered.wait(), 2)
        worker = gateway._outbound_worker
        generation = next(iter(gateway._generations.values()))
        if kind == "task":
            worker.cancel()
        else:
            release.set()
        assert await gateway.drain(timeout=1)
        history = await bot.ai.conversations.get_context("private:20001")
        prefix = transport.sent_messages[0]["message"][0]["data"]["text"]
        assert [m.content for m in history if m.role == "assistant"] == [prefix]
        assert prefix != text and text.startswith(prefix)
        assert generation.closed and not generation.is_current() and not gateway._generations
        await transport.receive(qq_message(user_id="20001", text="下一轮", message_id="91002"))
        idle = await gateway.drain(timeout=0.4)
        history = await bot.ai.conversations.get_context("private:20001")
        (tmp_path / "c1_cancel_snapshot.json").write_text(
            json.dumps(
                {
                    "kind": kind,
                    "prefix_preserved": True,
                    "generation_closed": generation.closed,
                    "worker_done": worker.done(),
                    "second_idle": idle,
                    "calls": count,
                    "assistant_history": [m.content for m in history if m.role == "assistant"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        assert idle and [m.content for m in history if m.role == "assistant"] == [
            prefix,
            "SECOND-ACK",
        ]
        assert count == 3 and gateway._outbound_worker is worker and not worker.done()
    finally:
        release.set()
        await gateway.stop(timeout=0.05)
        await bot.shutdown()


ACKS = [
    ({"status": "ok", "retcode": 0, "data": {"message_id": 42}}, True),
    ({"status": "ok", "retcode": 0, "data": {"message_id": -77}}, True),
    ({"status": "ok", "retcode": 0, "data": {"message_id": "-88"}}, False),
    ({"retcode": 0, "data": {"message_id": 42}}, False),
    ({"status": "ok", "data": {"message_id": 42}}, False),
    ({"status": "ok", "retcode": False, "data": {"message_id": 42}}, False),
    ({"status": "ok", "retcode": 0.0, "data": {"message_id": 42}}, False),
    ({"status": "ok", "retcode": "0", "data": {"message_id": 42}}, False),
    ({"status": "async", "retcode": 0, "data": {"message_id": 42}}, False),
    ({"status": "failed", "retcode": 0, "data": {"message_id": 42}}, False),
    ({"status": "ok", "retcode": 500, "data": {"message_id": 42}}, False),
    ({"status": "ok", "retcode": 0, "data": {}}, False),
    ({"status": "ok", "retcode": 0, "data": {"message_id": True}}, False),
    ({"status": "ok", "retcode": 0, "data": {"message_id": 1.0}}, False),
    ({"status": "ok", "retcode": 0, "data": {"message_id": 0}}, False),
    ({"status": "ok", "retcode": 0, "data": {"message_id": -1}}, False),
    (None, False),  # submitted, no response / timeout
]


@pytest.mark.parametrize(
    "reply,confirmed",
    ACKS,
    ids=[
        "positive",
        "negative",
        "signedstr",
        "missingstatus",
        "missingretcode",
        "boolretcode",
        "floatretcode",
        "strretcode",
        "async",
        "contradictionstatus",
        "contradictioncode",
        "missingid",
        "boolid",
        "floatid",
        "zero",
        "minusone",
        "timeout",
    ],
)
async def test_t3_t4_actual_wire_to_gateway_history(tmp_path, reply, confirmed):
    bot, sandbox, gateway, transport, provider = await environment(
        tmp_path, [proposal(text="WIRE-ACK")]
    )
    requests = []
    connection = None

    async def wire(raw):
        request = json.loads(raw)
        requests.append(request)
        if reply is None:
            return
        try:
            result = ApiResult.model_validate({**reply, "echo": request["echo"]})
        except ValidationError:
            return  # malformed packets cannot resolve a confirmed receipt
        connection.handle_api_result(result)

    connection = OneBotV11Connection(SimpleNamespace(send=wire))
    connection._default_timeout = 0.02
    server = ServerTransport(connection, manage_lifecycle=False)
    transport.send = server.send
    try:
        await transport.receive(qq_message(user_id="20001", text="回执测试", message_id="92001"))
        await settle(gateway)
        history = await bot.ai.conversations.get_context("private:20001")
        assert [m.content for m in history if m.role == "assistant"] == (
            ["WIRE-ACK"] if confirmed else []
        )
        assert gateway.sent == int(confirmed) and len(requests) == 1
        assert not gateway._generations and not connection._pending
    finally:
        connection.mark_closed()
        await gateway.stop()
        await bot.shutdown()


def proactive_bot(db, send, history):
    initiative = SimpleNamespace(record_sent=AsyncMock(), mark_skipped=AsyncMock())
    behavior = SimpleNamespace(initiative=initiative, time_context=lambda: None)
    bot = SimpleNamespace(
        database=db,
        behavior=behavior,
        character=SimpleNamespace(
            compose_initiative=AsyncMock(return_value="generated"),
            states=SimpleNamespace(load=AsyncMock()),
        ),
        relationships=SimpleNamespace(get=AsyncMock()),
        response_planner=SimpleNamespace(
            plan_reply=lambda *_a, **_k: ResponsePlan(chunks=["generated"])
        ),
        response_delivery=SimpleNamespace(
            deliver_result=send, target_for_user=MessageDelivery.target_for_user
        ),
        ai=SimpleNamespace(conversations=SimpleNamespace(append_assistant_message=history)),
    )
    return bot, behavior


@pytest.mark.parametrize("phase", ["ack_unknown", "history_unknown"])
async def test_t5_restart_cannot_clear_uncertain_proactive_hold(tmp_path, phase):
    db = await make_db(tmp_path)
    result = (
        DeliveryResult("unknown", reason="unconfirmed_ack", uncertain=True)
        if phase == "ack_unknown"
        else DeliveryResult("delivered", (ConfirmedDelivery("text", "ACKED", 42),))
    )
    send = AsyncMock(return_value=result)
    history = AsyncMock(return_value=phase != "history_unknown")
    bot, behavior = proactive_bot(db, send, history)
    candidate = SimpleNamespace(reason="normal", topic="synthetic")
    try:
        first = BehaviorScheduler(bot, behavior)
        if hasattr(first, "authorize_delivery_scope"):
            assert await first.authorize_delivery_scope(
                "private:20001", reason="synthetic owner enrollment", producers_quiesced=True
            )
        await first._send_initiative("private:20001", "20001", candidate)
        assert send.await_count == 1
        await db.close()
        db = await make_db(tmp_path)  # same TEMP SQLite, new connection and scheduler state
        bot.database = db
        send.reset_mock()
        bot.character.compose_initiative.reset_mock()
        send.return_value = DeliveryResult("delivered", (ConfirmedDelivery("text", "NEW", 43),))
        second = BehaviorScheduler(bot, behavior)
        assert not await second._send_initiative("private:20001", "20001", candidate)
        send.assert_not_awaited()
        bot.character.compose_initiative.assert_not_awaited()
    finally:
        await db.close()


async def test_t5_default_deny_atomic_one_shot_and_explicit_review(tmp_path):
    db = await make_db(tmp_path)
    db2 = await make_db(tmp_path)
    outcome = DeliveryResult("delivered", (ConfirmedDelivery("text", "ACKED", 42),))
    send = AsyncMock(return_value=outcome)
    bot, behavior = proactive_bot(db, send, AsyncMock(return_value=True))
    bot2, behavior2 = proactive_bot(db2, send, AsyncMock(return_value=True))
    candidate = SimpleNamespace(reason="normal", topic="synthetic")
    first, second = BehaviorScheduler(bot, behavior), BehaviorScheduler(bot2, behavior2)
    try:
        assert not await first._send_initiative("private:20001", "20001", candidate)
        send.assert_not_awaited()  # pre-C1 forgotten UNKNOWN cannot be guessed safe
        assert await first.authorize_delivery_scope(
            "private:20001", reason="owner reviewed legacy uncertainty", producers_quiesced=True
        )
        results = await asyncio.gather(
            first._send_initiative("private:20001", "20001", candidate),
            second._send_initiative("private:20001", "20001", candidate),
        )
        assert sum(results) == 1 and send.await_count == 1
        key = first.delivery_hold_key("private:20001")
        state = await db.get_setting_json(key)
        assert state["state"] == "REVIEW_REQUIRED"
        third = BehaviorScheduler(bot, behavior)
        assert not await third._send_initiative(
            "private:20001", "20001", candidate
        )  # even clean ACK held
        assert not await first.review_delivery_hold(
            "private:20001", expected_token=state["token"], reason="review"
        )
        assert not await first.review_delivery_hold(
            "private:20001", expected_token="stale", reason="review", producers_quiesced=True
        )
        assert await first.review_delivery_hold(
            "private:20001",
            expected_token=state["token"],
            reason="owner explicitly permits future candidate",
            producers_quiesced=True,
        )
        assert not await first.review_delivery_hold(
            "private:20001", expected_token=state["token"], reason="repeat", producers_quiesced=True
        )
        fourth = BehaviorScheduler(bot, behavior)
        assert await fourth._send_initiative("private:20001", "20001", candidate)
        assert send.await_count == 2
    finally:
        await db2.close()
        await db.close()


@pytest.mark.parametrize("fault", ["corrupt", "write_error", "committed_then_error"])
async def test_t5_claim_storage_fault_cannot_send(tmp_path, fault):
    db = await make_db(tmp_path)
    send = AsyncMock(return_value=DeliveryResult("unknown", uncertain=True))
    bot, behavior = proactive_bot(db, send, AsyncMock(return_value=True))
    scheduler = BehaviorScheduler(bot, behavior)
    candidate = SimpleNamespace(reason="normal", topic="synthetic")
    original = db.run_in_transaction
    try:
        assert await scheduler.authorize_delivery_scope(
            "private:20001", reason="synthetic enrollment", producers_quiesced=True
        )
        if fault == "corrupt":
            await db.execute(
                "UPDATE settings SET value='not-json' WHERE key=?",
                (scheduler.delivery_hold_key("private:20001"),),
            )
        elif fault == "write_error":
            db.run_in_transaction = AsyncMock(side_effect=RuntimeError("no durable claim"))
        else:

            async def committed(fn, **kw):
                await original(fn, **kw)
                raise RuntimeError("claim commit outcome unknown")

            db.run_in_transaction = committed
        assert not await scheduler._send_initiative("private:20001", "20001", candidate)
        send.assert_not_awaited()
        bot.character.compose_initiative.assert_not_awaited()
        db.run_in_transaction = original
        if fault != "write_error":
            fresh = BehaviorScheduler(bot, behavior)
            assert not await fresh._send_initiative("private:20001", "20001", candidate)
    finally:
        db.run_in_transaction = original
        await db.close()


async def test_t5_cancelled_claim_keeps_db_lock_and_durable_hold(tmp_path):
    import threading

    db = await make_db(tmp_path)
    send = AsyncMock()
    bot, behavior = proactive_bot(db, send, AsyncMock(return_value=True))
    scheduler = BehaviorScheduler(bot, behavior)
    candidate = SimpleNamespace(reason="normal", topic="synthetic")
    entered, release = threading.Event(), threading.Event()
    original = db.run_in_transaction
    try:
        assert await scheduler.authorize_delivery_scope(
            "private:20001", reason="synthetic enrollment", producers_quiesced=True
        )

        async def delayed(fn, **kw):
            def blocked(conn):
                result = fn(conn)
                entered.set()
                assert release.wait(3)
                return result

            return await original(blocked, **kw)

        db.run_in_transaction = delayed
        task = asyncio.create_task(scheduler._send_initiative("private:20001", "20001", candidate))
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        assert db._lock.locked() and not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        db.run_in_transaction = original
        fresh = BehaviorScheduler(bot, behavior)
        assert not await fresh._send_initiative("private:20001", "20001", candidate)
        send.assert_not_awaited()
    finally:
        release.set()
        db.run_in_transaction = original
        await db.close()


async def test_t5_ack_history_committed_then_error_survives_reopen(tmp_path):
    db = await make_db(tmp_path)
    outcome = DeliveryResult("delivered", (ConfirmedDelivery("text", "ACKED", 42),))
    send = AsyncMock(return_value=outcome)

    async def write_history(scope, text):
        await db.execute(
            "INSERT INTO conversations(session_id,role,content,created_at) VALUES(?,?,?,?)",
            (scope, "assistant", text, 1),
        )
        raise RuntimeError("history commit acknowledgement lost")

    bot, behavior = proactive_bot(db, send, write_history)
    candidate = SimpleNamespace(reason="normal", topic="synthetic")
    scheduler = BehaviorScheduler(bot, behavior)
    try:
        assert await scheduler.authorize_delivery_scope(
            "private:20001", reason="synthetic enrollment", producers_quiesced=True
        )
        await scheduler._send_initiative("private:20001", "20001", candidate)
        assert send.await_count == 1
        rows = await db.fetchall(
            "SELECT content FROM conversations WHERE session_id=?", ("private:20001",)
        )
        assert [r["content"] for r in rows] == ["ACKED"]
        await db.close()
        db = await make_db(tmp_path)
        bot.database = db
        fresh = BehaviorScheduler(bot, behavior)
        assert not await fresh._send_initiative("private:20001", "20001", candidate)
        assert send.await_count == 1
    finally:
        await db.close()


@pytest.mark.parametrize(
    "action", ["send_msg", "send_private_forward_msg", "send_group_forward_msg"]
)
@pytest.mark.parametrize(
    "status,code,confirmed", [("ok", 0, True), ("async", 0, False), ("ok", False, False)]
)
async def test_t3_t4_all_message_id_send_actions_keep_strict_metadata(
    action, status, code, confirmed
):
    connection = OneBotV11Connection(SimpleNamespace())
    future = asyncio.get_running_loop().create_future()
    connection._pending["forward"] = (future, action)
    connection.handle_api_result(
        ApiResult.model_validate(
            {"status": status, "retcode": code, "data": {"message_id": -77}, "echo": "forward"}
        )
    )
    data = await future
    assert data == {"message_id": -77} and data.confirmed is confirmed


async def test_t5_proactive_cancel_preserves_prefix_and_restart_block(tmp_path):
    from app.conversation.models import DeliveryCancelled

    db = await make_db(tmp_path)
    result = DeliveryResult(
        "cancelled", (ConfirmedDelivery("text", "ACKED-PREFIX", 42),), "cancelled", True
    )
    send = AsyncMock(side_effect=DeliveryCancelled(result))
    history = AsyncMock(return_value=True)
    bot, behavior = proactive_bot(db, send, history)
    candidate = SimpleNamespace(reason="normal", topic="synthetic")
    scheduler = BehaviorScheduler(bot, behavior)
    try:
        assert await scheduler.authorize_delivery_scope(
            "private:20001", reason="synthetic enrollment", producers_quiesced=True
        )
        with pytest.raises(DeliveryCancelled):
            await scheduler._send_initiative("private:20001", "20001", candidate)
        history.assert_awaited_once_with("private:20001", "ACKED-PREFIX")
        await db.close()
        db = await make_db(tmp_path)
        bot.database = db
        fresh = BehaviorScheduler(bot, behavior)
        assert not await fresh._send_initiative("private:20001", "20001", candidate)
        assert send.await_count == 1
    finally:
        await db.close()
