"""R18 candidate: real runtime/store/renderer; synthetic data, Mock provider only."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.character.shared_context import QQContextService
from app.continuity.scope import ContinuityScope
from app.memory.model import Memory
from app.sandbox.models import ActionDefinition
from app.sandbox.relations import InteractionSignificance, SocialInteractionFact
from tests.fake_onebot import qq_message
from tests.test_onebot_gateway import OTHER_BIBLE_PATH, proposal, settle
from tests.test_shared_qq_context import environment

A, B, G = "70001", "70002", "71001"


def scope(user=A, group=""):
    return ContinuityScope.resolve(
        f"group:{group}" if group else f"private:{user}",
        user,
        group_id=group or None,
        is_group=bool(group),
    )


@pytest.fixture
async def env(tmp_path, monkeypatch):
    import socket

    def deny_network(*args, **kwargs):
        raise AssertionError("R18 tests are offline only")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket, "create_connection", deny_network)
    bot, rt, gateway, transport, provider = await environment(tmp_path, [proposal()] * 12)
    bindings = {uid: f"合成核心好友-{index}" for index, uid in enumerate((A, B), 1)}
    rt.seed.core_friend_names = list(bindings.values())
    bot.config.sandbox.core_friend_identities = bindings
    assert bot.refresh_core_friends() == set(bindings)
    # The sandbox fixture clock starts in 2023; align it with the real
    # retriever clock so this is a fresh-experience test, not TTL expiry.
    import time

    rt._clock.now = time.time()
    try:
        yield bot, rt, gateway, transport, provider
    finally:
        await gateway.stop()
        await bot.shutdown()


async def solo(bot, rt, suffix=""):
    # A synthetic authored definition, completed by the ACTUAL runtime. No
    # hand-crafted Memory/proof or private character archive is used.
    aid = "r18_fixture_solo" + suffix
    rt.actions.definitions[aid] = ActionDefinition(
        id=aid,
        name="合成独自校准钟表R18" + suffix,
        activity="reading",
        spaces=[rt.character.location],
        typical_minutes=20,
    )
    instance = await rt._start_action(aid, reason=["synthetic_r18"])
    assert instance is not None
    rt._clock.now += 1200
    await rt._complete_action()
    await rt.flush_experiences()
    rows = await bot.memory.repository.candidates([f"character:{rt.character_id}"], limit=100)
    matches = [
        m
        for m in rows
        if m.provenance.get("audience_v1", {}).get("audience") == "solo"
        and m.content == "完成了合成独自校准钟表R18" + suffix
    ]
    assert len(matches) == 1, [(m.id, m.provenance) for m in rows]
    from app.memory.audience import character_memory_allows

    m = matches[0]
    row = await bot.database.fetchone(
        "SELECT * FROM sandbox_experiences WHERE id=?", (m.provenance["source_experience_ids"][0],)
    )
    assert await character_memory_allows(
        m, runtime=rt, database=bot.database, character_id=rt.character_id, qq_id=A, is_group=False
    ), (m.model_dump(), dict(row))
    return m


async def shared(bot, rt):
    person = rt.persons.for_qq(A)
    fact = SocialInteractionFact.create(
        character_id=rt.character_id,
        person_id=person.person_id,
        interaction_type="shared_activity",
        source="qq",
        timestamp=rt._clock(),
        external_ids=person.external_ids,
        significance=InteractionSignificance.major,
        metadata={"target_activity": "合成共同拼图R18", "duration_minutes": 60},
    )
    await rt.apply_social_interaction(fact)
    await rt.flush_experiences()
    rows = await bot.memory.repository.candidates([f"character:{rt.character_id}"], limit=100)
    matches = [
        m
        for m in rows
        if m.provenance.get("person_id") == person.person_id
        and m.provenance.get("audience_v1", {}).get("audience") == "private"
    ]
    assert len(matches) == 1, [(m.id, m.provenance) for m in rows]
    return matches[0], person


def ids(snapshot):
    return {x["id"] for x in snapshot.injected_items if x["kind"] == "memory"}


def trace_ids(runtime, snapshot):
    from app.sandbox.conversation import ConversationTurn

    turn = ConversationTurn(
        turn_id="r18_synthetic",
        character_id=runtime.character_id,
        external_actor_id=snapshot.scope.user_id,
    )
    request, messages = runtime.conversation._build_request(turn, "合成查询", snapshot)
    record = runtime.conversation._record_trace(turn, snapshot, messages, request, log=False)
    assert snapshot.system in messages[0].content
    assert "content" not in json.dumps(record["injected_items"])
    return {x["id"] for x in record["injected_items"]["items"]}


async def test_solo_actual_snapshot_private_group_and_readonly(env):
    bot, rt, *_ = env
    m = await solo(bot, rt)
    before = await bot.database.fetchone("SELECT use_count FROM memories WHERE id=?", (m.id,))
    for audience in (scope(A), scope(B), scope(A, G)):
        snap = await bot.qq_context.snapshot(audience, m.content)
        assert m.display_text in snap.system and m.display_text in snap.sections["S11"]
        assert m.id in ids(snap) and snap.memory_count > 0
        assert trace_ids(rt, snap) == ids(snap)
    after = await bot.database.fetchone("SELECT use_count FROM memories WHERE id=?", (m.id,))
    assert dict(before) == dict(after)


async def test_shared_real_identity_binding_owner_only(env):
    bot, rt, *_ = env
    m, person = await shared(bot, rt)
    assert person.person_id != A
    for audience, allowed in ((scope(A), True), (scope(B), False), (scope(A, G), False)):
        snap = await bot.qq_context.snapshot(audience, m.content)
        assert (m.display_text in snap.system) is allowed
        assert (m.id in ids(snap)) is allowed
        assert trace_ids(rt, snap) == ids(snap)
    legacy = await bot.character._safe_memories(f"private:{A}", m.content, scope=scope(A))
    assert m.id in {r.id for r in legacy}


@pytest.mark.parametrize("failure", ["missing", "wrong", "duplicate", "foreign_relation"])
async def test_invalid_mapping_snapshot_denies(env, failure):
    bot, rt, *_ = env
    m, person = await shared(bot, rt)
    positive = await bot.qq_context.snapshot(scope(A), m.content)
    assert m.id in ids(positive)  # non-vacuous positive BEFORE corrupting binding
    if failure == "missing":
        await bot.database.execute(
            "DELETE FROM sandbox_persons WHERE person_id=?", (person.person_id,)
        )
    elif failure == "wrong":
        await bot.database.execute(
            "UPDATE sandbox_persons SET external_ids=? WHERE person_id=?",
            (json.dumps({"qq": B}), person.person_id),
        )
    elif failure == "duplicate":
        await rt.relationships_dyn.remember_person(
            "conflicting_person", external_ids={"qq": A}, source="qq"
        )
    else:
        await bot.database.execute(
            "UPDATE sandbox_relationships SET character_id=? WHERE person_id=?",
            ("foreign_character", person.person_id),
        )
    snap = await bot.qq_context.snapshot(scope(A), m.content)
    assert m.id not in ids(snap) and m.display_text not in snap.system


@pytest.mark.parametrize("text", ["和小明一起在家谈过别人的事情", "没有人名的合成旧经历"])
async def test_unknown_history_is_not_solo_regardless_of_text(env, text):
    bot, rt, *_ = env
    m = await bot.memory.repository.add(
        Memory(
            scope_key=f"character:{rt.character_id}",
            character_id=rt.character_id,
            content=text,
            summary=text,
            category="event",
            source="sandbox",
            provenance={},
        )
    )
    assert await bot.memory.repository.get(m.id) is not None
    for audience in (scope(A), scope(B), scope(A, G)):
        snap = await bot.qq_context.snapshot(audience, text)
        assert m.id not in ids(snap) and text not in snap.system


async def test_no_role_context_and_forged_or_borrowed_proof_deny(env):
    bot, rt, *_ = env
    m = await solo(bot, rt)
    actual = await bot.qq_context.snapshot(scope(A), m.content)
    assert m.id in ids(actual)
    bot.sandbox = None
    try:
        snap = await bot.qq_context.snapshot(scope(A), m.content)
        assert m.id not in ids(snap) and m.display_text not in snap.system
    finally:
        bot.sandbox = rt
    # Even a copied genuine proof cannot bless replacement text.
    borrowed = m.model_copy(
        update={
            "id": 0,
            "content": "借用证明的他人隐私R18",
            "summary": "借用证明的他人隐私R18",
            "dedupe_key": "",
        }
    )
    borrowed = await bot.memory.repository.add(borrowed)
    snap = await bot.qq_context.snapshot(scope(A, G), borrowed.content)
    assert borrowed.id not in ids(snap) and borrowed.content not in snap.system


async def test_multi_actor_not_any_actor_union(env):
    bot, rt, *_ = env
    m, person = await shared(bot, rt)
    other = rt.persons.for_qq(B)
    # Both proof and provenance are changed: the persisted episode still proves
    # only one pair, so a memory-row claim cannot broaden that authority.
    prov = dict(m.provenance)
    proof = dict(prov["audience_v1"])
    proof["participants"] = [rt.character_id, person.person_id, other.person_id]
    prov.update(audience_v1=proof, actors=proof["participants"])
    await bot.database.execute(
        "UPDATE memories SET provenance=? WHERE id=?", (json.dumps(prov), m.id)
    )
    for audience in (scope(A), scope(B), scope(A, G)):
        snap = await bot.qq_context.snapshot(audience, m.content)
        assert m.id not in ids(snap) and m.display_text not in snap.system


async def test_two_live_roles_same_manager_concurrent_do_not_cross(env):
    bot, first, *_ = env
    # World snapshots are not multi-world storage. Seed the second synthetic
    # world explicitly before start, rather than restoring role one's world
    # with a different bible; the shared-memory database is the isolation target.
    from app.config.settings import SandboxConfig
    from app.sandbox.bible import BibleCompiler
    from app.sandbox.runtime import SandboxRuntime
    from app.sandbox.store import SandboxStore

    second = SandboxRuntime(
        SandboxConfig(enabled=True),
        SandboxStore(bot.database),
        bible=BibleCompiler(OTHER_BIBLE_PATH).compile(),
        clock=first._clock,
    )
    await second._seed_fresh()
    await second._snapshot()
    await second.start()
    assert second.character_id != first.character_id
    try:
        one = await solo(bot, first, "ONE")
        two = await solo(bot, second, "TWO")

        def service(rt):
            return QQContextService(
                SimpleNamespace(
                    sandbox=rt,
                    memory=bot.memory,
                    continuity=None,
                    personas=bot.personas,
                    ai=bot.ai,
                    character=bot.character,
                    core_friend_ids={A, B},
                )
            )

        s1, s2 = service(first), service(second)
        snaps = await asyncio.gather(
            *[s.snapshot(scope(A), "合成独自校准钟表R18") for _ in range(8) for s in (s1, s2)]
        )
        for index, snap in enumerate(snaps):
            own, foreign = (one, two) if index % 2 == 0 else (two, one)
            assert own.id in ids(snap) and own.display_text in snap.system
            assert foreign.id not in ids(snap) and foreign.display_text not in snap.system
        with pytest.raises(ValueError, match="Mismatched shared QQ context"):
            await second.conversation.respond(
                message="合成错配角色",
                actor_id=A,
                request_scope=scope(A),
                shared_context=snaps[0],
            )
    finally:
        await second.shutdown()


async def test_gateway_actual_mock_request_and_trace_ids(env):
    bot, rt, gateway, transport, provider = env
    m = await solo(bot, rt)
    await transport.receive(qq_message(user_id=A, text=m.content, message_id="r18-gateway"))
    await settle(gateway)
    assert provider.requests and transport.sent_messages
    request = provider.requests[-1]
    assert m.display_text in request["messages"][0]["content"]
    trace = request["metadata"]["prompt_trace_detail"]
    assert m.id in {x["id"] for x in trace["injected_items"]["items"]}
    from app.ai.models import ChatMessage
    from app.sandbox.prompt_trace import record_from_detail

    record = record_from_detail(
        trace, messages=[ChatMessage.model_validate(x) for x in request["messages"]]
    )
    assert record["injected_items"] == trace["injected_items"]
    assert "content" not in json.dumps(record["injected_items"])


@pytest.mark.parametrize("failure", ["extra_actor", "foreign_character"])
async def test_runtime_fact_cannot_omit_extra_actors_or_wrong_character(env, failure):
    bot, rt, *_ = env
    person = rt.persons.for_qq(A)
    metadata = {"target_activity": "合成多人拼图R18", "duration_minutes": 60}
    if failure == "extra_actor":
        metadata["actors"] = [person.person_id, rt.persons.for_qq(B).person_id]
    fact = SocialInteractionFact.create(
        character_id=rt.character_id if failure == "extra_actor" else "wrong_character",
        person_id=person.person_id,
        source="qq",
        interaction_type="shared_activity",
        external_ids=person.external_ids,
        significance=InteractionSignificance.major,
        metadata=metadata,
    )
    await rt.apply_social_interaction(fact)
    await rt.flush_experiences()
    rows = await bot.memory.repository.candidates([f"character:{rt.character_id}"], limit=100)
    matches = [m for m in rows if "合成多人拼图R18" in m.content]
    assert len(matches) == 1
    for audience in (scope(A), scope(B), scope(A, G)):
        snap = await bot.qq_context.snapshot(audience, matches[0].content)
        assert matches[0].id not in ids(snap)
        assert matches[0].display_text not in snap.system


async def test_legacy_caches_and_extra_scopes_cannot_bypass_audience(env):
    bot, rt, *_ = env
    own = await solo(bot, rt)
    common, person = await shared(bot, rt)
    query = own.content + common.content
    a = await bot.memory.retrieve_for_session(
        f"private:{A}", query, character_id=rt.character_id, character_runtime=rt
    )
    assert common.id in {m.id for m in a}
    b = await bot.memory.retrieve_for_session(
        f"private:{B}", query, character_id=rt.character_id, character_runtime=rt
    )
    assert own.id in {m.id for m in b} and common.id not in {m.id for m in b}
    foreign = await bot.memory.repository.add(
        Memory(
            scope_key="character:foreign",
            character_id="foreign",
            source="sandbox",
            category="event",
            content="合成不许额外scope绕行R18",
            provenance={},
        )
    )
    result = await bot.memory.retrieve_for_session(
        f"private:{A}",
        foreign.content,
        extra_scopes=["character:foreign"],
        character_id=rt.character_id,
        character_runtime=rt,
    )
    assert foreign.id not in {m.id for m in result}


async def test_renderer_truncation_does_not_claim_cut_memory(env):
    from app.character.context import CharacterContextBuilder
    from app.character.persona import Persona
    from app.character.shared_context import assemble_shared_context

    bot, rt, *_ = env
    memories = [
        Memory(id=i + 1000, scope_key=f"user:{A}", content=f"合成截断行{i}", category="event")
        for i in range(8)
    ]
    trace = {}
    persona = Persona(prompt_sections={"S4": "合成人格"})
    sections = CharacterContextBuilder().qq_reference_sections(
        persona, memories, None, scope(A), context_trace=trace
    )
    assert len(trace["injected_items"]) == 6
    snap = assemble_shared_context(
        persona=persona,
        segments=sections,
        scope=scope(A),
        injected_items=tuple(trace["injected_items"]),
    )
    assert ids(snap) == set(range(1000, 1006))
    assert memories[-1].content not in snap.system
    oversized = assemble_shared_context(
        persona=persona,
        segments=[("S4", "x" * 13999), ("S11", "cut-memory")],
        scope=scope(A),
        injected_items=({"kind": "memory", "id": 123},),
    )
    assert not oversized.injected_items and "cut-memory" not in oversized.system


# ---------------------------------------------------------------------------
# R-18b: corrections keep the audience grant; promises reach the QQ path.
# ---------------------------------------------------------------------------


def commitment_like(snapshot) -> list[dict]:
    return [x for x in snapshot.injected_items if x.get("kind") == "commitment"]


def make_commitment(rt, qq_id, activity, *, due_seconds=1800.0, audience=None):
    from app.sandbox.commitments import CommitmentKind, TimeWindow

    person = rt.persons.for_qq(qq_id)
    now = float(rt._clock())
    made_in = {"kind": "private", "user_id": str(qq_id)} if audience is None else dict(audience)
    return rt.commitments.create(
        person_id=person.person_id,
        kind=CommitmentKind.shared_activity,
        window=TimeWindow(
            earliest_at=now, latest_at=now + 3600.0, due_at=now + due_seconds, hint="合成约定"
        ),
        target_activity=activity,
        metadata={"audience": made_in},
    )


async def test_correction_of_solo_experience_keeps_all_audiences(env):
    bot, rt, *_ = env
    old = await solo(bot, rt)
    text = "修正后：合成独自校准了新钟表R18B"
    replacement = await bot.memory.force_supersede(old.id, content=text)
    assert replacement is not None
    assert replacement.character_id == rt.character_id
    assert replacement.supersedes_id == old.id
    assert replacement.provenance.get("audience_inherited_from") == old.id
    assert "audience_v1" not in replacement.provenance
    for audience in (scope(A), scope(B), scope(A, G)):
        snap = await bot.qq_context.snapshot(audience, text)
        assert text in snap.system and replacement.id in ids(snap)
        assert old.content not in snap.system and old.id not in ids(snap)
    rows = await bot.memory.retrieve_for_session(
        f"private:{A}", text, character_id=rt.character_id, character_runtime=rt
    )
    assert [m.id for m in rows] == [replacement.id]


async def test_correction_of_shared_experience_stays_with_that_person(env):
    bot, rt, *_ = env
    old, _person = await shared(bot, rt)
    text = "修正后：和那个人一起把拼图拼完了R18B"
    replacement = await bot.memory.force_supersede(old.id, content=text)
    assert replacement is not None and replacement.character_id == rt.character_id
    a = await bot.qq_context.snapshot(scope(A), text)
    assert text in a.system and replacement.id in ids(a)
    for other in (scope(B), scope(A, G)):
        snap = await bot.qq_context.snapshot(other, text)
        assert text not in snap.system and replacement.id not in ids(snap)
    rows = await bot.memory.retrieve_for_session(
        f"private:{B}", text, character_id=rt.character_id, character_runtime=rt
    )
    assert replacement.id not in {m.id for m in rows}


async def test_repeated_correction_keeps_audience_chain(env):
    bot, rt, *_ = env
    old = await solo(bot, rt)
    first = await bot.memory.force_supersede(old.id, content="第二版：合成独自校准R18B")
    second = await bot.memory.force_supersede(first.id, content="第三版：合成独自校准R18B")
    snap = await bot.qq_context.snapshot(scope(A, G), "第三版：合成独自校准R18B")
    assert "第三版：合成独自校准R18B" in snap.system and second.id in ids(snap)
    for gone in (old.content, first.content):
        assert gone not in snap.system


async def test_forged_inheritance_link_is_denied(env):
    bot, rt, *_ = env
    old, _person = await shared(bot, rt)
    from app.memory.model import Memory

    # (a) claims an inherited grant but is not the row that actually replaced it
    forged = await bot.memory.repository.add(
        Memory(
            scope_key=f"character:{rt.character_id}",
            character_id=rt.character_id,
            content="伪造继承：合成越界R18B",
            category="event",
            source="sandbox",
            provenance={
                "audience_inherited_from": old.id,
                "actors": list(old.provenance.get("actors") or []),
                "person_id": old.provenance.get("person_id", ""),
            },
        )
    )
    for audience in (scope(A), scope(B), scope(A, G)):
        snap = await bot.qq_context.snapshot(audience, forged.content)
        assert forged.id not in ids(snap) and forged.content not in snap.system
    # (b) the real link but a foreign character's scope cannot borrow it either
    foreign = await bot.memory.repository.add(
        Memory(
            scope_key="character:another_character",
            character_id="another_character",
            content="伪造跨角色：合成越界R18B",
            category="event",
            source="sandbox",
            provenance={"audience_inherited_from": old.id},
            supersedes_id=old.id,
        )
    )
    snap = await bot.qq_context.snapshot(scope(A), foreign.content)
    assert foreign.id not in ids(snap) and foreign.content not in snap.system


async def test_correction_inherits_subject_and_predicate_not_object(env):
    bot, rt, *_ = env
    from app.memory.model import Memory

    row = await bot.memory.repository.add(
        Memory(
            scope_key=f"user:{A}",
            content="旧偏好合成R18B",
            category="preference",
            subject_key=f"user:{A}",
            predicate="preference.any",
            object="旧对象",
            polarity="positive",
        )
    )
    replacement = await bot.memory.force_supersede(row.id, content="新偏好合成R18B")
    assert replacement is not None
    assert replacement.subject_key == row.subject_key
    assert replacement.predicate == row.predicate
    assert replacement.object == "" and replacement.polarity == "unknown"


async def test_commitment_reaches_snapshot_and_gateway_trace(env):
    bot, rt, gateway, transport, provider = env
    commitment = make_commitment(rt, A, "合成一起拼图R18B")
    assert commitment is not None
    snap = await bot.qq_context.snapshot(scope(A), "我们的约定")
    assert commitment.description in snap.system
    assert [x["id"] for x in commitment_like(snap)] == [commitment.commitment_id]
    assert trace_ids(rt, snap) == ids(snap) | {commitment.commitment_id}
    await transport.receive(qq_message(user_id=A, text="我们的约定是什么", message_id="r18b-cm"))
    await settle(gateway)
    request = provider.requests[-1]
    assert commitment.description in request["messages"][0]["content"]
    trace = request["metadata"]["prompt_trace_detail"]
    recorded = [x for x in trace["injected_items"]["items"] if x["kind"] == "commitment"]
    assert [x["id"] for x in recorded] == [commitment.commitment_id]
    assert "content" not in json.dumps(recorded)


async def test_commitment_is_not_shown_to_other_people_or_strangers(env):
    bot, rt, *_ = env
    commitment = make_commitment(rt, A, "合成只和A说好R18B")
    other = await bot.qq_context.snapshot(scope(B), commitment.description)
    assert commitment.description not in other.system and not commitment_like(other)
    stranger = "70009"
    make_commitment(rt, stranger, "合成与陌生人的约定R18B")
    stranger_snap = await bot.qq_context.snapshot(scope(stranger), "约定")
    assert not commitment_like(stranger_snap)
    assert "合成与陌生人的约定R18B" not in stranger_snap.system


async def test_commitment_trace_claims_only_what_was_rendered(env):
    bot, rt, *_ = env
    # A single promise that cannot fit the system budget is dropped wholly.
    huge = make_commitment(rt, A, "超长约定" + "长" * 20000)
    snap = await bot.qq_context.snapshot(scope(A), "约定")
    assert huge.description not in snap.system
    assert all(x["id"] != huge.commitment_id for x in commitment_like(snap))
    # Two large promises: the block shrinks line by line, and the recorded ids are
    # exactly the lines that made it in (never the dropped one).
    rt.commitments._items.pop(huge.commitment_id, None)
    first = make_commitment(rt, A, "第一条约定" + "长" * 7000)
    second = make_commitment(rt, A, "第二条约定" + "长" * 7000)
    snap = await bot.qq_context.snapshot(scope(A), "约定")
    recorded = [x["id"] for x in commitment_like(snap)]
    assert recorded == [first.commitment_id]
    assert first.description in snap.system and second.description not in snap.system


async def test_consolidation_skips_character_scope(env):
    bot, rt, *_ = env
    one = await solo(bot, rt, "一")
    two = await solo(bot, rt, "二")
    from app.memory.consolidation import MemoryConsolidator

    consolidator = MemoryConsolidator(bot.config.memory, bot.memory)
    report = await consolidator.run(f"character:{rt.character_id}", aggressive=True)
    assert report.compressed_clusters == 0
    for row in (one, two):
        fresh = await bot.memory.repository.get(row.id)
        assert fresh is not None and fresh.status == "active"


async def test_text_similarity_cannot_supersede_character_scope(env):
    bot, rt, *_ = env
    row = await solo(bot, rt)
    result = await bot.memory._resolve_similar(
        row,
        content=row.content,
        category=row.category,
        importance=0.9,
        confidence=0.95,
        layer=row.layer,
        summary=row.summary,
        source="explicit",
    )
    assert result is None
    fresh = await bot.memory.repository.get(row.id)
    assert fresh is not None and fresh.status == "active"


# ---------------------------------------------------------------------------
# R-18c: a promise appears only in the audience it was made in.
# ---------------------------------------------------------------------------


async def test_private_promise_only_in_that_private_chat(env):
    bot, rt, *_ = env
    made = make_commitment(rt, A, "合成只和A私下说好R18C")
    a = await bot.qq_context.snapshot(scope(A), "约定")
    assert made.description in a.system
    assert [x["id"] for x in commitment_like(a)] == [made.commitment_id]
    for other in (scope(B), scope(A, G)):
        snap = await bot.qq_context.snapshot(other, "约定")
        assert made.description not in snap.system
        assert made.commitment_id not in [x["id"] for x in commitment_like(snap)]
    assert rt.commitments.audience_blocked_by_reason.get("cross_audience", 0) >= 2


async def test_group_promise_only_in_that_group(env):
    bot, rt, *_ = env
    made = make_commitment(
        rt, A, "合成在群里答应的事R18C", audience={"kind": "group", "group_id": G}
    )
    group = await bot.qq_context.snapshot(scope(A, G), "约定")
    assert made.description in group.system
    assert [x["id"] for x in commitment_like(group)] == [made.commitment_id]
    # 同一个群里的另一个成员也在受众内（群里答应的事 ∈ 那个群），
    # 但那个人的私聊、以及**别的群**都不许看到。
    same_group = await bot.qq_context.snapshot(scope(B, G), "约定")
    assert made.commitment_id in [x["id"] for x in commitment_like(same_group)]
    others = (scope(A), scope(B), scope(A, "71002"))
    for other in others:
        snap = await bot.qq_context.snapshot(other, "约定")
        assert made.description not in snap.system
        assert made.commitment_id not in [x["id"] for x in commitment_like(snap)]


async def test_legacy_promise_without_audience_is_never_rendered(env):
    bot, rt, *_ = env
    made = make_commitment(rt, A, "合成旧承诺没有受众R18C")
    made.metadata.pop("audience", None)
    for audience in (scope(A), scope(B), scope(A, G)):
        snap = await bot.qq_context.snapshot(audience, "约定")
        assert made.description not in snap.system
        assert made.commitment_id not in [x["id"] for x in commitment_like(snap)]
    assert rt.commitments.audience_blocked_by_reason.get("unresolved", 0) >= 3


async def test_group_invitation_fact_keeps_its_transport_audience(env):
    bot, rt, *_ = env
    from app.sandbox.external_adapters import adapt_qq_message

    # 真实运输层的群消息 → 世界事件（群号与会话 id 都在 metadata 里）
    event = adapt_qq_message(
        message_id="r18c-group",
        actor_id=A,
        text="30分钟后一起玩",
        is_group=True,
        group_id=G,
        mentioned=True,
        social_space_id=f"qq:{G}",
        timestamp=float(rt._clock()),
    )
    audience = rt.qq_audience(event.metadata, event.actor_id)
    assert audience == {"kind": "group", "group_id": G}
    rt._record_invitation_outcome(
        actor=A,
        declined=False,
        correlation="",
        causation="",
        activity="游戏",
        hint_text="30分钟后",
        audience=audience,
    )
    await rt.wait_social()
    made = [c for c in rt.commitments.open() if c.target_activity == "游戏"]
    assert len(made) == 1
    assert made[0].metadata.get("audience") == {"kind": "group", "group_id": G}
    group = await bot.qq_context.snapshot(scope(A, G), "约定")
    assert made[0].commitment_id in [x["id"] for x in commitment_like(group)]
    private = await bot.qq_context.snapshot(scope(A), "约定")
    assert made[0].commitment_id not in [x["id"] for x in commitment_like(private)]
