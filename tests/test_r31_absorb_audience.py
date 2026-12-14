"""R-31：合并阶段丢受众证明（`_absorb` 按来源判定，不按"有没有证明"）。

真实链路、离线夹具、无手工经历：

* 跨里程碑的共同经历：经历折成 1 条、importance 0.75、**证明保住** → 对方私聊能查；
* 无来源的关系变更折进 episode：证明**不得**被继承（挡住"放宽"，那是 R-23 的翻版）；
* 带来源的关系变更（真实路径，causation 指向那条已证明事实）：证明保住；
* 承诺兑现形态：真相也保得住；
* 普通共同经历：经历上必须有证明，进不进长期记忆另说（0.45 < 0.5 是设计）。
"""

from __future__ import annotations

import json
import time

import pytest

from app.sandbox.events import SandboxEventType as ET
from app.sandbox.relations import InteractionSignificance, SocialInteractionFact
from tests.r31_shared_fixtures import drive_commitment_fulfilment
from tests.test_onebot_gateway import proposal
from tests.test_shared_qq_context import environment

OWNER, THIRD, GROUP = "70001", "70002", "72001"


@pytest.fixture
async def env(tmp_path):
    bot, rt, gateway, transport, provider = await environment(tmp_path, [proposal()] * 10)
    bindings = {uid: f"合成核心好友-{index}" for index, uid in enumerate((OWNER, THIRD), 1)}
    rt.seed.core_friend_names = list(bindings.values())
    bot.config.sandbox.core_friend_identities = bindings
    assert bot.refresh_core_friends() == set(bindings)
    rt._clock.now = time.time()  # keep rows inside the retriever's freshness window
    try:
        yield bot, rt
    finally:
        await gateway.stop()
        await bot.shutdown()


async def chat(
    rt,
    person_id,
    *,
    minutes=120,
    corr="r31",
    activity="合成一起打游戏R31",
    commitment_id="",
    interaction_id="",
):
    meta = {
        "target_activity": activity,
        "duration_minutes": minutes,
        "audience": {"kind": "private", "user_id": OWNER},
    }
    if commitment_id:
        meta["commitment_id"] = commitment_id
    if interaction_id:
        meta["interaction_id"] = interaction_id
    return await rt.apply_social_interaction(
        SocialInteractionFact.create(
            character_id=rt.character_id,
            person_id=person_id,
            interaction_type="shared_activity",
            source="qq",
            timestamp=rt._clock(),
            external_ids={"qq": OWNER},
            significance=InteractionSignificance.normal,
            metadata=meta,
        ),
        correlation_id=corr,
    )


async def experience(bot, marker: str) -> dict | None:
    row = await bot.database.fetchone(
        "SELECT * FROM sandbox_experiences WHERE instr(summary, ?) > 0 ORDER BY rowid DESC",
        (marker,),
    )
    if row is None:
        return None
    fields = dict(row)
    fields["metadata"] = json.loads(fields["metadata"] or "{}")
    fields["source_event_ids"] = json.loads(fields["source_event_ids"] or "[]")
    return fields


async def memory_for(bot, rt, person_id: str, marker: str):
    rows = await bot.memory.repository.candidates([f"character:{rt.character_id}"], limit=300)
    return [m for m in rows if m.provenance.get("person_id") == person_id and marker in m.content]


def allows():
    from app.memory.audience import character_memory_allows

    return character_memory_allows


async def test_cross_milestone_shared_episode_keeps_its_audience(env) -> None:
    bot, rt = env
    owner = rt.persons.for_qq(OWNER)
    await rt.apply_social_interaction(
        SocialInteractionFact.create(
            character_id=rt.character_id,
            person_id=owner.person_id,
            interaction_type="direct_chat",
            source="qq",
            timestamp=rt._clock(),
            external_ids={"qq": OWNER},
        )
    )
    state = await rt.relationships_dyn.get(owner.person_id)
    assert state is not None
    state.familiarity = 0.49
    await rt.relationships_dyn.save(state)

    await chat(rt, owner.person_id, corr="r31-cross")
    await rt.flush_experiences()

    crossed = [
        e
        for e in rt.events.of_type(ET.RELATIONSHIP_CHANGED)
        if str(e.payload.get("significance", "")) == "major"
    ]
    assert crossed, "the shared act must have crossed the milestone"
    exp = await experience(bot, "合成一起打游戏R31")
    assert exp is not None
    assert exp["importance"] == pytest.approx(0.75)
    assert exp["metadata"].get("audience_v1"), "merging must not strip the certificate"

    rows = await memory_for(bot, rt, owner.person_id, "打游戏")
    assert len(rows) == 1
    memory = rows[0]
    assert (memory.provenance.get("audience_v1") or {}).get("audience") == "private"
    assert await allows()(
        memory,
        runtime=rt,
        database=bot.database,
        character_id=rt.character_id,
        qq_id=OWNER,
        is_group=False,
    )
    assert not await allows()(
        memory,
        runtime=rt,
        database=bot.database,
        character_id=rt.character_id,
        qq_id=THIRD,
        is_group=False,
    )
    assert not await allows()(
        memory,
        runtime=rt,
        database=bot.database,
        character_id=rt.character_id,
        qq_id=OWNER,
        is_group=True,
    )


async def test_relationship_change_without_derivation_cannot_inherit_proof(env) -> None:
    bot, rt = env
    owner = rt.persons.for_qq(OWNER)
    # same episode, merged *before* persistence — the real ordering
    await chat(rt, owner.person_id, corr="r31-guard", activity="合成一起钓鱼R31")
    rt.events.publish(
        ET.RELATIONSHIP_CHANGED,
        source="r31_test",
        target=owner.person_id,
        payload={
            "person_id": owner.person_id,
            "interaction_type": "shared_activity",
            "significance": "major",
            "fields": ["trust"],
        },
        correlation_id="r31-guard",  # no causation → no derivation
    )
    await rt.flush_experiences()
    exp = await experience(bot, "合成一起钓鱼R31")
    assert exp is not None
    assert not exp["metadata"].get("audience_v1"), "unattributed facts must not inherit proof"
    rows = await memory_for(bot, rt, owner.person_id, "钓鱼")
    assert not [m for m in rows if (m.provenance or {}).get("audience_v1")]


async def test_relationship_change_with_derivation_keeps_the_certificate(env) -> None:
    """The real path: the social layer passes the fact as causation."""
    bot, rt = env
    owner = rt.persons.for_qq(OWNER)
    await chat(rt, owner.person_id, corr="r31-derived", activity="合成一起旅行R31")
    await rt.flush_experiences()
    exp = await experience(bot, "合成一起旅行R31")
    assert exp is not None
    proof = exp["metadata"].get("audience_v1")
    assert proof
    assert proof["event_id"] in exp["source_event_ids"]
    # every merged relationship change must be traceable to that proved event
    changes = [e for e in rt.events.of_type(ET.RELATIONSHIP_CHANGED)]
    assert changes
    assert all(str(e.causation_id or "") for e in changes)


async def test_commitment_fulfilment_episode_keeps_its_audience(env) -> None:
    bot, rt = env
    out = await drive_commitment_fulfilment(rt, rt._clock, qq=OWNER, activity="gaming")
    assert out.get("started"), out
    assert any(e.get("commitment_id") for e in out.get("shared_events", [])), out
    rows = await bot.database.fetchall(
        "SELECT * FROM sandbox_experiences WHERE kind = 'shared_activity'"
    )
    assert rows, "a kept promise is a lived shared episode"
    proofed = [dict(r) for r in rows if json.loads(dict(r)["metadata"] or "{}").get("audience_v1")]
    assert proofed, "a kept promise must keep its audience"
    assert max(float(r["importance"]) for r in rows) >= 0.5  # promoted, not a dead fact

    # R-32: a certificate on the row is not enough — the gate must actually allow the
    # person it names. A kept promise used to rewrite their binding to "commitment".
    person = rt.persons.for_qq(OWNER)
    binding = await bot.database.fetchone(
        "SELECT source FROM sandbox_persons WHERE person_id = ?", (person.person_id,)
    )
    assert dict(binding)["source"] == "qq", "a derived fact must not relabel the binding"
    memories = await memory_for(bot, rt, person.person_id, "gaming")
    assert memories, "the fulfilled-promise memory must exist"
    memory = memories[0]
    assert await allows()(
        memory,
        runtime=rt,
        database=bot.database,
        character_id=rt.character_id,
        qq_id=OWNER,
        is_group=False,
    ), "a kept promise must be readable right away, not after they speak again"
    hits = await bot.memory.retrieve_for_session(
        f"private:{OWNER}", memory.content, character_id=rt.character_id, character_runtime=rt
    )
    assert memory.id in {m.id for m in hits}
    assert not await allows()(
        memory,
        runtime=rt,
        database=bot.database,
        character_id=rt.character_id,
        qq_id=THIRD,
        is_group=False,
    )


async def test_derived_merge_never_rewrites_participants(env) -> None:
    """Guard: same act identity, but the incoming fact names someone else.

    The certificate is restored from *before* the merge, so `participants` stay the
    original pair and the newly named person cannot read it.
    """
    bot, rt = env
    owner = rt.persons.for_qq(OWNER)
    third = rt.persons.for_qq(THIRD)
    await chat(
        rt,
        owner.person_id,
        minutes=70,
        corr="r31-g1",
        activity="合成一起画画R31",
        commitment_id="cm_r31_guard",
    )
    await rt.flush_experiences()
    before = await memory_for(bot, rt, owner.person_id, "画画")
    assert before and (before[0].provenance or {}).get("audience_v1")
    original = dict(before[0].provenance["audience_v1"])

    # same commitment_id, different person, different duration → different summary
    await chat(
        rt,
        third.person_id,
        minutes=40,
        corr="r31-g1b",
        activity="合成一起画画R31",
        commitment_id="cm_r31_guard",
    )
    await rt.flush_experiences()
    rows = await bot.database.fetchall(
        "SELECT metadata FROM sandbox_experiences WHERE instr(summary, ?) > 0", ("画画R31",)
    )
    kept = [
        json.loads(dict(r)["metadata"] or "{}").get("audience_v1")
        for r in rows
        if json.loads(dict(r)["metadata"] or "{}").get("audience_v1")
    ]
    assert kept, "the certificate must survive a derived merge"
    assert all(p["participants"] == original["participants"] for p in kept)
    assert all(p["person_id"] == original["person_id"] for p in kept)
    assert not await allows()(
        before[0],
        runtime=rt,
        database=bot.database,
        character_id=rt.character_id,
        qq_id=THIRD,
        is_group=False,
    )


async def test_forged_proof_in_a_derived_merge_cannot_replace_the_certificate(env) -> None:
    """Guard: the same interaction id, but the incoming event brings its own proof."""
    bot, rt = env
    owner = rt.persons.for_qq(OWNER)
    third = rt.persons.for_qq(THIRD)
    fact = SocialInteractionFact.create(
        character_id=rt.character_id,
        person_id=owner.person_id,
        interaction_type="shared_activity",
        source="qq",
        timestamp=rt._clock(),
        external_ids={"qq": OWNER},
        significance=InteractionSignificance.normal,
        metadata={
            "target_activity": "合成一起看电影R31",
            "duration_minutes": 70.0,
            "audience": {"kind": "private", "user_id": OWNER},
        },
    )
    await rt.apply_social_interaction(fact, correlation_id="r31-g2")
    await rt.flush_experiences()
    rows = await bot.database.fetchall(
        "SELECT metadata FROM sandbox_experiences WHERE instr(summary, ?) > 0", ("看电影R31",)
    )
    original = [
        json.loads(dict(r)["metadata"])["audience_v1"]
        for r in rows
        if json.loads(dict(r)["metadata"]).get("audience_v1")
    ]
    assert original

    # the same interaction id, but this event claims a different person — it mints a
    # legitimate proof of its own, which must not take the episode's certificate over.
    impostor = fact.model_copy(
        update={
            "person_id": third.person_id,
            "metadata": {
                "target_activity": "合成一起看电影R31",
                "duration_minutes": 40.0,
                "audience": {"kind": "private", "user_id": THIRD},
            },
        }
    )
    await rt.apply_social_interaction(impostor, correlation_id="r31-g2b")
    await rt.flush_experiences()
    rows = await bot.database.fetchall(
        "SELECT metadata FROM sandbox_experiences WHERE instr(summary, ?) > 0", ("看电影R31",)
    )
    kept = [
        json.loads(dict(r)["metadata"])["audience_v1"]
        for r in rows
        if json.loads(dict(r)["metadata"]).get("audience_v1")
    ]
    assert kept
    assert all(p["person_id"] == original[0]["person_id"] for p in kept)
    assert all(p["participants"] == original[0]["participants"] for p in kept)


async def test_derived_source_cannot_relabel_a_platform_binding(env) -> None:
    """R-32: an internal/derived fact may never overwrite the QQ binding."""
    bot, rt = env
    owner = rt.persons.for_qq(OWNER)
    assert (
        await rt.relationships_dyn.remember_person(
            owner.person_id, source="qq", external_ids={"qq": OWNER}
        )
        is not False
    )
    await rt.relationships_dyn.remember_person(
        owner.person_id, source="commitment", external_ids={"qq": OWNER}
    )
    row = await bot.database.fetchone(
        "SELECT source FROM sandbox_persons WHERE person_id = ?", (owner.person_id,)
    )
    assert dict(row)["source"] == "qq", "derived facts must not relabel the binding"


async def test_plain_shared_activity_keeps_experience_proof(env) -> None:
    bot, rt = env
    owner = rt.persons.for_qq(OWNER)
    await chat(rt, owner.person_id, minutes=60, corr="r31-plain", activity="合成一起散步R31")
    await rt.flush_experiences()
    exp = await experience(bot, "合成一起散步R31")
    assert exp is not None
    assert exp["metadata"].get("audience_v1")
    # 0.45 < promotion threshold: not a long-term memory, by design — not a defect.
    assert await memory_for(bot, rt, owner.person_id, "散步") == []
