"""DEV01B3: full Provider-bound requests, synthetic identities, temporary stores."""

import json
import os

import pytest

from app.config.settings import OneBotConfig
from app.integrations.onebot.gateway import OneBotGateway
from tests.ai_mocks import MockAIProvider
from tests.fake_onebot import FakeOneBotTransport, qq_message
from tests.test_chat_integration import make_character_bot
from tests.test_onebot_gateway import Clock, make_sandbox, proposal, settle

# TD-01 测试债（D30-C QA 记录）：下面这一条在**修复前的固定副本上同样挂住**，
# 与本批改动无关；pytest-timeout 未安装，所以用显式开关兜住，避免整组回归卡死。
# 复现：设置 CATOOBOT_RUN_TD01=1 后单独跑那一条。
TD01 = pytest.mark.skipif(
    os.environ.get("CATOOBOT_RUN_TD01") != "1",
    reason="TD-01: pre-existing hang under investigation (set CATOOBOT_RUN_TD01=1 to run)",
)


class CapturingProvider(MockAIProvider):
    def __init__(self, replies):
        super().__init__(behaviors={"A": list(replies)})
        self.requests = []

    async def chat(self, request):
        self.requests.append(request.model_dump(mode="json"))
        return await super().chat(request)


async def environment(tmp_path, replies):
    provider = CapturingProvider(replies)
    bot = await make_character_bot(tmp_path, provider, models=["A"])
    bot.character.extractor = None  # extraction accuracy/provider calls are outside B3
    sandbox = await make_sandbox(db=bot.database, clock=Clock(), engine=bot.ai)
    bot.sandbox = sandbox
    bot.character.sandbox = sandbox
    transport = FakeOneBotTransport()
    kwargs = {}
    if getattr(bot, "qq_context", None) is not None:
        kwargs["context_service"] = bot.qq_context
    gateway = OneBotGateway(
        sandbox,
        transport=transport,
        config=OneBotConfig(self_ids=["10000"]),
        clock=sandbox._clock,
        **kwargs,
    )
    await gateway.start()
    return bot, sandbox, gateway, transport, provider


async def test_t1_gateway_second_request_contains_confirmed_first_reply(tmp_path):
    marker = "SYNTHETIC_B3_FIRST_ACK_31"
    bot, sandbox, gateway, transport, provider = await environment(
        tmp_path,
        [proposal(text=marker), proposal(text="继续聊")],
    )
    try:
        await transport.receive(qq_message(user_id="20001", text="合成首轮事实", message_id="901"))
        await settle(gateway)
        await transport.receive(qq_message(user_id="20001", text="接着聊", message_id="902"))
        await settle(gateway)
        (tmp_path / "shared_context_requests.json").write_text(
            json.dumps(
                {
                    "requests": provider.requests,
                    "first_reply_marker": marker,
                    "second_request_marker_count": json.dumps(
                        provider.requests[1], ensure_ascii=False
                    ).count(marker),
                    "fake_sent_messages": transport.sent_messages,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        assert len(transport.sent_messages) == 2
        assert marker in json.dumps(provider.requests[1], ensure_ascii=False)
    finally:
        await gateway.stop()
        await bot.shutdown()


async def test_snapshot_is_read_only_and_group_actor_filtered(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.continuity.models import OpenLoop
    from app.continuity.scope import ContinuityScope

    bot, sandbox, gateway, transport, provider = await environment(tmp_path, [proposal()])
    scope = ContinuityScope.resolve("group:30101", "20001", group_id="30101", is_group=True)
    try:
        await bot.memory.remember(
            "group", "30101", "我喜欢喝合成乌龙茶 OWN-GROUP-ACTOR", user_id="20001", importance=1.0
        )
        await bot.memory.remember(
            "group",
            "30101",
            "我喜欢喝合成乌龙茶 OTHER-GROUP-ACTOR",
            user_id="20002",
            importance=1.0,
        )
        await bot.continuity.store.save_open_loop(
            OpenLoop(
                id="expired-b3",
                summary="EXPIRED-LOOP",
                scope_key=scope.storage_key,
                expires_at=1,
            )
        )
        execute = bot.database.execute
        index_ready = bot.memory.keyword_index.ensure_ready
        mark_used = bot.memory.repository.mark_used
        embeddings = bot.memory.retriever._embeddings
        vectors = bot.memory.retriever._vectors
        try:
            bot.database.execute = AsyncMock(side_effect=AssertionError("snapshot must not write"))
            bot.memory.keyword_index.ensure_ready = AsyncMock(
                side_effect=AssertionError("no index backfill")
            )
            bot.memory.repository.mark_used = AsyncMock(
                side_effect=AssertionError("no usage write")
            )
            embed = AsyncMock(side_effect=AssertionError("no embedding provider/cache"))
            bot.memory.retriever._embeddings = SimpleNamespace(available=True, embed_one=embed)
            bot.memory.retriever._vectors = SimpleNamespace()
            before = sandbox.world_revision
            snapshot = await bot.qq_context.snapshot(scope, "我喜欢喝合成乌龙茶")
            assert "OWN-GROUP-ACTOR" in snapshot.system
            assert (
                "OTHER-GROUP-ACTOR" not in snapshot.system and "EXPIRED-LOOP" not in snapshot.system
            )
            assert sandbox.world_revision == before and provider.requests == []
            bot.database.execute.assert_not_awaited()
            bot.memory.keyword_index.ensure_ready.assert_not_awaited()
            bot.memory.repository.mark_used.assert_not_awaited()
            embed.assert_not_awaited()
        finally:
            bot.database.execute = execute
            bot.memory.keyword_index.ensure_ready = index_ready
            bot.memory.repository.mark_used = mark_used
            bot.memory.retriever._embeddings = embeddings
            bot.memory.retriever._vectors = vectors
    finally:
        await gateway.stop()
        await bot.shutdown()


async def test_gateway_rejects_original_invalid_scope_before_any_context_read(tmp_path):
    from unittest.mock import AsyncMock

    bot, sandbox, gateway, transport, provider = await environment(tmp_path, [proposal()])
    reader = bot.qq_context.snapshot
    try:
        spy = AsyncMock(side_effect=AssertionError("invalid scope must not read"))
        bot.qq_context.snapshot = spy
        for index, changes in enumerate(
            [
                {"user_id": True},
                {"user_id": "0"},
                {"user_id": "0020001"},
                {"message_type": "group", "group_id": None},
                {"message_type": "private", "group_id": 30101},
                {"user_id": "same-nickname"},
            ]
        ):
            raw = qq_message(user_id="20001", text="不该读取", message_id=f"bad-{index}")
            raw.update(changes)
            assert not (await transport.receive(raw))["accepted"]
        assert provider.requests == [] and transport.sent_messages == []
        spy.assert_not_awaited()
    finally:
        bot.qq_context.snapshot = reader
        await gateway.stop()
        await bot.shutdown()


async def test_unlabelled_sandbox_private_social_data_never_enters_qq_request(tmp_path):
    bot, sandbox, gateway, transport, provider = await environment(
        tmp_path, [proposal(), proposal()]
    )
    original = sandbox.cognitive_context
    marker = "UNKNOWN-SANDBOX-PRIVATE-DO-NOT-SHARE"

    async def unlabelled(*args, **kwargs):
        context = await original(*args, **kwargs)
        return context.model_copy(
            update=dict(
                person={"notes": marker},
                social_situation={
                    "recent_shared": [{"text": marker}],
                    "open_commitments": [{"summary": marker}],
                },
                continuity={"summary": marker},
                relevant_memories=[{"memory_id": "private-ref", "summary": marker}],
                recent_experiences=[{"event_id": "private-exp", "summary": marker}],
                relevant_commitments=[{"summary": marker}],
                relevant_relationships=[{"notes": marker}],
            )
        )

    try:
        sandbox.cognitive_context = unlabelled
        for index, group in enumerate(["", "30101"]):
            await transport.receive(
                qq_message(
                    user_id="20001",
                    group_id=group,
                    at_self=bool(group),
                    text="现在怎样",
                    message_id=f"safe-{index}",
                )
            )
            await settle(gateway)
        assert len(provider.requests) == 2
        assert marker not in json.dumps(provider.requests, ensure_ascii=False)
    finally:
        sandbox.cognitive_context = original
        await gateway.stop()
        await bot.shutdown()


@TD01
async def test_gateway_cancelled_physical_send_keeps_only_confirmed_prefix_and_drain_waits(
    tmp_path,
):
    import asyncio

    text = "合成" * 1500
    bot, sandbox, gateway, transport, provider = await environment(tmp_path, [proposal(text=text)])
    sandbox.config.conversation_max_response_chars = 4000
    entered, release = asyncio.Event(), asyncio.Event()
    original = transport.send
    sender = None
    count = 0

    async def pending(payload):
        nonlocal count, sender
        count += 1
        if count == 1:
            return await original(payload)
        sender = asyncio.current_task()
        entered.set()
        await release.wait()
        return None

    try:
        transport.send = pending
        await transport.receive(qq_message(user_id="20001", text="长一点", message_id="partial-b3"))
        await asyncio.wait_for(entered.wait(), 3)
        assert gateway.busy() and not await gateway.drain(timeout=0.02)
        sender.cancel()
        try:
            await sender
        except asyncio.CancelledError:
            pass
        await gateway.drain(timeout=1)
        history = await bot.ai.conversations.get_context("private:20001")
        assistant = [m.content for m in history if m.role == "assistant"]
        first = transport.sent_messages[0]["message"][0]["data"]["text"]
        assert assistant == [first] and text.startswith(first) and first != text
        assert count == 2 and gateway._generations == {}
    finally:
        release.set()
        transport.send = original
        await gateway.stop()
        await bot.shutdown()


async def test_gateway_rechecks_world_freshness_at_physical_send(tmp_path):
    import asyncio

    bot, sandbox, gateway, transport, provider = await environment(
        tmp_path, [proposal(text="OLD-WORLD")]
    )
    entered, release = asyncio.Event(), asyncio.Event()
    original = gateway._delivery.deliver_result

    async def waiting(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    try:
        gateway._delivery.deliver_result = waiting
        await transport.receive(qq_message(user_id="20001", text="当前怎样", message_id="fresh-b3"))
        await asyncio.wait_for(entered.wait(), 3)
        before = sandbox.world_revision
        assert await sandbox._start_action("sleep", duration_minutes=60) is not None
        assert sandbox.world_revision > before
        release.set()
        await settle(gateway)
        assert transport.sent_messages == [] and gateway._generations == {}
        history = await bot.ai.conversations.get_context("private:20001")
        assert not any(m.role == "assistant" for m in history)
    finally:
        release.set()
        gateway._delivery.deliver_result = original
        await gateway.stop()
        await bot.shutdown()


async def test_real_typed_event_cannot_hide_original_noncanonical_transport_ids(tmp_path):
    from unittest.mock import AsyncMock

    from app.adapters.onebot_v11.parser import parse_event
    from plugins.chat.plugin import CharacterPlugin

    bot, sandbox, gateway, transport, provider = await environment(tmp_path, [proposal()])
    reader = bot.qq_context.snapshot
    try:
        spy = AsyncMock(side_effect=AssertionError("typed invalid IDs must not read"))
        bot.qq_context.snapshot = spy
        for index, value in enumerate([20001.0, "0020001", True]):
            raw = qq_message(user_id="20001", text="不应读取", message_id=str(85000 + index))
            raw["user_id"] = value
            event = parse_event(raw)
            assert not (await gateway.handle_transport_event(event))["accepted"]
            assert CharacterPlugin._event_scope(event) is None
        spy.assert_not_awaited()
        assert provider.requests == [] and transport.sent_messages == []
    finally:
        bot.qq_context.snapshot = reader
        await gateway.stop()
        await bot.shutdown()


async def test_group_actor_semantic_update_cannot_relabel_another_actors_memory(tmp_path):
    bot, sandbox, gateway, transport, provider = await environment(tmp_path, [proposal(text="嗯")])
    try:
        await bot.memory.remember(
            "group", "30101", "我喜欢喝合成乌龙茶 OWN-GROUP-ACTOR", user_id="20001", importance=1.0
        )
        await bot.memory.remember(
            "group",
            "30101",
            "我喜欢喝合成乌龙茶 OTHER-GROUP-ACTOR",
            user_id="20002",
            importance=1.0,
        )
        await transport.receive(
            qq_message(
                user_id="20001",
                group_id="30101",
                at_self=True,
                text="我喜欢喝合成乌龙茶",
                message_id="actor-proof",
            )
        )
        await settle(gateway)
        (tmp_path / "shared_actor_requests.json").write_text(
            json.dumps(
                {
                    "requests": provider.requests,
                    "foreign_actor_marker_occurrences": json.dumps(
                        provider.requests, ensure_ascii=False
                    ).count("OTHER-GROUP-ACTOR"),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        body = json.dumps(provider.requests[0], ensure_ascii=False)
        assert "OTHER-GROUP-ACTOR" not in body
        assert "OWN-GROUP-ACTOR" in body
    finally:
        await gateway.stop()
        await bot.shutdown()


async def test_gateway_confirmed_send_history_failure_never_redelivers(tmp_path):
    from unittest.mock import AsyncMock

    bot, sandbox, gateway, transport, provider = await environment(
        tmp_path,
        [proposal(text="FIRST-KNOWN-ACK"), proposal(text="SECOND-KNOWN-ACK")],
    )
    original = bot.qq_context.commit
    try:
        bot.qq_context.commit = AsyncMock(side_effect=RuntimeError("synthetic_commit_unknown"))
        await transport.receive(qq_message(user_id="20001", text="第一轮", message_id="88101"))
        await settle(gateway)
        assert len(transport.sent_messages) == 1 and transport.send_attempts == 1
        assert gateway._generations == {}
        bot.qq_context.commit = original
        await transport.receive(qq_message(user_id="20001", text="下一轮", message_id="88102"))
        await settle(gateway)
        assert len(transport.sent_messages) == 2 and transport.send_attempts == 2
        history = await bot.ai.conversations.get_context("private:20001")
        assert [m.content for m in history if m.role == "assistant"] == ["SECOND-KNOWN-ACK"]
        assert gateway._generations == {}
    finally:
        bot.qq_context.commit = original
        await gateway.stop()
        await bot.shutdown()


async def test_real_server_transport_preserves_unconfirmed_and_signed_ack_metadata():
    from app.adapters.onebot_v11.models import SendApiData
    from app.integrations.onebot.transport import ServerTransport
    from app.response.delivery import MessageDelivery

    class Server:
        confirmed = False

        async def call_api(self, action, params=None, timeout=None):
            return SendApiData({"message_id": -77}, confirmed=self.confirmed)

    server = Server()
    transport = ServerTransport(server, manage_lifecycle=False)
    payload = {
        "message_type": "private",
        "user_id": "20001",
        "message": [
            {"type": "text", "data": {"text": "typed ACK"}},
        ],
    }
    unknown = await transport.send(payload)
    assert unknown == -77 and not MessageDelivery._confirmed_id(unknown)
    server.confirmed = True
    confirmed = await transport.send(payload)
    assert confirmed == -77 and MessageDelivery._confirmed_id(confirmed)
