"""DEV01B3 T2-T8: QQ dual-chain shared-context matrix (fake only).

Scope of this file: T2-T8 of DEV-01B-3. T1 (the first confirmed reply reaching the
second request) lives in the shared helper tests/test_shared_qq_context.py and is
NOT duplicated here.

Chains under test
* Legacy: plugin turn on the bot (CharacterRuntime builder).
* Gateway: OneBotGateway -> sandbox -> model, with the optional qq_context service
  injected by the shared helper once the production service exists.

Determinism: the gateway is settled through the public gateway.drain
(tests.test_onebot_gateway.settle); no sleep-based gambling, no real
Provider/QQ/network, temp SQLite only.

T8 keeps only minimal B1/B2 contract pointers; the full B1/B2 suites stay in their
own files (tests/test_continuity_scope_security.py, tests/test_reply_delivery_consistency.py)
and must not be re-implemented here.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from app.continuity.scope import ContinuityScope, ContinuityVisibility
from app.conversation.models import DeliveryResult
from app.integrations.onebot.transport import ServerTransport
from tests.conftest import private_event
from tests.fake_onebot import qq_message
from tests.test_onebot_gateway import proposal, settle
from tests.test_shared_qq_context import environment

USER_A = "20001"
USER_B = "20002"
GROUP_X = "30101"
GROUP_Y = "30102"
#: a constraint every Legacy prompt carries (app/character/context.py)
PERSONA_CONSTRAINT = "禁止客服腔"


def texts(provider) -> list[str]:
    return [json.dumps(item, ensure_ascii=False) for item in provider.requests]


def replies_of(transport) -> list[str]:
    out: list[str] = []
    for message in transport.sent_messages:
        segments = message.get("message") or []
        out.append(
            "".join(
                str(segment.get("data", {}).get("text", ""))
                for segment in segments
                if isinstance(segment, dict)
            )
        )
    return out


async def legacy_turn(bot, text: str, user_id: str) -> None:
    await bot.event_bus.emit(private_event(text, user_id=int(user_id)))
    await bot.conversation.wait_idle()


async def qq_receive(
    gateway, transport, text: str, *, user_id: str, message_id: str, group_id: str = ""
) -> None:
    await transport.receive(
        qq_message(
            user_id=user_id,
            text=text,
            message_id=message_id,
            group_id=group_id,
            at_self=bool(group_id),
        )
    )
    await settle(gateway)


async def stop_all(gateway, bot, sandbox) -> None:
    await gateway.stop()
    await bot.shutdown()
    # bot owns this same sandbox and closes the shared DB afterwards.


class _StubServer:
    """The bits of the existing OneBotV11 server the ServerTransport adapter uses."""

    def __init__(self) -> None:
        self.connected = True
        self.self_id = 10000
        self.calls: list[tuple[str, dict]] = []
        self.handlers: list = []

    def set_event_handler(self, handler) -> None:
        self.handlers.append(handler)

    async def call_api(self, action, params=None, timeout=None):
        self.calls.append((action, dict(params)))
        return {"status": "ok", "retcode": 0, "data": {"message_id": 1}}


# --------------------------------------------------------------------------
# T2 - one persona source and one constraint set on both chains
# --------------------------------------------------------------------------
async def test_t2_legacy_and_gateway_requests_carry_the_same_persona_constraints(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="CatooBot.Character")
    bot, sandbox, gateway, transport, provider = await environment(
        tmp_path, [proposal(text="旧链回复"), proposal(text="网关回复")]
    )
    try:
        bot.personas.persona.identity.background = "SYNTHETIC_B3_PERSONA_SOURCE_32"
        await legacy_turn(bot, "旧链提问", USER_A)
        await qq_receive(gateway, transport, "网关提问", user_id=USER_A, message_id="t2-1")
        legacy_request, gateway_request = texts(provider)[0], texts(provider)[1]

        assert PERSONA_CONSTRAINT in legacy_request
        assert PERSONA_CONSTRAINT in gateway_request
        assert len(transport.sent_messages) == 1  # the gateway reply left exactly once

        # V35-04 D25：两条链用**同一个 persona 源**，但身份文本的权威是档案。
        # 网关重建（stored persona 早于分段 prompt）会把身份段按档案重算，所以
        # 挂在 persona 对象上的手改只在旧链可见；这不是 bug，是既定策略——
        # 重建时必须留一条 WARN 把“这次手改没被发送”说出来，不许静默。
        assert "SYNTHETIC_B3_PERSONA_SOURCE_32" in legacy_request
        assert "SYNTHETIC_B3_PERSONA_SOURCE_32" not in gateway_request
        assert "背景：" in gateway_request, "identity block must still be sent, from the bible"
        assert any(
            "re-derived identity from the bible" in str(row.getMessage()) for row in caplog.records
        ), "the rebuild must say out loud that in-memory identity edits were dropped"
    finally:
        await stop_all(gateway, bot, sandbox)


# --------------------------------------------------------------------------
# T3 - authorised memory is relevant and scope-bound on both chains
# --------------------------------------------------------------------------
async def test_t3_scoped_memory_is_visible_only_to_its_scope_and_reaches_the_request(tmp_path):
    private_marker = "B3_MEM_PRIVATE_41"
    group_marker = "B3_MEM_GROUP_42"
    bot, sandbox, gateway, transport, provider = await environment(
        tmp_path, ["记得", proposal(text="也记得")]
    )
    try:
        assert bot.memory is not None
        await bot.memory.remember(
            "user", USER_A, "我喜欢合成蓝莓茶 " + private_marker, importance=1.0, category="fact"
        )
        await bot.memory.remember(
            "group", GROUP_X, group_marker, user_id=USER_A, importance=1.0, category="fact"
        )
        scope_a = ContinuityScope.resolve(f"private:{USER_A}", USER_A)
        scope_b = ContinuityScope.resolve(f"private:{USER_B}", USER_B)
        scope_x = ContinuityScope.resolve(
            f"group:{GROUP_X}", USER_A, group_id=GROUP_X, is_group=True
        )
        scope_y = ContinuityScope.resolve(
            f"group:{GROUP_Y}", USER_A, group_id=GROUP_Y, is_group=True
        )
        assert scope_a is not None and scope_b is not None
        assert scope_x is not None and scope_y is not None

        a_hits = await bot.memory.retrieve_for_scope(scope_a, private_marker)
        b_hits = await bot.memory.retrieve_for_scope(scope_b, private_marker)
        assert any(private_marker in item.content for item in a_hits)
        assert not any(private_marker in item.content for item in b_hits)

        x_hits = await bot.memory.retrieve_for_scope(scope_x, group_marker)
        y_hits = await bot.memory.retrieve_for_scope(scope_y, group_marker)
        assert any(group_marker in item.content for item in x_hits)
        assert not any(group_marker in item.content for item in y_hits)

        # the gateway chain reads the same authorised memory for this actor
        await legacy_turn(bot, "合成蓝莓茶", USER_A)
        await qq_receive(gateway, transport, "合成蓝莓茶", user_id=USER_A, message_id="t3-1")
        assert private_marker in texts(provider)[0] and private_marker in texts(provider)[1]
    finally:
        await stop_all(gateway, bot, sandbox)


# --------------------------------------------------------------------------
# T4 - full requests stay inside their audience (private/group/legacy globals)
# --------------------------------------------------------------------------
async def test_t4_full_requests_isolate_private_group_and_legacy_globals(tmp_path):
    bot, sandbox, gateway, transport, provider = await environment(
        tmp_path,
        [proposal(text="r1"), proposal(text="r2"), proposal(text="r3"), proposal(text="r4")],
    )
    try:
        sandbox.config.social_space_map = {GROUP_X: "same-world-lane", GROUP_Y: "same-world-lane"}
        manager = bot.continuity
        private_scope = ContinuityScope.resolve(f"private:{USER_A}", USER_A)
        group_scope = ContinuityScope.resolve(
            f"group:{GROUP_X}", USER_A, group_id=GROUP_X, is_group=True
        )
        assert private_scope is not None and group_scope is not None
        pv = ContinuityVisibility.PRIVATE_CONVERSATION
        gv = ContinuityVisibility.GROUP_CONVERSATION
        pub = ContinuityVisibility.PUBLIC_CHARACTER_STATE
        assert await manager.record_context(
            "current_interest",
            "B3_PRIVATE_A",
            scope=private_scope,
            visibility=pv,
            source="explicit test grant",
        )
        assert await manager.record_context(
            "current_focus",
            "B3_GROUP_X",
            scope=group_scope,
            visibility=gv,
            source="explicit test grant",
        )
        assert await manager.record_context(
            "next_natural_direction",
            "B3_PUBLIC",
            visibility=pub,
            source="explicit test grant",
        )
        manager.state.current_interest = "B3_LEGACY_SECRET"

        await qq_receive(gateway, transport, "A 的私聊", user_id=USER_A, message_id="t4-a")
        await qq_receive(gateway, transport, "B 的私聊", user_id=USER_B, message_id="t4-b")
        await qq_receive(
            gateway, transport, "群 X", user_id=USER_A, message_id="t4-x", group_id=GROUP_X
        )
        await qq_receive(
            gateway, transport, "群 Y", user_id=USER_A, message_id="t4-y", group_id=GROUP_Y
        )

        req_a, req_b, req_x, req_y = texts(provider)[:4]
        assert "B3_PRIVATE_A" in req_a and "B3_PRIVATE_A" not in req_b
        assert "B3_PRIVATE_A" not in req_x and "B3_PRIVATE_A" not in req_y
        assert "B3_GROUP_X" in req_x and "B3_GROUP_X" not in req_y
        assert "B3_GROUP_X" not in req_a
        for request in (req_a, req_b, req_x, req_y):
            assert "B3_PUBLIC" in request  # public character state is shared by design
            assert "B3_LEGACY_SECRET" not in request
    finally:
        await stop_all(gateway, bot, sandbox)


# --------------------------------------------------------------------------
# T5 - the latest sandbox revision is what the gateway prompt sees
# --------------------------------------------------------------------------
async def test_t5_gateway_prompt_reflects_the_latest_verified_sandbox_state(tmp_path):
    bot, sandbox, gateway, transport, provider = await environment(
        tmp_path,
        [proposal(mode="acknowledge", text="嗯")],
    )
    try:
        previous = sandbox.world_revision
        assert await sandbox._start_action("sleep", duration_minutes=60) is not None
        assert sandbox.world_revision > previous
        await qq_receive(gateway, transport, "现在在干嘛", user_id=USER_A, message_id="t5-1")
        prompt = provider.requests[0]["messages"][-1]["content"]
        world = json.loads(prompt.rsplit("当前上下文：", 1)[1])["current_world"]
        assert "sleep" in json.dumps(world) or "睡觉" in json.dumps(world, ensure_ascii=False)
        assert world["world_revision"] == sandbox.world_revision
        assert sandbox.current_action.definition_id == "sleep"  # model never changed it
    finally:
        await stop_all(gateway, bot, sandbox)


# --------------------------------------------------------------------------
# T6 - unacknowledged sends never become phantom assistant history
# --------------------------------------------------------------------------
@pytest.mark.parametrize("failure", ["exception", "unconfirmed"])
async def test_t6_unacknowledged_send_has_no_phantom_assistant(tmp_path, failure):
    bot, sandbox, gateway, transport, provider = await environment(
        tmp_path, [proposal(text="幽灵回复"), proposal(text="正常回复")]
    )
    try:
        session = f"private:{USER_A}"
        if failure == "exception":
            transport.fail_next_send(999)  # every attempt of turn 1 fails
        else:
            original_send = transport.send
            state = {"turn": 1}

            async def unconfirmed(payload):
                transport.send_attempts += 1
                if state["turn"] == 1:
                    return None  # no ACK at all during the first turn
                return await original_send(payload)  # preserve the restored fake ACK

            transport.send = unconfirmed  # type: ignore[assignment]

        await qq_receive(gateway, transport, "在吗", user_id=USER_A, message_id="t6-1")
        assert transport.sent_messages == []  # nothing was acknowledged
        history = await bot.ai.conversations.get_context(session)
        assert any(message.role == "user" for message in history)  # admit() kept the fact
        assert all(
            "幽灵回复" not in message.content for message in history if message.role == "assistant"
        )
        assert getattr(gateway, "_generations", {}) == {}  # no retained generation

        # the next turn is normal: one acknowledged reply and no residual generation
        if failure == "exception":
            transport.fail_next_send(0)
        else:
            state["turn"] = 2
        await qq_receive(gateway, transport, "再来一次", user_id=USER_A, message_id="t6-2")
        assert replies_of(transport) == ["正常回复"]
        assert getattr(gateway, "_generations", {}) == {}  # cleaned after the ACK
        history = await bot.ai.conversations.get_context(session)
        assistants = [message.content for message in history if message.role == "assistant"]
        assert assistants.count("正常回复") == 1  # only the ACK becomes history
    finally:
        await stop_all(gateway, bot, sandbox)


# --------------------------------------------------------------------------
# T7 - the real server-transport adapter routes each event exactly once
# --------------------------------------------------------------------------
async def test_t7_server_transport_handler_and_fallback_are_not_double_handled():
    seen: list[str] = []

    async def on_event(event) -> None:
        seen.append("gateway")

    async def fallback(event) -> None:
        seen.append("legacy")

    server = _StubServer()
    transport = ServerTransport(server, fallback=fallback)
    await transport.start(on_event)
    handler = server.handlers[-1]
    await handler(SimpleNamespace(post_type="message"))
    await handler(SimpleNamespace(post_type="meta_event"))
    await handler(SimpleNamespace(post_type="notice"))
    assert seen == ["gateway", "legacy", "legacy"]  # exactly once, no duplicate lane


async def test_t7_same_nickname_different_ids_stay_separate(tmp_path):
    bot, sandbox, gateway, transport, provider = await environment(
        tmp_path, [proposal(text="给 A"), proposal(text="给 B")]
    )
    try:
        # identical display name, different ids: identity must come from the id
        await transport.receive(
            qq_message(user_id=USER_A, display_name="重名同学", text="我是 A", message_id="t7-a")
        )
        await settle(gateway)
        await transport.receive(
            qq_message(user_id=USER_B, display_name="重名同学", text="我是 B", message_id="t7-b")
        )
        await settle(gateway)

        assert len(provider.requests) == 2
        targets = [message.get("user_id") for message in transport.sent_messages]
        assert targets == [USER_A, USER_B]  # ids, never the nickname
    finally:
        await stop_all(gateway, bot, sandbox)


# --------------------------------------------------------------------------
# T8 - minimal B1/B2 contract pointers (full suites stay in their own files)
# --------------------------------------------------------------------------
def test_t8_b1_b2_contract_pointers_still_hold():
    # B1 pointer: an unprovable identity can never become a scope.
    assert ContinuityScope.resolve("111111111", 111111111) is None
    # B2 pointer: a DeliveryResult with no acknowledgement is not a success.
    empty = DeliveryResult()
    assert empty.status == "not_sent"
    assert empty.complete is False
    assert empty.confirmed_texts == ()
    assert empty.any_confirmed is False
