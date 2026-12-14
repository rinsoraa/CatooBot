"""R-31 共用夹具：把「承诺兑现形态的共同经历」真正驱动出来（离线、真实链路）。

给 Life与记忆 独立复核用；也给 `tools/r31_redcases.py` 用。不构造事件、不手搓经历：

    promise（带 time_hint/target_activity/audience 的真实事实）
      → commitments.open() 里出现承诺
      → 时钟推进到执行窗口
      → commitment_bridge.evaluate() 生出 fulfill_commitment 目标与步骤
      → goals.advance() 起动作
      → 动作到点、tick 完成 → 目标步骤完成 → commitment 兑现
      → shared_activity 事实（带 commitment_id）进经历链

用法：

    from tests.r31_shared_fixtures import drive_commitment_fulfilment
    out = await drive_commitment_fulfilment(runtime, clock, qq="70001")

`runtime` 需要是真实 `SandboxRuntime`（带 store / persons / goals / commitment_bridge）。
"""

from __future__ import annotations

from typing import Any

from app.sandbox.relations import InteractionSignificance, SocialInteractionFact


async def _promise(runtime: Any, qq: str, activity: str, hint: str) -> Any:
    person = runtime.persons.for_qq(qq).person_id
    return await runtime.apply_social_interaction(
        SocialInteractionFact.create(
            character_id=runtime.character_id,
            person_id=person,
            interaction_type="invitation_accepted",
            # R-32: the *production* source for a QQ-side fact. "test" would be
            # rejected by the audience gate's binding whitelist and make every
            # gate-level assertion red for a reason that has nothing to do with R-31.
            source="qq",
            timestamp=runtime._clock(),
            significance=InteractionSignificance.meaningful,
            external_ids={"qq": qq},
            metadata={
                "time_hint": hint,
                "target_activity": activity,
                # R-23: 生产路径每条事实都带"发生在哪个受众里"
                "audience": {"kind": "private", "user_id": str(qq)},
            },
        )
    )


def _fulfill_goals(runtime: Any) -> list:
    from app.sandbox.goals import GoalKind

    return [goal for goal in runtime.goals.all() if goal.kind is GoalKind.fulfill_commitment]


async def drive_commitment_fulfilment(
    runtime: Any,
    clock: Any,
    *,
    qq: str,
    activity: str = "gaming",
    hint: str = "今晚一起打游戏",
) -> dict:
    """Drive one real promise all the way to a fulfilled shared activity.

    Returns a small dict of readings: whether the commitment/goal/step appeared,
    the action instance that honoured it, and the shared_activity events.
    """
    from app.sandbox.events import SandboxEventType as ET

    out: dict[str, Any] = {"qq": str(qq), "activity": activity}
    await _promise(runtime, qq, activity, hint)
    open_items = runtime.commitments.open()
    out["open_commitments"] = len(open_items)
    if not open_items:
        return out
    commitment = open_items[0]
    out["commitment_id"] = commitment.commitment_id

    target = float(commitment.earliest_at) + 60.0
    clock.advance(max(0.0, target - float(clock.now)))
    await runtime.commitment_bridge.evaluate()
    goals = _fulfill_goals(runtime)
    out["goals"] = len(goals)
    if not goals:
        return out
    await runtime.goals.advance()
    out["started"] = runtime.current_action is not None
    if runtime.current_action is None:
        return out
    out["action_instance_id"] = runtime.current_action.id
    out["action_definition"] = runtime.current_action.definition_id

    runtime.current_action.planned_end_at = float(clock.now)
    # a promise kept is a *real* session: give it real minutes, or the shared fact
    # falls under MIN_FULFILL_DURATION_MINUTES and never becomes an experience.
    clock.advance(1200)
    await runtime.tick(minutes=1)
    await runtime.wait_social()
    await runtime.flush_experiences()

    out["open_after"] = len(runtime.commitments.open())
    out["shared_events"] = [
        {
            "interaction_type": str(e.payload.get("interaction_type", "")),
            "commitment_id": str(e.payload.get("commitment_id", "")),
            "duration_minutes": float(e.payload.get("duration_minutes", 0.0) or 0.0),
        }
        for e in runtime.events.of_type(ET.SOCIAL_INTERACTION)
        if str(e.payload.get("interaction_type", "")) == "shared_activity"
    ]
    return out
