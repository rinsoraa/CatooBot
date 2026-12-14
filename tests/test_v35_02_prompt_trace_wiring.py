"""V35-02 fix round ①–③: the prompt trace is evidence, never a declaration.

Three defects were found by the independent audit on the same trace:

* ``section_items`` came from ``persona.section_item_map()`` — a fixed range — so a
  request whose ``S9`` was empty still reported ``P1–P8``/``RL1–RL8`` and the
  injected union was inflated to 54 items the model never saw;
* ``_emit_trace`` did not pass ``prompt`` to ``_record_trace``, so the live trace
  had five segments and no ``U1`` — the largest block of the request was invisible;
* the repair retry was assembled with ``model_copy`` and never traced, giving two
  provider calls against one trace line (a real request with no ``request_sha256``).

These tests pin the three repairs: observation ⊆ built segments, ``U1`` present on
the live path, and one trace per provider call including the repair turn.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.sandbox.bible import BibleCompiler
from app.sandbox.definition import CharacterDefinition
from app.sandbox.persona import build_persona_payload
from tests.test_sandbox_conversation import make_engine, make_sandbox, proposal, turn
from tests.test_sandbox_memory_foundation import Clock, make_db

BIBLE = Path(__file__).resolve().parent / "fixtures" / "public_character_bible.md"


def _payload() -> tuple[Any, Any, dict[str, Any]]:
    bible = BibleCompiler(BIBLE).compile()
    definition = CharacterDefinition.from_bible(bible)
    payload = build_persona_payload(bible, definition, active_modes=["home"])
    return bible, definition, payload


# ------------------------------------------------- ① observation, not declaration


def test_observed_items_are_a_subset_of_the_assembled_segments() -> None:
    _bible, _definition, payload = _payload()
    sections = payload["prompt_sections"]
    observed = payload["prompt_section_items"]
    assert observed, "the compiled persona must carry an observed segment→item map"
    assert set(observed) <= set(sections), (
        "a segment that was not built must not claim item ids: "
        f"{sorted(set(observed) - set(sections))}"
    )


def test_demoted_prose_contributes_no_p_items() -> None:
    _bible, _definition, payload = _payload()
    if "S9" in payload["prompt_sections"]:
        pytest.skip("this archive still needs the prose fallback")
    flat = {item for ids in payload["prompt_section_items"].values() for item in ids}
    prose = sorted(item for item in flat if item.startswith("P") and not item.startswith("PR"))
    assert prose == [], f"prose was downgraded but still declared as injected: {prose}"


def test_observed_ids_stay_inside_the_declared_ranges() -> None:
    from app.sandbox.persona import section_item_map

    declared = {item for ids in section_item_map().values() for item in ids}
    _bible, _definition, payload = _payload()
    flat = {item for ids in payload["prompt_section_items"].values() for item in ids}
    unknown = sorted(item for item in flat if item not in declared and not item.startswith("E:"))
    assert unknown == [], f"observed ids outside the archive's atom set: {unknown}"


def test_relationship_notes_segment_carries_its_own_items() -> None:
    """G10: the archive-notes segment is split out by ``character/context.py``.

    It must still report its own item ids, or Life sees a 454-char segment with no
    atoms behind it and the static/runtime two-source rule cannot be verified.
    """
    from app.character.context import CharacterContextBuilder
    from app.character.persona import Persona
    from app.character.shared_context import assemble_shared_context
    from app.continuity.scope import ContinuityScope

    _bible, _definition, payload = _payload()
    persona = Persona.model_validate(payload)
    scope = ContinuityScope(session_id="s", user_id="2001", group_id=None)
    segments = CharacterContextBuilder().qq_reference_sections(persona, [], None, scope)
    shared = assemble_shared_context(persona=persona, segments=segments, scope=scope)

    assert set(shared.section_items) <= set(shared.sections)
    notes = shared.section_items.get("S6.relationship_notes", ())
    assert notes, "the static relationship-notes segment must carry its RL ids"
    assert all(str(item).startswith("RL") for item in notes)
    assert set(notes) <= set(shared.item_ids)


def test_prose_is_recorded_as_covered_not_injected() -> None:
    """Chief ① : ``S9`` absent ⇒ ``P1–P8`` must not be in the injected union.

    They still have to be *visible* (Life's G13 needs ``covered_by``), just not as
    injected items — hence the separate ``covered_by_items`` field.
    """
    from app.character.context import CharacterContextBuilder
    from app.character.persona import Persona
    from app.character.shared_context import assemble_shared_context
    from app.continuity.scope import ContinuityScope

    _bible, _definition, payload = _payload()
    persona = Persona.model_validate(payload)
    scope = ContinuityScope(session_id="s", user_id="2001", group_id=None)
    segments = CharacterContextBuilder().qq_reference_sections(persona, [], None, scope)
    shared = assemble_shared_context(persona=persona, segments=segments, scope=scope)

    if "S9" in shared.sections:
        pytest.skip("this archive still needs the prose fallback")
    assert set(shared.covered_by_items) == {f"P{i}" for i in range(1, 9)}
    assert all(item not in shared.item_ids for item in shared.covered_by_items)


def test_segment_ids_are_unique() -> None:
    """Two sources must never share one segment id — the trace would merge them."""
    from app.character.context import CharacterContextBuilder
    from app.character.persona import Persona
    from app.continuity.scope import ContinuityScope

    _bible, _definition, payload = _payload()
    persona = Persona.model_validate(payload)
    scope = ContinuityScope(session_id="s", user_id="2001", group_id=None)
    segments = CharacterContextBuilder().qq_reference_sections(persona, [], None, scope)
    names = [name for name, _text in segments]
    assert len(names) == len(set(names)), names


def test_s7_carries_only_the_active_modes() -> None:
    """Chief ruling (b): ``S7`` = this turn's active modes, so its M count equals
    ``modes_used``; the runtime set and the prompt set are the same thing here."""
    from app.character.context import CharacterContextBuilder
    from app.character.persona import Persona
    from app.character.shared_context import assemble_shared_context
    from app.continuity.scope import ContinuityScope

    _bible, _definition, payload = _payload()
    persona = Persona.model_validate(payload)
    scope = ContinuityScope(session_id="s", user_id="2001", group_id=None)
    segments = CharacterContextBuilder().qq_reference_sections(persona, [], None, scope)
    shared = assemble_shared_context(
        persona=persona,
        segments=segments,
        scope=scope,
        active_modes=["home"],
        mode_prompt_line="当前表达序：日常 > 户外",
    )

    modes = shared.section_items.get("S7", ())
    expected = (payload["prompt_mode_items"]["home"],)
    assert modes == expected, modes
    assert len(shared.modes) == len(modes) == 1
    assert "当前表达序" in shared.sections["S7"], "the expression policy must be visible"


def test_u1_world_items_are_observed_not_declared() -> None:
    """G8/V35-03: an OB/IN/PT atom counts only inside its own clause of ``state_line``.

    A full-text match let one sentence hand out two ids: "这里有猫粮碗" named a bowl but
    matched the food item 猫粮, scoring both ``IN2`` and ``PT6`` from a container name.
    """
    from app.sandbox.persona import observed_world_items

    bible, _definition, _built = _payload()
    assert observed_world_items(bible, "现在她在客厅；正在闲着") == []
    # a container name alone is an object, never an item or the food atom
    assert observed_world_items(bible, "现在她在厨房；这里有猫粮碗") == ["OB9"]
    assert observed_world_items(bible, "现在她在厨房；这里有冰箱、猫粮碗、水碗") == [
        "OB1",
        "OB9",
        "OB10",
    ]
    assert observed_world_items(bible, "现在她在厨房；冰箱里有可乐×10、布丁×3") == ["IN1"]
    # the food atom only counts when the food itself is in the stock clause
    assert observed_world_items(bible, "现在她在厨房；猫粮碗里有猫粮×2") == ["IN2", "PT6"]
    # PT4 在 V35-04 换了**生成源**、没有放宽匹配器：宠物短语改用档案自己的
    # `行为` 词（趴腿上/踩键盘/吃粮…），读者只认这些词。旧的模板标签
    # （「在蹭主人要吃的」）档案从未写过 → 不得计分，这正是反向断言。
    assert observed_world_items(bible, "现在她在客厅；小喵蹭她撒娇") == ["PT4"]
    assert observed_world_items(bible, "现在她在客厅；小喵在蹭主人要吃的") == []


def test_a_persona_stored_before_the_segmented_prompt_is_rebuilt() -> None:
    """The live defect: a stale persona gives the gateway 10 segments and ``items=0``.

    ``S7b`` (speech examples), ``S8`` (rules) and ``S6.relationship_notes`` are the
    three segments whose absence proved the sampled prompt was not the production one.
    """
    from types import SimpleNamespace

    from app.character.persona import Persona
    from app.character.shared_context import QQContextService

    bible, _definition, _built = _payload()
    stale = Persona()
    assert stale.prompt_sections == {}, "the fixture must start without sections"
    service = QQContextService(SimpleNamespace(sandbox=SimpleNamespace(bible=bible)))
    repaired = service._repair_persona(stale)

    assert {"S7b", "S8"} <= set(repaired.prompt_sections), sorted(repaired.prompt_sections)
    assert repaired.relationship_notes, "the archive relationship notes must come back"
    items = sum(len(ids) for ids in repaired.prompt_section_items.values())
    assert items > 0, "a rebuilt persona must carry its observed segment→item map"


async def test_live_s7b_follows_the_active_modes() -> None:
    """§5b defect: ``S7b`` used to stay at the *boot* selection, so the live samples
    block never followed the active mode (same mode, different hash live vs offline).
    """
    from types import SimpleNamespace

    from app.character.context import CharacterContextBuilder
    from app.character.persona import Persona
    from app.character.shared_context import QQContextService
    from app.continuity.scope import ContinuityScope
    from app.sandbox.persona import build_persona_payload, examples_block

    bible, definition, _built = _payload()
    bible = bible.model_copy(
        update={"speech_examples": {**bible.speech_examples, "游戏模式": ["等我把这局打完。"]}}
    )
    boot = Persona.model_validate(build_persona_payload(bible, definition))  # no mode set

    class _Modes:
        def ids(self) -> list[str]:
            return ["home", "gaming"]

        def prompt_line(self, *, core_friend_private: bool = False) -> str:
            return "你现在的表达序：日常 > 游戏"

    class _Conversations:
        async def get_context(self, session_id: str) -> list:
            return []

    bot = SimpleNamespace(
        personas=SimpleNamespace(persona=boot),
        ai=SimpleNamespace(conversations=_Conversations()),
        memory=None,
        continuity=None,
        character=SimpleNamespace(builder=CharacterContextBuilder()),
        sandbox=SimpleNamespace(bible=bible, modes=_Modes()),
        core_friend_ids={"2001"},  # not a stranger: S7b is only sent to known people
    )
    scope = ContinuityScope(session_id="private:2001", user_id="2001")
    shared = await QQContextService(bot).snapshot(scope, "在吗")

    expected, expected_ids, _truncated = examples_block(bible, active_modes=["home", "gaming"])
    assert shared.sections["S7b"] == expected
    assert list(shared.example_ids) == expected_ids
    assert shared.sections["S7b"] != boot.prompt_sections.get("S7b", ""), (
        "the boot-time block must not survive into a two-mode turn"
    )


# ---------------------------------------------------- V35-02 product S8 rules


STRANGER_RULE = (
    "陌生轮：只回应对方说的内容；不主动提及自己的近况/生活细节（宠物、地点、作息、"
    "正在做的事）；不评论对方是不是新面孔、不用‘第一次’搭讪；不提问私人信息；"
    "回复不超过两句"
)


def _product_bot(bible, persona, *, core=(), relationship=None, modes=None):
    from types import SimpleNamespace

    from app.character.context import CharacterContextBuilder

    class _Modes:
        def ids(self) -> list[str]:
            return list(modes or ["home"])

        def prompt_line(self, *, core_friend_private: bool = False) -> str:
            return "你现在的表达序：日常"

    class _Conversations:
        async def get_context(self, session_id: str) -> list:
            return []

    class _Sandbox:
        def __init__(self) -> None:
            self.bible = bible
            self.modes = _Modes()

        async def relationship_for(self, actor_id: str):
            return relationship

    return SimpleNamespace(
        personas=SimpleNamespace(persona=persona),
        ai=SimpleNamespace(conversations=_Conversations()),
        memory=None,
        continuity=None,
        character=SimpleNamespace(builder=CharacterContextBuilder()),
        sandbox=_Sandbox(),
        core_friend_ids=set(core),
    )


async def _s8_for(bot) -> dict:
    from app.character.shared_context import QQContextService
    from app.continuity.scope import ContinuityScope

    scope = ContinuityScope(session_id="private:2001", user_id="2001")
    shared = await QQContextService(bot).snapshot(scope, "在吗")
    return {
        "s8": shared.sections.get("S8", ""),
        "items": list(shared.item_ids),
        "section_items": {name: len(ids) for name, ids in shared.section_items.items()},
        "product_rule_ids": list(shared.product_rule_ids),
        "mode_ceiling": shared.mode_ceiling,
        "shared": shared,
    }


async def test_stranger_turn_adds_the_product_rule_verbatim() -> None:
    from app.character.persona import Persona
    from app.sandbox.persona import build_persona_payload

    bible, definition, _built = _payload()
    persona = Persona.model_validate(build_persona_payload(bible, definition))
    data = await _s8_for(_product_bot(bible, persona))
    assert STRANGER_RULE in data["s8"], "the product rule must appear verbatim"
    assert data["product_rule_ids"] == ["product:stranger_first_contact"]
    assert data["mode_ceiling"] == "acknowledge", "a stranger turn is capped by the mechanism"


async def test_core_friend_turn_never_carries_the_stranger_rule() -> None:
    from app.character.persona import Persona
    from app.sandbox.persona import build_persona_payload

    bible, definition, _built = _payload()
    persona = Persona.model_validate(build_persona_payload(bible, definition))
    data = await _s8_for(_product_bot(bible, persona, core=("2001",)))
    assert STRANGER_RULE not in data["s8"]
    assert data["product_rule_ids"] == ["product:tone_marker"]
    assert data["mode_ceiling"] == "", "a core friend keeps the normal ceiling"


async def test_known_person_with_history_is_not_a_stranger() -> None:
    from types import SimpleNamespace

    from app.character.persona import Persona
    from app.sandbox.persona import build_persona_payload

    bible, definition, _built = _payload()
    persona = Persona.model_validate(build_persona_payload(bible, definition))
    known = SimpleNamespace(interaction_count=7, stage="familiar", metadata={})
    data = await _s8_for(_product_bot(bible, persona, relationship=known))
    assert data["product_rule_ids"] == ["product:tone_marker"]


async def test_product_rule_never_enters_the_item_denominator() -> None:
    from app.character.persona import Persona
    from app.sandbox.persona import build_persona_payload

    bible, definition, _payload_data = _payload()
    persona = Persona.model_validate(build_persona_payload(bible, definition))
    archive = await _s8_for(_product_bot(bible, persona, core=("2001",)))
    stranger = await _s8_for(_product_bot(bible, persona))
    # the rule itself adds no item id: the stranger set is a *subset* of the archive set
    assert set(stranger["items"]) <= set(archive["items"])
    assert stranger["section_items"]["S8"] == 4  # the four archive rules only
    assert all(not str(item).startswith("product") for item in stranger["items"])


async def test_stranger_turn_ships_minimal_context() -> None:
    """§5b: forbid the private details *and* stop sending them."""
    from app.character.persona import Persona
    from app.sandbox.persona import build_persona_payload

    bible, definition, _built = _payload()
    persona = Persona.model_validate(build_persona_payload(bible, definition))
    data = await _s8_for(_product_bot(bible, persona))
    sections = data["shared"].sections
    assert "S7" not in sections and "S7b" not in sections
    assert "S6.relationship_notes" not in sections
    s4 = sections.get("S4", "")
    assert s4 and all(
        line.startswith(("名字：", "昵称：")) for line in s4.splitlines() if line.strip()
    )
    s6 = sections.get("S6", "")
    assert all(line.startswith("特质：") for line in s6.splitlines() if line.strip()), s6
    pet = bible.pet.name
    assert pet and pet not in sections.get("S6", "") + sections.get("S4", "")


async def test_live_trace_marks_the_s8_variant() -> None:
    import tempfile

    import app.sandbox.prompt_trace as prompt_trace
    from app.character.persona import Persona
    from app.sandbox.conversation import ConversationRuntime, ConversationTurn
    from app.sandbox.persona import build_persona_payload
    from tests.test_sandbox_conversation import make_engine, make_sandbox
    from tests.test_sandbox_memory_foundation import Clock, make_db

    bible, definition, _built = _payload()
    persona = Persona.model_validate(build_persona_payload(bible, definition))
    shared = (await _s8_for(_product_bot(bible, persona)))["shared"]

    seen: list = []
    original = prompt_trace.record_prompt_trace

    def _spy(*args, **kwargs):  # type: ignore[no-untyped-def]
        record = original(*args, **kwargs)
        seen.append(record)
        return record

    prompt_trace.record_prompt_trace = _spy  # type: ignore[assignment]
    db = await make_db(Path(tempfile.mkdtemp(prefix="v35-variant-")))
    engine, _p = make_engine([proposal(text="在的。")])
    runtime = await make_sandbox(db=db, clock=Clock(), engine=engine)
    try:
        turn = ConversationTurn(turn_id="t1", character_id=runtime.character_id)
        context = await runtime.cognitive_context(query="在吗", relationship_target="2001")
        record = ConversationRuntime(runtime, clock=Clock()).assemble_prompt_trace(
            turn=turn, context=context, shared_context=shared, purpose="P-08"
        )
    finally:
        await runtime.shutdown()
        await db.close()
        prompt_trace.record_prompt_trace = original  # type: ignore[assignment]

    assert record["s8_variant"] == "product:stranger", record.get("s8_variant")
    assert record["product_rules"] and record["product_rules"][0]["source"] == "product"


async def test_a_capped_turn_clamps_the_mode_instead_of_going_silent(tmp_path: Any) -> None:
    """V35-02: the stranger cap must lower the register, never delete the reply.

    The rejected version turned ``mode='reply'`` above the ceiling into a
    ``mode_not_allowed`` rejection, so the whole turn ended silent — including for the
    configured baseline audience, which broke the gate's "audience always gets a reply".
    """
    db = await make_db(tmp_path)
    engine, _provider = make_engine([proposal(text="嗯，你好。")])
    runtime = await make_sandbox(db=db, clock=Clock(), engine=engine)
    try:
        response = await turn(runtime, message="在吗", actor_id="9901", mode_ceiling="acknowledge")
    finally:
        await runtime.shutdown()
        await db.close()

    assert response.mode == "acknowledge", response
    assert response.text.strip(), "a capped turn must still say something"


# ------------------------------------------------- ②③ one request, one trace line


def _capture_traces(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    import app.sandbox.prompt_trace as prompt_trace

    seen: list[dict[str, Any]] = []
    original = prompt_trace.record_prompt_trace

    def spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        record = original(*args, **kwargs)
        seen.append(record)
        return record

    monkeypatch.setattr(prompt_trace, "record_prompt_trace", spy)
    return seen


FENCED = "```json\n" + proposal(text="在的。") + "\n```"


async def test_repair_turn_leaves_its_own_trace_and_the_live_one_carries_u1(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capture_traces(monkeypatch)
    db = await make_db(tmp_path)
    clock = Clock()
    engine, _provider = make_engine([FENCED, proposal(text="在的。")])
    runtime = await make_sandbox(db=db, clock=clock, engine=engine)
    try:
        await turn(runtime, message="在吗", actor_id="9901")
        calls = runtime.conversation.llm_calls
    finally:
        await runtime.shutdown()
        await db.close()

    purposes = [str(record.get("purpose", "")) for record in seen]
    assert purposes == ["conversation_response", "conversation_response_repair"], purposes
    assert calls == len(seen) == 2, f"provider calls {calls} vs trace lines {len(seen)}"

    for record in seen:
        names = [str(section.get("name", "")) for section in record["sections"]]
        assert "U1" in names, f"live trace is missing the prompt itself: {names}"
        u1 = next(s for s in record["sections"] if s["name"] == "U1")
        assert u1["len"] > 0
        assert len(str(record.get("request_sha256") or "")) == 64
        assert record.get("message_sha256"), "per-message hashes must be present"
        # a segment that carries items must be a segment that was actually built
        for section in record["sections"]:
            if section.get("items"):
                assert section["len"] > 0, f"items on an empty segment: {section['name']}"

    repair = seen[1]
    assert repair["sections"], "the repair request must carry its own sections"
    assert json.dumps(repair)[:1] == "{"
