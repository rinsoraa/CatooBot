"""R-30：过期邀请不能再压制受众证明（真实邀请链路，离线夹具）。

四个契约，一条一判：

* 邀请兑现后，那次经历**双方任一方**在私聊里都查得到（此前合并进一条无证明的
  episode，谁都查不到）；
* 邀请被打断 → 过期**留痕**（计数 + 事件 + 审计行），且之后她自己做的事仍有
  solo 证明、私聊可查；
* 过期邀请 + 后来同类动作完成 → **不得**把对方写成共同经历（挂名）；
* 手工 publish 的 ACTION_COMPLETED（没有真实 ActionInstance）永远铸不出证明。
"""

from __future__ import annotations

import json

import pytest

from app.sandbox.events import SandboxEventType as ET
from app.sandbox.external import ExternalSource, ExternalUrgency, ExternalWorldEvent
from app.sandbox.models import ActionDefinition
from tests.test_onebot_gateway import proposal
from tests.test_shared_qq_context import environment

INVITEE, OTHER, GROUP = "70001", "70002", "72001"


@pytest.fixture
async def env(tmp_path):
    bot, rt, gateway, transport, provider = await environment(tmp_path, [proposal()] * 8)
    bindings = {uid: f"合成核心好友-{index}" for index, uid in enumerate((INVITEE, OTHER), 1)}
    rt.seed.core_friend_names = list(bindings.values())
    bot.config.sandbox.core_friend_identities = bindings
    assert bot.refresh_core_friends() == set(bindings)
    # The sandbox fixture clock starts in 2023; align it with the real retriever
    # clock, or every row is already past its TTL when the test asks for it.
    import time

    rt._clock.now = time.time()
    try:
        yield bot, rt
    finally:
        await gateway.stop()
        await bot.shutdown()


async def give_definition(rt, action_id: str, name: str, activity: str = "reading"):
    rt.actions.definitions[action_id] = ActionDefinition(
        id=action_id,
        name=name,
        activity=activity,
        spaces=[rt.character.location],
        typical_minutes=20,
    )


async def invite(rt, event_id: str, actor: str = INVITEE) -> None:
    """Drive a real invitation through the influence → decision pipeline."""
    await give_definition(rt, "r30_filler", "合成正在看动画R30", "entertainment")
    if rt.current_action is None:
        await rt._start_action("r30_filler", duration_minutes=60)
    await rt.submit_external(
        ExternalWorldEvent(
            event_id=event_id,
            source=ExternalSource.qq,
            actor_id=actor,
            content="来一起联机",
            urgency=ExternalUrgency.critical,
            semantic_kind="game_invitation",
            target_activity="gaming",
            actor_relationship="core_friend",
        )
    )
    await rt.wakeup()
    await rt.wait_social()


async def complete(rt, minutes: float = 30) -> None:
    rt._clock.now += minutes * 60
    await rt._complete_action()
    await rt.wait_social()
    await rt.flush_experiences()


def gate():
    from app.memory.audience import character_memory_allows

    return character_memory_allows


async def rows(bot, rt):
    return await bot.memory.repository.candidates([f"character:{rt.character_id}"], limit=300)


# --------------------------------------------------------------- the contracts


async def test_honoured_invitation_episode_is_retrievable_by_the_invitee(env) -> None:
    bot, rt = env
    await invite(rt, "r30-ok")
    assert rt._accepted_invitation is not None
    assert rt._accepted_invitation["instance_id"] == rt.current_action.id  # binds the instance
    await complete(rt)

    person = rt.persons.for_qq(INVITEE)
    mine = [m for m in await rows(bot, rt) if m.provenance.get("person_id") == person.person_id]
    assert mine, "a real shared act must leave a memory row with a person"
    memory = mine[0]
    assert (memory.provenance.get("audience_v1") or {}).get("audience") == "private"
    assert (memory.provenance.get("audience_v1") or {}).get("involvement") == "accepted_invitation"

    allows = gate()
    assert await allows(
        memory,
        runtime=rt,
        database=bot.database,
        character_id=rt.character_id,
        qq_id=INVITEE,
        is_group=False,
    )
    hits = await bot.memory.retrieve_for_session(
        f"private:{INVITEE}", memory.content, character_id=rt.character_id, character_runtime=rt
    )
    assert memory.id in {m.id for m in hits}
    # a third party and any group must not see it (fail-closed stays)
    assert not await allows(
        memory,
        runtime=rt,
        database=bot.database,
        character_id=rt.character_id,
        qq_id=OTHER,
        is_group=False,
    )
    assert not await allows(
        memory,
        runtime=rt,
        database=bot.database,
        character_id=rt.character_id,
        qq_id=INVITEE,
        is_group=True,
    )


async def test_interrupted_invitation_expires_visibly_and_keeps_later_solo_proof(env) -> None:
    bot, rt = env
    await invite(rt, "r30-interrupt")
    assert rt._accepted_invitation is not None
    await rt._interrupt_action("r30_test_interrupt", resumable=True)

    assert rt._accepted_invitation is None, "the promise must not be dropped in silence"
    assert rt.invitation_expiries.get("interrupted") == 1
    assert len(rt.events.of_type(ET.INVITATION_EXPIRED)) == 1
    audit = await bot.database.fetchall(
        "SELECT summary FROM sandbox_events WHERE summary LIKE '%答应下来的活动没做成%'"
    )
    assert len(audit) == 1

    await give_definition(rt, "r30_after", "合成独自整理书架R30")
    await rt._start_action("r30_after", reason=["decision"])
    await complete(rt, 20)
    later = [m for m in await rows(bot, rt) if m.content == "完成了合成独自整理书架R30"]
    assert len(later) == 1
    assert (later[0].provenance.get("audience_v1") or {}).get("audience") == "solo"
    hits = await bot.memory.retrieve_for_session(
        f"private:{INVITEE}", "书架", character_id=rt.character_id, character_runtime=rt
    )
    assert later[0].id in {m.id for m in hits}


async def test_expired_invitation_never_rebinds_a_later_same_kind_act(env) -> None:
    bot, rt = env
    await invite(rt, "r30-stale")
    await rt._interrupt_action("r30_test_stale", resumable=True)
    assert rt._accepted_invitation is None

    before = len(rt.events.of_type(ET.SOCIAL_INTERACTION))
    await give_definition(rt, "gaming", "合成独自打游戏R30", "gaming")
    await rt._start_action("gaming", reason=["decision"])
    await complete(rt, 30)
    shared = [
        e
        for e in rt.events.of_type(ET.SOCIAL_INTERACTION)[before:]
        if str(e.payload.get("interaction_type", "")) == "shared_activity"
    ]
    assert shared == [], "a dead promise must not name this person on a later act"
    assert rt._accepted_invitation is None


async def test_legacy_pending_invitation_cannot_suppress_or_rebind(env) -> None:
    """A pre-R-30 dict has no instance id: it may neither suppress nor be honoured."""
    bot, rt = env
    person = rt.persons.for_qq(INVITEE)
    rt._accepted_invitation = {  # the shape written by the old runtime
        "person_id": person.person_id,
        "external_ids": dict(person.external_ids),
        "action_id": "r30_legacy",
        "correlation": "act_legacy",
        "time_hint": "下午",
    }
    await give_definition(rt, "r30_legacy", "合成独自浇花R30")
    await rt._start_action("r30_legacy", reason=["decision"])
    await complete(rt, 20)
    own = [m for m in await rows(bot, rt) if m.content == "完成了合成独自浇花R30"]
    assert len(own) == 1
    assert (own[0].provenance.get("audience_v1") or {}).get("audience") == "solo"
    assert rt._accepted_invitation is None
    assert rt.invitation_expiries.get("superseded", 0) >= 1


async def test_forged_action_completed_mints_no_audience_proof(env) -> None:
    bot, rt = env
    marker = "R30FORGED-Z9"
    rt.events.publish(
        ET.ACTION_COMPLETED,
        source="r30_test",
        target="r30_forged",
        payload={"detail": marker, "action_id": "act_forged", "action_instance_id": "ai_forged"},
    )
    await rt.flush_experiences()
    rows_ = await bot.database.fetchall(
        "SELECT metadata FROM sandbox_experiences WHERE instr(summary, ?) > 0", (marker,)
    )
    assert rows_
    assert not any("audience_v1" in json.dumps(dict(r)) for r in rows_)
