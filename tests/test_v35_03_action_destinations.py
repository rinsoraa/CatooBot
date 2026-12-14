"""V35-03: action destinations must fit the world, and must never reroute to a shop.

Two defects are pinned here:

* ``outside`` does not exist in the baseline world (11 spaces), so a chore pointing
  there could not start at all (``unknown_space``);
* the resolver's old fallback sent a destination that was *missing* to ``shop_ids[0]``
  — 扔垃圾 ended up walking to the convenience store. That is worse than failing.
"""

from __future__ import annotations

from pathlib import Path

from app.sandbox import action_templates
from app.sandbox.bible import BibleCompiler
from app.sandbox.definition import CharacterDefinition

ROOT = Path(__file__).resolve().parent.parent
BIBLE = Path(__file__).resolve().parent / "fixtures" / "public_character_bible.md"
BASELINE_SPACES = {
    "apartment",
    "bedroom",
    "livingroom",
    "kitchen",
    "bathroom",
    "entrance",
    "hallway",
    "elevator",
    "neighborhood",
    "convenience_store",
    "dessert_shop",
}


def _resolve(space_ids: set[str], template_id: str) -> dict:
    bible = BibleCompiler(BIBLE).compile()
    CharacterDefinition.from_bible(bible)  # the bible must compile for this world
    return (
        action_templates.resolve_action_template(
            action_templates.ACTION_TEMPLATES[template_id],
            template_id=template_id,
            anchors={
                "drink": "可乐",
                "snack": "布丁",
                "dessert": "蛋糕",
                "fruit": "苹果",
                "breakfast": "面包",
                "staple": "米饭",
                "meat": "鸡胸肉",
                "vegetable": "青菜",
                "pet_food": bible.pet.food_item or "猫粮",
            },
            inventories=bible.inventories or {},
            pet_name=bible.pet.name,
            project_id="proj",
            social_ids=set(bible.social_spaces or []),
            space_ids=space_ids,
            shop_ids=sorted(sid for sid in space_ids if "store" in sid or "shop" in sid),
            home_space="apartment",
        )
        or {}
    )


def test_the_trash_run_prefers_outside_when_the_world_has_it() -> None:
    payload = _resolve({"apartment", "outside", "neighborhood"}, "take_out_trash")
    assert payload.get("destination") == "outside"


def test_the_trash_run_falls_back_to_the_neighbourhood_not_a_shop() -> None:
    payload = _resolve(BASELINE_SPACES, "take_out_trash")
    assert payload.get("destination") == "neighborhood"


def test_a_missing_destination_is_dropped_never_rerouted_to_a_shop() -> None:
    """D14: the old fallback walked a chore to ``shop_ids[0]``."""
    world = {"apartment", "livingroom", "convenience_store", "dessert_shop"}
    payload = _resolve(world, "take_out_trash")
    assert payload.get("destination", "") == "", payload


def test_an_unknown_single_destination_is_not_substituted() -> None:
    template = dict(action_templates.ACTION_TEMPLATES["take_out_trash"])
    template["destination"] = "not_in_this_world"
    resolved = action_templates.resolve_action_template(
        template,
        template_id="take_out_trash_probe",
        anchors={"pet_food": "猫粮"},
        inventories={},
        pet_name="",
        project_id="proj",
        social_ids=set(),
        space_ids={
            "apartment",
            "livingroom",
            "entrance",
            "neighborhood",
            "convenience_store",
            "dessert_shop",
        },
        shop_ids=["convenience_store", "dessert_shop"],
        home_space="apartment",
    )
    assert resolved is not None
    assert "destination" not in resolved, resolved
