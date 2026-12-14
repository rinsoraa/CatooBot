"""D29-01：动作模板的占位符必须被吃掉（``玩{game}`` 显示缺陷）。

现象：生产日志里出现过 4 次 ``玩{game}`` —— 模板 ``play_minecraft`` 的显示名写了
``玩{game}``，但 ``resolve_action_template`` 的占位符表里**没有 ``game`` 这个来源**，
于是字面量原样漏进了日志与证据件。它不是崩溃，但读日志的人会以为产品坏了，而且
证据里出现占位符本身就是“未经渲染的内部表示”。

修法两层：给 ``game`` 一个来源（世界锚点，缺失则中性词）；``_substitute`` 收尾再做一次
残留检查，**任何** 未替换的 ``{xxx}`` 都不允许留在对外文本里（已知的用中性词，未知的
退化成裸词）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.sandbox import action_templates
from app.sandbox.action_templates import PLACEHOLDER_FALLBACKS, _substitute
from app.sandbox.bible import BibleCompiler

BIBLE = Path(__file__).resolve().parent / "fixtures" / "public_character_bible.md"

WORLD_SPACES = {
    "apartment",
    "bedroom",
    "livingroom",
    "kitchen",
    "bathroom",
    "entrance",
    "outside",
    "elevator",
    "neighborhood",
    "convenience_store",
    "dessert_shop",
}


def _resolve(template_id: str, *, anchors: dict[str, str] | None = None) -> dict:
    bible = BibleCompiler(BIBLE).compile()
    base = {
        "drink": "可乐",
        "snack": "布丁",
        "dessert": "蛋糕",
        "fruit": "苹果",
        "breakfast": "面包",
        "staple": "米饭",
        "meat": "鸡胸肉",
        "vegetable": "青菜",
        "pet_food": getattr(getattr(bible, "pet", None), "food_item", "") or "猫粮",
    }
    base.update(anchors or {})
    return (
        action_templates.resolve_action_template(
            action_templates.ACTION_TEMPLATES[template_id],
            template_id=template_id,
            anchors=base,
            inventories=getattr(bible, "inventories", {}) or {},
            pet_name=getattr(getattr(bible, "pet", None), "name", "") or "小喵",
            project_id="proj",
            social_ids=set(getattr(bible, "social_spaces", None) or []),
            space_ids=set(WORLD_SPACES),
            shop_ids=["convenience_store", "dessert_shop"],
            home_space="apartment",
        )
        or {}
    )


class TestSubstituteNeverLeavesBraces:
    def test_known_placeholder_uses_its_value(self) -> None:
        assert _substitute("玩{game}", {"game": "Minecraft"}) == "玩Minecraft"

    def test_known_placeholder_falls_back_to_neutral_word(self) -> None:
        assert _substitute("玩{game}", {}) == "玩" + PLACEHOLDER_FALLBACKS["game"]

    def test_unknown_placeholder_loses_its_braces(self) -> None:
        assert _substitute("带{foo}出门", {}) == "带foo出门"

    def test_placeholders_inside_containers_are_handled(self) -> None:
        out = _substitute({"a": ["玩{game}"], "b": {"c": "{game}"}}, {})
        assert out["a"][0] == "玩" + PLACEHOLDER_FALLBACKS["game"]
        assert out["b"]["c"] == PLACEHOLDER_FALLBACKS["game"]


class TestPlayMinecraftName:
    def test_name_has_no_placeholder_without_a_game_anchor(self) -> None:
        payload = _resolve("play_minecraft")
        assert payload, "这个世界应当拥有 play_minecraft"
        name = payload["name"]
        assert "{" not in name and "}" not in name
        assert "game" in PLACEHOLDER_FALLBACKS and PLACEHOLDER_FALLBACKS["game"] in name

    def test_name_uses_the_world_game_anchor_when_seeded(self) -> None:
        payload = _resolve("play_minecraft", anchors={"game": "Minecraft"})
        assert payload["name"] == "玩Minecraft"


class TestEveryTemplateResolvesClean:
    def test_no_template_leaks_a_placeholder(self) -> None:
        leaks: list[tuple[str, str]] = []
        for template_id in action_templates.ACTION_TEMPLATES:
            try:
                payload = _resolve(template_id)
            except Exception as exc:  # noqa: BLE001 - 记录而不是掩盖
                pytest.fail(f"{template_id} 解析直接抛错：{type(exc).__name__}: {exc}")
            if not payload:
                continue  # 这个世界不支持它：属“没有拥有”，不是占位符问题
            for field in ("name", "detail"):
                value = str(payload.get(field, "") or "")
                if "{" in value or "}" in value:
                    leaks.append((template_id, f"{field}={value}"))
        assert leaks == [], f"占位符漏进对外文本：{leaks}"
