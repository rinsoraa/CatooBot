"""V35-03 D20 —— 对象状态的**取值域**要由世界声明，效果只能走到边界为止。

契约：
* 系统对象目录（`OBJECT_TEMPLATES`）给 `trash_bag.state.level` 声明 `[0, 1]`，
  种子产物和运行世界都必须带着这个域（``WorldObjectItem.state_bounds``）；
* 效果累加后按域夹逼：``-1.0`` 把 0.25 的垃圾袋清到 **0.0**，不是 -0.75；
  连续扔也不会变成负值（生产里漂到 -16.05 的正是这个口子）；
* 走**真实完成路径**（`_complete_action` 消费模板 effects）也必须被夹住；
* 从快照恢复时，旧快照 payload 里没有域 → 从种子继承，不能因为恢复就关掉夹逼。
"""

from __future__ import annotations

from pathlib import Path

from app.config.settings import SandboxConfig
from app.sandbox.bible import BibleCompiler
from app.sandbox.definition import CharacterDefinition
from app.sandbox.models import WorldObjectItem
from app.sandbox.runtime import SandboxRuntime
from app.sandbox.seed import build_objects
from app.sandbox.store import SandboxStore
from app.sandbox.world import ObjectSystem
from app.sandbox.world_seed import build_world_seed
from tests.test_sandbox_memory_foundation import Clock, make_db

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MAIN_BIBLE = FIXTURES / "public_character_bible.md"


def _seed():  # type: ignore[no-untyped-def]
    bible = BibleCompiler(MAIN_BIBLE).compile()
    definition = CharacterDefinition.from_bible(bible)
    return build_world_seed(definition, bible, simulation_seed=7)


async def _runtime(tmp_path):  # type: ignore[no-untyped-def]
    clock = Clock()
    db = await make_db(tmp_path)
    runtime = SandboxRuntime(
        SandboxConfig(enabled=True, tick_seconds=600, simulation_seed=7),
        SandboxStore(db),
        bible=BibleCompiler(MAIN_BIBLE).compile(),
        clock=clock,
    )
    await runtime.start()
    return runtime, db, clock


# ------------------------------------------------------------------ 种子产物


def test_seed_declares_the_fill_ratio_domain() -> None:
    objects = {obj.id: obj for obj in build_objects(_seed())}
    trash = objects["trash_bag"]
    assert trash.state["level"] == 0.25
    assert trash.state_bounds == {"level": [0.0, 1.0]}
    # unbounded fields stay unbounded — the domain is opt-in data, not a global rule
    assert objects["computer"].state_bounds == {}


# -------------------------------------------------------------- 写入点夹逼


def test_effect_clamps_to_the_declared_domain() -> None:
    objects = ObjectSystem(
        [
            WorldObjectItem(
                id="trash_bag",
                name="垃圾袋",
                space_id="entrance",
                state={"level": 0.25},
                state_bounds={"level": [0.0, 1.0]},
            )
        ]
    )
    objects.apply_effect("object:trash_bag.level", -1.0)
    assert objects.get("trash_bag").state["level"] == 0.0
    for _ in range(5):  # never becomes a debt again
        objects.apply_effect("object:trash_bag.level", -1.0)
    assert objects.get("trash_bag").state["level"] == 0.0
    objects.apply_effect("object:trash_bag.level", 0.05)
    assert objects.get("trash_bag").state["level"] == 0.05
    objects.apply_effect("object:trash_bag.level", 5.0)
    assert objects.get("trash_bag").state["level"] == 1.0


# ------------------------------------------------------- 真实完成路径（产物）


async def test_completing_take_out_trash_never_overdraws_the_bag(tmp_path) -> None:  # type: ignore[no-untyped-def]
    runtime, db, clock = await _runtime(tmp_path)
    try:
        for index in range(2):
            if index:  # D22: an empty bag may not be taken out again — refill a little
                runtime.objects.get("trash_bag").state["level"] = 0.05
            instance = await runtime._start_action("take_out_trash")
            assert instance is not None
            instance.planned_end_at = float(clock())
            await runtime._complete_action()
            level = runtime.objects.get("trash_bag").state["level"]
            assert 0.0 <= level <= 1.0, level
        assert runtime.objects.get("trash_bag").state["level"] == 0.0
    finally:
        await runtime.shutdown()
        await db.close()


# --------------------------------------------------------------- 恢复路径


async def test_restore_inherits_the_domain_from_the_seed(tmp_path) -> None:  # type: ignore[no-untyped-def]
    runtime, db, _clock = await _runtime(tmp_path)
    try:
        snapshot = await runtime._snapshot(persist=False)
        # an older snapshot predates the field: no domain in the payload
        for payload in snapshot.objects:
            payload.pop("state_bounds", None)
        runtime._apply_snapshot(snapshot)
        trash = runtime.objects.get("trash_bag")
        assert trash.state_bounds == {"level": [0.0, 1.0]}
        runtime.apply_object_effect("object:trash_bag.level", -1.0, reason="test")
        assert runtime.objects.get("trash_bag").state["level"] == 0.0
    finally:
        await runtime.shutdown()
        await db.close()


# ------------------------------------------------ D22：空袋子不该出门扔一趟


def test_take_out_trash_declares_its_container_floor() -> None:
    """前提条件是**数据**：模板自己声明「容器高于这个水位才值得走一趟」。"""
    from app.sandbox.seed import build_action_definitions

    objects = build_action_definitions(_seed())
    trash = objects["take_out_trash"]
    assert trash.requires_object_level_above == {"trash_bag": 0.0}
    # 其它动作不受影响：没有这条声明的就没有这条约束
    assert objects["feed_cat"].requires_object_level_above == {}


async def test_empty_trash_bag_is_not_a_candidate(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """D22 回归（产物层）：袋子 0.0 时不该被选，>0 时照旧可选。"""
    runtime, db, _clock = await _runtime(tmp_path)
    try:
        runtime.needs.all()["household_maintenance"].level = 0.99
        runtime.objects.get("trash_bag").state["level"] = 0.0
        empty = {
            definition.id
            for definition, _score, _reasons in runtime.engine.candidates(
                space_id=runtime.character.location
            )
        }
        assert "take_out_trash" not in empty, "an empty bag must not justify the trip"

        runtime.objects.get("trash_bag").state["level"] = 0.05
        full = {
            definition.id
            for definition, _score, _reasons in runtime.engine.candidates(
                space_id=runtime.character.location
            )
        }
        assert "take_out_trash" in full, "a bag with something in it is still actionable"
    finally:
        await runtime.shutdown()
        await db.close()


async def test_the_v4_step622_idle_trip_cannot_happen(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """v4 step 622 型回归：袋子 0.0、家务需求顶着，她也不该再出门扔一趟。

    这一条同时钉住**两条选择路径**——候选过滤 与 启动卡点。后者是因为目标步骤
    (``goals.py``) 与外部请求直接调 ``_start_action``，根本不经过候选生成；只钉
    前者，目标驱动的空转照样会发生。
    """
    runtime, db, _clock = await _runtime(tmp_path)
    try:
        runtime.needs.all()["household_maintenance"].level = 0.99
        runtime.objects.get("trash_bag").state["level"] = 0.0

        # 1) 决策路径：不进候选，也就不会被选中
        decision, _trace = await runtime.engine.decide_next(
            space_id=runtime.character.location, current=None
        )
        assert decision.action_id != "take_out_trash"

        # 2) 启动卡点：目标步骤/外部请求走这条路，必须拒绝且不留「开始了」事件
        events: list[dict] = []
        runtime.events.subscribe(lambda event: events.append(event.model_dump(mode="json")))
        before = runtime.character.location
        assert await runtime._start_action("take_out_trash") is None
        assert runtime.character.location == before, "she must not walk out for an empty bag"
        assert not [e for e in events if e["event_type"] == "action_started"]

        # 3) 有东西时两条路径都恢复
        runtime.objects.get("trash_bag").state["level"] = 0.05
        assert await runtime._start_action("take_out_trash") is not None
    finally:
        await runtime.shutdown()
        await db.close()
