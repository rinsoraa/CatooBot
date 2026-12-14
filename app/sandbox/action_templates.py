"""System-level action templates (§15/§20/§21).

Templates carry *generic* mechanics only: durations, needs physics, effect
shapes, and ``{placeholder}`` slots. Every character-specific value (pet name,
anchor items, project id, which spaces exist) is injected by
:func:`resolve_action_template` from the world seed — a template is legal
system knowledge; a hardcoded character is not (§10).
"""

from __future__ import annotations

import re
from typing import Any

#: D29-01：模板占位符的收尾检查。已知占位符给定中性词；残留的 ``{xxx}`` 由正则兜底，
#: 保证 ``玩{game}`` 这类字面量**再也不会**出现在日志、证据件或界面上。
PLACEHOLDER_FALLBACKS: dict[str, str] = {"game": "游戏"}
_PLACEHOLDER_RE = re.compile(r"\{([a-z_][a-z0-9_]*)\}")

#: system-level mode ids the *engine* can derive (home/outdoor by place, gaming
#: and online_social by activity, deep_night by the clock). A character bible may
#: simply not declare one of these — then nothing can ever activate it and the
#: templates depending on it are not owned (V35-03: that is a reported gap, not a
#: fatal compile error). A template naming an id *outside* this set is a
#: catalogue bug and still breaks loudly.
CONVENTIONAL_MODES: dict[str, dict[str, Any]] = {
    "home": {"priority": 10, "default": True},
    "outdoor": {"priority": 20},
    "gaming": {"priority": 30},
    "online_social": {"priority": 40},
    "deep_night": {"priority": 30},
}

ACTION_TEMPLATES: dict[str, dict[str, Any]] = {
    "play_minecraft": {
        "activity": "gaming",
        "name": "玩{game}",
        "spaces": ["livingroom"],
        "required_objects": ["computer"],
        "min_minutes": 30,
        "typical_minutes": 120,
        "max_minutes": 360,
        "interruptibility": 0.35,
        "priority": 0.7,
        "tags": ["game", "favorite"],
        "need_relief": {"entertainment": 0.85, "social_need": 0.15},
        "need_cost": {"sleepiness": 0.05, "hunger": 0.04, "thirst": 0.04},
        "effects": {"project:{project}": 0.03},
        "modes": ["home", "gaming"],
        "detail_pool": ["在建城", "在搭红石", "在挖矿", "在扩建建筑"],
        "social_space": "minecraft_server",
    },
    "play_singleplayer": {
        "activity": "gaming",
        "name": "玩单机游戏",
        "spaces": ["livingroom"],
        "required_objects": ["computer"],
        "min_minutes": 30,
        "typical_minutes": 90,
        "max_minutes": 240,
        "interruptibility": 0.4,
        "priority": 0.6,
        "tags": ["game", "favorite"],
        "need_relief": {"entertainment": 0.8},
        "need_cost": {"sleepiness": 0.05, "hunger": 0.04, "thirst": 0.04},
        "modes": ["home", "gaming"],
        "detail_pool": ["在打Boss", "在刷成就", "在读档重来"],
    },
    "late_night_quiet": {
        # V35-03 §3: ``deep_night`` 此前在动作层零绑定——档案里的深夜行为（安静下来、
        # 翻旧照片、把东西归位、安静吃布丁）没有任何消费者。这条模板把模式本身变成
        # 一个可选活动：``requires_mode`` 让它在没有该模式的世界上干脆不存在，
        # 有该模式的世界里只在模式激活时才进候选（D16：此前它既没被播种、
        # 也没有任何门控，属于「选了等于没选」）。
        "activity": "home",
        "name": "安静地待着",
        "spaces": ["bedroom", "livingroom"],
        "min_minutes": 15,
        "typical_minutes": 40,
        "max_minutes": 90,
        "interruptibility": 0.3,
        "priority": 0.35,
        "tags": ["quiet", "night"],
        # 深夜不是需求驱动的动作：给很低的松弛，优先级排在需求动作之后
        "need_relief": {"entertainment": 0.15},
        "need_cost": {"sleepiness": 0.02},
        "modes": ["home", "deep_night"],
        "requires_mode": ["deep_night"],
        "detail_pool": ["翻着旧照片", "把桌上的东西归位", "安静地吃布丁", "盯着天花板发呆"],
    },
    "watch_animation": {
        "activity": "reading",
        "name": "看动画",
        "spaces": ["livingroom"],
        "required_objects": ["tv"],
        "min_minutes": 25,
        "typical_minutes": 60,
        "max_minutes": 180,
        "interruptibility": 0.6,
        "priority": 0.5,
        "tags": ["entertainment"],
        "need_relief": {"entertainment": 0.75},
        "need_cost": {"sleepiness": 0.03},
        "modes": ["home"],
        "detail_pool": ["在看新番", "在补旧番", "在看动画电影"],
    },
    "browse_social": {
        "activity": "online",
        "name": "刷群/论坛",
        "spaces": ["livingroom", "bedroom"],
        "required_objects": ["phone"],
        "min_minutes": 10,
        "typical_minutes": 30,
        "max_minutes": 90,
        "interruptibility": 0.8,
        "priority": 0.5,
        "tags": ["social"],
        "need_relief": {"social_need": 0.8, "entertainment": 0.2},
        "modes": ["home", "online_social"],
        "detail_pool": ["在群里吹水", "在刷论坛", "在回消息"],
        "social_space": "game_group",
    },
    "chat_group": {
        "activity": "online",
        "name": "在群里聊天",
        "spaces": ["livingroom", "bedroom"],
        "required_objects": ["phone"],
        "min_minutes": 5,
        "typical_minutes": 20,
        "max_minutes": 60,
        "interruptibility": 0.9,
        "priority": 0.45,
        "tags": ["social"],
        "need_relief": {"social_need": 0.6},
        "modes": ["home", "online_social"],
        "detail_pool": ["在接梗", "在发表情包", "在跟群友聊天"],
        "social_space": "game_group",
    },
    "browse_forum": {
        "activity": "online",
        "name": "刷论坛",
        "spaces": ["livingroom", "bedroom"],
        "required_objects": ["phone"],
        "min_minutes": 10,
        "typical_minutes": 25,
        "max_minutes": 60,
        "interruptibility": 0.85,
        "priority": 0.4,
        "tags": ["social"],
        "need_relief": {"social_need": 0.5, "entertainment": 0.25},
        "modes": ["home", "online_social"],
        "detail_pool": ["在刷论坛", "在回帖"],
        "social_space": "game_forum",
    },
    "eat_pudding": {
        "activity": "eating",
        "name": "吃{snack}",
        "spaces": ["kitchen"],
        "required_objects": ["fridge"],
        "min_minutes": 3,
        "typical_minutes": 8,
        "max_minutes": 15,
        "interruptibility": 0.95,
        "priority": 0.5,
        "tags": ["food", "favorite"],
        "need_relief": {"hunger": 0.5},
        "consumes": {"fridge": {"{snack}": 1}},
        "modes": ["home"],
        "detail_pool": ["在吃{snack}", "挖了一勺{snack}"],
        "requires_anchor": "snack",
    },
    "eat_cake": {
        "activity": "eating",
        "name": "吃{dessert}",
        "spaces": ["kitchen"],
        "required_objects": ["fridge"],
        "min_minutes": 5,
        "typical_minutes": 12,
        "max_minutes": 25,
        "interruptibility": 0.95,
        "priority": 0.5,
        "tags": ["food", "favorite"],
        "need_relief": {"hunger": 0.65},
        "consumes": {"fridge": {"{dessert}": 1}},
        "modes": ["home"],
        "detail_pool": ["在吃{dessert}"],
        "requires_anchor": "dessert",
    },
    "eat_fruit": {
        "activity": "eating",
        "name": "吃水果",
        "spaces": ["kitchen"],
        "required_objects": ["fridge"],
        "min_minutes": 5,
        "typical_minutes": 10,
        "max_minutes": 20,
        "interruptibility": 0.95,
        "priority": 0.4,
        "tags": ["food"],
        "need_relief": {"hunger": 0.45, "thirst": 0.2},
        "consumes": {"fridge": {"{fruit}": 1}},
        "modes": ["home"],
        "detail_pool": ["在吃{fruit}"],
        "requires_anchor": "fruit",
    },
    "drink_cola": {
        "activity": "eating",
        "name": "喝{drink}",
        "spaces": ["kitchen"],
        "required_objects": ["fridge"],
        "min_minutes": 2,
        "typical_minutes": 5,
        "max_minutes": 10,
        "interruptibility": 0.98,
        "priority": 0.5,
        "tags": ["drink", "favorite"],
        "need_relief": {"thirst": 0.75},
        "consumes": {"fridge": {"{drink}": 1}},
        "modes": ["home"],
        "detail_pool": ["在喝冰{drink}"],
        "requires_anchor": "drink",
    },
    "feed_cat": {
        "activity": "pet_care",
        "name": "给{pet}添粮",
        "spaces": ["kitchen"],
        "required_objects": ["cat_food_bowl"],
        "min_minutes": 2,
        "typical_minutes": 4,
        "max_minutes": 8,
        "interruptibility": 1.0,
        "priority": 0.6,
        "tags": ["pet", "care"],
        "need_relief": {"pet_care": 0.95},
        "consumes": {"cat_food_bowl": {"{pet_food}": -1}},
        "effects": {"pet:feed": 1.0},
        "modes": ["home"],
        "detail_pool": ["在给{pet}添粮"],
        "requires_pet": True,
        "requires_inventory": "cat_food_bowl",
    },
    "talk_to_cat": {
        "activity": "pet_care",
        "name": "跟{pet}说话",
        "spaces": ["livingroom", "bedroom"],
        "min_minutes": 1,
        "typical_minutes": 5,
        "max_minutes": 12,
        "interruptibility": 1.0,
        "priority": 0.3,
        "tags": ["pet"],
        "need_relief": {"pet_care": 0.35, "social_need": 0.1},
        "modes": ["home"],
        "detail_pool": ["在跟{pet}说话", "被{pet}蹭了"],
        "requires_pet": True,
    },
    "film_cat": {
        "activity": "pet_care",
        "name": "拍{pet}发群",
        "spaces": ["livingroom"],
        "required_objects": ["phone"],
        "min_minutes": 2,
        "typical_minutes": 5,
        "max_minutes": 10,
        "interruptibility": 1.0,
        "priority": 0.35,
        "tags": ["pet", "social"],
        "need_relief": {"social_need": 0.3, "pet_care": 0.1},
        "modes": ["home", "online_social"],
        "detail_pool": ["在拍{pet}", "发了一张宠物图"],
        "social_space": "cat_group",
        "requires_pet": True,
    },
    "take_out_trash": {
        "activity": "out",
        "name": "扔垃圾",
        "spaces": ["entrance", "neighborhood"],
        "required_objects": ["trash_bag"],
        "min_minutes": 5,
        "typical_minutes": 10,
        "max_minutes": 20,
        "interruptibility": 0.2,
        "priority": 0.55,
        "tags": ["chore", "outdoor"],
        "need_relief": {"household_maintenance": 0.95},
        "need_cost": {"sleepiness": 0.02},
        "effects": {"object:trash_bag.level": -1.0},
        # D22: an empty bag is not a reason to walk out with it. The requirement is
        # data, not a branch: "only while the container is above this level".
        "requires_object_level_above": {"trash_bag": 0.0},
        "modes": ["outdoor"],
        # V35-03 §1: 12 个空间里 10 个没有任何动作目标，`outside` 只连 apartment，
        # 所以“有连线、无动作”。扔垃圾必须真的走到楼外，否则轨迹里永远没有 `outside`。
        # 目的地写成“按世界择一”：基线世界没有 `outside`（只有 11 个空间），此时退到
        # `neighborhood`；绝不能让 resolver 的“缺失目的地→第一个商店”把扔垃圾送到便利店。
        "destination": ["outside", "neighborhood"],
        "detail_pool": ["去扔垃圾"],
    },
    "pick_up_package": {
        "activity": "out",
        "name": "取快递",
        "spaces": ["entrance", "neighborhood"],
        "required_objects": ["door"],
        "min_minutes": 5,
        "typical_minutes": 8,
        "max_minutes": 15,
        "interruptibility": 0.3,
        "priority": 0.5,
        "tags": ["chore", "outdoor"],
        "need_relief": {"household_maintenance": 0.2},
        "effects": {"object:package_box.present": 0.0},
        "modes": ["outdoor"],
        # 取快递在小区（快递柜），让 `neighborhood` 也可达而不是只在边上挂着。
        "destination": ["neighborhood", "outside"],
        "detail_pool": ["去取快递"],
    },
    "buy_cola": {
        "activity": "out",
        "name": "买{drink}",
        "spaces": ["convenience_store"],
        "min_minutes": 8,
        "typical_minutes": 15,
        "max_minutes": 30,
        "interruptibility": 0.2,
        "priority": 0.6,
        "tags": ["shopping", "outdoor"],
        "purchase": {"fridge": {"{drink}": 6}},
        "restock": {"inventory": "fridge", "slot": "{drink}", "min": 2, "target": 6},
        "effects": {"object:trash_bag.level": 0.05},
        "modes": ["outdoor"],
        "detail_pool": ["在便利店买{drink}"],
        "requires_anchor": "drink",
    },
    "buy_snacks": {
        "activity": "out",
        "name": "买零食",
        "spaces": ["convenience_store"],
        "min_minutes": 8,
        "typical_minutes": 15,
        "max_minutes": 30,
        "interruptibility": 0.2,
        "priority": 0.5,
        "tags": ["shopping", "outdoor"],
        "purchase": {"fridge": {"{snack}": 2}},
        "restock": {"inventory": "fridge", "slot": "{snack}", "min": 1, "target": 2},
        "modes": ["outdoor"],
        "detail_pool": ["在便利店补货"],
        "requires_anchor": "snack",
    },
    "buy_sweets": {
        "activity": "out",
        "name": "买甜食",
        "spaces": ["dessert_shop"],
        "min_minutes": 10,
        "typical_minutes": 20,
        "max_minutes": 35,
        "interruptibility": 0.2,
        "priority": 0.65,
        "tags": ["shopping", "outdoor", "favorite"],
        "purchase": {"fridge": {"{dessert}": 2}},
        "restock": {"inventory": "fridge", "slot": "{dessert}", "min": 1, "target": 3},
        "modes": ["outdoor"],
        "detail_pool": ["在甜品店挑蛋糕", "在甜品店买布丁"],
        "requires_anchor": "dessert",
    },
    "return_home": {
        "activity": "out",
        "name": "回家",
        "spaces": ["home"],
        "min_minutes": 10,
        "typical_minutes": 20,
        "max_minutes": 40,
        "interruptibility": 0.6,
        "priority": 0.4,
        "tags": ["chore"],
        "modes": ["outdoor"],
        "detail_pool": ["往家走", "回到家了"],
    },
    "go_shopping_cola": {
        "activity": "out",
        "name": "出门买{drink}",
        "spaces": ["*"],
        "min_minutes": 25,
        "typical_minutes": 40,
        "max_minutes": 70,
        "interruptibility": 0.25,
        "priority": 0.7,
        "tags": ["shopping", "outdoor", "favorite"],
        "need_relief": {"thirst": 0.8},
        "effects": {"inventory:fridge:{drink}": 6, "object:trash_bag.level": 0.05},
        "modes": ["outdoor"],
        "destination": "convenience_store",
        "requires_absent": {"fridge": ["{drink}"]},
        "detail_pool": ["去便利店抱了一批{drink}回来", "在便利店补{drink}"],
        "requires_anchor": "drink",
    },
    "go_shopping_sweets": {
        "activity": "out",
        "name": "出门买甜食",
        "spaces": ["*"],
        "min_minutes": 30,
        "typical_minutes": 50,
        "max_minutes": 90,
        "interruptibility": 0.2,
        "priority": 0.7,
        "tags": ["shopping", "outdoor", "favorite"],
        "need_relief": {"hunger": 0.4, "entertainment": 0.2},
        "effects": {"inventory:fridge:{snack}": 2, "inventory:fridge:{dessert}": 1},
        "modes": ["outdoor"],
        "destination": "dessert_shop",
        "requires_absent": {"fridge": ["{snack}", "{dessert}"]},
        "detail_pool": ["去甜品店挑了半天", "在甜品店买了草莓蛋糕和布丁"],
        "requires_anchor": "snack",
    },
    "sleep": {
        "activity": "sleeping",
        "name": "睡觉",
        "spaces": ["bedroom"],
        "required_objects": ["bed"],
        "min_minutes": 240,
        "typical_minutes": 540,
        "max_minutes": 720,
        "interruptibility": 0.05,
        "priority": 0.95,
        "tags": ["rest", "core"],
        "need_relief": {"sleepiness": 1.0, "energy": 1.0},
        "modes": ["home"],
        "detail_pool": ["在睡觉"],
    },
    "nap": {
        "activity": "napping",
        "name": "补觉",
        "spaces": ["bedroom", "livingroom"],
        "required_objects": ["bed"],
        "min_minutes": 40,
        "typical_minutes": 120,
        "max_minutes": 240,
        "interruptibility": 0.25,
        "priority": 0.6,
        "tags": ["rest"],
        "need_relief": {"sleepiness": 0.6, "energy": 0.5},
        "modes": ["home"],
        "detail_pool": ["在补觉"],
    },
    "shower": {
        "activity": "self_care",
        "name": "洗澡",
        "spaces": ["bathroom"],
        "min_minutes": 10,
        "typical_minutes": 20,
        "max_minutes": 40,
        "interruptibility": 0.1,
        "priority": 0.5,
        "tags": ["self-care"],
        "need_relief": {"hygiene": 0.95},
        "modes": ["home"],
        "detail_pool": ["在洗澡"],
    },
    "tidy_room": {
        "activity": "household",
        "name": "整理房间",
        "spaces": ["livingroom", "bedroom"],
        "min_minutes": 15,
        "typical_minutes": 40,
        "max_minutes": 90,
        "interruptibility": 0.5,
        "priority": 0.4,
        "tags": ["chore"],
        "need_relief": {"household_maintenance": 0.5},
        "effects": {"object:trash_bag.level": 0.15},
        "modes": ["home"],
        "detail_pool": ["在收拾屋子"],
    },
    "work_commission": {
        "activity": "working",
        "name": "做零工",
        "spaces": ["livingroom"],
        "required_objects": ["computer"],
        "min_minutes": 30,
        "typical_minutes": 75,
        "max_minutes": 180,
        "interruptibility": 0.5,
        "priority": 0.55,
        "tags": ["work"],
        "need_relief": {"work_need": 0.9},
        "need_cost": {"sleepiness": 0.04},
        "effects": {"commission:progress": 0.25},
        "modes": ["home"],
        "detail_pool": ["在做委托", "在写稿", "在画稿"],
    },
    "idle_on_sofa": {
        "activity": "idle",
        "name": "瘫在沙发上",
        "spaces": ["livingroom"],
        "required_objects": ["sofa"],
        "min_minutes": 10,
        "typical_minutes": 30,
        "max_minutes": 90,
        "interruptibility": 1.0,
        "priority": 0.2,
        "tags": ["idle"],
        "need_relief": {},
        "modes": ["home"],
        "detail_pool": ["瘫在沙发上玩手机", "窝着发呆"],
    },
    "change_to_homewear": {
        "activity": "idle",
        "name": "换睡衣",
        "spaces": ["bedroom", "entrance"],
        "required_objects": ["wardrobe"],
        "min_minutes": 2,
        "typical_minutes": 3,
        "max_minutes": 6,
        "interruptibility": 1.0,
        "priority": 0.7,
        "tags": ["ritual"],
        "need_relief": {},
        "modes": ["home"],
        "detail_pool": ["换上了睡衣"],
    },
    "change_to_outdoor": {
        "activity": "idle",
        "name": "换外出装",
        "spaces": ["bedroom", "entrance"],
        "required_objects": ["wardrobe"],
        "min_minutes": 3,
        "typical_minutes": 5,
        "max_minutes": 10,
        "interruptibility": 1.0,
        "priority": 0.7,
        "tags": ["ritual", "outdoor"],
        "need_relief": {},
        "modes": ["outdoor"],
        "detail_pool": ["打理好外表换上外出装"],
    },
    "think": {
        "activity": "idle",
        "name": "发呆/想事情",
        "spaces": ["*"],
        "min_minutes": 5,
        "typical_minutes": 15,
        "max_minutes": 45,
        "interruptibility": 1.0,
        "priority": 0.15,
        "tags": ["idle"],
        "need_relief": {},
        "modes": ["home"],
        "detail_pool": ["在发呆", "在想事情"],
    },
    "walk": {
        "activity": "out",
        "name": "在外面走",
        "spaces": ["neighborhood"],
        "min_minutes": 5,
        "typical_minutes": 15,
        "max_minutes": 40,
        "interruptibility": 0.6,
        "priority": 0.3,
        "tags": ["outdoor"],
        "need_relief": {"entertainment": 0.1},
        "modes": ["outdoor"],
        "detail_pool": ["在外面走"],
    },
    "idle": {
        "activity": "idle",
        "name": "闲着",
        "spaces": ["*"],
        "min_minutes": 5,
        "typical_minutes": 15,
        "max_minutes": 40,
        "interruptibility": 1.0,
        "priority": 0.1,
        "tags": ["idle"],
        "modes": ["home"],
        "detail_pool": ["闲着呢"],
    },
}


def resolve_action_template(
    template: dict[str, Any],
    *,
    template_id: str,
    anchors: dict[str, str],
    inventories: dict[str, dict[str, int]],
    pet_name: str,
    project_id: str,
    social_ids: set[str],
    space_ids: set[str] | None = None,
    shop_ids: list[str] | None = None,
    home_space: str = "",
) -> dict[str, Any] | None:
    """Template + seed → one concrete action payload (§20/§21).

    Returns None when the world cannot support the action (missing anchor
    item / required pet / missing inventory / no valid space) — the character
    simply does not own it, which the coverage report shows instead of hiding.
    """
    anchor_slot = template.get("requires_anchor", "")
    if anchor_slot and not anchors.get(anchor_slot):
        return None
    if template.get("requires_pet") and not pet_name:
        return None
    required_inventory = template.get("requires_inventory", "")
    if required_inventory and required_inventory not in inventories:
        return None
    # feeding needs a food item to require
    if "{pet_food}" in str(template.get("consumes", {})) and not any(
        "bowl" in key or "food" in key for key in inventories
    ):
        return None

    values: dict[str, str] = {
        "pet": pet_name or "宠物",
        "pet_food": next(
            (
                item
                for key, items in inventories.items()
                if ("bowl" in key or "food" in key)
                for item in items
            ),
            "粮",
        ),
        "drink": anchors.get("drink", ""),
        "snack": anchors.get("snack", ""),
        "dessert": anchors.get("dessert", ""),
        "fruit": anchors.get("fruit", ""),
        "project": project_id,
        # D29-01：``play_minecraft`` 的显示名模板是 ``玩{game}``，但过去没有 ``game``
        # 的来源，于是日志与证据里留下了字面量 ``玩{game}``。世界若种了 ``game`` 锚点就用它，
        # 否则用中性词——**占位符绝不允许漏到对外文本里**（见 _substitute 的收尾检查）。
        "game": str(anchors.get("game") or PLACEHOLDER_FALLBACKS["game"]),
    }
    payload: dict[str, Any] = {"id": template_id}
    for key, value in template.items():
        if key in ("requires_anchor", "requires_pet", "requires_inventory"):
            continue
        payload[key] = _substitute(value, values)
    # spaces / destination must exist in this world; else fall back sensibly
    if space_ids is not None:
        mapped = map_spaces(payload.get("spaces", []), space_ids, home_space=home_space)
        if mapped is None:
            return None
        payload["spaces"] = mapped
        destination = payload.get("destination", "")
        # V35-03 D15: keep the *authored chain* on the definition. ``destination``
        # below is only this bible's pick; the runtime re-resolves against the live
        # world, which can be smaller than the compiled one (restored snapshot).
        chain = (
            [str(item) for item in destination if str(item)]
            if isinstance(destination, (list, tuple))
            else ([str(destination)] if isinstance(destination, str) and destination else [])
        )
        if chain:
            payload["destination_alternatives"] = chain
        if isinstance(destination, (list, tuple)):
            # V35-03: a destination may name alternatives ("outside, else neighborhood")
            # so a world without the first one still walks somewhere sensible instead of
            # falling through to the shop fallback below.
            chosen = next((str(item) for item in destination if str(item) in space_ids), "")
            if chosen:
                payload["destination"] = chosen
            else:
                payload.pop("destination", None)
            destination = chosen
        if isinstance(destination, str) and destination:
            if destination in space_ids:
                pass
            else:
                # D14: never reroute to "the first shop" — that sent 扔垃圾 to the
                # convenience store, which is semantically wrong. A destination that
                # does not exist in this world is simply dropped.
                payload.pop("destination", None)
    # social_space must exist; else fall back to any seeded social space
    social_ref = str(payload.get("social_space", ""))
    if social_ref and social_ids:
        if social_ref not in social_ids:
            payload["social_space"] = sorted(social_ids)[0]
    elif social_ref and not social_ids:
        payload.pop("social_space", None)
    return payload


def _substitute(value: Any, values: dict[str, str]) -> Any:
    if isinstance(value, str):
        out = value
        for key, replacement in values.items():
            out = out.replace("{" + key + "}", replacement)
        if "{" in out:
            # D29-01：模板占位符必须被吃掉。残留 ``{xxx}`` 曾经以 ``玩{game}`` 的形式
            # 进了运行日志与证据件，看起来像产品坏了，读的人也找不到原因。
            # 已知占位符用约定的中性词；未知的退化成裸词，**绝不把花括号留在对外文本里**。
            out = _PLACEHOLDER_RE.sub(
                lambda match: PLACEHOLDER_FALLBACKS.get(match.group(1), match.group(1)), out
            )
        return out
    if isinstance(value, list):
        return [_substitute(item, values) for item in value]
    if isinstance(value, dict):
        return {_substitute(key, values): _substitute(item, values) for key, item in value.items()}
    return value


def map_spaces(
    template_spaces: list[str], space_ids: set[str], *, home_space: str = ""
) -> list[str] | None:
    """Map conventional template space ids onto this world's actual spaces.

    ``*`` passes through, and the conventional token ``home`` resolves to the
    seed's own home space (a template may say "she goes home" without knowing
    the character's room ids). A conventional id that exists is kept; missing
    ids are dropped, and if nothing remains the action is not ownable (None).

    The definition layer reuses this for capability ownership, so resolution
    and ownership never disagree about what "this world has that room" means.
    """
    if "*" in template_spaces:
        return ["*"]
    mapped = [
        home_space if space == "home" and home_space in space_ids else space
        for space in template_spaces
        if space in space_ids or (space == "home" and home_space in space_ids)
    ]
    return mapped or None


class UnknownActionModeError(ValueError):
    """An action template references a mode the character bible does not define."""


def template_mode_ids() -> frozenset[str]:
    """Every mode id the catalogue can run in, *derived* from the template data.

    Nothing is authored twice: the templates' own ``modes`` fields are the single
    source of truth, so this set can never disagree with the catalogue.
    """
    return frozenset(
        str(mode)
        for template in ACTION_TEMPLATES.values()
        for mode in (template.get("modes") or ())
    )


def template_required_mode_ids() -> frozenset[str]:
    """Modes a template declares as its **existence contract** (``requires_mode``).

    These are optional dependencies: a character bible without 深夜模式 simply
    owns no 深夜 action (V35-03 D16), so their absence is a reported ownership
    fact, not a rename. Expression-only mode references keep the loud check.
    """
    return frozenset(
        str(mode)
        for template in ACTION_TEMPLATES.values()
        for mode in (template.get("requires_mode") or ())
    )


def templates_requiring_mode(mode_id: str) -> list[str]:
    """Catalogue templates bound to one mode (``requires_mode`` declarations)."""
    return sorted(
        template_id
        for template_id, template in ACTION_TEMPLATES.items()
        if mode_id in {str(mode) for mode in (template.get("requires_mode") or ())}
    )


def validate_template_modes(bible_modes: Any) -> dict[str, list[str] | str]:
    """Bind the catalogue to the character bible, loudly where it matters.

    Two different kinds of "the bible does not define this mode":

    * **a conventional id it simply does not have** (``gaming``, ``online_social``,
      ``deep_night``…) — the world can never enter that mode, so the templates
      bound to it are *not owned*. Reported under ``unavailable`` and in the seed's
      coverage rows, never fatal: otherwise a character bible with only 宅家/外出
      could not be compiled at all (V35-03 — a user's own character is a first
      class case, not a fixture).
    * **an id no conventional vocabulary knows** — a typo or a removed/renamed
      id in the catalogue itself. That still raises: silently dropping the action
      it carries is exactly the failure this check exists for.
    """
    known = {str(getattr(mode, "id", mode)) for mode in bible_modes or ()}
    used = template_mode_ids()
    if not known:
        # A bible without a ``## Modes`` section has no mode identity to drift
        # from (fixture bibles, alternate characters): nothing to rename, so this
        # is not the failure the check exists to catch.
        return {"used": sorted(used), "unused": [], "skipped": "bible defines no modes"}
    unknown = sorted(used - known)
    conventional = set(CONVENTIONAL_MODES)
    fatal = sorted(set(unknown) - conventional)
    if fatal:
        raise UnknownActionModeError(
            "action templates reference modes no character bible can define: "
            + ", ".join(fatal)
            + " (bible defines: "
            + ", ".join(sorted(known))
            + ")"
        )
    return {
        "used": sorted(used),
        "unused": sorted(known - used),
        # modes this world does not have → the actions bound to them are unownable
        # on purpose (reported in coverage, never silently dropped)
        "unavailable": sorted(set(unknown) & conventional),
    }
