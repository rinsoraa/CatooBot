"""R-23（P0）：承诺只在其创建受众里渲染。

来源受众最严范围：群承诺只进那个群、私聊承诺只进本人私聊、没有受众证明的承诺
永不渲染（只计数）；不以"反正是同一个人"放宽。
"""

from __future__ import annotations

import pytest

QQ_A = "70001"
GROUP = "851667169"
PRIV = "R23PRIV41"
GROUP_MARK = "R23GROUP42"
NONE_MARK = "R23NONE43"


@pytest.fixture()
async def world(tmp_path):
    from app.sandbox.commitments import CommitmentKind, TimeWindow
    from tests.test_sandbox_memory_foundation import Clock, make_db
    from tests.test_sandbox_social_cognition import make_sandbox, person_of

    db = await make_db(tmp_path)
    runtime = await make_sandbox(db=db, clock=Clock())
    person = person_of(runtime, QQ_A)
    due = float(runtime._clock()) + 3600  # noqa: SLF001

    def make(mark: str, audience: dict | None) -> None:
        runtime.commitments.create(
            person_id=person,
            kind=CommitmentKind.shared_activity,
            window=TimeWindow(hint=f"{mark}HINT", due_at=due),
            target_activity=mark,
            metadata={"audience": audience} if audience else {},
        )

    make(PRIV, {"kind": "private", "user_id": QQ_A})
    make(GROUP_MARK, {"kind": "group", "group_id": GROUP})
    make(NONE_MARK, None)
    try:
        yield runtime, person
    finally:
        await runtime.shutdown()
        await db.close()


async def _payload(runtime, audience) -> str:
    import json

    cog = await runtime.cognitive_context(query="约定", relationship_target=QQ_A, audience=audience)
    return json.dumps(cog.as_prompt_payload(), ensure_ascii=False)


async def test_group_turn_only_sees_group_promises(world) -> None:
    runtime, _ = world
    blob = await _payload(runtime, {"kind": "group", "group_id": GROUP})
    assert GROUP_MARK in blob
    assert PRIV not in blob, "私聊承诺不得进群（第三方可见）"
    assert NONE_MARK not in blob, "无受众承诺不得渲染"


async def test_private_turn_only_sees_private_promises(world) -> None:
    runtime, _ = world
    blob = await _payload(runtime, {"kind": "private", "user_id": QQ_A})
    assert PRIV in blob
    assert GROUP_MARK not in blob, "群承诺不得进私聊"
    assert NONE_MARK not in blob


async def test_other_group_does_not_see_this_group_promise(world) -> None:
    runtime, _ = world
    blob = await _payload(runtime, {"kind": "group", "group_id": "999000111"})
    assert GROUP_MARK not in blob
    assert NONE_MARK not in blob


async def test_no_audience_turn_renders_no_promise(world) -> None:
    runtime, _ = world
    blob = await _payload(runtime, None)
    assert PRIV not in blob and GROUP_MARK not in blob and NONE_MARK not in blob


async def test_withheld_promises_are_counted_without_text(world) -> None:
    runtime, _ = world
    await _payload(runtime, {"kind": "group", "group_id": GROUP})
    counts = dict(runtime.commitments.audience_blocked_by_reason)
    assert counts.get("cross_audience", 0) >= 1
    assert counts.get("unresolved", 0) >= 1
    assert all(isinstance(v, int) for v in counts.values())
    assert not any(mark in str(counts) for mark in (PRIV, GROUP_MARK, NONE_MARK))
