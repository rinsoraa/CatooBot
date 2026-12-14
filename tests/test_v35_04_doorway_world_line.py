"""V35-04 · 玄关过渡语义（G8）、库存行按需求选容器（IN2）、宠物短语用档案词（PT4）。

Life 的处置表 + Chief 的四条断言，落成机器可查的契约：

* **G8 玄关**：`door 门（玄关）：外出必经`。进出家门的路是**两段**，玄关是真实停留
  一拍的地方（不是隐形跳点）；居家内移动**不得**绕玄关。判定按**档案 `Spaces` 归属**
  （编译进 seed 的 kind），不按快照里的 `private`、更不按运行期 mode 反推 —— 这份
  项目的基线快照把 走廊/电梯/小区 都标成 `private=True`，用快照反推会让“门”永远不触发。
* **IN2 库存行**：世界行里的容器按 **need 相关度** 选（喂猫/看猫时是猫粮碗，饿/渴时
  是冰箱），不是“房间里第一个容器”。反向断言：只有“猫粮碗”三个字（`这里有…` 子句）
  不得给 `IN2`/`PT6` 计分。
* **PT4 宠物动作**：短语改用**档案自己的行为词**（趴腿上/踩键盘/吃粮…），匹配器不放宽。
  反向断言：档案没写过的说法（旧的模板标签）不得判 `PT4`。
"""

from __future__ import annotations

from pathlib import Path

from app.config.settings import SandboxConfig
from app.sandbox.bible import BibleCompiler
from app.sandbox.models import PetActivity
from app.sandbox.persona import observed_world_items
from app.sandbox.runtime import SandboxRuntime
from app.sandbox.store import SandboxStore
from tests.test_sandbox_memory_foundation import Clock, make_db

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MAIN_BIBLE = FIXTURES / "public_character_bible.md"


async def _runtime(tmp_path):  # type: ignore[no-untyped-def]
    clock = Clock()
    db = await make_db(tmp_path)
    runtime = SandboxRuntime(
        SandboxConfig(enabled=True, tick_seconds=900, simulation_seed=7),
        SandboxStore(db),
        bible=BibleCompiler(MAIN_BIBLE).compile(),
        clock=clock,
    )
    await runtime.start()
    return runtime, db, clock


def _move(runtime, space: str) -> None:
    runtime.move_entity(entity_id="character", to_space=space, source="test", reason="setup")


def _action(runtime, action_id: str):
    definition = runtime.actions.definitions[action_id]
    return runtime.actions.start(
        definition, space_id=runtime.character.location, reason_code="test"
    )


# --------------------------------------------------------------- G8 出门路径


async def test_a_trip_out_stops_in_the_entrance_for_one_tick(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """出门第一拍人在玄关（真实动作在跑），第二拍才到街上。"""
    runtime, db, clock = await _runtime(tmp_path)
    try:
        _move(runtime, "kitchen")
        started = await runtime._start_action("buy_sweets")  # noqa: SLF001 - product path
        assert started is not None
        # the *trip* keeps its own identity — the walk is deferred, the action is not
        assert started.definition_id == "buy_sweets"
        assert runtime.current_action is started
        assert runtime.character.location == "entrance"
        assert "出门路上" in started.detail
        # next tick: she steps out, and the dwell in the entrance is a real sampled tick
        clock.advance(900)
        report = await runtime.tick(minutes=15)
        assert report.get("doorway") == "through"
        assert runtime.character.location == "dessert_shop"
        assert runtime.current_action is started
    finally:
        await runtime.shutdown()
        await db.close()


async def test_a_home_to_home_move_never_detours_through_the_entrance(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """B 断言（结构性）：居家内移动是一次移动，不是“出门绕一圈”。"""
    runtime, db, _clock = await _runtime(tmp_path)
    try:
        _move(runtime, "bedroom")
        started = await runtime._start_action("play_minecraft")  # noqa: SLF001
        assert started is not None
        assert runtime.character.location == "livingroom"
        assert runtime._doorway is None  # noqa: SLF001 - nothing pending, no doorway leg
        assert not any(
            item.get("after") == "entrance"
            for item in runtime.mutations.recent(limit=20)
            if item.get("target") == "character.location"
        )
    finally:
        await runtime.shutdown()
        await db.close()


async def test_the_doorway_is_a_state_of_the_walk_not_a_new_action(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """玄关那一拍由路径规则插入，不新增“动作候选”，也不跟她想要什么竞争。"""
    runtime, db, _clock = await _runtime(tmp_path)
    try:
        _move(runtime, "kitchen")
        candidates = [
            definition.id
            for definition, _score, _reasons in runtime.engine.candidates(space_id="kitchen")
        ]
        assert "pass_entrance" not in candidates  # no transit action exists at all
        started = await runtime._start_action("buy_sweets")  # noqa: SLF001
        assert started is not None and started.definition_id == "buy_sweets"
        assert runtime.character.location == "entrance"
    finally:
        await runtime.shutdown()
        await db.close()


async def test_a_world_without_a_doorway_walks_straight_through(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """没有玄关的世界不许假装有：直接走过去，并且记录这件事。"""
    runtime, db, _clock = await _runtime(tmp_path)
    try:
        _move(runtime, "kitchen")
        runtime.spaces = type(runtime.spaces)(
            [space for space in runtime.spaces.all() if space.id != "entrance"]
        )
        runtime.engine.spaces = runtime.spaces
        started = await runtime._start_action("buy_sweets")  # noqa: SLF001
        assert started is not None
        assert started.definition_id == "buy_sweets"
        assert runtime.character.location == "dessert_shop"
        assert runtime._doorway is None  # noqa: SLF001
    finally:
        await runtime.shutdown()
        await db.close()


async def test_the_walk_home_is_still_one_move_and_that_is_the_known_gap(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """已知残留：**§30 自动回家的那一次移动仍是直跳**（`_complete_action` 的 auto-home move 没改）。

    注意别把它说大：由 `return_home` 动作完成的回程是**两段**、经玄关（本批 7 日实测 26 次）；
    缺口只是“办完有目的地的差事后自动走回家”这一跳（实测 5 次）。改它会把收尾拆成两拍，直接动摇
    `shopping_trip` 的收尾断言（本批实测 8 条回归），而档案写的是「外出必经」——所以只保留这个缺口，
    并让这条测试当看门狗：谁哪天把回程也做两段，它会红，届时请连同 shopping_trip 的收尾语义一起改。
    """
    runtime, db, clock = await _runtime(tmp_path)
    try:
        _move(runtime, "dessert_shop")
        # an errand *with* a destination owns the §30 "she walks home after it" move
        started = await runtime._start_action("go_shopping_sweets")  # noqa: SLF001
        assert started is not None
        assert runtime.character.location == "dessert_shop"  # already at the shop
        started.planned_end_at = float(clock())
        clock.advance(900)
        await runtime.tick(minutes=15)
        # §30: the walk home is part of the errand and happens in one move — asserted on
        # the mutation log, because the same tick may already start her next action
        moves = [
            (item.get("before"), item.get("after"))
            for item in runtime.mutations.recent(limit=40)
            if item.get("target") == "character.location"
        ]
        assert ("dessert_shop", runtime._default_location) in moves, moves  # noqa: SLF001
    finally:
        await runtime.shutdown()
        await db.close()


async def test_the_entrance_objects_reach_the_world_line(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """G8 的验收面：玄关物件必须由「这里有…」子句真实出现（OB8/OB11/OB12）。"""
    runtime, db, _clock = await _runtime(tmp_path)
    try:
        _move(runtime, "entrance")
        runtime.current_action = None
        line = runtime.context()["state_line"]
        assert "这里有" in line
        for name in ("垃圾袋", "门", "快递盒"):
            assert name in line
        sources = observed_world_items(runtime.bible, line)
        assert {"OB8", "OB11", "OB12"} <= set(sources)
    finally:
        await runtime.shutdown()
        await db.close()


# ------------------------------------------------------- IN2 库存行按需求选


async def test_the_world_line_reports_the_container_that_fits_what_she_is_doing(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """喂猫时是猫粮碗，吃东西时是冰箱 —— 不是“房间里第一个容器”。"""
    runtime, db, _clock = await _runtime(tmp_path)
    try:
        _move(runtime, "kitchen")
        runtime.needs.all()["pet_care"].level = 0.95
        runtime.current_action = _action(runtime, "feed_cat")
        line = runtime.context()["state_line"]
        assert "猫粮碗里有" in line
        assert "猫粮" in line.split("猫粮碗里有", 1)[1]
        assert "IN2" in observed_world_items(runtime.bible, line)
        assert "PT6" in observed_world_items(runtime.bible, line)

        runtime.needs.all()["pet_care"].level = 0.05
        runtime.current_action = _action(runtime, "eat_cake")
        line = runtime.context()["state_line"]
        assert "冰箱里有" in line
        assert "IN1" in observed_world_items(runtime.bible, line)
    finally:
        await runtime.shutdown()
        await db.close()


def test_a_container_name_alone_never_scores_in2_or_pt6() -> None:
    """反向断言：`这里有…猫粮碗…` 只是点名了碗，不得给库存行/猫粮计分。"""
    bible = BibleCompiler(MAIN_BIBLE).compile()
    named_only = "现在她在厨房；这里有冰箱、猫粮碗、水碗"
    found = observed_world_items(bible, named_only)
    assert "IN2" not in found
    assert "PT6" not in found
    # …and the stock clause is exactly what does score, with the food item itself present
    stocked = "现在她在厨房；猫粮碗里有猫粮×9"
    found = observed_world_items(bible, stocked)
    assert "IN2" in found
    assert "PT6" in found


# ------------------------------------------------------------- PT4 档案词表


async def test_the_pet_clause_uses_the_bibles_own_words(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """宠物短语来自档案 `行为` 词，读者与写者用同一套词。"""
    runtime, db, _clock = await _runtime(tmp_path)
    try:
        runtime.pet_system.pet.activity = PetActivity.eating
        line = runtime.pet_system.prompt_line()
        assert runtime.bible.pet.actions  # the bible declares behaviour words
        assert any(word in line for word in runtime.bible.pet.actions)
        assert "PT4" in observed_world_items(runtime.bible, f"现在她在客厅；{line}")

        runtime.pet_system.pet.activity = PetActivity.sitting_near_owner
        line = runtime.pet_system.prompt_line()
        assert "趴腿上" in line  # the bible's own word, not a template phrase
        assert "PT4" in observed_world_items(runtime.bible, f"现在她在客厅；{line}")
    finally:
        await runtime.shutdown()
        await db.close()


def test_a_phrase_the_bible_never_wrote_is_not_pt4() -> None:
    """反向断言：旧模板标签（档案没写过）不得判 `PT4`。"""
    bible = BibleCompiler(MAIN_BIBLE).compile()
    template_only = "现在她在客厅；小喵在蹭主人要吃的（livingroom）"
    assert "PT4" not in observed_world_items(bible, template_only)
    # the bible's own vocabulary in the same clause does score
    assert "PT4" in observed_world_items(bible, "现在她在客厅；小喵蹭她撒娇（livingroom）")
