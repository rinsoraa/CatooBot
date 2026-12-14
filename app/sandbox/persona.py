"""Bible → Persona (v2.0): the character page reads the compiled bible.

The sandbox bible is the canonical source for *who she is*; this module maps
it onto the Persona the WebUI edits and the prompt builder consumes, so the
``/character`` page is never empty and the chat prompt always carries her
identity. Everything here is derived from the bible's own data — names,
habits, relationships — with no character-specific literals.
"""

from __future__ import annotations

from typing import Any

from app.sandbox.bible import CharacterBible
from app.sandbox.definition import CharacterDefinition

#: conventional rule ids whose *label text* the bible itself carries — the
#: rule text always wins; this map only adds prompt phrasing where the bible
#: label is too terse. Unknown ids fall through to their own text.
RULE_PROMPT_HINTS: dict[str, str] = {
    "romance_avoidance": "不聊恋爱处对象类话题（回避、装死、转移话题）",
    "lecture_resistance": "不接受说教（敷衍过去，然后我行我素）",
    "smalltalk_aversion": "无信息量的客套懒得回",
    "casual_income": "偶尔接线上零工，不是正式职业",
}

#: V35-02 §4: the examples block is *calibration*, so the disclaimer is mandatory —
#: without it the model treats sample lines as things that happened.
EXAMPLES_DISCLAIMER = "以下只是说话样例，只学语气，不是事实、不是世界状态、不得当作经历复述。"
EXAMPLES_PER_GROUP = 3
EXAMPLES_MAX_CHARS = 600


def build_persona_payload(
    bible: CharacterBible,
    definition: CharacterDefinition | None = None,
    *,
    active_modes: list[str] | None = None,
    core_friend_private: bool = False,
    mode_prompt_line: str = "",
) -> dict[str, Any]:
    """The ``character:`` shape Persona.model_validate understands.

    ``active_modes``/``core_friend_private``/``mode_prompt_line`` let the caller pass
    the *current* mode state so ``S7``/``S7b`` can be assembled per turn; without
    them the payload is static (WebUI character page, tests).
    """
    if definition is None:
        from app.sandbox.definition import CharacterDefinition as _CD

        definition = _CD.from_bible(bible)
    facts = bible.facts
    identity_def = definition.identity
    preferences = bible.preferences

    likes: list[str] = []
    banned: list[str] = []
    for key in ("食物饮料", "游戏", "猫", "甜品店"):
        for item in preferences.get(key, []):
            # V35-02: no ``[:30]`` truncation — a clipped copy next to the full
            # archive line is exactly the "残句副本" problem Life flagged on dislikes.
            head = item.split("。")[0].strip()
            if not head:
                continue
            if "禁止" in head or "不符" in head:
                banned.append("不提" + head.split("：", 1)[-1])
            elif head not in likes:
                likes.append(head)
    # bible-derived only: no hardcoded fallback list (an empty likes stays empty)
    likes = likes[:8]

    # dislikes: the bible's own Social Boundaries lead the list
    dislikes = [boundary.split("：", 1)[-1] for boundary in bible.boundaries[:4]]
    dislikes.extend(banned)

    # habits: the default mode's behaviors are her daily habits (bible text)
    habits: list[str] = []
    default_mode = next(
        (mode for mode in definition.modes if mode.is_default),
        definition.modes[0] if definition.modes else None,
    )
    if default_mode is not None:
        source_mode = next((m for m in bible.modes if m.id == default_mode.id), None)
        if source_mode is not None:
            habits.extend(behavior[:40] for behavior in source_mode.behavior[:5])
    interests = [line.split("：")[0][:20] for line in bible.preferences.get("游戏", [])]
    interests.extend(line.split("：")[0][:20] for line in bible.preferences.get("猫", []))

    # traits: the whole Values section leads (V35-02 G12: no [:5] cap — the archive
    # has 8 values and dropping the tail silently lost V6/V7), then the home style.
    traits = [trait for trait in definition.personality.traits]
    for mode in bible.modes:
        if mode.id == "home" and mode.style:
            traits.append(mode.style.split("；")[0][:20])

    behavior_rules: list[str] = []
    for rule in bible.rules:
        if not rule.canonical:
            continue
        text = rule.text
        hint = RULE_PROMPT_HINTS.get(rule.id)
        if hint:
            text = hint
        if text and text not in behavior_rules:
            behavior_rules.append(text)
    # keep the boundaries verbatim too (they are emphatic in the bible)
    for boundary in bible.boundaries[:4]:
        text = boundary.split("：", 1)[-1].strip()[:60]
        if text and text not in behavior_rules:
            behavior_rules.append(text)

    occupation = str(facts.get("生活状态", ""))
    occupation_short = ""
    if "不用工作" in occupation or "不用上学" in occupation:
        occupation_short = "不上学也不上班"
    if str(bible.livelihood.get("casual_income", "")).lower() in ("true", "yes", "是", "有"):
        occupation_short += "，偶尔接线上零工" if occupation_short else "偶尔接线上零工"

    identity = {
        "name": identity_def.name or str(facts.get("角色名", "")),
        "nickname": identity_def.nickname or str(facts.get("别名", "")).split("、")[0],
        "age": identity_def.age or str(facts.get("年龄", "")),
        "birthday": identity_def.birthday or str(facts.get("生日", "")),
        "gender": identity_def.gender or str(facts.get("性别", "")),
        "occupation": occupation_short,
        "location": (identity_def.household or str(facts.get("居住", "")))[:20],
        "background": (
            f"{facts.get('居住', '')}；{facts.get('生活状态', '')}；外貌：{facts.get('外貌', '')}"
        ).strip("；"),
    }

    # V35-02 fix round (Chief ruling b): ``S7`` carries the **active** modes only. A
    # static catalogue makes the situation stop mattering to the tone, and "the mode
    # really changes the wording" is the very thing this stage has to prove. Without
    # an explicit active set (WebUI page, boot-time sync) the full catalogue stays.
    mode_styles = {str(mode.id): f"{mode.name}：{mode.style}" for mode in bible.modes if mode.style}
    if active_modes:
        style_notes = " / ".join(
            mode_styles[mode_id] for mode_id in active_modes if mode_id in mode_styles
        )
    else:
        style_notes = " / ".join(mode_styles.values())

    # ---- G10: archive-only relationship notes ---------------------------------
    # Deliberately a separate block: ``character/context.py:265-266`` injects the
    # *runtime* relationship notes (from interaction facts). Same Chinese name,
    # different source — evidence must never mix them up.
    relationship_notes = _relationship_notes(bible)

    # ---- L5 S7b: speech examples (Life ruling §4: 接入, not a缺口) ------------
    examples_text, example_ids, examples_truncated = _examples_block(
        bible, active_modes=active_modes, core_friend_private=core_friend_private
    )

    # the relationship/pet lines come from the bible's own data
    context_lines: list[str] = []
    if bible.pet.name:
        pet_traits = "、".join(bible.pet.traits[:2]) or "有个性的"
        context_lines.append(f"{bible.pet.name}是她的{bible.pet.species}（{pet_traits}）。")
    for rel in bible.relationships:
        if rel.type == "core_friend":
            context_lines.append(f"{rel.name}是她的核心朋友。")
            break

    sections, provenance = _assemble_prompt_sections(
        identity=identity,
        height=str(facts.get("身高", "") or ""),
        game_name=str(facts.get("游戏名", "") or ""),
        traits=traits,
        likes=likes,
        dislikes=dislikes,
        habits=habits,
        interests=interests,
        livelihood=bible.livelihood,
        relationship_notes=relationship_notes,
        style_notes=style_notes,
        mode_line=mode_prompt_line,
        examples_text=examples_text,
        behavior_rules=behavior_rules,
        context_lines=context_lines,
        prose=bible.prose,
    )
    system_prompt = "\n\n".join(text for text in sections.values() if text)

    persona_name = identity["name"] or "角色"

    return {
        "name": f"{persona_name}（人物档案）",
        "identity": identity,
        "personality": {
            "traits": traits,
            "likes": likes,
            "dislikes": dislikes,
            "habits": habits,
            "interests": interests,
        },
        "speaking_style": {
            "language": "zh-CN",
            "tone": (definition.modes[0].tone if definition.modes else "") or "casual",
            "emoji": True,
            "kaomoji": False,
            "length_preference": (
                (definition.modes[0].length if definition.modes else "") or "short"
            ),
            "notes": style_notes[:200],
        },
        "behavior_rules": {"rules": behavior_rules},
        "system_prompt": system_prompt,
        #: V35-02 §1: per-segment text so the caller can feed
        #: ``prompt_trace.record_prompt_trace(sections=…)`` with Life's segment ids.
        "prompt_sections": sections,
        "prompt_provenance": provenance,
        "prompt_section_items": observed_section_items(
            bible, sections, definition=definition, example_ids=example_ids
        ),
        #: the mode ids whose own style line actually reached ``S7`` — the trace's
        #: ``modes_used`` is taken from here, so "M count == modes_used count" holds
        #: by construction instead of comparing two different sources.
        "prompt_section_modes": [
            str(mode.id) for mode in bible.modes if _seen(mode.name, sections.get("S7", ""))
        ],
        "prompt_mode_styles": mode_styles,
        "prompt_mode_items": {
            str(mode.id): f"M{index}" for index, mode in enumerate(bible.modes, start=1)
        },
        "examples_ids": list(example_ids),
        "examples_truncated": examples_truncated,
        "relationship_notes": list(relationship_notes),
    }


# --------------------------------------------------------------- assembly (V35-02)


def section_item_map() -> dict[str, list[str]]:
    """Segment → the Life ``item_id`` **range** that *may* feed it (V35-02 §5).

    Declaration only — never evidence. The fix round of V35-02 showed why: this
    fixed range put ``P1–P8``/``RL1–RL8`` into a trace whose request never
    contained them (``S9`` empty, no ``S6.relationship_notes`` segment), inflating
    the injected union to 54 and letting G8/G13 pass on items the model never saw.
    Anything that records what a turn *actually* injected must use
    :func:`observed_section_items` instead.

    Ids are ranges published by Life (F1–F11 facts, M1–M5 modes, B1–B4 boundaries,
    V1–V8 values, P1–P8 prose, E1–E6 examples, PR1–PR4 preferences, LV1–LV4
    livelihood, RL1–RL8 relations).
    """
    facts = [f"F{i}" for i in range(1, 12)]
    modes = [f"M{i}" for i in range(1, 6)]
    boundaries = [f"B{i}" for i in range(1, 5)]
    values = [f"V{i}" for i in range(1, 9)]
    prose = [f"P{i}" for i in range(1, 9)]
    examples = [f"E{i}" for i in range(1, 7)]
    preferences = [f"PR{i}" for i in range(1, 5)]
    livelihood = [f"LV{i}" for i in range(1, 5)]
    relation_notes = [f"RL{i}" for i in range(1, 9)]
    return {
        "S4": sorted({*facts, "F7"}),
        "S6": sorted({*values, *preferences, *livelihood, *relation_notes, "F3"}),
        "S7": sorted(modes),
        "S7b": sorted(examples),
        "S8": sorted({*boundaries, *values}),
        "S9": sorted(prose),
        "S6.relationship_notes": sorted(relation_notes),
    }


#: V35-02 **product-level** rules (``source=product``). They are *not* part of the
#: archive's 91 atoms and never enter that denominator — they exist because a real
#: QQ stranger does reach the model in production (the audience gate only runs in the
#: ``text_baseline`` profile), so the prompt needs an explicit first-contact boundary.
PRODUCT_RULES: dict[str, str] = {
    "product:stranger_first_contact": (
        "陌生轮：只回应对方说的内容；不主动提及自己的近况/生活细节（宠物、地点、作息、"
        "正在做的事）；不评论对方是不是新面孔、不用‘第一次’搭讪；不提问私人信息；"
        "回复不超过两句。不要评论对方是第一次/新面孔，也不要主动招呼或表示熟络"
    ),
    "product:tone_marker": (
        "即使对方只说一两个字，也要带出当前模式的语气标记（口头禅/情绪词），不许写成通用客服式应答"
    ),
}

#: which product rule marks a turn as the stranger variant (everything else is archive)
STRANGER_RULE_ID = "product:stranger_first_contact"


def product_rule_text(rule_id: str) -> str:
    return str(PRODUCT_RULES.get(str(rule_id), ""))


def _norm(text: Any) -> str:
    return " ".join(str(text or "").split())


#: V35-02 fix round: bump this whenever ``build_persona_payload`` changes the shape of
#: ``prompt_sections``/``prompt_section_items``. A persona synced by an older build
#: keeps its old (or empty) sections forever, because ``bible.version`` does not move
#: for a code change — the real gateway then silently loses ``S7b``/``S8``/
#: ``S6.relationship_notes`` while a freshly built prompt has them.
PERSONA_PROMPT_SCHEMA = 2

#: the bible's inventory groups, in Life's ``IN1…IN3`` order (mapping table §2)
INVENTORY_KEYS: tuple[str, ...] = ("fridge", "cat_food_bowl", "character")


def _seen(text: Any, body: str, *, head: int = 12) -> bool:
    """True when this atom's own opening words really appear in the segment."""
    probe = _norm(text)[:head]
    return bool(probe) and bool(body) and probe in body


def observed_section_items(
    bible: CharacterBible,
    sections: dict[str, str],
    *,
    definition: CharacterDefinition | None = None,
    example_ids: list[str] | None = None,
) -> dict[str, list[str]]:
    """Segment → the item ids **observed** in the text actually assembled (V35-02 ①).

    This is the evidence path: an id is returned only when that atom's own
    rendered text is present in the segment that was really built, so

    * a segment that was not built contributes nothing (``S9`` after the prose
      downgrade, ``S6.relationship_notes`` when the archive has no notes), and
    * the union can no longer be inflated by a declared range — ``section_item_map()``
      states what *may* feed a segment, this states what *did*.

    Keys are always a subset of ``sections``.
    """
    if definition is None:
        definition = CharacterDefinition.from_bible(bible)
    body = {name: _norm(text) for name, text in (sections or {}).items()}
    s4 = body.get("S4", "")
    s6 = body.get("S6", "")
    s7 = body.get("S7", "")
    s8 = body.get("S8", "")
    s9 = body.get("S9", "")
    s_rel = body.get("S6.relationship_notes", "")

    found: dict[str, list[str]] = {}

    def push(segment: str, item: str) -> None:
        if segment not in body:
            return
        bucket = found.setdefault(segment, [])
        if item not in bucket:
            bucket.append(item)

    # ---- S4/S6 facts (F) ------------------------------------------------------
    for index, (_key, value) in enumerate(bible.facts.items(), start=1):
        item = f"F{index}"
        if _seen(value, s4):
            push("S4", item)
        elif _seen(value, s6):
            push("S6", item)

    # ---- S6 values (V) — the whole "对X：态度" line, never the bare prefix ----
    for index, trait in enumerate(definition.personality.traits, start=1):
        if _seen(trait, s6):
            push("S6", f"V{index}")

    # ---- S6 preferences (PR) --------------------------------------------------
    for index, (_key, values) in enumerate(bible.preferences.items(), start=1):
        if index > 4:
            break
        if any(_seen(value, s6) for value in values if str(value).strip()):
            push("S6", f"PR{index}")

    # ---- S6 livelihood (LV) ---------------------------------------------------
    for index, (_key, value) in enumerate(bible.livelihood.items(), start=1):
        if index > 4:
            break
        if _seen(value, s6):
            push("S6", f"LV{index}")

    # ---- S6 / S6.relationship_notes relations (RL) ---------------------------
    for index, note in enumerate(_relationship_notes(bible), start=1):
        item = f"RL{index}"
        if _seen(note, s6):
            push("S6", item)
        if _seen(note, s_rel):
            push("S6.relationship_notes", item)

    # ---- S7 modes (M) — only the modes whose own line is in the section ------
    for index, mode in enumerate(bible.modes, start=1):
        if _seen(mode.name, s7):
            push("S7", f"M{index}")

    # ---- S8 boundaries (B) ----------------------------------------------------
    for index, boundary in enumerate(bible.boundaries[:4], start=1):
        if _seen(str(boundary).split("：", 1)[-1], s8):
            push("S8", f"B{index}")

    # ---- S9 prose (P) — only when the fallback actually ran ------------------
    if s9:
        lines = [line.strip() for line in str(bible.prose or "").splitlines() if line.strip()]
        for index, line in enumerate(lines, start=1):
            if _seen(line, s9):
                push("S9", f"P{index}")

    # ---- S7b examples (E) — already exact: these ids were selected ----------
    if body.get("S7b"):
        for item in example_ids or []:
            push("S7b", str(item))

    return {name: ids for name, ids in found.items() if ids}


def observed_world_items(bible: CharacterBible, text: str) -> list[str]:
    """``U1`` item ids **observed** in the ``state_line`` she is actually given.
    Clause-scoped on purpose (V35-03 §2, Life's ruling): a full-text substring match let
    one sentence hand out two ids for free — "这里有猫粮碗" named a *bowl* but matched the
    food item ``猫粮``, so both ``IN2`` and ``PT6`` scored from a container name. Each
    clause now feeds only its own kind of atom:

    * ``这里有A、B、C`` → ``OB*`` only,
    * ``X里有A×N、B×M`` → the ``IN*`` of X's inventory group, plus ``PT6`` only when the
      food item itself is in that stock,
    * the pet clause → ``PT4`` when one of her behaviours is named.

    An unmentioned fridge is still not "injected": this reports what the text says, no
    more.
    """
    body = _norm(text)
    if not body:
        return []
    found: list[str] = []

    clauses = [part.strip() for part in body.split("；") if part.strip()]
    object_names = {str(obj.name): index for index, obj in enumerate(bible.objects, start=1)}
    key_ids = {key: f"IN{index}" for index, key in enumerate(INVENTORY_KEYS, start=1)}
    # bible objects carry no ``inventory_key``; their *id* is the inventory key
    # (fridge / cat_food_bowl), so map both the Chinese name and the id onto it.
    inventory_key_of: dict[str, str] = {}
    for obj in bible.objects:
        inventory_key_of[str(obj.name)] = str(obj.id)
        inventory_key_of[str(obj.id)] = str(obj.id)

    for clause in clauses:
        if clause.startswith("这里有"):
            rest = clause[len("这里有") :]
            for name, index in object_names.items():
                if name and name in rest:
                    found.append(f"OB{index}")
            continue
        if "里有" in clause:
            container, _, stock = clause.partition("里有")
            key = inventory_key_of.get(container.strip(), "")
            if key and key in key_ids:
                taken = [
                    item for item in dict((bible.inventories or {}).get(key) or {}) if item in stock
                ]
                if taken:
                    found.append(key_ids[key])
                if bible.pet.food_item and bible.pet.food_item in stock:
                    found.append("PT6")
            continue
        # Match the character bible's own behavior words, like the world line.
        if (
            bible.pet.name
            and bible.pet.name in clause
            and any(str(action) in clause for action in (bible.pet.actions or ()))
        ):
            found.append("PT4")

    return list(dict.fromkeys(found))


def observed_world_item_sources(bible: CharacterBible, text: str) -> dict[str, str]:
    """``item_id → the clause of ``state_line`` that produced it`` (V35-03 evidence).

    Life's rule: every id in a union table has to name its source clause, so a hit can
    never be a bare coincidence of the whole paragraph. Same matching as
    :func:`observed_world_items`, returning the clause instead of dropping it.
    """
    sources: dict[str, str] = {}
    body = _norm(text)
    if not body:
        return sources
    object_names = {str(obj.name): index for index, obj in enumerate(bible.objects, start=1)}
    key_ids = {key: f"IN{index}" for index, key in enumerate(INVENTORY_KEYS, start=1)}
    inventory_key_of: dict[str, str] = {}
    for obj in bible.objects:
        inventory_key_of[str(obj.name)] = str(obj.id)
        inventory_key_of[str(obj.id)] = str(obj.id)
    for clause in [part.strip() for part in body.split("；") if part.strip()]:
        if clause.startswith("这里有"):
            rest = clause[len("这里有") :]
            for name, index in object_names.items():
                if name and name in rest:
                    sources.setdefault(f"OB{index}", clause)
            continue
        if "里有" in clause:
            container, _, stock = clause.partition("里有")
            key = inventory_key_of.get(container.strip(), "")
            if key and key in key_ids:
                taken = [
                    item for item in dict((bible.inventories or {}).get(key) or {}) if item in stock
                ]
                if taken:
                    sources.setdefault(key_ids[key], clause)
                if bible.pet.food_item and bible.pet.food_item in stock:
                    sources.setdefault("PT6", clause)
            continue
        if (
            bible.pet.name
            and bible.pet.name in clause
            and any(str(action) in clause for action in (bible.pet.actions or ()))
        ):
            sources.setdefault("PT4", clause)
    return sources


def _relationship_notes(bible: CharacterBible) -> list[str]:
    """The bible's *static* relationship notes (G10).

    Deliberately separate from ``character/context.py:265-266``, which injects the
    *runtime* notes built from interaction facts. Same Chinese wording, different
    source — the evidence layer must be able to tell them apart.
    """
    lines: list[str] = []
    for rel in bible.relationships:
        for note in getattr(rel, "notes", []) or []:
            text = str(note).strip()
            if text:
                lines.append(f"{rel.name}：{text}")
    return lines


def examples_block(
    bible: CharacterBible,
    *,
    active_modes: list[str] | None = None,
    core_friend_private: bool = False,
) -> tuple[str, list[str], bool]:
    """Public wrapper for ``S7b`` selection (mode → example group, Life §4).

    The runtime rebuild needs exactly the same selection as the compiler, so both
    call this one function — otherwise the live ``S7b`` stays whatever the *boot*
    compile produced, and "samples follow the active mode" is only true on paper.
    """
    return _examples_block(
        bible, active_modes=active_modes, core_friend_private=core_friend_private
    )


def _examples_block(
    bible: CharacterBible,
    *,
    active_modes: list[str] | None = None,
    core_friend_private: bool = False,
) -> tuple[str, list[str], bool]:
    """``S7b``: speech examples, selected by the active modes (Life §4).

    Returns ``(text, ids, truncated)``. Texts are *samples of tone*, never facts:
    the disclaimer leads the block, per-group and total budgets are enforced, and
    ids are stable ``E:<group>#<n>`` so the trace can match Life's ``item_id``.
    """
    groups = bible.speech_examples or {}
    if not groups:
        return "", [], False
    wanted: list[str] = []
    for mode_id in list(active_modes or [])[:2]:
        name = next((mode.name for mode in bible.modes if mode.id == mode_id), "")
        for key in groups:
            if ((name and name in key) or mode_id in key) and key not in wanted:
                wanted.append(key)
    if core_friend_private:
        friend_names = tuple(
            rel.name for rel in bible.relationships if rel.type == "core_friend" and rel.name
        )
        for key in groups:
            if ("互动" in key or any(name in key for name in friend_names)) and key not in wanted:
                wanted.append(key)
    if not wanted:
        wanted = list(groups)[:1]

    lines: list[str] = []
    ids: list[str] = []
    chars = 0
    truncated = False
    for key in wanted:
        for index, sample in enumerate(groups.get(key) or [], start=1):
            if index > EXAMPLES_PER_GROUP:
                truncated = True
                break
            text = f"{key}：{sample}"
            if chars + len(text) > EXAMPLES_MAX_CHARS:
                truncated = True
                break
            lines.append(text)
            ids.append(f"E:{key}#{index}")
            chars += len(text)
    if not lines:
        return "", [], truncated
    body = "\n".join(lines)
    return f"{EXAMPLES_DISCLAIMER}\n{body}", ids, truncated


def _assemble_prompt_sections(
    *,
    identity: dict[str, str],
    height: str,
    game_name: str,
    traits: list[str],
    likes: list[str],
    dislikes: list[str],
    habits: list[str],
    interests: list[str],
    livelihood: dict[str, Any],
    relationship_notes: list[str],
    style_notes: str,
    mode_line: str,
    examples_text: str,
    behavior_rules: list[str],
    context_lines: list[str],
    prose: str,
) -> tuple[dict[str, str], dict[str, str]]:
    """L0–L6 segment assembly (Life §1) with prose demoted to a fallback (§2)."""
    identity_lines = [
        f"{label}：{value}"
        for label, value in (
            ("名字", identity.get("name", "")),
            ("昵称", identity.get("nickname", "")),
            ("年龄", identity.get("age", "")),
            ("生日", identity.get("birthday", "")),
            ("性别", identity.get("gender", "")),
            ("职业", identity.get("occupation", "")),
            ("所在地", identity.get("location", "")),
            ("身高", height),
        )
        if str(value or "").strip()
    ]
    background = str(identity.get("background", "") or "").strip()
    if background:
        identity_lines.append(f"背景：{background}")

    personality_parts: list[str] = []
    for label, values in (
        ("特质", traits),
        ("喜欢", likes),
        ("不喜欢", dislikes),
        ("习惯", habits),
        ("兴趣", interests),
    ):
        cleaned = [str(item).strip() for item in values or [] if str(item).strip()]
        if cleaned:
            personality_parts.append(f"{label}：" + "；".join(cleaned))
    if game_name:
        personality_parts.append(f"常玩游戏：{game_name}")
    usage = str(
        livelihood.get("收入用途")
        or livelihood.get("casual_income_usage")
        or livelihood.get("income_usage")
        or ""
    )
    if usage.strip():
        personality_parts.append(f"收入用途：{usage.strip()}")
    note = str(livelihood.get("说明") or "").strip()
    if note:
        personality_parts.append(f"零工说明：{note}")
    if relationship_notes:
        # Static archive notes — labeled so they can never be read as the runtime ones.
        personality_parts.append("档案静态关系备注：" + "；".join(relationship_notes))
    if context_lines:
        personality_parts.append("".join(context_lines))

    style_parts = [text for text in (style_notes, mode_line) if text]

    sections = {
        "S4": "\n".join(identity_lines),
        "S6": "\n".join(personality_parts),
        "S7": "\n".join(style_parts),
        "S7b": examples_text,
        "S8": "\n".join(f"- {rule}" for rule in behavior_rules if str(rule).strip()),
        "S9": "",
    }
    provenance = {name: "structured" for name in ("S4", "S6", "S7", "S7b", "S8")}
    # §2: prose is a *fallback*, used only when the structured blocks are empty.
    if not (sections["S4"] or sections["S6"] or sections["S7"]):
        sections["S9"] = str(prose or "").strip()
        provenance["S9"] = "prose"
        provenance["covered_by"] = "S4,S6,S7"
    else:
        provenance["S9"] = "covered_by:S4,S6,S7"
    return {name: text for name, text in sections.items() if text}, provenance
