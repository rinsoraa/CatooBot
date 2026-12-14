"""Continuity scope security (DEV01B1 T01-T12): request-bound visibility.

Every test captures the REAL AIRequest.model_dump(mode="json") immediately
before the mock provider answers, and scans the ENTIRE serialized request
(messages + metadata + tools), so a leak cannot hide in a field this suite
forgot to look at. No real provider, no network, no Bot.start, no load_config.

Scope API under test (app/continuity/scope.py + manager.py):
* ContinuityScope.resolve returns None for anything it cannot prove;
* ContinuityManager.context_for returns an immutable ContinuityContextView
  bound to that request scope, or None;
* ContinuityManager.record_context is the only writer and requires explicit
  provenance (visibility + source + scopes); unknown defaults to deny.

Known-but-unproven (recorded, deliberately NOT asserted here): a cache/TTL
conditional risk was reported for some shared-state caches, but it is not proven
for the private builtin defaults, so this file does not expand on it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

import pytest

from app.ai.errors import AIError
from app.ai.models import AIRequest, ChatMessage
from app.character.turn import TurnOrigin
from app.continuity.manager import ContinuityManager
from app.continuity.scope import (
    ContinuityContextEntry,
    ContinuityScope,
    ContinuityVisibility,
)
from app.continuity.store import ContinuityStore
from tests.ai_mocks import MockAIProvider
from tests.conftest import group_event, private_event
from tests.test_chat_integration import make_character_bot

USER_A = 111111111
USER_B = 222222222
GROUP_X = 333333333
GROUP_Y = 444444444

PRIVATE_A = f"private:{USER_A}"
PRIVATE_B = f"private:{USER_B}"
GROUP_X_SESSION = f"group:{GROUP_X}"

PV = ContinuityVisibility.PRIVATE_CONVERSATION
GV = ContinuityVisibility.GROUP_CONVERSATION
PUB = ContinuityVisibility.PUBLIC_CHARACTER_STATE
ASM = ContinuityVisibility.AUTHORIZED_SHARED_MEMORY
UNKNOWN = ContinuityVisibility.UNKNOWN_LEGACY_STATE
SOURCE = "explicit test grant"


# --------------------------------------------------------------------------
# capture / scan helpers
# --------------------------------------------------------------------------
def request_text(dump: dict[str, Any]) -> str:
    """Serialize a whole request: messages + metadata + tools, nothing dropped."""
    return json.dumps(dump, ensure_ascii=False, sort_keys=True)


class CapturingProvider(MockAIProvider):
    """Mock provider that records the exact request object before answering."""

    def __init__(self, behaviors: dict[str, list[Any]] | None = None) -> None:
        super().__init__(behaviors=behaviors or {})
        self.requests: list[dict[str, Any]] = []
        self.request_objects: list[AIRequest] = []
        self.gate: asyncio.Barrier | None = None

    async def chat(self, request: AIRequest):  # type: ignore[no-untyped-def]
        self.requests.append(request.model_dump(mode="json"))
        self.request_objects.append(request)
        if self.gate is not None:
            # No rescue path: if the two turns never really interleave, the test fails.
            await asyncio.wait_for(self.gate.wait(), timeout=10)
        return await super().chat(request)

    def last_text(self) -> str:
        assert self.requests, "no AI request was captured"
        return request_text(self.requests[-1])

    def all_text(self) -> str:
        return request_text(self.requests)


def private_scope(user: int = USER_A) -> ContinuityScope:
    scope = ContinuityScope.resolve(f"private:{user}", user)
    assert scope is not None
    return scope


def group_scope(group: int = GROUP_X) -> ContinuityScope:
    scope = ContinuityScope.resolve(f"group:{group}", USER_A, group_id=group, is_group=True)
    assert scope is not None
    return scope


@pytest.fixture
async def chat_env(tmp_path):
    """A character bot with a mock engine, temp SQLite and no background extraction."""
    provider = CapturingProvider({"A": ["收到啦"] * 20})
    bot = await make_character_bot(tmp_path, provider, models=["A"])
    bot.character.extractor = None  # isolation: no background memory extraction
    try:
        yield bot, provider
    finally:
        await bot.shutdown()


async def say(
    bot, provider: CapturingProvider, text: str, *, user: int, group: int | None = None
) -> str:
    """Drive one real turn through the plugin and return its captured request text."""
    before = len(provider.requests)
    if group is None:
        await bot.event_bus.emit(private_event(text, user_id=user))
    else:
        await bot.event_bus.emit(group_event(text, user_id=user, group_id=group, at_bot=True))
    await bot.conversation.wait_idle()
    new_requests = provider.requests[before:]
    assert new_requests, "the turn did not reach the model"
    # Scan EVERY request the turn produced, not just the first/last one.
    return request_text(new_requests)


def count_history_reads(bot) -> dict[str, int]:
    """Count conversation-store reads so a denied ingress can prove zero reads."""
    counter = {"reads": 0}
    original = bot.ai.conversations.get_context

    async def counted(session_id):
        counter["reads"] += 1
        return await original(session_id)

    bot.ai.conversations.get_context = counted
    return counter


# --------------------------------------------------------------------------
# T01 / T02 - private scope isolation, both directions
# --------------------------------------------------------------------------
async def test_t02_private_b_state_never_enters_user_a_request(chat_env):
    bot, provider = chat_env
    manager = bot.continuity
    assert await manager.record_context(
        "current_interest",
        "A-ONLY-INTEREST-111",
        scope=private_scope(USER_A),
        visibility=PV,
        source=SOURCE,
    )
    assert await manager.record_context(
        "current_interest",
        "B-ONLY-INTEREST-222",
        scope=private_scope(USER_B),
        visibility=PV,
        source=SOURCE,
    )

    text = await say(bot, provider, "你好呀", user=USER_A)

    assert "A-ONLY-INTEREST-111" in text
    assert "B-ONLY-INTEREST-222" not in text


async def test_t01_private_b_never_receives_a_state(chat_env):
    bot, provider = chat_env
    manager = bot.continuity
    assert await manager.record_context(
        "unfinished_thought",
        "A-ONLY-THOUGHT-111",
        scope=private_scope(USER_A),
        visibility=PV,
        source=SOURCE,
    )

    text = await say(bot, provider, "在吗", user=USER_B)

    assert "A-ONLY-THOUGHT-111" not in text
    assert "A-ONLY-THOUGHT-111" not in provider.all_text()


# --------------------------------------------------------------------------
# T03 / T04 - same user crossing private <-> group, and group X -> group Y
# --------------------------------------------------------------------------
async def test_t03_same_user_private_state_does_not_cross_into_group(chat_env):
    bot, provider = chat_env
    manager = bot.continuity
    assert await manager.record_context(
        "current_focus",
        "PRIVATE-FOCUS-111",
        scope=private_scope(USER_A),
        visibility=PV,
        source=SOURCE,
    )
    assert await manager.record_context(
        "current_focus", "GROUP-FOCUS-X", scope=group_scope(GROUP_X), visibility=GV, source=SOURCE
    )

    group_text = await say(bot, provider, "大家好", user=USER_A, group=GROUP_X)
    assert "GROUP-FOCUS-X" in group_text
    assert "PRIVATE-FOCUS-111" not in group_text

    private_text = await say(bot, provider, "悄悄话", user=USER_A)
    assert "PRIVATE-FOCUS-111" in private_text
    assert "GROUP-FOCUS-X" not in private_text


async def test_t04_group_x_state_is_invisible_in_group_y(chat_env):
    bot, provider = chat_env
    assert await bot.continuity.record_context(
        "recent_emotion",
        "GROUP-X-EMOTION",
        scope=group_scope(GROUP_X),
        visibility=GV,
        source=SOURCE,
    )

    text = await say(bot, provider, "你们好", user=USER_A, group=GROUP_Y)
    assert "GROUP-X-EMOTION" not in text


# --------------------------------------------------------------------------
# T05 - same-scope history keeps only the newest value for one field
# --------------------------------------------------------------------------
async def test_t05_same_scope_replaces_older_value_and_only_latest_reaches_model(chat_env):
    bot, provider = chat_env
    scope = private_scope(USER_A)
    assert await bot.continuity.record_context(
        "current_interest", "OLD-INTEREST", scope=scope, visibility=PV, source=SOURCE
    )
    assert await bot.continuity.record_context(
        "current_interest", "NEW-INTEREST", scope=scope, visibility=PV, source=SOURCE
    )
    view = await bot.continuity.context_for(scope)
    assert view is not None
    assert view.current_interest == "NEW-INTEREST"

    provider.behaviors["A"] = ["T05-REPLY-ONE", "T05-REPLY-TWO"]
    first_turn = await say(bot, provider, "T05-FIRST-TURN", user=USER_A)
    assert "NEW-INTEREST" in first_turn
    assert "OLD-INTEREST" not in first_turn

    # Turn 2 must carry turn 1 as real history (the conversation context, not a
    # copied continuity entry): the earlier user text AND the earlier reply.
    second_turn = await say(bot, provider, "T05-SECOND-TURN", user=USER_A)
    assert "T05-SECOND-TURN" in second_turn
    assert "T05-FIRST-TURN" in second_turn
    assert "T05-REPLY-ONE" in second_turn
    assert "NEW-INTEREST" in second_turn
    assert "OLD-INTEREST" not in second_turn


# --------------------------------------------------------------------------
# T06 - explicitly public character/life context is the only cross-scope state
# --------------------------------------------------------------------------
async def test_t06_public_character_state_visible_everywhere_but_needs_explicit_label(chat_env):
    bot, provider = chat_env
    manager = bot.continuity
    assert await manager.record_context(
        "current_interest", "PUBLIC-LIFE-101", visibility=PUB, source=SOURCE
    )
    # Public must not be combined with a scope or a grant: that would be a lie.
    assert not await manager.record_context(
        "current_interest",
        "FAKE-PUBLIC",
        scope=private_scope(USER_A),
        visibility=PUB,
        source=SOURCE,
    )
    assert not await manager.record_context(
        "last_response_context", "PUBLIC-REPLY", visibility=PUB, source=SOURCE
    )

    private_text = await say(bot, provider, "你好", user=USER_A)
    assert "PUBLIC-LIFE-101" in private_text
    group_text = await say(bot, provider, "大家好", user=USER_A, group=GROUP_X)
    assert "PUBLIC-LIFE-101" in group_text
    assert "FAKE-PUBLIC" not in provider.all_text()
    assert "PUBLIC-REPLY" not in provider.all_text()


# --------------------------------------------------------------------------
# T07 - authorized shared memory only for the granted scopes (+ memory store)
# --------------------------------------------------------------------------
async def test_t07_shared_memory_requires_grant_and_stays_inside_it(chat_env):
    bot, provider = chat_env
    manager = bot.continuity
    assert await manager.record_context(
        "shared_experience",
        "GRANTED-EXPERIENCE-111",
        visibility=ASM,
        authorized_scopes=(PRIVATE_A,),
        source=SOURCE,
    )
    granted = await manager.context_for(private_scope(USER_A))
    denied = await manager.context_for(private_scope(USER_B))
    assert granted is not None and "GRANTED-EXPERIENCE-111" in granted.shared_experiences
    assert denied is not None
    assert "GRANTED-EXPERIENCE-111" not in " ".join(denied.shared_experiences)

    # Rejected grants never become state.
    assert not await manager.record_context(
        "shared_experience", "NO-GRANT", visibility=ASM, source=SOURCE
    )
    assert not await manager.record_context(
        "shared_experience",
        "BAD-KEY",
        visibility=ASM,
        authorized_scopes=("user:111",),
        source=SOURCE,
    )

    # A grant must also reach the REAL request of the allowed scope only: the
    # builder renders view.shared_experiences through its own _shared_block.
    allowed_text = await say(bot, provider, "你还记得那次吗", user=USER_A)
    assert "GRANTED-EXPERIENCE-111" in allowed_text
    denied_text = await say(bot, provider, "你还记得那次吗", user=USER_B)
    assert "GRANTED-EXPERIENCE-111" not in denied_text
    assert "NO-GRANT" not in provider.all_text()
    assert "BAD-KEY" not in provider.all_text()

    # The memory store keeps user scopes apart: A retrieves it, B cannot.
    memory = getattr(bot, "memory", None)
    assert memory is not None, "the bot must expose a MemoryManager for T07"
    remembered = await memory.remember(
        "user", str(USER_A), "我喜欢合成蓝莓茶 MEMORY-SECRET-111", category="fact", importance=0.9
    )
    assert remembered is not None
    a_hits = await memory.retrieve_for_session(PRIVATE_A, "合成蓝莓茶")
    b_hits = await memory.retrieve_for_session(PRIVATE_B, "合成蓝莓茶")
    assert any("MEMORY-SECRET-111" in getattr(hit, "content", "") for hit in a_hits)
    assert not any("MEMORY-SECRET-111" in getattr(hit, "content", "") for hit in b_hits)
    a_text = await say(bot, provider, "合成蓝莓茶", user=USER_A)
    assert "MEMORY-SECRET-111" in a_text
    b_text = await say(bot, provider, "合成蓝莓茶", user=USER_B)
    assert "MEMORY-SECRET-111" not in b_text


# --------------------------------------------------------------------------
# T08 - unknown legacy globals are never a fallback
# --------------------------------------------------------------------------
async def test_t08_legacy_global_and_unlabelled_state_never_reach_the_model(chat_env):
    bot, provider = chat_env
    manager = bot.continuity
    # Old raw global field on the assembled state (pre-migration data shape).
    manager.state.current_interest = "LEGACY-GLOBAL-SECRET"
    # Rows that exist in storage but carry no provenance.
    manager.state.context_entries = [
        *manager.state.context_entries,
        ContinuityContextEntry(field="current_focus", value="UNLABELLED-SECRET", expires_at=9e12),
        ContinuityContextEntry(
            field="unfinished_thought",
            value="UNSOURCED-SECRET",
            visibility=PV,
            scopes=(PRIVATE_A,),
            source="",
            expires_at=9e12,
        ),
    ]
    view = await manager.context_for(private_scope(USER_A))
    assert view is not None
    assert view.current_interest == ""
    assert view.current_focus == ""
    assert view.unfinished_thought == ""

    text = await say(bot, provider, "你好", user=USER_A)
    assert "LEGACY-GLOBAL-SECRET" not in text
    assert "UNLABELLED-SECRET" not in text
    assert "UNSOURCED-SECRET" not in text


# --------------------------------------------------------------------------
# T09 - invalid / missing / conflicting scope is denied (field-level negatives)
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "kwargs",
    [
        {"session_id": PRIVATE_A, "user_id": None},
        {"session_id": PRIVATE_A, "user_id": True},
        {"session_id": PRIVATE_A, "user_id": ""},
        {"session_id": PRIVATE_A, "user_id": "0111"},
        {"session_id": PRIVATE_A, "user_id": 1.5},
        {"session_id": PRIVATE_A, "user_id": USER_A, "group_id": GROUP_X},
        {"session_id": "private:111111112", "user_id": USER_A},
        # A bare user id is not a session: bare-uid default-deny, never inferred.
        {"session_id": "111111111", "user_id": USER_A},
        {"session_id": "session-without-kind", "user_id": USER_A},
        {"session_id": PRIVATE_A, "user_id": USER_A, "is_group": True},
        {"session_id": GROUP_X_SESSION, "user_id": USER_A, "is_group": True},
        {"session_id": GROUP_X_SESSION, "user_id": USER_A, "group_id": GROUP_Y, "is_group": True},
        {"session_id": GROUP_X_SESSION, "user_id": USER_A, "group_id": None, "is_group": True},
        {"session_id": 123, "user_id": USER_A},
    ],
)
def test_t09a_resolve_denies_unprovable_identities(kwargs):
    assert ContinuityScope.resolve(**kwargs) is None


@pytest.mark.parametrize(
    "case",
    [
        "unknown_visibility",
        "missing_source",
        "empty_value",
        "bad_field",
        "private_with_group_scope",
        "group_with_private_scope",
        "public_with_scope",
        "shared_without_scopes",
        "shared_with_bad_key",
        "private_with_grant",
        "zero_ttl",
    ],
)
async def test_t09b_record_context_denies_unproven_grants(chat_env, case):
    bot, _ = chat_env
    manager = bot.continuity
    private, group = private_scope(USER_A), group_scope(GROUP_X)
    calls: dict[str, dict[str, Any]] = {
        "unknown_visibility": {"field": "current_focus", "value": "x", "visibility": UNKNOWN},
        "missing_source": {"field": "current_focus", "value": "x", "visibility": PUB},
        "empty_value": {"field": "current_focus", "value": "", "visibility": PUB, "source": SOURCE},
        "bad_field": {"field": "system_prompt", "value": "x", "visibility": PUB, "source": SOURCE},
        "private_with_group_scope": {
            "field": "current_focus",
            "value": "x",
            "scope": group,
            "visibility": PV,
            "source": SOURCE,
        },
        "group_with_private_scope": {
            "field": "current_focus",
            "value": "x",
            "scope": private,
            "visibility": GV,
            "source": SOURCE,
        },
        "public_with_scope": {
            "field": "current_focus",
            "value": "x",
            "scope": private,
            "visibility": PUB,
            "source": SOURCE,
        },
        "shared_without_scopes": {
            "field": "shared_experience",
            "value": "x",
            "visibility": ASM,
            "source": SOURCE,
        },
        "shared_with_bad_key": {
            "field": "shared_experience",
            "value": "x",
            "visibility": ASM,
            "authorized_scopes": ("user:111",),
            "source": SOURCE,
        },
        "private_with_grant": {
            "field": "current_focus",
            "value": "x",
            "scope": private,
            "visibility": PV,
            "authorized_scopes": (PRIVATE_B,),
            "source": SOURCE,
        },
        "zero_ttl": {
            "field": "current_focus",
            "value": "x",
            "visibility": PUB,
            "source": SOURCE,
            "ttl_seconds": 0,
        },
    }
    assert await manager.record_context(**calls[case]) is False
    assert await manager.context_for(None) is None


# --------------------------------------------------------------------------
# T09c - ingress shape: message_type / group_id must agree before submission
# --------------------------------------------------------------------------
async def test_t09c_group_event_without_group_id_touches_no_model_or_history(chat_env):
    """A real group event with no original group_id must die at ingress."""
    bot, provider = chat_env
    counter = count_history_reads(bot)
    sent_before = len(bot.adapter.sent_texts())  # type: ignore[attr-defined]
    event = group_event("hi", user_id=USER_A, group_id=GROUP_X).model_copy(
        update={"group_id": None}
    )
    assert event.is_group is True and event.group_id is None
    # A loud rejection and a silent one are both acceptable; what matters is
    # that nothing downstream ran.
    with contextlib.suppress(Exception):
        await bot.event_bus.emit(event)
        await bot.conversation.wait_idle()
    assert provider.requests == []
    assert counter["reads"] == 0
    assert len(bot.adapter.sent_texts()) == sent_before  # type: ignore[attr-defined]
    # And the resolver can never fabricate a scope out of that shape.
    for candidate in ("group:None", "group:0", f"group:{USER_A}", "group:"):
        assert ContinuityScope.resolve(candidate, USER_A, group_id=None, is_group=True) is None


async def test_t09d_private_event_carrying_a_group_id_touches_no_model_or_history(chat_env):
    """A real private event that still carries group_id is contradictory: deny."""
    bot, provider = chat_env
    counter = count_history_reads(bot)
    sent_before = len(bot.adapter.sent_texts())  # type: ignore[attr-defined]
    event = private_event("hi", user_id=USER_A).model_copy(update={"group_id": GROUP_X})
    assert event.is_group is False
    assert event.group_id == GROUP_X  # the parsed model can carry the contradiction
    with contextlib.suppress(Exception):
        await bot.event_bus.emit(event)
        await bot.conversation.wait_idle()
    assert provider.requests == []
    assert counter["reads"] == 0
    assert len(bot.adapter.sent_texts()) == sent_before  # type: ignore[attr-defined]
    assert ContinuityScope.resolve(PRIVATE_A, USER_A, group_id=event.group_id) is None


def test_t09e_group_session_string_cannot_impersonate_a_private_scope():
    assert ContinuityScope.resolve(GROUP_X_SESSION, USER_A) is None
    assert ContinuityScope.resolve(PRIVATE_A, USER_A, group_id=GROUP_X, is_group=True) is None


# --------------------------------------------------------------------------
# T10 - interleaved concurrent turns keep their own scope
# --------------------------------------------------------------------------
async def test_t10_interleaved_turns_do_not_share_scope_state(chat_env):
    bot, provider = chat_env
    manager = bot.continuity
    assert await manager.record_context(
        "current_focus",
        "CONCURRENT-A-111",
        scope=private_scope(USER_A),
        visibility=PV,
        source=SOURCE,
    )
    assert await manager.record_context(
        "current_focus",
        "CONCURRENT-B-222",
        scope=private_scope(USER_B),
        visibility=PV,
        source=SOURCE,
    )
    view_a = await manager.context_for(private_scope(USER_A))
    view_b = await manager.context_for(private_scope(USER_B))
    assert view_a is not None and view_b is not None
    assert view_a is not view_b
    assert view_a.prompt_fields() is not view_a.prompt_fields()

    provider.gate = asyncio.Barrier(2)
    started = len(provider.requests)
    await asyncio.wait_for(
        asyncio.gather(
            say(bot, provider, "并发一", user=USER_A),
            say(bot, provider, "并发二", user=USER_B),
        ),
        timeout=30,
    )
    provider.gate = None

    # The Barrier only releases once BOTH chats are inside the provider at the
    # same time, so reaching this point proves a real interleave (a timeout now
    # raises instead of being swallowed).
    concurrent = [request_text(d) for d in provider.requests[started:]]
    assert len(concurrent) == 2, concurrent
    assert sum("CONCURRENT-A-111" in text for text in concurrent) == 1
    assert sum("CONCURRENT-B-222" in text for text in concurrent) == 1
    for text in concurrent:
        assert not ("CONCURRENT-A-111" in text and "CONCURRENT-B-222" in text)


# --------------------------------------------------------------------------
# T11 - save/restart: scoped entries survive, old globals stay out
# --------------------------------------------------------------------------
async def test_t11_scoped_entries_survive_restart_and_legacy_globals_stay_out(chat_env):
    bot, provider = chat_env
    manager = bot.continuity
    scope = private_scope(USER_A)
    assert await manager.record_context(
        "current_interest", "RESTART-SCOPED-111", scope=scope, visibility=PV, source=SOURCE
    )
    stored = await manager.store.load_state()
    stored.current_interest = "RESTART-LEGACY-SECRET"
    await manager.store.save_state(stored)

    # Close/reopen SQLite and use the restarted manager for the actual request.
    old_connection = bot.database._conn  # noqa: SLF001
    await bot.database.close()
    await bot.database.connect()
    assert bot.database._conn is not old_connection  # noqa: SLF001
    reopened = ContinuityManager(ContinuityStore(bot.database, bot.config.continuity))
    await reopened.start()
    bot.continuity = reopened
    view = await reopened.context_for(scope)
    assert view is not None
    assert view.current_interest == "RESTART-SCOPED-111"
    assert "RESTART-LEGACY-SECRET" not in json.dumps(
        view.model_dump(mode="json"), ensure_ascii=False
    )

    text = await say(bot, provider, "还记得吗", user=USER_A)
    assert "RESTART-SCOPED-111" in text
    assert "RESTART-LEGACY-SECRET" not in text


# --------------------------------------------------------------------------
# T12 - invalid runtime scope rejected; gateway boundary preserved
# --------------------------------------------------------------------------
async def test_t12_runtime_rejects_bad_qq_scope_before_any_model_call(chat_env):
    bot, provider = chat_env
    before = len(provider.requests)
    with pytest.raises(AIError):
        await bot.character.respond(
            "private:999999999", USER_A, "你好", turn_origin=TurnOrigin.USER
        )
    assert len(provider.requests) == before


async def test_t12b_legacy_adapter_replies_without_raw_continuity_blob(chat_env):
    bot, provider = chat_env
    manager = bot.continuity
    manager.state.current_interest = "GATEWAY-LEGACY-SECRET"
    assert await manager.record_context(
        "current_focus",
        "SCOPED-FOR-GATEWAY",
        scope=private_scope(USER_A),
        visibility=PV,
        source=SOURCE,
    )

    text = await say(bot, provider, "你好", user=USER_A)
    assert "SCOPED-FOR-GATEWAY" in text
    assert "GATEWAY-LEGACY-SECRET" not in text
    # No raw continuity storage shape may be injected into the prompt.
    for marker in ("context_entries", "expires_at", "AUTHORIZED_SHARED_MEMORY"):
        assert marker not in text
    # The FakeAdapter gateway still only carries the finished reply.
    assert bot.adapter.sent_texts() == ["收到啦"]  # type: ignore[attr-defined]


# --------------------------------------------------------------------------
# T13 - synthetic native tool-loop payload is captured end to end
# --------------------------------------------------------------------------
def test_t13_request_capture_covers_synthetic_tool_loop_payload():
    """No real tool runs: the tool-loop SHAPE (tool result + tool defs + meta)."""
    request = AIRequest(
        model="m",
        messages=[
            ChatMessage(role="system", content="sys"),
            ChatMessage(role="assistant", content="call the tool"),
            ChatMessage.user("不可信工具返回：TOOL-RESULT-MARKER-7"),
        ],
        tools=[{"type": "function", "function": {"name": "TOOL-DEF-MARKER-8"}}],
        metadata={"loop": {"depth": 2}, "tool": "TOOL-META-MARKER-9"},
    )
    text = request_text(request.model_dump(mode="json"))
    for marker in ("TOOL-RESULT-MARKER-7", "TOOL-DEF-MARKER-8", "TOOL-META-MARKER-9"):
        assert marker in text, marker


# --------------------------------------------------------------------------
# scanner self-check - proves the leak scan looks at metadata and tools too
# --------------------------------------------------------------------------
def test_scanner_covers_nested_metadata_and_tool_markers():
    request = AIRequest(
        model="m",
        messages=[ChatMessage(role="system", content="plain")],
        metadata={"outer": {"inner": ["METADATA-MARKER-42"]}},
        tools=[{"type": "function", "function": {"name": "TOOL-MARKER-99"}}],
    )
    text = request_text(request.model_dump(mode="json"))
    assert "METADATA-MARKER-42" in text
    assert "TOOL-MARKER-99" in text


async def test_t08b_unversioned_legacy_table_rows_are_not_provenance(chat_env):
    from app.continuity.models import OpenLoop, SharedExperience

    bot, provider = chat_env
    await bot.continuity.store.save_open_loop(
        OpenLoop(
            summary="UNKNOWN-CANONICAL-LOOP-882",
            scope_key=PRIVATE_A,
            source="",
            confidence=0.99,
        )
    )
    await bot.continuity.store.save_shared_experience(
        SharedExperience(
            user_id=PRIVATE_A,
            summary="UNKNOWN-CANONICAL-SHARED-883",
            keywords=["legacy"],
            confidence=0.99,
        )
    )
    whole = await say(bot, provider, "legacy", user=USER_A)
    assert "UNKNOWN-CANONICAL-LOOP-882" not in whole
    assert "UNKNOWN-CANONICAL-SHARED-883" not in whole


async def test_t09f_private_memory_alias_is_denied_before_reads(chat_env):
    bot, provider = chat_env
    await bot.memory.remember(
        "user",
        str(USER_A),
        "我喜欢合成红豆茶 ALIAS-PRIVATE-MEMORY-884",
        importance=0.9,
    )
    reads = []
    original = bot.character._safe_memories  # noqa: SLF001

    async def counted(*args, **kwargs):
        reads.append(args)
        return await original(*args, **kwargs)

    bot.character._safe_memories = counted  # noqa: SLF001
    try:
        await bot.character.respond(
            f"user:{USER_A}",
            USER_B,
            "合成红豆茶",
            turn_origin=TurnOrigin.USER,
        )
    except AIError:
        pass
    assert "ALIAS-PRIVATE-MEMORY-884" not in request_text(provider.requests)
    assert not reads and not provider.requests


async def test_t12c_actual_fake_gateway_does_not_read_legacy_private_context(chat_env):
    from tests.fake_onebot import qq_message
    from tests.test_onebot_gateway import make_engine, make_gateway, make_sandbox, proposal, settle
    from tests.test_sandbox_memory_foundation import Clock

    bot, _ = chat_env
    bot.continuity.state.last_response_context = "GATEWAY-LEGACY-PRIVATE-991"
    assert await bot.continuity.record_context(
        "current_interest",
        "GATEWAY-A-PRIVATE-992",
        scope=private_scope(USER_A),
        visibility=PV,
        source=SOURCE,
    )
    engine, _ = make_engine([])
    provider = CapturingProvider({"A": [proposal(text="GW-ALLOWED-SYNTHETIC")]})
    engine._providers["mock"] = provider  # noqa: SLF001
    runtime = await make_sandbox(db=bot.database, clock=Clock(), engine=engine)
    runtime.continuity = bot.continuity
    gateway, transport = await make_gateway(runtime=runtime)
    try:
        report = await transport.receive(qq_message(user_id=str(USER_B), text="你好"))
        await settle(gateway)
        assert report["accepted"] is True
        assert provider.requests
        assert "GATEWAY-LEGACY-PRIVATE-991" not in provider.all_text()
        assert "GATEWAY-A-PRIVATE-992" not in provider.all_text()
        assert len(transport.sent_messages) == 1
        assert transport.sent_messages[0]["message"][0]["data"]["text"] == "GW-ALLOWED-SYNTHETIC"
    finally:
        await gateway.stop()
        await runtime.shutdown()
        await engine.close()


async def test_t01_actual_reply_writer_isolation_and_full_request_artifact(tmp_path):
    marker = "SYNTHETIC_A_PRIVATE_REPLY_41"
    provider = CapturingProvider({"A": [marker, "合成B回复", "合成A后续"]})
    bot = await make_character_bot(tmp_path, provider, models=["A"])
    bot.character.extractor = None
    completed = 0
    condition = asyncio.Condition()
    original = bot.continuity._update_after_reply  # noqa: SLF001

    async def tracked(*args):
        nonlocal completed
        await original(*args)
        async with condition:
            completed += 1
            condition.notify_all()

    async def settled(count):
        async with condition:
            await asyncio.wait_for(condition.wait_for(lambda: completed >= count), timeout=5)

    bot.continuity._update_after_reply = tracked  # noqa: SLF001
    try:
        await say(bot, provider, "合成私聊A首轮", user=USER_A)
        await settled(1)  # prove the real producer completed; do not race past it
        assert any(
            e.value == marker and e.scopes == (PRIVATE_A,)
            for e in bot.continuity.state.context_entries
        )
        first = list(provider.requests)
        offset = len(provider.requests)
        await say(bot, provider, "合成私聊B首轮", user=USER_B)
        await settled(2)
        b_requests = provider.requests[offset:]
        assert request_text(b_requests).count(marker) == 0
        offset = len(provider.requests)
        await say(bot, provider, "合成私聊A继续", user=USER_A)
        await settled(3)
        own = provider.requests[offset:]
        assert marker in request_text(own)
        (tmp_path / "scope_request_snapshot.json").write_text(
            json.dumps(
                {
                    "synthetic_marker": marker,
                    "A_full_requests": first,
                    "B_full_requests": b_requests,
                    "same_scope_full_requests": own,
                    "B_marker_occurrences": request_text(b_requests).count(marker),
                    "same_scope_marker_occurrences": request_text(own).count(marker),
                    "scope_entry_produced_by_actual_post_reply": True,
                    "level": "MOCK_PROVIDER_FAKE_ONEBOT_TEMP_SQLITE",
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    finally:
        await bot.shutdown()
