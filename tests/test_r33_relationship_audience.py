"""R-33：跨里程碑的关系变更铸"当事人私聊"受众（门不动）+ 内文不出现内部 id。

判据（Chief 2026-11-08 定）：
  1. 跨里程碑关系变更 → 派生记忆带 audience_v1{private}
  2. 当事人私聊：门 True 且检索命中同一行
  3. 群按受众判定：门 False
  4. 无关第三人私聊：门 False
  5. 文字面：person_qq_… 这类内部 id 不得出现在摘要/正文；有 display_name 用它，
     没有就"对方"
"""

from __future__ import annotations

import time

import pytest

from app.memory.audience import character_memory_allows
from app.sandbox.relations import InteractionSignificance, SocialInteractionFact
from tests.test_onebot_gateway import proposal
from tests.test_shared_qq_context import environment

OWNER, THIRD, GROUP = "70001", "70002", "72001"


@pytest.fixture
async def env(tmp_path):
    bot, rt, gateway, transport, provider = await environment(tmp_path, [proposal()] * 8)
    bindings = {uid: f"合成核心好友-{index}" for index, uid in enumerate((OWNER,), 1)}
    rt.seed.core_friend_names = list(bindings.values())
    bot.config.sandbox.core_friend_identities = bindings
    assert bot.refresh_core_friends() == set(bindings)
    rt._clock.now = time.time()
    try:
        yield bot, rt
    finally:
        await gateway.stop()
        await bot.shutdown()


async def cross_milestone(bot, rt, *, display_name: str = "") -> object:
    """真实 apply_social_interaction，familiarity 0.49 → shared_activity 跨 0.5。"""
    owner = rt.persons.for_qq(OWNER)
    await rt.apply_social_interaction(
        SocialInteractionFact.create(
            character_id=rt.character_id,
            person_id=owner.person_id,
            interaction_type="direct_chat",
            source="qq",
            timestamp=rt._clock(),
            external_ids={"qq": OWNER},
            significance=InteractionSignificance.normal,
        )
    )
    state = await rt.relationships_dyn.get(owner.person_id)
    state.familiarity = 0.49
    await rt.relationships_dyn.save(state)

    meta = {
        "target_activity": "gaming",
        "duration_minutes": 5.0,  # < MIN_FULFILL → 不产 shared 经历
        "audience": {"kind": "private", "user_id": OWNER},
    }
    if display_name:
        meta["display_name"] = display_name
    await rt.apply_social_interaction(
        SocialInteractionFact.create(
            character_id=rt.character_id,
            person_id=owner.person_id,
            interaction_type="shared_activity",
            source="qq",
            timestamp=rt._clock(),
            external_ids={"qq": OWNER},
            significance=InteractionSignificance.normal,
            metadata=meta,
        )
    )
    await rt.flush_experiences()
    return owner


async def owner_memory(bot, rt, owner) -> object | None:
    key = f"character:{rt.character_id}"
    rows = [
        m
        for m in await bot.memory.repository.candidates([key], limit=300)
        if m.provenance.get("person_id") == owner.person_id
    ]
    return rows[0] if rows else None


async def test_major_relationship_change_mints_private_audience(env) -> None:
    bot, rt = env
    owner = await cross_milestone(bot, rt)
    memory = await owner_memory(bot, rt, owner)
    assert memory is not None
    proof = (memory.provenance or {}).get("audience_v1") or {}
    assert proof.get("audience") == "private"
    assert proof.get("participants") == [rt.character_id, owner.person_id]
    assert proof.get("person_id") == owner.person_id


async def test_owner_private_retrieval_hits_same_row(env) -> None:
    bot, rt = env
    owner = await cross_milestone(bot, rt)
    memory = await owner_memory(bot, rt, owner)
    assert memory is not None
    assert await character_memory_allows(
        memory,
        runtime=rt,
        database=bot.database,
        character_id=rt.character_id,
        qq_id=OWNER,
        is_group=False,
    )
    hits = await bot.memory.retrieve_for_session(
        f"private:{OWNER}",
        memory.content,
        character_id=rt.character_id,
        character_runtime=rt,
    )
    assert memory.id in {m.id for m in hits}


async def test_group_and_third_party_are_denied(env) -> None:
    bot, rt = env
    owner = await cross_milestone(bot, rt)
    memory = await owner_memory(bot, rt, owner)
    assert memory is not None
    assert not await character_memory_allows(
        memory,
        runtime=rt,
        database=bot.database,
        character_id=rt.character_id,
        qq_id=OWNER,
        is_group=True,
    )
    assert not await character_memory_allows(
        memory,
        runtime=rt,
        database=bot.database,
        character_id=rt.character_id,
        qq_id=THIRD,
        is_group=False,
    )


async def test_internal_id_never_reaches_prose(env) -> None:
    bot, rt = env
    owner = await cross_milestone(bot, rt)
    memory = await owner_memory(bot, rt, owner)
    assert memory is not None
    # 没有 display_name 时，正文/摘要是"对方"，不是 person_qq_… 内部 id
    assert "person_" not in memory.content
    assert "person_" not in memory.summary
    assert "对方" in memory.content


async def test_display_name_is_used_when_present(env) -> None:
    bot, rt = env
    owner = await cross_milestone(bot, rt, display_name="杏仁罐头")
    memory = await owner_memory(bot, rt, owner)
    assert memory is not None
    assert "杏仁罐头" in memory.content
    assert "person_" not in memory.content
