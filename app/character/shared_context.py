"""Small QQ adapter over existing services; no persona/memory/history storage."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from typing import Any

from app.ai.models import ChatMessage
from app.character.role_context import LifeView, RoleSnapshot, rendered_memory_ids
from app.character.state import MOOD_LEVELS
from app.continuity.scope import ContinuityScope
from app.conversation.models import DeliveryResult


@dataclass(frozen=True)
class SharedQQContext:
    scope: ContinuityScope
    system: str = ""
    history: tuple[ChatMessage, ...] = ()
    character_name: str = ""
    #: V35-02: the same block split by Life's segment ids (``S3``…``S12``) so the
    #: prompt trace records per-segment length/hash instead of one opaque blob.
    sections: dict[str, str] = field(default_factory=dict)
    #: evidence-only ids passed straight to ``record_prompt_trace``
    modes: tuple[str, ...] = ()
    item_ids: tuple[str, ...] = ()
    example_ids: tuple[str, ...] = ()
    provenance: dict[str, str] = field(default_factory=dict)
    #: segment-level provenance (``S9`` → ``covered_by:S4,S6,S7``); kept apart from
    #: the item-level map so a segment id can never leak into the 91-item denominator
    section_provenance: dict[str, str] = field(default_factory=dict)
    #: V35-02 fix round: segment → the item ids **observed** in that segment. This is
    #: the observation the trace records; the compiler's declared range is never used
    #: as evidence (it reported ``P1–P8`` for a request that had no ``S9``).
    section_items: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: V35-02 fix round: prose atoms that were **not** injected but are covered by the
    #: structured segments (``P1–P8`` → ``S4,S6,S7`` after the §G4 downgrade). Kept out
    #: of ``item_ids`` on purpose: "covered" must never be counted as "injected".
    covered_by_items: dict[str, str] = field(default_factory=dict)
    #: V35-02: the ``source=product`` rules that were added to the prompt this turn
    #: (never archive atoms, never in the 91-item denominator).
    product_rule_ids: tuple[str, ...] = ()
    #: V35-02: a ceiling the caller must apply, ``""`` when nothing changes. A stranger
    #: turn is capped to ``acknowledge`` so the mechanism — not the prompt alone — keeps
    #: the reply short; the gateway and the sampler both read it from here.
    mode_ceiling: str = ""
    memory_count: int = 0
    injected_items: tuple[dict[str, object], ...] = ()
    character_id: str = ""
    role_snapshot: RoleSnapshot | None = None
    culture_guard: Any = field(default=None, repr=False, compare=False)

    def matches(self, scope: ContinuityScope | None) -> bool:
        return scope is not None and scope.is_valid() and self.scope == scope


#: segments that are rendered **as a whole** or not at all: a partial block would
#: claim rows/承诺 whose text was actually cut off (the evidence must never lie).
_WHOLE_SEGMENTS = frozenset({"S11", "S12.commitments"})


def assemble_shared_context(
    *,
    persona: Any,
    segments: list[tuple[str, str]],
    scope: ContinuityScope,
    history: tuple[ChatMessage, ...] = (),
    memory_count: int = 0,
    active_modes: list[str] | None = None,
    mode_prompt_line: str = "",
    example_text: str | None = None,
    example_ids: list[str] | None = None,
    product_rule_ids: tuple[str, ...] = (),
    mode_ceiling: str = "",
    observed_items: dict[str, tuple[str, ...]] | None = None,
    injected_items: tuple[dict[str, object], ...] = (),
    character_id: str = "",
) -> SharedQQContext:
    """The one place a ``SharedQQContext`` is built — live snapshot and dry-run alike.

    Keeping this out of :meth:`QQContextService.snapshot` means the 16-scenario
    dry-run does not have to re-implement segment joining / observed-item collection
    and then drift from what production actually sends.
    """
    system = "\n\n".join(text for _segment, text in segments)
    sections: dict[str, str] = {}
    for segment, text in segments:
        sections[segment] = f"{sections[segment]}\n\n{text}" if segment in sections else text
    # V35-02 ①: observation only — a segment that was not built reports nothing, so
    # ``P1–P8`` can never appear for a request that has no ``S9``.
    observed = {
        str(name): tuple(str(item) for item in ids)
        for name, ids in (getattr(persona, "prompt_section_items", {}) or {}).items()
        if name in sections and ids
    }
    if observed_items is not None:
        # A trimmed section must be re-observed: a 12-character name-only ``S4`` cannot
        # keep claiming the nine fact ids the full block carried.
        observed = {
            str(name): tuple(str(item) for item in ids)
            for name, ids in observed_items.items()
            if name in sections and ids
        }
    # ``S6.relationship_notes`` is split out by ``character/context.py`` (G10: the
    # archive notes must not share a name with the runtime ones), so the compiler's
    # observed map never lists it. Its atoms are exactly the RL ids that reached S6.
    if "S6.relationship_notes" in sections and "S6.relationship_notes" not in observed:
        notes = tuple(str(item) for item in observed.get("S6", ()) if str(item).startswith("RL"))
        if notes:
            observed["S6.relationship_notes"] = notes
    # §5b defect: ``S7b`` was left as whatever the *boot* compile produced, so the live
    # samples never followed the active mode (same mode, different hash live vs recompute).
    # Rebuilding it here from the same selection function the compiler uses closes that.
    if example_text is not None and "S7b" in sections:
        sections["S7b"] = example_text
        observed["S7b"] = tuple(str(item) for item in (example_ids or ()))
    # V35-02 product rules (``source=product``): appended to the rules segment, never
    # given an archive item id, so they cannot leak into the 91-item denominator.
    applied_rules = tuple(str(rule) for rule in (product_rule_ids or ()) if str(rule))
    if applied_rules and "S8" in sections:
        from app.sandbox.persona import product_rule_text

        lines = [product_rule_text(rule) for rule in applied_rules]
        lines = [line for line in lines if line]
        if lines:
            sections["S8"] = sections["S8"] + "\n" + "\n".join(f"- {line}" for line in lines)
    # Chief ruling (b): ``S7`` lists only this turn's **active** modes, so "M count ==
    # ``modes_used`` count" holds by construction. The rebuild happens here because the
    # snapshot knows the live mode state while the persona itself is compiled at boot.
    used_modes = tuple(str(mode) for mode in (active_modes or ()) if str(mode))
    styles = dict(getattr(persona, "prompt_mode_styles", {}) or {})
    mode_items = dict(getattr(persona, "prompt_mode_items", {}) or {})
    if used_modes and "S7" in sections and styles:
        lines = [styles[mode] for mode in used_modes if mode in styles]
        if mode_prompt_line:
            lines.append(str(mode_prompt_line))
        if lines:
            sections["S7"] = "\n".join(lines)
            observed["S7"] = tuple(mode_items[mode] for mode in used_modes if mode in mode_items)

    provenance: dict[str, str] = {item: "structured" for ids in observed.values() for item in ids}
    covered_by: dict[str, str] = {}
    if "S9" not in sections:
        # §G4: prose is a fallback that did not run. Its atoms are recorded as *covered
        # by* the structured segments — in their own field, never in the injected set,
        # so the 91-item denominator can tell "injected" from "covered" (Chief ①).
        from app.sandbox.persona import section_item_map

        for item in section_item_map().get("S9", ()):
            covered_by[str(item)] = "S4,S6,S7"
    # Rebuild after mode/rule substitution. Rich reference blocks are **whole or
    # none**: truncation must never claim a row/承诺 whose text was cut off.
    rendered: dict[str, str] = {}
    remaining = 14000
    for name, text in sections.items():
        separator = 2 if rendered else 0
        available = max(0, remaining - separator)
        if name in _WHOLE_SEGMENTS and len(text) > available:
            continue
        clipped = text[:available]
        if clipped:
            rendered[name] = clipped
            remaining -= separator + len(clipped)
    sections = rendered
    observed = {name: ids for name, ids in observed.items() if name in sections}
    system = "\n\n".join(sections.values())
    # An injected item is real only when the segment that renders it survived.
    actual_injected = tuple(
        item
        for item in injected_items
        if not (
            (item.get("kind") == "memory" and "S11" not in sections)
            or (item.get("kind") == "commitment" and "S12.commitments" not in sections)
        )
    )
    item_ids = tuple(dict.fromkeys(item for ids in observed.values() for item in ids))
    return SharedQQContext(
        scope,
        system,
        history,
        getattr(getattr(persona, "identity", None), "name", "") or getattr(persona, "name", ""),
        sections=sections,
        modes=used_modes
        or tuple(str(mode) for mode in (getattr(persona, "prompt_section_modes", ()) or ())),
        item_ids=item_ids,
        example_ids=tuple(
            str(item)
            for item in (
                example_ids
                if example_ids is not None
                else (getattr(persona, "examples_ids", ()) or ())
            )
        ),
        provenance=provenance,
        section_provenance=dict(getattr(persona, "prompt_provenance", {}) or {}),
        section_items=observed,
        covered_by_items=covered_by,
        product_rule_ids=applied_rules,
        mode_ceiling=str(mode_ceiling or ""),
        memory_count=memory_count,
        injected_items=actual_injected,
        character_id=character_id,
    )


class QQContextService:
    def __init__(self, bot: Any) -> None:
        self._bot = bot  # live existing services, including disabled/reloaded continuity

    @staticmethod
    def _validate(scope: ContinuityScope) -> None:
        if not isinstance(scope, ContinuityScope) or not scope.is_valid():
            raise ValueError("Invalid QQ audience")

    async def snapshot(
        self, scope: ContinuityScope, query: str, *, include_continuity: bool = True
    ) -> SharedQQContext:
        """One turn's shared context for this audience.

        ``include_continuity=False`` 是第一方「聊天」用的：连续性快照里装的是
        **原话碎片**（``last_response_context`` 就是上一条回复的前 200 字，渲染成
        「你上一句刚说过」），那是 QQ 那边的对话原文，不属于「共用一份记忆」。
        本机首句只带人物档案与结构化记忆；QQ 那条链路用默认值，行为一字不改
        （Chief 2026-11-26 定，审计 2026-11-26 发现）。
        """
        self._validate(scope)
        bot = self._bot
        sandbox = getattr(bot, "sandbox", None)
        live_modes: list[str] = []
        live_mode_line = ""
        if sandbox is not None:
            try:
                live_modes = list(sandbox.modes.ids())
                live_mode_line = str(sandbox.modes.prompt_line())
            except Exception:  # noqa: BLE001 - a mode read must never break a snapshot
                live_modes, live_mode_line = [], ""
        persona = self._repair_persona(
            bot.personas.persona.model_copy(deep=True), active_modes=live_modes
        )
        history = await bot.ai.conversations.get_context(scope.session_id)
        history = tuple(
            ChatMessage(role=m.role, content=m.content[:1600], created_at=m.created_at)
            for m in history[-12:]
            if m.role in ("user", "assistant")
        )
        memories = []
        if bot.memory is not None:
            # Explicit request-local role context: no default character and no
            # mutable global resolver shared between concurrent characters.
            character_id = getattr(sandbox, "character_id", "")
            if not isinstance(character_id, str):
                character_id = ""
            memories = await bot.memory.retrieve_for_scope(
                scope,
                query,
                read_only=True,
                character_id=character_id,
                character_runtime=sandbox,
            )
        continuity = None
        if include_continuity and bot.continuity is not None:
            continuity = await bot.continuity.context_for(scope, query=query, read_only=True)
        # R-18b ②: her open promises with **this** speaker. The build path already
        # renders them; the QQ path never did, so the injection trace was empty for
        # commitments. Same audience rule as `cognitive_context` — current speaker
        # only, no global scan, ids only in the evidence.
        commitments = self._open_commitments(sandbox, scope)
        render_trace: dict[str, Any] = {}
        segments = bot.character.builder.qq_reference_sections(
            persona,
            memories,
            continuity,
            scope,
            commitments=commitments,
            context_trace=render_trace,
        )
        # §5b: the examples block follows the *active* modes, exactly like the compiler.
        bible = getattr(sandbox, "bible", None) if sandbox is not None else None
        example_text: str | None = None
        example_ids: list[str] | None = None
        if bible is not None and live_modes:
            try:
                from app.sandbox.persona import examples_block

                example_text, example_ids, _truncated = examples_block(
                    bible, active_modes=live_modes
                )
            except Exception:  # noqa: BLE001 - selection must never break a snapshot
                logging.getLogger("CatooBot.Character").exception(
                    "[Persona] S7b selection failed; keeping the compiled block"
                )
                example_text, example_ids = None, None
        is_stranger = await self._is_stranger(str(scope.user_id))
        observed_items = None
        if is_stranger and bible is not None:
            # §5b: strip her private life instead of merely forbidding it.
            segments = self._minimal_stranger_segments(segments, bible)
            example_text, example_ids = None, None
            merged: dict[str, str] = {}
            for name, text in segments:
                merged[name] = f"{merged[name]}\n\n{text}" if name in merged else text
            try:
                from app.sandbox.persona import observed_section_items

                observed_items = observed_section_items(bible, merged)
            except Exception:  # noqa: BLE001 - evidence must never break a turn
                observed_items = None
        shared = assemble_shared_context(
            persona=persona,
            segments=segments,
            scope=scope,
            history=history,
            memory_count=len(memories),
            active_modes=live_modes,
            mode_prompt_line=live_mode_line,
            example_text=example_text,
            example_ids=example_ids,
            product_rule_ids=(
                ("product:stranger_first_contact",) if is_stranger else ("product:tone_marker",)
            ),
            mode_ceiling="acknowledge" if is_stranger else "",
            observed_items={key: tuple(values) for key, values in observed_items.items()}
            if observed_items
            else None,
            injected_items=tuple(render_trace.get("injected_items", ())),
            character_id=(
                getattr(sandbox, "character_id", "")
                if isinstance(getattr(sandbox, "character_id", ""), str)
                else ""
            ),
        )
        service = getattr(bot, "role_context", None)
        if service is None:
            return shared
        state = await bot.character.states.read_for_admission()
        life = (
            LifeView("character_state", mood=state.mood, mood_source="character_state")
            if state is not None and state.mood in MOOD_LEVELS
            else None
        )
        snapshot = await service.snapshot(
            scope,
            query,
            canon_ids=shared.item_ids,
            life=life,
            memories=memories,
            visible_memory_ids=rendered_memory_ids(shared.injected_items),
            history_count=len(shared.history),
            allow_examples=not is_stranger,
        )
        return replace(
            shared,
            role_snapshot=snapshot,
            culture_guard=(lambda: service.delivery_guard(snapshot)) if snapshot.culture else None,
        )

    @staticmethod
    def _open_commitments(sandbox: Any, scope: ContinuityScope) -> list[dict[str, str]]:
        """The promises that belong to **this** audience (read-only, text + id only).

        R-18c（Chief 拍板）：承诺只在其**创建受众**出现——私聊里答应的事只进那个人
        私聊的 prompt，群里答应的事只进那个群。跨受众一律不渲染并计数；受众未知
        （旧数据、或事实没带受众）同样不渲染——"不知道在哪儿说的"不等于"到处都能说"。
        """
        if sandbox is None:
            return []
        audience = (
            {"kind": "group", "group_id": str(scope.group_id)}
            if scope.group_id
            else {"kind": "private", "user_id": str(scope.user_id)}
        )
        try:
            manager = sandbox.commitments
            matched: list[tuple[tuple[float, float, float], dict[str, str]]] = []
            for item in manager.open():
                stored = manager.normalize_audience((item.metadata or {}).get("audience"))
                if not stored:
                    manager.note_audience_block("unresolved")
                    continue
                if stored.get("kind") != audience["kind"] or stored.get(
                    "group_id" if audience["kind"] == "group" else "user_id"
                ) != audience.get("group_id" if audience["kind"] == "group" else "user_id"):
                    manager.note_audience_block("cross_audience")
                    continue
                description = str(item.description or "")
                if not description:
                    continue
                matched.append(
                    (
                        (
                            float(item.due_at or 1e18),
                            -float(item.priority or 0.0),
                            float(item.created_at or 0.0),
                        ),
                        {
                            "commitment_id": str(item.commitment_id),
                            "kind": item.kind.value,
                            "status": item.status.value,
                            "description": description,
                        },
                    )
                )
        except Exception:  # noqa: BLE001 - a promise read must never break a snapshot
            return []
        matched.sort(key=lambda pair: pair[0])
        return [payload for _order, payload in matched[:2]]

    @staticmethod
    def _minimal_stranger_segments(
        segments: list[tuple[str, str]], bible: Any
    ) -> list[tuple[str, str]]:
        """Stranger turns carry the **minimum** the answer needs (V35-02 §5b).

        The S8 rule alone could not hold: the prompt asked for "don't mention your pet,
        place or what you are doing" while S4/S6/S7 handed over five such details (the
        pet alone appeared four times), and the model dutifully repeated them. So the
        private material is removed instead of forbidden:

        * ``S4`` keeps only the name lines,
        * ``S6`` keeps only the traits line (and drops it if it names a private entity),
        * ``S7``/``S7b`` (mode catchphrases, speech samples) are not sent at all.

        ``S3``/``S7.limits``/``S10``/``S8`` still ship, so the answer keeps its shape and
        the rules — which is exactly what a first contact needs.
        """
        pet = getattr(bible, "pet", None)
        private = {
            str(term)
            for term in (
                getattr(pet, "name", ""),
                getattr(pet, "food_item", ""),
                "猫",
                "猫粮",
            )
            if str(term or "").strip()
        }
        for space in getattr(bible, "spaces", []) or []:
            name = str(getattr(space, "name", "") or "")
            if name:
                private.add(name)

        out: list[tuple[str, str]] = []
        for segment, text in segments:
            if segment == "S4":
                lines = [
                    line
                    for line in str(text).splitlines()
                    if line.strip().startswith(("名字：", "昵称："))
                ]
                if lines:
                    out.append((segment, "\n".join(lines)))
            elif segment == "S6":
                # keep her manner, drop only the clauses that name her private life
                trait_lines: list[str] = []
                for line in str(text).splitlines():
                    stripped = line.strip()
                    if not stripped.startswith("特质："):
                        continue
                    body = stripped[len("特质：") :]
                    kept = [
                        part.strip()
                        for part in body.split("；")
                        if part.strip() and not any(term in part for term in private)
                    ]
                    if kept:
                        trait_lines.append("特质：" + "；".join(kept))
                if trait_lines:
                    out.append((segment, "\n".join(trait_lines)))
            elif segment in ("S7", "S7b"):
                continue  # mode catchphrases and samples carry her everyday life
            elif segment == "S6.relationship_notes":
                continue  # her notes about *other* people: never first-contact material
            elif segment == "S12.commitments":
                continue  # promises are between her and someone she already knows
            else:
                # ``S11``/``S12`` stay: they are memories and continuity bound to *this
                # speaker's own scope* — dropping them broke "the speaker's memory must
                # reach the prompt" without protecting anything of hers.
                out.append((segment, text))
        return out

    async def _is_stranger(self, actor_id: str) -> bool:
        """Zero-profile rule (Chief): core friend → no; unknown / no interaction / new → yes.

        Deliberately read-only and free of any new profile system: a core friend is
        excluded by id, and everything the relationship store does not positively know
        counts as a stranger. Production has no audience gate outside ``text_baseline``,
        so a real unknown QQ account does reach the model and needs this boundary.
        """
        core = {str(uid) for uid in (getattr(self._bot, "core_friend_ids", set()) or set())}
        actor = str(actor_id)
        if actor in core:
            return False
        # No audience exemption on purpose: Chief's rule is zero-profile, core friends
        # only. It is also what makes a *live* stranger-turn trace obtainable — swapping
        # the baseline audience to an unknown account keeps it a stranger, which an
        # exemption would have quietly turned into the archive variant.
        sandbox = getattr(self._bot, "sandbox", None)
        if sandbox is None:
            return True
        try:
            view = await sandbox.relationship_for(actor)
        except Exception:  # noqa: BLE001 - an unknown person is simply a stranger
            return True
        if view is None:
            return True
        try:
            count = int(getattr(view, "interaction_count", 0) or 0)
        except (TypeError, ValueError):
            count = 0
        stage = str(getattr(view, "stage", "") or "")
        if not stage:
            stage = str((getattr(view, "metadata", {}) or {}).get("stage", "") or "")
        if stage == "new":
            return True
        return count == 0

    def _repair_persona(self, persona: Any, *, active_modes: list[str] | None = None) -> Any:
        """V35-02 defect guard for a persona stored before the segmented prompt.

        The boot-time sync now carries a prompt-schema stamp, but a database that has
        not booted the new build yet still holds the old persona — and that is exactly
        how the real gateway request ended up with 10 segments: no ``S7b`` (speech
        examples), no ``S8`` (rules), no ``S6.relationship_notes``. Rebuilding the
        prompt fields in memory is the difference between sending them and silently
        dropping them.

        V35-04 D25 — what a rebuild does *not* preserve: the identity text. The bible
        is the single authority for who she is (``bot._boot_sandbox`` replaces the
        stored persona with ``build_persona_payload(bible)`` whenever the bible
        version or the prompt schema moves), so the rebuilt S4 carries the
        **bible-derived** identity block, not identity fields edited on the persona
        object. The object itself is left alone, but those edits never reach the
        prompt — that is now logged (``fields=…``) instead of happening silently.
        """
        if dict(getattr(persona, "prompt_sections", {}) or {}):
            return persona
        bible = getattr(getattr(self._bot, "sandbox", None), "bible", None)
        if bible is None:
            return persona
        try:
            from app.sandbox.persona import build_persona_payload

            payload = build_persona_payload(bible, active_modes=list(active_modes or []))
            repaired = persona.model_copy(
                update={
                    key: payload[key]
                    for key in (
                        "prompt_sections",
                        "prompt_provenance",
                        "prompt_section_items",
                        "prompt_mode_styles",
                        "prompt_mode_items",
                        "prompt_section_modes",
                        "examples_ids",
                        "relationship_notes",
                    )
                    if key in payload
                }
            )
        except Exception:  # noqa: BLE001 - a snapshot must never fail on this
            logging.getLogger("CatooBot.Character").exception(
                "[Persona] stored persona has no prompt sections and the rebuild failed"
            )
            return persona
        logger = logging.getLogger("CatooBot.Character")
        logger.warning(
            "[Persona] stored persona predates the segmented prompt; rebuilt in memory"
            " (sections=%d, items=%d)",
            len(repaired.prompt_sections),
            sum(len(value) for value in repaired.prompt_section_items.values()),
        )
        # D25: make "your edit did not get sent" visible instead of silent. The
        # rebuilt S4 carries the *bible-derived* identity block (``payload["identity"]``),
        # not the values parked on the persona object.
        source = payload.get("identity") or {}

        def _identity_value(container: Any, field: str) -> str:
            if isinstance(container, dict):
                return str(container.get(field, "") or "").strip()
            return str(getattr(container, field, "") or "").strip()

        dropped = [
            field
            for field in (
                "name",
                "nickname",
                "age",
                "birthday",
                "gender",
                "occupation",
                "location",
                "height",
                "background",
            )
            if _identity_value(getattr(persona, "identity", None), field)
            != _identity_value(source, field)
        ]
        if dropped:
            logger.warning(
                "[Persona] rebuild re-derived identity from the bible; these in-memory"
                " edits are NOT sent (bible is the identity authority): %s",
                ", ".join(dropped),
            )
        return repaired

    async def admit(self, scope: ContinuityScope, text: str) -> bool | None:
        self._validate(scope)
        return await self._bot.ai.conversations.append_user_message(scope.session_id, text)

    async def commit(self, scope: ContinuityScope, result: DeliveryResult) -> bool | None:
        self._validate(scope)
        if not isinstance(result, DeliveryResult) or not result.confirmed_text:
            return None
        return await self._bot.ai.conversations.append_assistant_message(
            scope.session_id,
            result.confirmed_text,
        )
