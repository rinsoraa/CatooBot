"""V35-03 D15 / D16 —— 修复必须落在**运行时真正消费的产物**上。

D15（`outside` 不可达）
    模板里的目的地是链 `["outside", "neighborhood"]`，编译期按**档案空间集**解析后
    写进 `ActionDefinition.destination`；但运行时世界可以比档案小（从旧快照恢复的
    世界里根本没有 `outside`），于是 3 日模拟里 52 次
    ``cannot reach outside (unknown_space)``、动作起不来、人卡住。
    契约：目的地链随定义一起落到 `ActionDefinition.destination_alternatives`，
    运行时按**活世界**重新解析；解析不到就老实待在原地，绝不回退到商店（D14）。

D16（`late_night_quiet` 选了等于没选）
    根因不是选择器优先级，而是它**从来没被播种**：归属只遍历 `ACTION_KEYWORDS`，
    表里没有它；就算播种进去，`modes` 也不参与候选门控、分数只有
    ``entertainment × 0.15``。契约：模板用 `requires_mode` 声明模式契约 → 世界没有
    该模式就不拥有该动作；有则只在模式激活时进候选，并在窗口早期拿到足够分数。

回归一律钉在**定义产物 / 决策产物**上（`build_action_definitions()`、
`engine.candidates()`、`decide_next()`），不钉中间 helper。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from app.config.settings import SandboxConfig
from app.sandbox.actions import resolve_destination
from app.sandbox.bible import BibleCompiler
from app.sandbox.definition import CharacterDefinition
from app.sandbox.runtime import SandboxRuntime
from app.sandbox.seed import build_action_definitions
from app.sandbox.store import SandboxStore
from app.sandbox.world_seed import build_world_seed
from tests.test_sandbox_memory_foundation import Clock, make_db

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MAIN_BIBLE = FIXTURES / "public_character_bible.md"


# --------------------------------------------------------------------- helpers


def _definition(*, drop_spaces: tuple[str, ...] = (), drop_modes: tuple[str, ...] = ()):
    """Compiled definition + seed for the fixture bible, optionally pruned.

    Pruning models the real mismatch: the bible declares a space (``outside``) or a
    mode (``deep_night``) that this particular world does not have.
    """
    bible = BibleCompiler(MAIN_BIBLE).compile()
    updates: dict[str, object] = {}
    if drop_spaces:
        updates["spaces"] = [space for space in bible.spaces if space.id not in drop_spaces]
    if drop_modes:
        updates["modes"] = [mode for mode in bible.modes if mode.id not in drop_modes]
    if updates:
        bible = bible.model_copy(update=updates)
    definition = CharacterDefinition.from_bible(bible)
    seed = build_world_seed(definition, bible, simulation_seed=7)
    return definition, seed, build_action_definitions(seed)


async def _runtime(tmp_path, *, hour: int = 2, drop_spaces: tuple[str, ...] = ()):  # type: ignore[no-untyped-def]
    clock = Clock(datetime.now().replace(hour=hour, minute=5, second=0, microsecond=0).timestamp())
    db = await make_db(tmp_path)
    bible = BibleCompiler(MAIN_BIBLE).compile()
    if drop_spaces:
        bible = bible.model_copy(
            update={"spaces": [space for space in bible.spaces if space.id not in drop_spaces]}
        )
    runtime = SandboxRuntime(
        SandboxConfig(enabled=True, tick_seconds=600, simulation_seed=7),
        SandboxStore(db),
        bible=bible,
        clock=clock,
    )
    await runtime.start()
    return runtime, db, clock


def _repoint_spaces(runtime, *, drop: tuple[str, ...], link: tuple[str, str] = ("", "")):  # type: ignore[no-untyped-def]
    """Rebuild the **live** space system without ``drop`` — like a snapshot restore.

    ``_apply_snapshot`` replaces ``runtime.spaces`` with the snapshot's own list and
    re-points the engine at it; this reproduces that effect without a snapshot row.
    ``link`` mirrors what the older bible did in the real persisted world: it wired
    ``apartment`` straight to ``hallway`` instead of hanging the outdoor cluster off
    ``outside`` (probed from ``sandbox_spaces`` of the baseline fixture), so the live
    world is still *connected* after ``outside`` is gone.
    """
    from app.sandbox.models import SpaceNode
    from app.sandbox.world import SpaceSystem

    kept: list[SpaceNode] = []
    for space in runtime.spaces.all():
        if space.id in drop:
            continue
        node = SpaceNode.model_validate(space.model_dump(mode="json"))
        for endpoint in link:
            if endpoint and endpoint != node.id and endpoint not in node.connects:
                node.connects.append(endpoint)
        kept.append(node)
    runtime.spaces = SpaceSystem(kept)
    runtime.engine.spaces = runtime.spaces
    return [space.id for space in runtime.spaces.all()]


# ---------------------------------------------------------------- D15: 定义链


def test_destination_chain_survives_onto_the_definition() -> None:
    """编译产物上必须同时有「本档案的选择」和「作者写的备选链」。"""
    _definition_obj, _seed, defs = _definition()
    trash = defs["take_out_trash"]
    assert trash.destination == "outside"  # this bible *does* have outside
    assert trash.destination_alternatives == ["outside", "neighborhood"]


def test_definition_picks_a_destination_this_world_has() -> None:
    """没有 ``outside`` 的档案：编译期就该落到 ``neighborhood``，不是丢掉目的地。"""
    _definition_obj, _seed, defs = _definition(drop_spaces=("outside",))
    trash = defs["take_out_trash"]
    assert trash.destination == "neighborhood"
    assert trash.destination_alternatives == ["outside", "neighborhood"]


def test_resolve_destination_never_falls_back_to_a_shop() -> None:
    """活世界一个备选都没有 → 空串（原地做），不是便利店（D14）。"""
    _definition_obj, seed, defs = _definition()
    trash = defs["take_out_trash"]
    live = {space.id for space in seed.spaces}
    assert resolve_destination(trash, live) == "outside"
    assert resolve_destination(trash, live - {"outside"}) == "neighborhood"
    assert resolve_destination(trash, set()) == ""
    assert resolve_destination(trash, {"entrance", "convenience_store", "dessert_shop"}) == ""


# -------------------------------------------------------------- D15: 运行时


async def test_runtime_walks_to_the_live_world_destination(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """活世界没有 ``outside`` 时，扔垃圾要真的走到 ``neighborhood`` 并起得来。

    V35-04 G8：出门是两段——第一拍人在玄关（`door 门（玄关）：外出必经`），
    第二拍才到小区；所以这里多走一拍再断言目的地。
    """
    runtime, db, clock = await _runtime(tmp_path)
    try:
        live = _repoint_spaces(runtime, drop=("outside",), link=("apartment", "hallway"))
        assert "outside" not in live
        instance = await runtime._start_action("take_out_trash")
        assert instance is not None, "move must not be rejected with unknown_space"
        assert runtime.character.location == "entrance"  # the doorway is a real tick
        clock.advance(900)
        await runtime.tick(minutes=15)
        assert runtime.character.location == "neighborhood"
    finally:
        await runtime.shutdown()
        await db.close()


async def test_runtime_stays_put_when_no_destination_exists(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """连备选都没有时她照做（不失败、不传送），并把「目的地被丢弃」写进事件。"""
    runtime, db, _clock = await _runtime(tmp_path)
    try:
        _repoint_spaces(runtime, drop=("outside", "neighborhood"), link=("apartment", "hallway"))
        events: list[dict] = []
        runtime.events.subscribe(lambda event: events.append(event.model_dump(mode="json")))
        instance = await runtime._start_action("take_out_trash")
        assert instance is not None
        assert runtime.character.location == "entrance"  # definition.spaces[0]
        started = [e for e in events if e["event_type"] == "action_started"]
        assert started and started[-1]["payload"]["destination_dropped"] is True
    finally:
        await runtime.shutdown()
        await db.close()


# ---------------------------------------------------------------- D16: 归属


def test_late_night_quiet_is_owned_only_where_the_mode_exists() -> None:
    """世界声明了 深夜模式 → 拥有；没有该模式 → 不拥有（不是「播种了选不中」）。

    缺模式不是「改名」，所以不许抛 ``UnknownActionModeError`` 把整份档案判死：
    正确结果是这个动作不存在，并把缺哪个模式记进 ``mode_binding.unavailable``。
    """
    definition, _seed, _defs = _definition()
    assert "late_night_quiet" in definition.action_ownership
    assert definition.mode_binding.get("unavailable", []) == []

    pruned, _seed2, _defs2 = _definition(drop_modes=("deep_night",))
    assert "late_night_quiet" not in pruned.action_ownership
    assert pruned.mode_binding.get("unavailable") == ["deep_night"]


def test_late_night_quiet_reaches_the_seeded_world() -> None:
    """必须真的进世界（上一版只存在于模板表里，世界 31 个动作里没有它）。"""
    _definition_obj, seed, defs = _definition()
    assert "late_night_quiet" in defs
    seeded = next(action for action in seed.actions if action["id"] == "late_night_quiet")
    assert seeded["requires_mode"] == ["deep_night"]
    assert "deep_night" in defs["late_night_quiet"].modes


# ---------------------------------------------------------------- D16: 选择


async def test_deep_night_action_is_selectable_only_in_its_window(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """02:00（深夜里、不困）→ 进候选并被选中；12:00 → 根本不进候选。"""
    runtime, db, _clock = await _runtime(tmp_path, hour=2)
    try:
        runtime.needs.all()["sleepiness"].level = 0.0
        runtime.needs.all()["entertainment"].level = 0.0
        runtime._derive_modes()
        assert "deep_night" in runtime.modes.ids()

        options = runtime.engine.candidates(space_id=runtime.character.location)
        picked = {definition.id: (score, reasons) for definition, score, reasons in options}
        assert "late_night_quiet" in picked, sorted(picked)
        score, reasons = picked["late_night_quiet"]
        assert "mode:deep_night" in reasons
        assert score > picked["sleep"][0], "深夜活动要压过「没事就睡」的默认分数"

        decision, _trace = await runtime.engine.decide_next(
            space_id=runtime.character.location, current=None
        )
        assert decision.action_id == "late_night_quiet"
        assert "mode:deep_night" in decision.reason_codes
    finally:
        await runtime.shutdown()
        await db.close()

    noon, db2, _clock2 = await _runtime(tmp_path, hour=12)
    try:
        noon._derive_modes()
        assert "deep_night" not in noon.modes.ids()
        noon_ids = {
            definition.id
            for definition, _s, _r in noon.engine.candidates(space_id=noon.character.location)
        }
        assert "late_night_quiet" not in noon_ids
    finally:
        await noon.shutdown()
        await db2.close()
