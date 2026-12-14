"""V35-03 —— conventional 模式缺失：非致命，但必须**可观测**且不许静默缩减世界。

契约（Chief 裁定）：
* 档案没声明某个 conventional 模式（`gaming` / `online_social` / `deep_night`…）
  → 不致命：那些模式永远无法激活，绑定它们的动作不拥有。这条对「用户自带一个只有
  宅家+外出模式的角色」是必需路径，否则 `from_bible` 直接抛、整个世界建不起来；
* 缺失必须**可观测**：`mode_binding.unavailable` + 种子 `mode_gaps` + 覆盖率行，
  不许静默变小；
* 「目录里写了一个谁都定义不了的 id」继续致命（打错一个字不能把动作悄悄吃掉）；
* 验收不是「不抛异常」，而是用真档案**建一个世界并跑一次决策**。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config.settings import SandboxConfig
from app.sandbox.action_templates import ACTION_TEMPLATES, UnknownActionModeError
from app.sandbox.bible import BibleCompiler
from app.sandbox.definition import CharacterDefinition
from app.sandbox.runtime import SandboxRuntime
from app.sandbox.store import SandboxStore
from app.sandbox.world_seed import build_world_seed
from tests.test_sandbox_memory_foundation import Clock, make_db

FIXTURES = Path(__file__).resolve().parent / "fixtures"
CAPABLE_BIBLE = FIXTURES / "character_bible_capable.md"
MAIN_BIBLE = FIXTURES / "public_character_bible.md"

#: 一个「用户自带的、只有宅家+外出两种模式」的角色：这正是旧代码编译不过的真实场景
MINIMAL_BIBLE = """# 阿岚档案

## Static Facts

- 角色名：阿岚
- 性别：女
- 居住：一居公寓

## Modes

### 宅家模式
- id: home
- 触发：在家，默认状态
- 风格：简短
- 行为：待在屋里

### 外出模式
- id: outdoor
- 触发：出门买东西
- 风格：简短
- 行为：走路、买东西

## World Seed

### Spaces
- apartment（公寓，根空间）：
  - livingroom 客厅
  - bedroom 卧室

### Objects
- bed 床（卧室）：睡觉

### Inventory
- fridge：可乐 × 3
"""


def _compile(path: Path):
    bible = BibleCompiler(path).compile()
    definition = CharacterDefinition.from_bible(bible)
    return bible, definition, build_world_seed(definition, bible, simulation_seed=7)


def _compile_minimal(tmp_path: Path):
    path = tmp_path / "minimal_bible.md"
    path.write_text(MINIMAL_BIBLE, encoding="utf-8")
    return _compile(path)


def test_minimal_character_bible_is_no_longer_fatal(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """只有 home+outdoor 的档案必须能编译——旧行为是直接抛，整个世界建不起来。"""
    _bible, definition, seed = _compile_minimal(tmp_path)
    unavailable = definition.mode_binding.get("unavailable", [])
    assert {"gaming", "online_social", "deep_night"} <= set(unavailable)
    assert seed.actions, "the world must still have actions"


def test_the_gap_is_reported_not_silent(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """缺失必须落到覆盖率里：种子的 mode_gaps + coverage_report 的可读行。"""
    bible, _definition, seed = _compile_minimal(tmp_path)
    gaps = {gap["mode"]: gap["unowned_actions"] for gap in seed.mode_gaps}
    assert {"gaming", "online_social", "deep_night"} <= set(gaps)
    assert gaps["deep_night"] == ["late_night_quiet"]
    report = seed.coverage_report(bible)
    assert report["mode_gaps"], "coverage report must carry the rows"
    joined = "\n".join(report["unresolved"])
    assert "deep_night" in joined


def test_capable_fixture_only_lacks_the_night_mode() -> None:
    """`character_bible_capable.md` 声明了 home/outdoor/gaming/online_social，只缺 deep_night。"""
    _bible, definition, seed = _compile(CAPABLE_BIBLE)
    assert definition.mode_binding.get("unavailable") == ["deep_night"]
    assert [gap["mode"] for gap in seed.mode_gaps] == ["deep_night"]


def test_catalogue_typo_still_breaks_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    """目录里出现一个没人定义的 id → 仍然致命，不许静默吃掉动作。"""
    broken = dict(ACTION_TEMPLATES["late_night_quiet"])
    broken["modes"] = ["home", "night_owl_mode"]
    broken["requires_mode"] = ["night_owl_mode"]
    monkeypatch.setitem(ACTION_TEMPLATES, "late_night_quiet", broken)
    bible = BibleCompiler(CAPABLE_BIBLE).compile()
    with pytest.raises(UnknownActionModeError):
        CharacterDefinition.from_bible(bible)


async def test_capable_bible_really_builds_a_world_and_decides(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """验收钉在产物上：真建世界、真跑一次决策，不是只断言不抛。"""
    clock = Clock()
    db = await make_db(tmp_path)
    try:
        runtime = SandboxRuntime(
            SandboxConfig(enabled=True, tick_seconds=600, simulation_seed=7),
            SandboxStore(db, clock=clock),
            bible=BibleCompiler(CAPABLE_BIBLE).compile(),
            clock=clock,
        )
        await runtime.start()
        try:
            assert len(runtime.spaces.all()) >= 3
            assert runtime.objects.all(), "the world must actually have objects"
            assert runtime.seed.mode_gaps, "the gap must survive into the running world"

            # 世界能做出真实决策：把一个需求推到临界，看她会不会真的选动作
            runtime.needs.all()["hygiene"].level = 1.0
            decision, _trace = await runtime.engine.decide_next(
                space_id=runtime.character.location, current=None
            )
            assert decision.action_id, "a world without deep_night must still decide"

            clock.advance(600)
            report = await runtime.tick(minutes=10.0)
            assert "decision_reason" in report and report["decision_reason"]
        finally:
            await runtime.shutdown()
    finally:
        await db.close()


async def test_full_bible_keeps_the_deep_night_action() -> None:
    """反过来：档案声明了 深夜模式 时，缺口为空、动作照旧拥有。"""
    _bible, definition, seed = _compile(MAIN_BIBLE)
    assert definition.mode_binding.get("unavailable", []) == []
    assert seed.mode_gaps == []
    assert "late_night_quiet" in definition.action_ownership
