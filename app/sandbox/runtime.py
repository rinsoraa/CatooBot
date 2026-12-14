"""SandboxRuntime (v2.0 §67-§74/§145-§146): the world that keeps living.

Tick (default 10 min) is CPU/DB only — no LLM unless a genuine ambiguity comes
up (§69/§193). External events wake it immediately (§70). Restart settles
through the gap bounded, never replaying every missed tick (§72). All state
mutations flow through ``_transaction`` and the only writer is this runtime
(§76/§77).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from collections import deque
from collections.abc import Callable
from typing import Any

from app.runtime.console_world import ConsoleWorldReporter, console_world_snapshot
from app.sandbox.actions import ActionSystem, infeasible_reason, resolve_destination
from app.sandbox.bible import CharacterBible
from app.sandbox.cognitive import CognitiveContext, CognitiveContextBuilder
from app.sandbox.commitments import (
    CommitmentDetector,
    CommitmentGoalBridge,
    CommitmentManager,
)
from app.sandbox.continuity_snapshot import (
    ContinuitySnapshot,
    ContinuitySnapshotBuilder,
)
from app.sandbox.conversation import ConversationResponse, ConversationRuntime
from app.sandbox.decision import (
    InterruptEvaluator,
    ProposalValidator,
    SandboxDecisionEngine,
)
from app.sandbox.definition import CharacterDefinition
from app.sandbox.entities import PetSystem
from app.sandbox.events import EventBus, SandboxEventType
from app.sandbox.events import SandboxEventType as ET
from app.sandbox.experience import ExperienceBuilder
from app.sandbox.external import (
    ExternalEventQueue,
    ExternalInfluenceEvaluator,
    ExternalSource,
    ExternalWorldEvent,
    InfluenceAction,
)
from app.sandbox.external_adapters import from_legacy_event, legacy_meaning
from app.sandbox.goals import (
    GoalDetector,
    GoalKind,
    GoalManager,
    GoalStatus,
    StepStatus,
)
from app.sandbox.intent import (
    CandidateKind,
    DecisionCandidate,
    DecisionCoordinator,
    DecisionTrigger,
)
from app.sandbox.interactions import InteractionResolver
from app.sandbox.memory_foundation import (
    MemoryCandidateBuilder,
    SandboxMemoryStore,
)
from app.sandbox.models import (
    ActionDefinition,
    ActionInstance,
    ActionStatus,
    CharacterEntity,
    Commission,
    DecisionTrace,
    EventLevel,
    EventSource,
    ExternalEvent,
    InterruptedActionContext,
    PetState,
    SandboxDecision,
    SandboxEventRecord,
    SandboxPhase,
    SandboxSnapshot,
    SocialSpace,
    SpaceNode,
    WorldObjectItem,
)
from app.sandbox.modes import ModeRuntime
from app.sandbox.mutations import MutationLog, MutationResult, StateMutation
from app.sandbox.needs import NeedSystem
from app.sandbox.relations import (
    InteractionSignificance,
    PersonIdentityResolver,
    RelationshipStore,
    RelationshipUpdateEngine,
    SocialInteractionFact,
    classify_significance,
)
from app.sandbox.seed import (
    build_action_definitions,
    build_inventories,
    build_needs,
    build_objects,
    build_projects,
    build_social_spaces,
    build_spaces,
    seeded_rng,
)
from app.sandbox.store import SandboxStore, SnapshotCorrupted
from app.sandbox.world import (
    InventorySystem,
    ObjectSystem,
    SpaceSystem,
    WorldRuleEngine,
)
from app.sandbox.world_seed import build_world_seed
from app.utils.narrator import narrate

logger = logging.getLogger("CatooBot.Sandbox")

TickListener = Callable[[dict[str, Any]], None]

#: V35-04 G8 — the bible's own line is ``door 门（玄关）：外出必经``. Crossing the
#: home/outside threshold is therefore a stop *in the doorway*, never a teleport from
#: a room to the street: the deterministic 7-day runs left home 39–43 times per seed
#: and printed ``entrance`` **zero** times, so 垃圾袋/门/快递盒 (OB8/OB11/OB12) could not
#: be observed at all. Only the *walk* is split (the action keeps running, saying
#: 出门路上); a world without an ``entrance`` space walks straight through, visibly.
DOORWAY_SPACE = "entrance"


def seed_pets(runtime: Any) -> Any:
    """The runtime seed's first pet (or None) — helper for narrow uses."""
    pets = getattr(getattr(runtime, "seed", None), "pets", None)
    return pets[0] if pets else None


# ------------------------------------------------------- seed-derived helpers


def _pet_tags(pet: Any) -> list[str]:
    """Fact-injection tags for the pet: name + species + behavior keywords."""
    tags = [pet.name, pet.species]
    for behavior in pet.behaviors[:6]:
        for word in (behavior[:2], behavior[:3]):
            if word and word not in tags:
                tags.append(word)
                break
    return [tag for tag in tags if tag]


def _pet_food_name(seed: Any) -> str:
    return seed.pets[0].food_item if seed.pets else ""


def _locate_item(seed: Any, item: str) -> str:
    """The inventory key holding ``item`` (fridge / bowl / …), or ''."""
    if not item:
        return ""
    for key, items in seed.inventories.items():
        if item in items:
            return key
    return ""


def _first_action_with_tag(seed: Any, tag: str) -> str:
    for action in seed.actions:
        if tag in (action.get("tags") or []):
            return str(action["id"])
    return ""


def _gaming_action_ids(seed: Any) -> tuple[str, ...]:
    return tuple(
        str(action["id"]) for action in seed.actions if "gaming" in (action.get("modes") or [])
    )


def _preference_bonus(seed: Any) -> dict[str, float]:
    """§180: the bible's favorite actions get a deterministic nudge."""
    return {
        str(action["id"]): 0.3 if "favorite" in action.get("tags", []) else 0.15
        for action in seed.actions
        if "favorite" in action.get("tags", []) or "social" in action.get("tags", [])
    }


def _home_space_set(seed: Any) -> set[str]:
    """Home spaces = the home root plus its children (go-do-it reachability)."""
    home = seed.character.home_space
    ids = {home}
    ids.update(space.id for space in seed.spaces if space.parent == home)
    return ids


#: Phase A — soft repetition penalty bands (seconds since the same action ended)
RECENCY_FRESH_SECONDS = 1800.0  # 30 min
RECENCY_RECENT_SECONDS = 7200.0  # 2 h
RECENCY_NORMAL_SECONDS = 14400.0  # 4 h
#: how much score a just-finished action loses, per band
RECENCY_PENALTY_FRESH = 0.6
RECENCY_PENALTY_RECENT = 0.3
RECENCY_PENALTY_NORMAL = 0.1
#: extra penalty for repeating in the very same place (buy again at the counter)
RECENCY_SAME_SPACE_BONUS = 0.2
RECENCY_PENALTY_CAP = 0.8
#: a critical need shrinks the penalty to this fraction (emergency beats novelty)
RECENCY_CRITICAL_FACTOR = 0.25


class SandboxRuntime:
    """The character's persistent life. One instance per bot."""

    def __init__(
        self,
        config: Any,
        store: SandboxStore,
        *,
        bible: CharacterBible,
        bot: Any = None,
        clock: Any = time.time,
        ai_decider: Any = None,
        ai_engine: Any = None,
        logger_: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.bible = bible
        self.bot = bot
        self._clock = clock
        self._log = logger_ or logger
        #: the shared AI engine (decision layer + tie-break calls); a Phase 2
        #: ``ai_decider`` that wraps one is used as the fallback source.
        self.ai_engine = (
            ai_engine if ai_engine is not None else getattr(ai_decider, "_engine", None)
        )
        #: Phase 14 §34-§36: the unified ordering point — a tick and an external
        #: wakeup never interleave inside the world (no half-updated reads)
        self._world_lock = asyncio.Lock()
        #: Phase 15 §8-§11: the identity of the decision situation the last
        #: autonomous decision was taken for. Pure runtime control state — never
        #: persisted, never world truth: an unchanged opportunity is not re-asked
        self._last_decision_signature = ""
        self.suppressed_decisions = 0
        #: monotonic counter bumped by every *applied* mutation — a proposal
        #: built against an older revision is stale and must be re-validated (§20)
        self.world_revision = 0
        #: the second consistency line (Phase 8.1 §13): what the character
        #: *knows* changed (relationship/social context) without the physical
        #: world moving; a proposal is stale against either revision (§16)
        self.cognitive_revision = 0
        simulation_seed = int(getattr(config, "simulation_seed", 0))
        self._rng = seeded_rng(simulation_seed)

        # ------------------------------------------- definition + seed (§27)
        #: CharacterDefinition is the runtime contract; the seed is the full
        #: initial world. Both derive from the bible alone — no hardcoded
        #: character anywhere downstream (§6/§26/§27).
        self.definition = CharacterDefinition.from_bible(bible)
        self.seed = build_world_seed(self.definition, bible, simulation_seed=simulation_seed)
        seed = self.seed

        # ------------------------------------------------------------ state
        self.phase = SandboxPhase.initializing
        self.character = CharacterEntity(
            name=seed.character.name,
            location=seed.character.start_location,
            modes=list(seed.character.start_modes),
        )
        pet_seed = seed.pets[0] if seed.pets else None
        self.pet: PetState | None = (
            PetState(
                name=pet_seed.name,
                species=pet_seed.species,
                tags=_pet_tags(pet_seed),
                location=pet_seed.start_location or seed.character.start_location,
                habits=list(pet_seed.behaviors),
                owner_relationship="companion",
            )
            if pet_seed is not None
            else None
        )
        self.projects = build_projects(seed)
        self.social_spaces: dict[str, SocialSpace] = {}
        self.commissions: dict[str, Commission] = {}
        self.knowledge: dict[str, dict[str, Any]] = {}
        self.pending_events: list[ExternalEvent] = []
        #: §53: every state change is recorded with source/reason/before/after
        self.mutations = MutationLog()
        #: §14: one bus per runtime — events are facts, owned by this world
        self.events = EventBus(clock=clock)
        #: §11: kind-driven interaction resolver (what the world allows)
        self.interactions = InteractionResolver(self)
        #: §6/§9 (Phase 3): outside world → queue → influence → wakeup
        self.external_queue = ExternalEventQueue()
        self.influence = ExternalInfluenceEvaluator()
        #: §14: the paused action waiting to resume, if any
        self._interrupted: InterruptedActionContext | None = None
        #: Phase A: (definition_id, ended_at, space_id) of recently finished
        #: actions — the source of the soft repetition penalty
        self._recent_actions: deque[tuple[str, float, str]] = deque(maxlen=32)
        #: PET_HUNGRY fires once per crossing, not every tick
        self._pet_hungry_signaled = False
        self._last_pet_hungry: Any = None
        # §6: reactions subscribe to facts — a begging pet raises pet_care.
        self.events.subscribe(self._on_pet_approached)
        # --------------------------------------------- memory foundation (§4)
        #: the isolation boundary a memory belongs to (bible-content stable)
        self.character_id = f"{seed.character.name}@{bible.source_hash[:8]}"
        #: SandboxEvent → Experience (noise-filtered, one per behaviour chain)
        self.experiences = ExperienceBuilder(self, clock=clock)
        self.events.subscribe(self.experiences.observe)
        #: Experience → candidate → memories row (existing table, no embedding)
        self.candidates = MemoryCandidateBuilder()
        #: §10.1 §7: episodes whose row already existed (restart replay)
        self.duplicate_episodes_skipped = 0
        #: change-driven console world log (observability only, runtime memory)
        self.console_world = ConsoleWorldReporter(
            emit=lambda snapshot: narrate().world(snapshot.line(), detail=snapshot.detail())
        )
        self.memory = SandboxMemoryStore(
            store.database, character_id=self.character_id, clock=clock, logger=self._log
        )
        #: read model only — never feeds decision/persona/speech (§25)
        self.continuity_snapshot = ContinuitySnapshotBuilder(self, clock=clock)
        #: Phase 5 bridge: read-only cognitive context for chat turns
        self.cognition = CognitiveContextBuilder(self, clock=clock)
        #: Phase 6 decision layer: gate → request → model → validate → events
        self.decisions = DecisionCoordinator(self)
        self.mutations.on_record = self._bump_world_revision
        #: Phase 8 social layer: relationship dynamics (character-scoped)
        self.relationships_dyn = RelationshipStore(self)
        self.persons = PersonIdentityResolver(self)
        self.social = RelationshipUpdateEngine(self)
        #: an accepted invitation waiting for its shared-activity outcome (§19)
        self._accepted_invitation: dict[str, Any] | None = None
        #: R-30: monotonic counters of invitations that will never be honoured, by
        #: reason. Never derived from the pending dict, which is gone by definition.
        self.invitation_expiries: dict[str, int] = {}
        #: Phase 16 §46-§49: the *current* social interaction session (runtime
        #: only — person/space/timing/counts, never message bodies) while a real
        #: conversation is in progress; repeat messages stay inside it instead of
        #: creating nested interruptions (§28/§29)
        self._social_session: dict[str, Any] | None = None
        #: Phase 7 goal layer: why she keeps doing something (§4-§34)
        self.goals = GoalManager(self, clock=clock)
        self.goal_detector = GoalDetector(self.goals, clock=clock)
        self.events.subscribe(self.goal_detector.observe)
        self.events.subscribe(self._on_goal_facts)
        # Phase 9.1 §3: COMMITMENT_FULFILLED → the exact goal completes
        self.events.subscribe(self.goals.on_commitment_fulfilled)
        #: Phase 9 social commitment layer: what she promised whom (§5-§46)
        self.commitments = CommitmentManager(self, clock=clock)
        self.commitment_detector = CommitmentDetector(self.commitments, clock=clock)
        self.commitment_bridge = CommitmentGoalBridge(self.commitments, clock=clock)
        self.events.subscribe(self.commitment_detector.observe)
        #: Phase 12: turn → context → proposed reply → validated response
        self.conversation = ConversationRuntime(self, clock=clock)
        self._last_tick = float(clock())
        self._notes: list[str] = []  # micro-continuity feed
        self._restored = False
        self._private_chat_until = 0.0  # online-social window after a chat
        #: V35-04 G8: the second leg of a doorway crossing, started on the next tick.
        #: ``{"action_id", "space_id", "reason", "duration_minutes"}`` — an empty
        #: ``action_id`` means "just finish the walk home" (the errand already ended).
        self._doorway: dict[str, Any] | None = None
        #: narrative-on-every-tick switch (logging.narrate_world_ticks)
        self.narrate_ticks = False
        #: optional ContinuityManager — meaningful events feed recent_events
        self.continuity: Any = None
        #: in-memory ring of recent events (works without a database too)
        self._recent_memory: list[SandboxEventRecord] = []
        #: optional async (activity, location, energy) -> None projection into
        #: CharacterState so WebUI/prompts/timing all read the same life.
        self.state_sync: Any = None
        #: seed-derived anchors: where her food/drink live, what she comes home to
        self._default_location = seed.character.start_location
        self._home_space = seed.character.home_space
        food_name = _pet_food_name(seed)
        self._pet_food: tuple[str, str] | None = (
            (_locate_item(seed, food_name), food_name) if food_name else None
        )
        self._drink_item = seed.anchors.get("drink", "")
        self._fridge_key = _locate_item(seed, self._drink_item)
        self._gaming_action_id = _first_action_with_tag(seed, "game")

        # ------------------------------------------------------------ systems
        self.spaces = SpaceSystem(build_spaces(seed))
        self.objects = ObjectSystem(build_objects(seed))
        self.inventories = InventorySystem(build_inventories(seed))
        self.needs = NeedSystem(build_needs(seed), clock=clock, labels=seed.need_labels)
        self.actions = ActionSystem(build_action_definitions(seed), rng=self._rng, clock=clock)
        self.rules = WorldRuleEngine(bible)
        self.modes = ModeRuntime(clock=clock, definitions=seed.modes)
        self.pet_system: PetSystem | None = (
            PetSystem(
                self.pet,
                rng=self._rng,
                clock=clock,
                nap_spots=self._nap_spots(),
                gaming_action_ids=self._gaming_action_ids(),
                # V35-04 PT4: the pet clause is written in the bible's own words
                behaviour_words=list(getattr(getattr(bible, "pet", None), "actions", ()) or ()),
            )
            if self.pet is not None
            else None
        )
        self.interrupt = InterruptEvaluator(bible=bible, clock=clock)
        self.validator = ProposalValidator(self.rules, self.actions)
        self.social_spaces = build_social_spaces(seed)
        self.engine = SandboxDecisionEngine(
            bible=bible,
            actions=self.actions,
            needs=self.needs,
            spaces=self.spaces,
            objects=self.objects,
            inventories=self.inventories,
            rules=self.rules,
            modes=self.modes,
            pet=self.pet_system,
            rng=self._rng,
            clock=clock,
            ai_decider=(
                self.decisions.wrap_tie_breaker(ai_decider)
                if ai_decider is not None and getattr(config, "allow_ai_decisions", True)
                else None
            ),
            preference_bonus=_preference_bonus(seed),
            home_spaces=_home_space_set(seed),
            recency_penalty=self._recency_penalty,
        )
        if ai_decider is not None and hasattr(ai_decider, "set_character_context"):
            try:
                ai_decider.set_character_context(
                    name=seed.character.name,
                    traits=self.definition.personality.traits,
                    pet_name=seed.pets[0].name if seed.pets else "",
                )
            except Exception:  # noqa: BLE001 - cosmetic context only
                pass
        self.current_action: ActionInstance | None = None

    # ------------------------------------------------------------------ api

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.config, "enabled", True))

    async def start(self) -> None:
        """Load persisted state; recover through any downtime (§72)."""
        restored = await self._restore()
        now = float(self._clock())
        if restored:
            elapsed_min = max(0.0, (now - self._last_tick) / 60.0)
            if elapsed_min >= 1.0:
                self.phase = SandboxPhase.recovering
                await self._settle_gap(elapsed_min)
        else:
            await self._seed_fresh()
        # §20: pending external events survive a restart; consumed ids too (§19)
        await self._restore_external_state()
        # Phase A: rebuild the repetition history so a restart does not reset it
        await self._restore_recent_actions()
        # §34: goals survive a restart; each is re-checked against the world,
        # and the world's existing open business is swept once
        await self.goals.restore()
        self.goal_detector.sweep()
        await self.goals.flush()
        # §29: commitments reload, missed ones are evaluated, then the bridge
        # re-decides which of them actually needs a goal (never "one goal each")
        await self.commitments.restore()
        self.commitments.sweep()
        self.commitment_bridge.cancel_stale()
        await self.commitment_bridge.evaluate()
        await self.commitments.flush()
        # §28: the bible's relationships are the canonical starting states
        self.relationships_dyn.seed_initial()
        await self.relationships_dyn.seed_persisted()
        self.phase = SandboxPhase.running
        await self.store.state_set("phase", self.phase.value)
        self._derive_modes()
        await self._sync_state()
        # 启动时就核对「配置里的主人」与「身份行里写的号」（审计 G9303）：
        # 分裂时不是静默跑起来，而是留一条明确的告警，并且入站闸会拒绝两边。
        try:
            await self.check_owner_identity()
        except Exception:  # noqa: BLE001 - 核对失败不阻断启动，闸自己会 fail-closed
            self._log.exception("[Sandbox] owner identity check failed")
        if not restored:
            # V35-03 D21: a freshly seeded world writes its first snapshot at once.
            # Otherwise "no snapshot rows but world state exists" (a world whose
            # snapshots were deleted) would be indistinguishable from "seeded one
            # second ago", and the fail-closed rule would refuse to boot a healthy
            # brand-new world.
            await self._snapshot()

    async def shutdown(self) -> None:
        self.phase = SandboxPhase.stopped
        await self.wait_social()
        await self.flush_experiences()
        await self.build_continuity()
        await self.commitments.flush()
        await self._persist_all()
        await self.store.state_set("phase", self.phase.value)

    # ---------------------------------------------------------------- seed

    async def _seed_fresh(self) -> None:
        """First run of a new character: seed → initial world (§120)."""
        self._log.info(
            "[Sandbox] seeding a fresh world from %s (character=%s, pet=%s)",
            self.bible.version,
            self.character.name,
            self.pet.name if self.pet else "-",
        )
        self.character.location = self._default_location
        if self.pet is not None:
            self.pet.location = self._default_location
        await self.store.save_bible(self.bible)
        await self.store.state_set("bible_version", self.bible.version)
        await self._persist_all()
        await self._append_event(
            "sandbox_initialized",
            "世界初始化完成（根据人物档案）",
            source=EventSource.system,
            level=EventLevel.major,
            reason="bible_seed",
        )

    def _nap_spots(self) -> list[str]:
        """Pet nap spots that exist in *this* world's spaces."""
        if not seed_pets(self):
            return []
        known = {space.id for space in self.spaces.all()}
        spots = list(seed_pets(self).nap_spots)
        return [spot for spot in spots if spot in known] or [self._default_location]

    def _gaming_action_ids(self) -> tuple[str, ...]:
        """Owned actions tagged with the gaming mode (seed-derived)."""
        gaming_modes = {
            mode.get("id")
            for mode in self.seed.modes
            if mode.get("trigger_kind") == "action" and "游戏" in str(mode.get("trigger", ""))
        }
        return tuple(
            action["id"]
            for action in self.seed.actions
            if gaming_modes & set(action.get("modes") or [])
        )

    async def reinitialize(self) -> None:
        """Admin/Rebuild path (§155): wipe runtime, seed from the bible again."""
        await self._seed_fresh()
        self.phase = SandboxPhase.running

    # ------------------------------------------------------------ tick loop

    def _on_pet_approached(self, event: Any) -> None:
        """Bus handler: a hungry pet approaching bumps her care need (§177)."""
        if event.event_type is SandboxEventType.PET_APPROACHED:
            self._adjust_need("pet_care", 0.25, source="pet_action", reason="pet_approached")

    def adjust_need(
        self,
        key: str,
        *,
        delta: float = 0.0,
        relieve: float = 0.0,
        source: str,
        reason: str,
        correlation: str = "",
        causation_id: str = "",
    ) -> MutationResult:
        """Canonical need change (§3.5): mutation → NEED_CHANGED, or nothing.

        Two semantics, both recorded identically:

        * ``delta``   — absolute pressure change (action cost, stimulus);
        * ``relieve`` — proportional relief of the *remaining* pressure,
          matching :meth:`NeedSystem.relieve` (action completion).
        """
        before = self.needs.level(key)
        if delta:
            self.needs.add(key, delta)
        if relieve:
            self.needs.relieve({key: relieve})
        after = self.needs.level(key)
        if after == before:
            return MutationResult(ok=True)
        mutation = self.mutations.record(
            StateMutation(
                target=f"needs:{key}",
                field="level",
                before=before,
                after=after,
                source=source,
                reason=reason,
            )
        )
        self.events.publish(
            SandboxEventType.NEED_CHANGED,
            source=source,
            target=key,
            payload={
                "before": before,
                "after": after,
                "source": source,
                "reason": reason,
            },
            causation_id=causation_id,
            correlation_id=correlation,
        )
        return MutationResult(ok=True, mutations=[mutation])

    def _adjust_need(self, key: str, delta: float, *, source: str, reason: str) -> None:
        """Convenience alias (Phase 3 call sites): absolute delta, no causation."""
        self.adjust_need(key, delta=delta, source=source, reason=reason)

    def _note_need_drift(self, before_bands: dict[str, str]) -> None:
        """Time-driven drift (tick/settle): band crossings become facts (§3.5).

        Continuous level drift itself is time evolution, not a business
        mutation — but when a need enters a new band (soft/strong/critical)
        that *is* a world fact worth recording (payload carries both levels).
        """
        for key, band_after in self.needs.bands().items():
            band_before = before_bands.get(key, band_after)
            if band_before == band_after:
                continue
            need = self.needs.get(key)
            self.events.publish(
                SandboxEventType.NEED_CHANGED,
                source="time_advance",
                target=key,
                payload={
                    "before": need.level if need else 0.0,
                    "after": need.level if need else 0.0,
                    "band_before": band_before,
                    "band_after": band_after,
                    "source": "time_advance",
                    "reason": "time_advance",
                },
            )

    def update_project_progress(
        self,
        project_id: str,
        *,
        delta: float,
        source: str,
        reason: str,
        correlation: str = "",
        causation_id: str = "",
    ) -> MutationResult:
        """Canonical project progress (§4): mutation → PROJECT_PROGRESS_CHANGED.

        Completion (crossing into progress == 1.0) is reported in the same
        event's payload — no second project-event system.
        """
        project = self.projects.get(project_id)
        if project is None:
            return MutationResult(ok=False, error="unknown_project")
        before = float(project.get("progress", 0.0))
        after = max(0.0, min(1.0, before + delta))
        if after == before:
            return MutationResult(ok=True)
        project["progress"] = after
        completed = before < 1.0 <= after
        if completed:
            project["status"] = "completed"
        mutation = self.mutations.record(
            StateMutation(
                target=f"project:{project_id}",
                field="progress",
                before=before,
                after=after,
                source=source,
                reason=reason,
            )
        )
        self.events.publish(
            SandboxEventType.PROJECT_PROGRESS_CHANGED,
            source=source,
            target=project_id,
            payload={
                "before": before,
                "after": after,
                "delta": round(after - before, 6),
                "completed": completed,
                "source": source,
                "reason": reason,
            },
            causation_id=causation_id,
            correlation_id=correlation,
        )
        return MutationResult(ok=True, mutations=[mutation])

    def set_knowledge(
        self,
        key: str,
        *,
        known: bool = True,
        source: str,
        reason: str,
        data: dict[str, Any] | None = None,
        correlation: str = "",
        causation_id: str = "",
    ) -> MutationResult:
        """Canonical knowledge write (§5): mutation → KNOWLEDGE_CHANGED.

        ``learned_at`` / ``source`` stay in the entry payload as before; the
        before/after pair is the entry itself, so a future Memory/Continuity
        pass can tell *when* she learned what and why.
        """
        before = self.knowledge.get(key)
        entry = {
            "known": bool(known),
            "source": source,
            "learned_at": float(self._clock()),
            "data": dict(data or {}),
        }
        if before == entry:
            return MutationResult(ok=True)
        self.knowledge[key] = entry
        mutation = self.mutations.record(
            StateMutation(
                target=f"knowledge:{key}",
                field="entry",
                before=before,
                after=dict(entry),
                source=source,
                reason=reason,
            )
        )
        self.events.publish(
            SandboxEventType.KNOWLEDGE_CHANGED,
            source=source,
            target=key,
            payload={
                "key": key,
                "before": before,
                "after": dict(entry),
                "source": source,
                "reason": reason,
            },
            causation_id=causation_id,
            correlation_id=correlation,
        )
        return MutationResult(ok=True, mutations=[mutation])

    async def tick(self, *, minutes: float | None = None) -> dict[str, Any]:
        """One sandbox tick (§68). Returns a small report for logs/tests.

        Serialized with :meth:`wakeup` (Phase 14 §34-§36): an external event and
        a world step never mutate the same state at the same time.
        """
        async with self._world_lock:
            return await self._tick_locked(minutes=minutes)

    async def _tick_locked(self, *, minutes: float | None = None) -> dict[str, Any]:
        if self.phase not in (SandboxPhase.running, SandboxPhase.degraded):
            return {"skipped": self.phase.value}
        step = minutes if minutes is not None else self._tick_minutes()
        now = float(self._clock())
        bands_before = self.needs.bands()
        self.needs.advance(step, rest=self._rest_coefficient())
        self._note_need_drift(bands_before)
        pet_events: list[tuple[str, str]] = []
        if self.pet_system is not None:
            pet_events = self.pet_system.tick(
                minutes=step,
                owner_space=self.character.location,
                owner_action=self.current_action.definition_id if self.current_action else "",
                owner_home=self.spaces.is_home(self.character.location),
                food_available=self._pet_food_available(),
            )
        for kind, line in pet_events:
            await self._append_event(
                "pet",
                line,
                source=EventSource.pet_action,
                level=EventLevel.micro,
                reason=kind,
            )
        # §7 Case A: hunger crossing becomes a fact event; the *reaction*
        # (need bump) rides the bus as a handler, not an inline if.
        if self.pet is not None:
            if self.pet.hunger >= 0.7 and not self._pet_hungry_signaled:
                self._pet_hungry_signaled = True
                hungry = self.events.publish(
                    SandboxEventType.PET_HUNGRY,
                    source=self.pet.id,
                    payload={"hunger": self.pet.hunger},
                )
                self._last_pet_hungry = hungry
            elif self.pet.hunger < 0.5:
                self._pet_hungry_signaled = False
            if any(kind == "hungry_approach" for kind, _l in pet_events):
                self.events.publish(
                    SandboxEventType.PET_APPROACHED,
                    source=self.pet.id,
                    target="character",
                    payload={"line": pet_events[0][1]},
                    causation_id=(self._last_pet_hungry.event_id if self._last_pet_hungry else ""),
                    correlation_id=(
                        self._last_pet_hungry.correlation_id if self._last_pet_hungry else ""
                    ),
                )

        report: dict[str, Any] = {"minutes": step, "pet": [line for _k, line in pet_events]}
        self._last_tick = now

        # V35-04 G8 second leg: she stepped into the doorway on the previous tick, so the
        # rest of the walk happens now — *before* the action lifecycle, so an errand can
        # never apply its effects from the hallway.
        if self._doorway is not None:
            pending, self._doorway = self._doorway, None
            if self.current_action is not None and self.current_action.id == str(
                pending.get("instance_id", "")
            ):
                moved = self.move_entity(
                    entity_id="character",
                    to_space=str(pending["walk_to"]),
                    source="character_action",
                    reason=str(pending.get("action_id", "") or "doorway"),
                    correlation=f"act_{self.current_action.id}",
                )
                self.current_action.detail = str(pending.get("detail", "") or "")
                if moved.ok:
                    # the walk out took time; the errand's own clock starts on arrival
                    dwell = max(0.0, float(self._clock()) - float(pending.get("opened_at", 0.0)))
                    self.current_action.planned_end_at += dwell
                self._log.info(
                    "[Sandbox] doorway through: %s -> %s (action=%s)",
                    DOORWAY_SPACE,
                    pending["walk_to"],
                    pending.get("action_id", ""),
                )
                report["doorway"] = "through" if moved.ok else f"blocked:{moved.error}"
            else:
                # the action ended while she was still in the hallway (interrupt or
                # refusal): she stays where she is and the next decision walks from here
                report["doorway"] = "dropped"
                self._log.info("[Sandbox] doorway leg dropped: %s", pending.get("action_id"))

        # Action lifecycle.
        if self.current_action is not None:
            self.current_action.progress = self.actions.progress(self.current_action, now=now)
            if self.actions.is_due(self.current_action, now=now):
                await self._complete_action()
                report["completed"] = True

        # Critical needs / no action → decision point. A goal with a legal
        # next step drives first (§15); otherwise the existing engine decides.
        # §29 (Phase 9): commitments are swept first, so a promise whose window
        # just opened can become a goal *this* tick instead of the next one.
        report["commitments"] = self.commitments.sweep()
        self.commitment_bridge.cancel_stale()
        report["commitment_goals"] = len(await self.commitment_bridge.evaluate())
        await self.commitments.flush()
        if (
            self.current_action is None
            and self._interrupted is not None
            and not self.social_session_active()
        ):
            # Phase 16 §91: the conversation session ended (inactivity) — the
            # paused life continues as the same paused instance, before any new
            # decision is taken
            await self._resume_interrupted()
        need_decision = self.current_action is None or self.needs.critical()
        if need_decision:
            signature = self.decision_opportunity()
            suppressed = signature == self._last_decision_signature
            drove = False
            decision_reason = "suppressed"
            if suppressed:
                # §7/§8/§11 (Phase 15): the *same* unchanged situation is not
                # decided again — no repeated engine run and certainly no
                # repeated model call. Any real change (revision, running
                # instance, a critical band, the active goal) yields a new
                # signature and re-opens the opportunity.
                self.suppressed_decisions += 1
                self.events.publish(
                    SandboxEventType.AUTONOMOUS_ACTION_SUPPRESSED,
                    source="character",
                    payload={"reason": "same_opportunity", "signature": signature},
                )
            else:
                self._last_decision_signature = signature
                drove = await self.goals.advance(space_id=self.character.location)
                if not drove:
                    decision = await self._decide_and_apply(space_id=self.character.location)
                    decision_reason = decision.reason_codes[0] if decision.reason_codes else ""
                else:
                    decision_reason = "goal"
                self.events.publish(
                    SandboxEventType.AUTONOMOUS_DECISION,
                    source="character",
                    payload={
                        "goal_drove": drove,
                        "action": (
                            self.current_action.definition_id if self.current_action else ""
                        ),
                        "reason": "decision_taken",
                    },
                )
            report["decided"] = True
            report["goal_drove"] = drove
            report["decision_opportunity"] = signature
            report["decision_suppressed"] = suppressed
            report["action_selected"] = (
                self.current_action.definition_id if self.current_action else ""
            )
            # V35-03 D16 observability: the *reason* a step went the way it did. A
            # critical need preempting a night-mode action must be visible to the
            # driver instead of looking like "she simply did not choose it".
            report["decision_reason"] = decision_reason

        self._derive_modes()
        # derived projection: `needs:energy` is the writer; this mirror is
        # recomputed every tick (not an independent state change, §53 audit)
        self.character.energy = max(0.0, min(1.0, 1.0 - self.needs.level("energy")))
        await self._process_pending_events()
        if self._should_snapshot():
            await self._snapshot()
        await self._persist_deltas()
        await self.goals.flush()
        await self.flush_experiences()
        if self.narrate_ticks:
            # change-driven (§2/§9): the tick still runs every second, the world
            # line is printed only when what the terminal shows actually changed
            self.console_world.observe(console_world_snapshot(self))
        return report

    # ------------------------------------------------- social session (§46-§49)

    @property
    def session_timeout_seconds(self) -> float:
        return float(getattr(self.config, "interaction_episode_timeout_seconds", 900.0))

    def social_session_active(
        self, *, person_id: str = "", social_space_id: str = "", now: float | None = None
    ) -> bool:
        """Is a conversation session still running for this person/space (§47/§48)?"""
        session = self._social_session
        if session is None:
            return False
        stamp = float(self._clock()) if now is None else float(now)
        if stamp - float(session.get("last_activity_at", 0.0)) >= self.session_timeout_seconds:
            self._social_session = None  # inactivity closes it (§91/§92)
            return False
        if person_id and str(session.get("person_id", "")) != person_id:
            return False
        if social_space_id:
            return str(session.get("social_space_id", "")) == social_space_id
        return True

    def social_session_snapshot(self) -> dict[str, Any] | None:
        """Read-only *copy* of the open interaction session (§46-§49), or None.

        A copy on purpose: WebUI read models must never be able to mutate the
        live session dict (that path belongs to ``touch_social_session`` /
        ``close_social_session``). ``person_name`` is resolved through the
        existing commitment label accessor — the session itself stores ids only.
        """
        session = self._social_session
        if session is None:
            return None
        person_id = str(session.get("person_id", ""))
        return {
            "person_id": person_id,
            "person_name": self.commitments.person_label(person_id) if person_id else "",
            "social_space_id": str(session.get("social_space_id", "")),
            "started_at": float(session.get("started_at", 0.0)),
            "last_activity_at": float(session.get("last_activity_at", 0.0)),
            "turns": int(session.get("turns", 0)),
            "interrupted": bool(session.get("interrupted", False)),
        }

    def touch_social_session(
        self, *, person_id: str, social_space_id: str, interrupted: bool = False
    ) -> dict[str, Any]:
        """Open or refresh the current session (counts only, no transcripts)."""
        now = float(self._clock())
        if not self.social_session_active(person_id=person_id, social_space_id=social_space_id):
            self._social_session = {
                "person_id": person_id,
                "social_space_id": social_space_id,
                "started_at": now,
                "turns": 0,
                "interrupted": False,
            }
        current = self._social_session
        assert current is not None  # just created above when it was absent
        session: dict[str, Any] = current
        session["last_activity_at"] = now
        session["turns"] = int(session.get("turns", 0)) + 1
        session["interrupted"] = bool(session.get("interrupted")) or interrupted
        return session

    def _social_session_blocks(self, event: Any) -> bool:
        """Should this interrupt be folded into the open session (Phase 16 §29)?

        True only while a session with the *same* person and social space is
        open: the first interaction establishes the pause, the rest of the
        conversation happens inside it.
        """
        person = self.persons.for_qq(str(event.actor_id)).person_id
        space = str(event.metadata.get("social_space_id", "") or "")
        return self.social_session_active(person_id=person, social_space_id=space)

    def close_social_session(self) -> str:
        """End the session explicitly (inactivity also ends it); returns the person."""
        session = self._social_session or {}
        self._social_session = None
        return str(session.get("person_id", ""))

    # ------------------------------------------------ Phase A: recent actions

    def _note_action_finished(self, action: ActionInstance) -> None:
        """Remember a finished action for the soft repetition penalty."""
        definition_id = str(getattr(action, "definition_id", "") or "")
        if not definition_id:
            return
        self._recent_actions.append(
            (definition_id, float(self._clock()), str(getattr(action, "space_id", "") or ""))
        )

    def _recency_band(self) -> str:
        """Discrete age band of the most recent finish ("" when nothing yet).

        Discrete on purpose: it is part of the decision-opportunity signature, so
        crossing a boundary re-opens a decision without deciding every tick.
        """
        if not self._recent_actions:
            return ""
        age = max(0.0, float(self._clock()) - max(item[1] for item in self._recent_actions))
        if age < RECENCY_FRESH_SECONDS:
            return "fresh"
        if age < RECENCY_RECENT_SECONDS:
            return "recent"
        if age < RECENCY_NORMAL_SECONDS:
            return "normal"
        return "stale"

    def _recency_penalty(self, definition: Any) -> float:
        """Soft score reduction because this action was just done (§A).

        A critical need cuts the penalty to ``RECENCY_CRITICAL_FACTOR`` so a real
        emergency still wins; the same place repeating adds a little extra.
        """
        definition_id = str(getattr(definition, "id", "") or "")
        if not definition_id or not self._recent_actions:
            return 0.0
        newest: tuple[str, float, str] | None = None
        for item in self._recent_actions:
            if item[0] != definition_id:
                continue
            if newest is None or item[1] > newest[1]:
                newest = item
        if newest is None:
            return 0.0
        age = max(0.0, float(self._clock()) - newest[1])
        if age < RECENCY_FRESH_SECONDS:
            penalty = RECENCY_PENALTY_FRESH
        elif age < RECENCY_RECENT_SECONDS:
            penalty = RECENCY_PENALTY_RECENT
        elif age < RECENCY_NORMAL_SECONDS:
            penalty = RECENCY_PENALTY_NORMAL
        else:
            return 0.0
        primary_space = ""
        spaces = list(getattr(definition, "spaces", []) or [])
        if spaces and spaces[0] != "*":
            primary_space = str(spaces[0])
        if primary_space and newest[2] and newest[2] == primary_space:
            penalty += RECENCY_SAME_SPACE_BONUS
        penalty = min(RECENCY_PENALTY_CAP, penalty)
        relief = dict(getattr(definition, "need_relief", {}) or {})
        critical_keys = {need.key for need in self.needs.critical()}
        if relief and critical_keys & set(relief):
            penalty *= RECENCY_CRITICAL_FACTOR
        return round(penalty, 4)

    async def _restore_recent_actions(self) -> None:
        """Rebuild the penalty history from the database (restart continuity)."""
        try:
            rows = await self.store.recent_finished_actions(limit=32)
        except Exception:  # noqa: BLE001 - history is best-effort
            return
        known = {action_id for action_id, _, _ in self._recent_actions}
        for definition_id, ended_at, space_id in rows:
            if definition_id and definition_id not in known:
                self._recent_actions.append((definition_id, float(ended_at), space_id))

    def decision_opportunity(self) -> str:
        """A deterministic identity for "this decision situation" (§8).

        Built from state the world already owns: the revision, the running
        instance, the critical need bands and the active goal. It is *control*
        state, not a fact — nothing is persisted and nothing reads it back into
        the world (§10).
        """
        goal = self.goals.active_goal()
        critical = ",".join(sorted(need.key for need in self.needs.critical()))
        instance = self.current_action.id if self.current_action is not None else ""
        # the goal's *dedupe key* (character|kind|target), never its uuid: the
        # signature must be reproducible for the same world (§49)
        goal_key = goal.dedupe_key if goal is not None else ""
        # Phase A: the recency band joins the identity — crossing fresh→recent→
        # normal re-opens one decision (the penalty decayed), while plain time
        # passing inside a band still suppresses re-decisions.
        band = self._recency_band()
        return f"{self.world_revision}|{instance}|{critical}|{goal_key}|{band}"

    def _tick_minutes(self) -> float:
        """Fallback step for a caller that passed no step (Phase 14.1 §11).

        Production never relies on it: the RuntimeScheduler always passes the
        real elapsed time. The ``tick_seconds`` bound here only caps how far a
        *manual* tick or a recovery step may move the world at once.
        """
        if self._last_tick <= 0:
            return max(1.0, float(self.config.tick_seconds) / 60.0)
        elapsed = max(0.0, (float(self._clock()) - self._last_tick) / 60.0)
        cap = max(1.0, float(self.config.tick_seconds) / 60.0 * 2)
        return max(1.0, min(cap, elapsed))

    # ------------------------------------------------------------ actions

    def _pet_food_available(self) -> bool:
        """Is there pet food in its bowl? (key + item both come from the seed)"""
        if not self._pet_food:
            return False
        key, item = self._pet_food
        return self.inventories.get(key).count(item) > 0

    # ------------------------------------------ mutation helpers (§6/§52)

    def take_item(
        self,
        inventory_key: str,
        item: str,
        *,
        quantity: int = 1,
        source: str,
        reason: str,
        correlation: str = "",
        causation_id: str = "",
    ) -> MutationResult:
        """Consume N items — the only sanctioned inventory-consumption path.

        Emits ITEM_CONSUMED per call and INVENTORY_DEPLETED when the
        container runs empty, with before/after mutations recorded (§53).
        """
        inventory = self.inventories.get(inventory_key)
        if inventory.count(item) < quantity:
            return MutationResult(ok=False, error="not_enough_items")
        before = inventory.count(item)
        inventory.take(item, quantity)
        after = inventory.count(item)
        mutation = self.mutations.record(
            StateMutation(
                target=f"inventory:{inventory_key}",
                field=item,
                before=before,
                after=after,
                source=source,
                reason=reason,
            )
        )
        consumed = self.events.publish(
            SandboxEventType.ITEM_CONSUMED,
            source=source,
            target=f"inventory:{inventory_key}",
            payload={"item": item, "quantity": quantity, "left": after},
            causation_id=causation_id,
            correlation_id=correlation,
        )
        event_ids = [consumed.event_id] if consumed else []
        depleted = None
        if inventory.count(item) <= 0:
            # *this item* ran out ("the last bottle" — Phase 7 Case A); the
            # payload also says whether the container itself is now empty
            depleted = self.events.publish(
                SandboxEventType.INVENTORY_DEPLETED,
                source=source,
                target=f"inventory:{inventory_key}",
                payload={"was": item, "container_empty": not inventory.items},
                causation_id=causation_id or (consumed.event_id if consumed else ""),
                correlation_id=correlation or (consumed.correlation_id if consumed else ""),
            )
            if depleted:
                event_ids.append(depleted.event_id)
        return MutationResult(ok=True, mutations=[mutation], event_ids=event_ids)

    def acquire_item(
        self,
        inventory_key: str,
        item: str,
        *,
        quantity: int = 1,
        source: str,
        reason: str,
        correlation: str = "",
        causation_id: str = "",
    ) -> MutationResult:
        """Counterpart of take_item: items enter the world (shopping effects)."""
        inventory = self.inventories.get(inventory_key)
        before = inventory.count(item)
        inventory.add(item, quantity)
        mutation = self.mutations.record(
            StateMutation(
                target=f"inventory:{inventory_key}",
                field=item,
                before=before,
                after=inventory.count(item),
                source=source,
                reason=reason,
            )
        )
        self.events.publish(
            SandboxEventType.ITEM_ACQUIRED,
            source=source,
            target=f"inventory:{inventory_key}",
            payload={"item": item, "quantity": quantity, "total": inventory.count(item)},
            causation_id=causation_id,
            correlation_id=correlation,
        )
        return MutationResult(ok=True, mutations=[mutation])

    def move_entity(
        self,
        *,
        entity_id: str,
        to_space: str,
        source: str,
        reason: str,
        correlation: str = "",
        causation_id: str = "",
    ) -> MutationResult:
        """Canonical movement (§9): validate, mutate, ENTITY_MOVED/REJECTED.

        Feature code must never assign ``character.location`` directly —
        this gate owns existence + reachability validation.
        """
        requested = self.events.publish(
            SandboxEventType.ENTITY_MOVE_REQUESTED,
            source=entity_id,
            target=to_space,
            payload={"reason": reason},
            causation_id=causation_id,
            correlation_id=correlation,
        )
        parent = causation_id or (requested.event_id if requested else "")
        if self.spaces.get(to_space) is None:
            self._record_rejected(
                target="character.location",
                field="location",
                source=source,
                reason="move_rejected:unknown_space",
            )
            self.events.publish(
                SandboxEventType.ENTITY_MOVE_REJECTED,
                source=entity_id,
                target=to_space,
                payload={"reason": "unknown_space"},
                causation_id=parent,
                correlation_id=correlation or (requested.correlation_id if requested else ""),
            )
            return MutationResult(ok=False, error="unknown_space")
        if to_space != self.character.location and not self._space_enterable(
            self.character.location, to_space
        ):
            self._record_rejected(
                target="character.location",
                field="location",
                source=source,
                reason="move_rejected:not_reachable",
            )
            self.events.publish(
                SandboxEventType.ENTITY_MOVE_REJECTED,
                source=entity_id,
                target=to_space,
                payload={"reason": "not_reachable"},
                causation_id=parent,
                correlation_id=correlation or (requested.correlation_id if requested else ""),
            )
            return MutationResult(ok=False, error="not_reachable")
        before = self.character.location
        self.character.location = to_space
        mutation = self.mutations.record(
            StateMutation(
                target="character.location",
                field="location",
                before=before,
                after=to_space,
                source=source,
                reason=reason,
            )
        )
        self.events.publish(
            SandboxEventType.ENTITY_MOVED,
            source=entity_id,
            target=to_space,
            payload={"from": before, "reason": reason},
            causation_id=parent,
            correlation_id=correlation or (requested.correlation_id if requested else ""),
        )
        return MutationResult(ok=True, mutations=[mutation])

    def _record_rejected(
        self, *, target: str, field: str, source: str, reason: str
    ) -> StateMutation:
        """§53: a refused change is auditable too (state untouched, ok=False)."""
        return self.mutations.record(
            StateMutation(
                target=target,
                field=field,
                before=None,
                after=None,
                source=source,
                reason=reason,
                ok=False,
            )
        )

    def set_character_field(
        self,
        field: str,
        value: Any,
        *,
        source: str,
        reason: str,
        correlation: str = "",
        causation_id: str = "",
    ) -> MutationResult:
        """Character scalar state (current_action_id / focus / …) — always recorded."""
        before = getattr(self.character, field, None)
        if before == value:
            return MutationResult(ok=True)
        setattr(self.character, field, value)
        mutation = self.mutations.record(
            StateMutation(
                target=f"character.{field}",
                field=field,
                before=before,
                after=value,
                source=source,
                reason=reason,
            )
        )
        self.events.publish(
            SandboxEventType.CHARACTER_FIELD_CHANGED,
            target=f"character.{field}",
            payload={"before": before, "after": value, "reason": reason},
            causation_id=causation_id,
            correlation_id=correlation,
        )
        return MutationResult(ok=True, mutations=[mutation])

    def update_social_space(
        self,
        space_id: str,
        *,
        presence: str = "",
        temperature_delta: float = 0.0,
        source: str,
        reason: str,
        correlation: str = "",
        causation_id: str = "",
    ) -> MutationResult:
        """Canonical social-space change: mutation → SOCIAL_SPACE_CHANGED.

        External influence (and anything else) must call this instead of
        assigning ``character_presence`` / ``social_temperature`` directly.
        """
        social = self.social_spaces.get(space_id)
        if social is None:
            return MutationResult(ok=False, error="unknown_social_space")
        mutations: list[StateMutation] = []
        if presence and social.character_presence != presence:
            before = social.character_presence
            social.character_presence = presence
            mutations.append(
                self.mutations.record(
                    StateMutation(
                        target=f"social_space:{space_id}",
                        field="character_presence",
                        before=before,
                        after=presence,
                        source=source,
                        reason=reason,
                    )
                )
            )
        if temperature_delta:
            before_t = float(social.social_temperature)
            after_t = max(0.0, min(1.0, before_t + temperature_delta))
            if after_t != before_t:
                social.social_temperature = after_t
                mutations.append(
                    self.mutations.record(
                        StateMutation(
                            target=f"social_space:{space_id}",
                            field="social_temperature",
                            before=before_t,
                            after=after_t,
                            source=source,
                            reason=reason,
                        )
                    )
                )
        if mutations:
            self.events.publish(
                SandboxEventType.SOCIAL_SPACE_CHANGED,
                target=space_id,
                payload={
                    "fields": [m.field for m in mutations],
                    "presence": social.character_presence,
                    "temperature": round(float(social.social_temperature), 4),
                    "reason": reason,
                },
                causation_id=causation_id,
                correlation_id=correlation,
            )
        return MutationResult(ok=True, mutations=mutations)

    def _space_enterable(self, from_space: str, to_space: str) -> bool:
        """Graph reachability (multi-hop: errands walk through the world)."""
        return self.spaces.is_reachable(from_space, to_space)

    def feed_pet(
        self, *, source: str, reason: str, correlation: str = "", causation_id: str = ""
    ) -> bool:
        """Case A tail: consume pet food, relieve hunger, emit PET_FED.

        Generic on the seed's (bowl inventory, food item) — no names here.
        """
        if self.pet_system is None or self.pet is None or not self._pet_food:
            return False
        key, item = self._pet_food
        taken = self.take_item(
            key,
            item,
            quantity=1,
            source=source,
            reason=reason,
            correlation=correlation,
            causation_id=causation_id,
        )
        if not taken.ok:
            return False
        before = self.pet.hunger
        self.pet_system.feed()
        self.mutations.record(
            StateMutation(
                target=f"pet:{self.pet.id}",
                field="hunger",
                before=before,
                after=self.pet.hunger,
                source=source,
                reason=reason,
            )
        )
        self.events.publish(
            SandboxEventType.PET_FED,
            source=source,
            target=self.pet.id,
            payload={"food": item, "hunger_after": self.pet.hunger},
            causation_id=(taken.event_ids[-1] if taken.event_ids else causation_id),
            correlation_id=correlation,
        )
        return True

    def apply_object_effect(
        self,
        effect_key: str,
        value: float,
        *,
        reason: str,
        correlation: str = "",
        causation_id: str = "",
    ) -> None:
        """Object-state effects emit OBJECT_STATE_CHANGED (§6)."""
        self.objects.apply_effect(effect_key, value)
        rest = effect_key.partition(":")[2]
        obj_id, _, obj_field = rest.partition(".")
        obj = self.objects.get(obj_id)
        self.events.publish(
            SandboxEventType.OBJECT_STATE_CHANGED,
            target=obj_id,
            payload={"field": obj_field, "value": obj.state.get(obj_field) if obj else None},
            causation_id=causation_id,
            correlation_id=correlation,
        )

    async def _complete_action(self) -> None:
        action = self.current_action
        if action is None:
            return
        definition = self.actions.definition(action)
        if definition is None:
            action.status = ActionStatus.completed
            self.current_action = None
            return

        # R-30: a pending invitation belongs to *its own* action instance, never to
        # "whatever she is doing now". A different act completing means that promise
        # can no longer be honoured — expire it (visibly) *before* the completion is
        # published, so this act keeps its own solo audience proof.
        invitation = self._accepted_invitation
        if (
            isinstance(invitation, dict)
            and str(invitation.get("instance_id", "") or "") != action.id
        ):
            await self._expire_accepted_invitation("superseded")

        correlation = f"act_{action.id}"
        if self._doorway is not None and self._doorway.get("instance_id") == action.id:
            # V35-04 G8: an action can only *finish where it happens*. If the walk out was
            # still pending (a direct caller completed it before the world ticked), the
            # second leg happens now — completion never happens from the hallway, and the
            # §30 walk home below then runs from the real place.
            pending, self._doorway = self._doorway, None
            self.move_entity(
                entity_id="character",
                to_space=str(pending.get("walk_to", "") or ""),
                source="character_action",
                reason=str(pending.get("action_id", "") or "doorway"),
                correlation=correlation,
            )
            action.detail = str(pending.get("detail", "") or "")
            self._log.info(
                "[Sandbox] doorway through on completion: %s (action=%s)",
                pending.get("walk_to"),
                pending.get("action_id", ""),
            )

        def apply() -> None:
            self.actions.finish(action, ActionStatus.completed)
            self._note_action_finished(action)
            # §11 (3.5): every effect below hangs off this event — one chain,
            # no orphan facts.
            applied = self.events.publish(
                SandboxEventType.ACTION_EFFECT_APPLIED,
                source="character",
                target=definition.id,
                payload={
                    "need_relief": definition.need_relief,
                    "need_cost": definition.need_cost,
                    "consumes": definition.consumes,
                    "purchase": definition.purchase,
                },
                correlation_id=correlation,
            )
            cause = applied.event_id if applied else ""

            def effect_context() -> dict[str, Any]:
                return {"correlation": correlation, "causation_id": cause}

            # consumption goes through the mutation path (ITEM_CONSUMED…)
            for inv_key, items in definition.consumes.items():
                for item, count in items.items():
                    if count > 0:
                        self.take_item(
                            inv_key,
                            item,
                            quantity=count,
                            source="character_action",
                            reason=definition.id,
                            **effect_context(),
                        )
                    elif count < 0:
                        # negative = "must exist, not consumed" (e.g. pet food)
                        pass
            # purchases are the counterpart: items enter the world through the
            # canonical acquisition path (ITEM_ACQUIRED + StateMutation). A
            # purchase never relieves a need — only eating/drinking does.
            for inv_key, items in definition.purchase.items():
                for item, count in items.items():
                    if count > 0:
                        self.acquire_item(
                            inv_key,
                            item,
                            quantity=count,
                            source="character_action",
                            reason=definition.id,
                            **effect_context(),
                        )
            # needs: relief and cost both go through adjust_need (§3.5)
            for key, amount in definition.need_relief.items():
                self.adjust_need(
                    key,
                    relieve=amount,
                    source="character_action",
                    reason=definition.id,
                    **effect_context(),
                )
            for key, amount in definition.need_cost.items():
                self.adjust_need(
                    key,
                    delta=amount,
                    source="character_action",
                    reason=definition.id,
                    **effect_context(),
                )
            for effect_key, value in definition.effects.items():
                if effect_key.startswith("object:"):
                    self.apply_object_effect(
                        effect_key,
                        value,
                        reason=definition.id,
                        **effect_context(),
                    )
                elif effect_key.startswith("inventory:"):
                    _, inv_key, item = effect_key.split(":", 2)
                    self.acquire_item(
                        inv_key,
                        item,
                        quantity=int(value),
                        source="character_action",
                        reason=definition.id,
                        **effect_context(),
                    )
                elif effect_key.startswith("pet:"):
                    # §18: generic pet effects — the seed decides what exists
                    self.feed_pet(
                        source="character_action",
                        reason=definition.id,
                        **effect_context(),
                    )
                elif effect_key.startswith("project:"):
                    name = effect_key.split(":", 1)[1]
                    self.update_project_progress(
                        name,
                        delta=float(value),
                        source="character_action",
                        reason=definition.id,
                        **effect_context(),
                    )
                elif effect_key.startswith("commission:"):
                    self._advance_commission(float(value))
            if resolve_destination(definition, self.spaces.ids()):
                # she walked home after the errand (§30: space affects behavior)
                self.move_entity(
                    entity_id="character",
                    to_space=self._default_location,
                    source="character_action",
                    reason=definition.id,
                    **effect_context(),
                )
            if definition.consumes:
                # eating/drinking from a container → she knows its stock now
                container = next(iter(definition.consumes), "")
                self.set_knowledge(
                    f"{container}_stock",
                    source="observation",
                    reason=definition.id,
                    **effect_context(),
                )
            # her staple drink ran out → replenishment awareness (Case B tail)
            if (
                self._fridge_key
                and self._drink_item
                and self.inventories.get(self._fridge_key).count(self._drink_item) == 0
            ):
                self.set_knowledge(
                    f"{self._fridge_key}_empty_{self._drink_item}",
                    source="observation",
                    reason=definition.id,
                    **effect_context(),
                )

        await self._transaction(apply, label=f"complete:{action.definition_id}")
        # Phase C: a finishing *trip step* is tagged, so the experience layer
        # can fold the individual purchases into the one trip episode
        trip_context = self._active_trip_step(action.id)
        completion_payload: dict[str, Any] = {
            "action_id": definition.id,
            "action_instance_id": action.id,
            "detail": action.detail,
            "reason": "natural_completion",
        }
        if trip_context is not None:
            completion_payload["trip_id"] = trip_context["trip_id"]
            completion_payload["trip_stop_index"] = trip_context["trip_stop_index"]
        # the completion's experiences reach the store right away (§28-1)
        self.events.publish(
            SandboxEventType.ACTION_COMPLETED,
            source="character",
            target=definition.id,
            payload=completion_payload,
            correlation_id=correlation,
        )
        await self._persist_deltas()
        await self._append_event(
            "action_completed",
            f"{definition.name}结束" + (f"（{action.detail}）" if action.detail else ""),
            source=EventSource.character_action,
            level=EventLevel.normal if definition.typical_minutes >= 20 else EventLevel.micro,
            reason="natural_completion",
        )
        self._notes.append(f"{definition.name}做完了")
        accepted = self._accepted_invitation
        shared_with: dict[str, Any] | None = None
        # R-30: honour the invitation only for the exact action instance it accepted.
        # Matching on the definition id alone let a stale promise attach this person
        # to a later, unrelated act of the same kind (the "挂名" risk).
        if accepted is not None and str(accepted.get("instance_id", "") or "") == action.id:
            self._accepted_invitation = None
            shared_with = dict(accepted)
            # §23: if exactly one open promise fits this activity, this *is* it
            matched, _why = self.commitments.match_shared_activity(
                str(shared_with.get("person_id", "")),
                definition.activity,
                now=float(self._clock()),
            )
            if matched is not None:
                shared_with["commitment_id"] = matched.commitment_id
        else:
            # Phase 9 §20: a promise she keeps on her own initiative is still a
            # shared activity — the commitment supplies the other party, so the
            # same fact (and therefore the same fulfilment rule) applies
            shared_with = self._commitment_step_shared(action, definition)
        if shared_with is not None:
            fact = SocialInteractionFact.create(  # §19: the activity *did* happen
                character_id=self.character_id,
                person_id=str(shared_with["person_id"]),
                interaction_type="shared_activity",
                source="character_action",
                timestamp=float(self._clock()),
                outcome="completed",
                external_ids=dict(shared_with.get("external_ids", {}) or {}),
                metadata={
                    # Phase 9 §20: what the activity was and how long it ran —
                    # a promise is only fulfilled by the real thing
                    "target_activity": str(shared_with.get("activity", "") or definition.activity),
                    "duration_minutes": round(
                        self.actions.elapsed_minutes(action, now=float(self._clock())), 2
                    ),
                    "time_hint": str(shared_with.get("time_hint", "") or ""),
                    # Phase 9.1 §10: the exact promise, when one is known
                    "commitment_id": str(shared_with.get("commitment_id", "") or ""),
                    # Phase 10 §4: which ActionInstance this episode really was
                    "action_id": definition.id,
                    "action_instance_id": action.id,
                },
            )
            task = asyncio.create_task(
                self.apply_social_interaction(
                    fact, correlation_id=str(shared_with.get("correlation", ""))
                )
            )
            self._track_background(task)
        self.current_action = None
        await self.store.save_action(action)
        await self._resume_interrupted()
        await self._sync_state()

    async def _expire_accepted_invitation(self, reason: str, *, instance_id: str = "") -> bool:
        """R-30: record an accepted invitation that can never be honoured.

        An invitation is a promise she made to someone. If the action it was for is
        interrupted, superseded or otherwise gone, dropping the dict silently would
        erase that promise from her world — the same class of harm as R-24's silent
        residue. So the expiry is always **visible three ways**: a bus event, an
        audit row, and a monotonic counter. The pending dict itself is cleared,
        because the proof it would suppress belongs to a different act now.

        ``instance_id`` narrows the call to "this is the very action that invitation
        was for"; a pending dict from before R-30 carries no instance id, so it can
        never match and is expired rather than honoured.
        """
        invitation = self._accepted_invitation
        if not isinstance(invitation, dict):
            return False
        bound = str(invitation.get("instance_id", "") or "")
        if instance_id and bound != instance_id:
            return False
        self._accepted_invitation = None
        self.invitation_expiries[reason] = self.invitation_expiries.get(reason, 0) + 1
        action_id = str(invitation.get("action_id", "") or "")
        self.events.publish(
            SandboxEventType.INVITATION_EXPIRED,
            source="runtime",
            target=action_id,
            payload={
                "person_id": str(invitation.get("person_id", "") or ""),
                "action_id": action_id,
                "action_instance_id": bound,
                "reason": reason,
            },
        )
        self._log.info(
            "[Sandbox] accepted invitation expired: reason=%s action=%s instance=%s total=%s",
            reason,
            action_id,
            bound,
            self.invitation_expiries[reason],
        )
        await self._append_event(
            "invitation_expired",
            f"答应下来的活动没做成（{reason}）",
            source=EventSource.system,
            level=EventLevel.normal,
            reason=reason,
        )
        return True

    def _commitment_step_shared(self, action: Any, definition: Any) -> dict[str, Any] | None:
        """The promise this completing action was honouring (Phase 9.1 §20-§23).

        Identity is the *step's action instance* — an empty instance id is a
        wildcard and is refused (Phase 7.1 discipline). The step may already be
        ``completed`` here because ACTION_COMPLETED is published first (§6), so
        only failed / skipped / blocked steps are excluded.
        """
        instance_id = str(getattr(action, "id", "") or "")
        for goal in self.goals.all():
            if goal.kind is not GoalKind.fulfill_commitment:
                continue
            if goal.status is not GoalStatus.active:
                continue
            step = goal.current_step
            if step is None or step.status not in (StepStatus.active, StepStatus.completed):
                continue
            if not instance_id or step.action_instance_id != instance_id:
                continue  # exact instance only — never a wildcard, never a guess
            commitment_id = str(goal.metadata.get("commitment_id", "") or goal.target_commitment)
            commitment = self.commitments.get(commitment_id)
            if commitment is None or not commitment.open:
                continue
            return {
                "person_id": commitment.person_id,
                "external_ids": {},
                "activity": commitment.target_activity or definition.activity,
                "time_hint": commitment.time_hint,
                "correlation": commitment.correlation_id,
                # §10: the exact promise — fulfilment needs no inference
                "commitment_id": commitment.commitment_id,
            }
        return None

    async def _resume_interrupted(self) -> str:
        """§15: pick the paused action back up — a *new* lifecycle, honestly.

        Skipped when a critical need now outranks the old plan (the context is
        dropped instead of pretending nothing happened). The remaining time is
        restored from the saved context, not re-rolled.
        """
        context = self._interrupted
        if context is None or not context.resumable:
            return ""
        self._interrupted = None
        if self.current_action is not None or self.needs.critical():
            return ""
        definition = self.actions.definitions.get(context.definition_id)
        if definition is None:
            return ""
        requested = self.events.publish(
            SandboxEventType.ACTION_REQUESTED,
            source="character",
            target=context.definition_id,
            payload={
                "reason": "resume_after_interrupt",
                "remaining_minutes": context.remaining_minutes,
            },
        )
        instance = await self._start_action(
            context.definition_id,
            reason=[f"resume:{context.interrupt_reason}"],
            duration_minutes=context.remaining_minutes,
        )
        if instance is None:
            return ""
        # §7/§9: resume creates a new lifecycle — the waiting goal step follows
        # and the new binding is persisted before this returns
        await self.goals.rebind_instance(
            context.definition_id,
            old_instance_id=context.action_id,
            new_instance_id=instance.id,
        )
        self.events.publish(
            SandboxEventType.ACTION_RESUMED,
            source="character",
            target=context.definition_id,
            payload={
                "remaining_minutes": round(context.remaining_minutes, 1),
                "interrupt_reason": context.interrupt_reason,
            },
            causation_id=requested.event_id if requested else "",
        )
        await self._append_event(
            "action_resumed",
            f"回到刚才没做完的{definition.name}",
            source=EventSource.character_action,
            level=EventLevel.micro,
            reason="resume_after_interrupt",
        )
        return context.definition_id

    async def _decide_and_apply(self, *, space_id: str) -> SandboxDecision:
        decision, trace = await self.engine.decide_next(
            space_id=space_id, current=self.current_action, asleep=self._is_asleep()
        )
        if decision.decision in ("switch", "interrupt") and decision.action_id:
            current_definition = self.current_action.definition_id if self.current_action else ""
            # Already doing the right thing (a critical need can re-fire every
            # tick): let it run to completion instead of restarting it.
            if (
                decision.action_id == current_definition
                and self.current_action is not None
                and not self.actions.is_due(self.current_action)
            ):
                return decision
            requested = self.events.publish(
                SandboxEventType.ACTION_REQUESTED,
                source="character",
                target=decision.action_id,
                payload={"space": space_id, "reason_codes": decision.reason_codes},
            )
            ok, reason = self.validator.validate(decision.action_id, space_id)
            if not ok:
                trace.factors.append(f"rejected:{reason}")
                self.events.publish(
                    SandboxEventType.ACTION_FAILED,
                    source="character",
                    target=decision.action_id,
                    payload={"reason": reason},
                    causation_id=requested.event_id if requested else "",
                )
                decision = SandboxDecision(
                    decision="continue",
                    action_id=decision.action_id,
                    reason_codes=["validator_rejected", reason],
                )
            else:
                await self._start_action(decision.action_id, reason=decision.reason_codes[:1])
        if self.current_action is not None:
            definition = self.actions.definition(self.current_action)
            if (
                decision.decision == "extend"
                and definition is not None
                and self.actions.can_extend(self.current_action, definition)
            ):
                extra = self.actions.extend(self.current_action, definition)
                if extra:
                    trace.factors.append(f"extended:{int(extra)}m")
        await self.store.append_trace(trace)
        return decision

    async def _start_action(
        self,
        action_id: str,
        *,
        reason: list[str] | None = None,
        space_id: str | None = None,
        duration_minutes: float | None = None,
        detail: str = "",
    ) -> ActionInstance | None:
        definition = self.actions.definitions.get(action_id)
        if definition is None:
            return None
        # V35-03 D22 hard gate: candidate filtering keeps an infeasible action out of
        # the selector, but goal steps and external requests call this method
        # directly — so the same rule is enforced here. A goal step then fails
        # visibly ("action_not_started") instead of walking out with an empty bag.
        refusal = infeasible_reason(definition, self.objects)
        if refusal:
            self._log.info("[Sandbox] action %s not started: %s (infeasible)", action_id, refusal)
            return None
        target_space = space_id or self._space_for(definition)
        urgency = max(
            (self.needs.pressure(key) for key in definition.need_relief),
            default=0.0,
        )
        # V35-03 D15: the walk target is resolved against the *live* space set, not
        # the compiled seed — a restored world can lack a space the bible declares.
        destination = resolve_destination(definition, self.spaces.ids())
        destination_dropped = bool(
            (definition.destination or definition.destination_alternatives) and not destination
        )
        if destination:
            target_space = destination
        # V35-04 G8: the doorway splits the *walk*, never the destination check. A start
        # that could never reach its space must fail here and now — a goal step has to
        # see the failure at start, or it would hang waiting for an outcome that never
        # comes (the doorway leg is reachable, the destination is not).
        if target_space not in self.spaces.ids():
            self._refuse_start(action_id, target_space, "unknown_space")
            return None
        if target_space != self.character.location and not self._space_enterable(
            self.character.location, target_space
        ):
            self._refuse_start(action_id, target_space, "not_reachable")
            return None
        # V35-04 G8: `door 门（玄关）：外出必经`. A walk that crosses the home/outside
        # threshold is two legs, and the doorway is a place she is actually in for a
        # full tick — 3 × 7 days of deterministic simulation printed `entrance` **zero**
        # times, which is exactly why 垃圾袋/门/快递盒 (OB8/OB11/OB12) could never show up.
        #
        # Only the *walk* is deferred (never the action): the instance keeps its own
        # identity from this moment on, so goal steps, trip bookkeeping and the effect
        # timeline are untouched — she simply stands in the hall for this tick and the
        # street starts on the next one.
        crossing = self._crosses_threshold(target_space)
        # R-30: if she is starting something while an *older* accepted invitation is
        # still pending for an action that is no longer the current one, that promise
        # cannot be honoured any more — record it before it silently suppresses the
        # next completion's audience proof.
        pending_invitation = self._accepted_invitation
        if isinstance(pending_invitation, dict) and (
            self.current_action is None
            or self.current_action.id != str(pending_invitation.get("instance_id", "") or "")
        ):
            await self._expire_accepted_invitation("superseded")
        if self._doorway is not None and not str(self._doorway.get("instance_id", "")):
            # a pending walk home is superseded by whatever she does next — otherwise
            # the next tick would drag her back to the doorway mid-errand
            self._doorway = None
        if crossing and self.spaces.get(DOORWAY_SPACE) is None:
            self._log.info(
                "[Sandbox] no doorway in this world: walking straight to %s", target_space
            )
            crossing = False
        instance = self.actions.start(
            definition,
            space_id=target_space,
            reason_code=(reason[0] if reason else "decision"),
            urgency=urgency,
            duration_minutes=duration_minutes,
            detail=detail,
        )
        correlation = f"act_{instance.id}"
        walk_to = target_space
        if crossing:
            walk_to = DOORWAY_SPACE
            outgoing = bool(self.spaces.is_home(str(self.character.location)))
            self._doorway = {
                "walk_to": target_space,
                "action_id": action_id,
                "instance_id": instance.id,
                "detail": instance.detail,
                # the errand's own clock starts when she *arrives*: the doorway dwell
                # must not eat into shopping time, or a short errand would be due the
                # moment she reaches the shop and the destination row would vanish.
                "opened_at": float(self._clock()),
            }
            instance.detail = (
                f"出门路上（去{self.spaces.name(target_space)}）" if outgoing else "回家的路上"
            )
        # §9/remediation: movement first, through the canonical gate only —
        # a rejected move fails the action instead of teleporting her there.
        if walk_to != self.character.location:
            moved = self.move_entity(
                entity_id="character",
                to_space=walk_to,
                source="character_action",
                reason=action_id,
                correlation=correlation,
            )
            if moved.ok and crossing:
                # V35-04 G8: visible in the log, not only inferable from a location row
                self._log.info(
                    "[Sandbox] doorway open: %s (to=%s action=%s)",
                    DOORWAY_SPACE,
                    target_space,
                    action_id,
                )
            if not moved.ok:
                instance.status = ActionStatus.blocked
                self.events.publish(
                    SandboxEventType.ACTION_FAILED,
                    source="character",
                    target=action_id,
                    payload={"reason": f"move_rejected:{moved.error}", "space": target_space},
                    correlation_id=correlation,
                )
                self._log.warning(
                    "[Sandbox] action %s not started: cannot reach %s (%s)",
                    action_id,
                    target_space,
                    moved.error,
                )
                return None
        await self._transaction(
            lambda: setattr(self, "current_action", instance), label=f"start:{action_id}"
        )
        self.set_character_field(
            "current_action_id",
            instance.id,
            source="character_action",
            reason=action_id,
            correlation=correlation,
        )
        self.events.publish(
            SandboxEventType.ACTION_STARTED,
            source="character",
            target=action_id,
            payload={
                "action_id": action_id,
                "action_instance_id": instance.id,
                "space": target_space,
                "detail": instance.detail,
                # V35-04 G8: the doorway leg is visible in the audit trail
                "walk_via": DOORWAY_SPACE if crossing else "",
                # V35-03 D15: visible, not silent, when the world cannot offer the
                # authored destination (she then just does it where she stands)
                "destination_dropped": destination_dropped,
            },
            correlation_id=correlation,
        )
        await self.store.save_action(instance)
        await self._sync_state()
        if definition.typical_minutes >= 20:
            await self._append_event(
                "action_started",
                f"开始{definition.name}" + (f"（{instance.detail}）" if instance.detail else ""),
                source=EventSource.character_action,
                level=EventLevel.micro,
                reason=instance.reason_code,
            )
            narrate().world(
                f"{definition.name}" + (f"·{instance.detail}" if instance.detail else ""),
                detail=f"在{self.spaces.name(target_space)}",
            )
        return instance

    def _space_for(self, definition: ActionDefinition) -> str:
        if "*" in definition.spaces:
            return self.character.location
        if self.character.location in definition.spaces:
            return self.character.location
        # Deliberately the compiled choice: if this world lacks that room the move is
        # rejected and the caller learns it (a purchase must not happen at home just
        # because the shop is missing). Destinations are the case that *is* re-resolved
        # against the live world — see resolve_destination / D15.
        return definition.spaces[0] if definition.spaces else self.character.location

    def _refuse_start(self, action_id: str, space: str, reason: str) -> None:
        """§9: a start that can never reach its space fails here, auditably.

        Same rejection ``move_entity`` would produce (rejected mutation + event + failed
        action), just decided before the walk begins. Used for a missing space and for an
        unreachable one, so the doorway can never turn "this errand is impossible" into
        "she stands in the hall for a tick".
        """
        self._record_rejected(
            target="character.location",
            field="location",
            source="character_action",
            reason=f"move_rejected:{reason}",
        )
        self.events.publish(
            SandboxEventType.ENTITY_MOVE_REJECTED,
            source="character",
            target=space,
            payload={"reason": reason},
        )
        self.events.publish(
            SandboxEventType.ACTION_FAILED,
            source="character",
            target=action_id,
            payload={"reason": f"move_rejected:{reason}", "space": space},
        )
        self._log.warning(
            "[Sandbox] action %s not started: cannot reach %s (%s)", action_id, space, reason
        )

    # ------------------------------------------------- doorway (V35-04 G8)

    def _space_is_home(self, space_id: str) -> bool:
        """Is this space on the home side of the threshold?

        Read from the **bible's** space table (compiled into the seed), never from the
        restored snapshot's ``private`` flag: the baseline fixture in this project marks
        走廊/电梯/小区 as ``private=True``, so a snapshot-derived answer calls every space
        "home" and no threshold is ever crossed. Chief's rule for this gate says the same
        thing — ownership comes from the bible's ``Spaces``, not from runtime state.
        """
        for space in self.seed.spaces:
            if space.id == space_id:
                return str(space.kind) not in ("outdoor", "shop", "transit")
        return False

    def _crosses_threshold(self, target_space: str) -> bool:
        """Does walking to ``target_space`` cross the home/outside threshold?"""
        here = str(getattr(self.character, "location", "") or "")
        if not here or not target_space or here == target_space:
            return False
        if here == DOORWAY_SPACE or target_space == DOORWAY_SPACE:
            return False  # already in the doorway, or walking to it on purpose
        return self._space_is_home(here) != self._space_is_home(target_space)

    # ------------------------------------------------------- external events

    # ---------------------------------------------- external world (§4-§13)

    def _bump_world_revision(self, mutation: Any) -> None:
        # relationship/social bookkeeping is audited like anything else, but it
        # cannot change what an action requires or does — it never touches the
        # world revision; the cognitive line is bumped once per *change* by its
        # owner (Phase 8.1 §13-§16)
        if not getattr(mutation, "affects_world", True):
            return
        self.world_revision += 1

    def note_cognitive_change(self, *, reason: str = "") -> None:
        """One thing the character *learned* (§13) — one bump, whatever it moved.

        A relationship fact that shifts four dimensions is still a single
        change; the callers are the owners of the cognitive line (today: the
        relationship engine) so the counting stays in one place.
        """
        self.cognitive_revision += 1
        if reason:
            self._log.debug("[Sandbox] cognitive revision %d (%s)", self.cognitive_revision, reason)

    # ---------------------------------------------------- goal layer (§7)

    def _on_goal_facts(self, event: Any) -> None:
        """Bus handler: world facts advance/complete goals (sync; flushed later)."""
        payload = event.payload
        if event.event_type is SandboxEventType.ACTION_COMPLETED:
            self.goals.on_action_completed(
                str(event.target_entity_id),
                action_instance_id=str(payload.get("action_instance_id", "") or ""),
            )
        elif event.event_type is SandboxEventType.PET_FED:
            self.goals.on_pet_fed(pet_id=str(event.target_entity_id))
        elif event.event_type is SandboxEventType.ITEM_ACQUIRED:
            self.goals.on_item_acquired(
                inventory_key=str(event.target_entity_id).replace("inventory:", ""),
                item=str(payload.get("item", "")),
                total=int(payload.get("total", 0) or 0),
            )

    def _active_trip_step(self, action_instance_id: str) -> dict[str, Any] | None:
        """Phase C: is this finishing instance the current step of an open
        shopping_trip? Returns its trip identity, or None for every ordinary
        action (which must keep its own standalone experience)."""
        if not action_instance_id:
            return None
        for goal in self.goals.all():
            if goal.kind is not GoalKind.shopping_trip:
                continue
            if goal.status is not GoalStatus.active:
                continue  # only the trip that is actually running tags its steps
            step = goal.current_step
            if step is None or step.action_instance_id != action_instance_id:
                continue
            if step.status not in (StepStatus.pending, StepStatus.active):
                continue
            trip_id = str(goal.metadata.get("trip_id", "") or "")
            if not trip_id:
                continue
            result = dict(step.result or {})
            return {
                "trip_id": trip_id,
                "trip_stop_index": int(result.get("trip_stop_index", -1) or -1),
            }
        return None

    def restock_actions(self, inventory_key: str, item: str) -> list[Any]:
        """Owned actions that replenish (key, item) — seed-derived.

        This is the whole definition of "restockable" (§10): if no action in
        this world adds the item back, it simply is not a goal. Two canonical
        sources count — an explicit ``purchase`` (Phase B: shopping buys stock)
        and a legacy positive ``effects`` gain; the reported quantity is the
        purchase count / effect gain.
        """
        result = []
        for action_id, definition in self.actions.definitions.items():
            quantity = int(definition.purchase.get(inventory_key, {}).get(item, 0) or 0)
            if quantity <= 0:
                gain = float(
                    definition.effects.get(f"inventory:{inventory_key}:{item}", 0.0) or 0.0
                )
                quantity = int(gain)
            if quantity > 0:
                result.append((action_id, definition, quantity))
        return result

    def pet_care_actions(self) -> list[Any]:
        """Owned actions that act on the pet (effects key ``pet:*``)."""
        return [
            (action_id, definition)
            for action_id, definition in self.actions.definitions.items()
            if any(key.startswith("pet:") for key in definition.effects)
        ]

    def project_actions(self, project_id: str) -> list[Any]:
        """Owned actions that advance this project (effects key ``project:<id>``)."""
        needle = f"project:{project_id}"
        return [
            (action_id, definition)
            for action_id, definition in self.actions.definitions.items()
            if needle in definition.effects
        ]

    def commitment_actions(self, activity: str) -> list[Any]:
        """Owned actions that can honour an activity (Phase 9 §15).

        The world decides: an activity no action can engage simply has no
        step, and the bridge then has nothing to schedule.
        """
        if not activity:
            return []
        return [
            (action_id, definition)
            for action_id, definition in self.actions.definitions.items()
            if definition.activity == activity
        ]

    def goal_precheck(self, goal: Any) -> str:
        """Phase 9 §37/§38: "" when the goal may run, else the stale reason."""
        ok, reason = self.commitment_bridge.validate(goal)
        return "" if ok else reason

    def _invitation_candidates(self, activity: str, *, from_core: bool) -> list[DecisionCandidate]:
        """The legal options for an activity invitation — world-derived (§5).

        Priorities encode the *trigger's* strength (a core friend's invitation
        outranks continuing; a stranger's does not), so the deterministic
        fallback needs no model to stay in character.
        """
        candidates: list[DecisionCandidate] = []
        if self.current_action is not None:
            definition = self.actions.definition(self.current_action)
            label = definition.name if definition is not None else "正在做的事"
            candidates.append(
                DecisionCandidate(
                    candidate_id="continue_current_action",
                    kind=CandidateKind.continue_current,
                    label=f"继续{label}",
                    reason="keep_running_action",
                    priority=0.5,
                )
            )
        action_id = self._action_for_activity(activity)
        if action_id:
            definition = self.actions.definitions[action_id]
            requirements: list[str] = []
            allowed, rule_reason = self.rules.allows_action(definition.id)
            if not allowed:
                requirements.append(rule_reason or "rule_blocked")
            if not self.engine._objects_available(definition):  # noqa: SLF001
                requirements.append("objects_unavailable")
            if not self.inventories.can_consume(definition.consumes):
                requirements.append("requirements_unmet")
            if not self.engine._requirements_met(definition):  # noqa: SLF001
                requirements.append("requirements_unmet")
            candidates.append(
                DecisionCandidate(
                    candidate_id=f"action:{action_id}",
                    kind=CandidateKind.action,
                    action_id=action_id,
                    label=definition.name,
                    reason="accept_invitation" if from_core else "join_activity",
                    requirements=requirements,
                    priority=0.85 if from_core else 0.6,
                )
            )
        candidates.append(
            DecisionCandidate(
                candidate_id="postpone_invitation",
                kind=CandidateKind.postpone,
                label="先不理会，按原计划来",
                reason="keep_own_plan",
                priority=0.4,
            )
        )
        return candidates

    async def _run_invitation_decision(
        self,
        *,
        activity: str,
        from_core: bool,
        actor: str,
        reason_code: str,
        received_id: str,
        correlation: str,
        hint_text: str = "",
        audience: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """§14: invitation → decision pipeline → (maybe) interrupt + action.

        Thin orchestration only: the coordinator decides and validates, this
        method executes the accepted outcome through the normal action path.
        """
        candidates = self._invitation_candidates(activity, from_core=from_core)
        relationship = await self.relationship_for(actor)
        context = {
            "world": self.context().get("state_line", ""),
            "mode": self.modes.prompt_line(),
            "needs": self.needs.summary_line(),
            "goal": self.context().get("goal", ""),
            "invitation": {"actor": actor, "activity": activity, "reason": reason_code},
            "relationship": self.relationships_dyn.describe(relationship) if relationship else "",
        }
        if relationship is not None:
            # §21/§22: closeness nudges *desirability* — the gate still decides
            bonus = min(0.15, relationship.closeness * 0.15 + relationship.trust * 0.05)
            for candidate in candidates:
                if candidate.kind is CandidateKind.action:
                    candidate.priority = min(1.0, candidate.priority + bonus)
        outcome = await self.decisions.decide(
            trigger=DecisionTrigger.external_invitation,
            candidates=candidates,
            correlation_id=correlation,
            causation_id=received_id,
            context=context,
        )
        result: dict[str, Any] = {
            "interrupt": False,
            "decision": outcome.model_dump(),
        }
        if not outcome.accepted or outcome.kind != CandidateKind.action.value:
            # §19/§20: declining is a fact of its own (a small comfort dip)
            self._record_invitation_outcome(
                actor=actor,
                declined=True,
                correlation=correlation,
                causation=received_id,
                activity=activity,
                hint_text=hint_text,
                audience=audience,
            )
            return result
        self.events.publish(
            SandboxEventType.ACTION_REQUESTED,
            source="character",
            target=outcome.action_id,
            payload={"reason": f"decision:{outcome.source}", "space": self.character.location},
            causation_id=received_id,
            correlation_id=correlation,
        )
        if self.current_action is not None:
            await self._interrupt_action(reason_code, resumable=True)
        started = await self._start_action(outcome.action_id, reason=[f"decision:{outcome.source}"])
        if started is None:
            return result
        # §19/§33: acceptance is recorded, the shared activity only after it runs
        self._record_invitation_outcome(
            actor=actor,
            declined=False,
            correlation=correlation,
            causation=received_id,
            activity=activity,
            hint_text=hint_text,
            audience=audience,
        )
        person = self.persons.for_qq(actor)
        # R-30: a new acceptance replaces any older pending promise — that older one
        # is expired *visibly* rather than overwritten in silence.
        await self._expire_accepted_invitation("replaced")
        self._accepted_invitation = {
            "person_id": person.person_id,
            "external_ids": dict(person.external_ids),
            "action_id": outcome.action_id,
            # R-30: the *instance*, not just the definition — this is what makes
            # "the act she agreed to" distinguishable from a later same-kind act.
            "instance_id": str(started.id),
            "correlation": correlation,
            # Phase 9 §36: the wording that may or may not contain an arrangement
            "time_hint": hint_text[:120],
        }
        result["interrupt"] = True
        result["action"] = outcome.action_id
        self.events.publish(
            SandboxEventType.WORLD_EXTERNAL_INFLUENCE,
            source="external",
            target=outcome.action_id,
            payload={
                "actor": actor,
                "semantic_kind": "activity_invitation",
                "reason": reason_code,
                "decision_source": outcome.source,
            },
            causation_id=received_id,
            correlation_id=correlation,
        )
        return result

    def _record_invitation_outcome(
        self,
        *,
        actor: str,
        declined: bool,
        correlation: str,
        causation: str,
        activity: str = "",
        hint_text: str = "",
        audience: dict[str, str] | None = None,
    ) -> None:
        person = self.persons.for_qq(actor)
        fact = SocialInteractionFact.create(
            character_id=self.character_id,
            person_id=person.person_id,
            interaction_type="invitation_declined" if declined else "invitation_accepted",
            source="character_decision",
            timestamp=float(self._clock()),
            outcome="declined" if declined else "accepted",
            significance=InteractionSignificance.meaningful,
            external_ids=dict(person.external_ids),
            metadata={
                # Phase 9 §35: the detector reads the *fact*, never the chat
                "target_activity": activity,
                "time_hint": hint_text[:120],
                # R-18c：这桩答应发生在哪个受众里（群 / 某个私聊）。
                "audience": dict(audience or {}),
            },
        )
        task = asyncio.create_task(
            self.apply_social_interaction(fact, correlation_id=correlation, causation_id=causation)
        )
        self._track_background(task)

    def _activity_index(self) -> set[str]:
        """Activities this world can engage — read from ActionDefinition (§18).

        No id→activity mapping lives here: the seed's action templates declare
        ``activity`` and the runtime only aggregates what it finds.
        """
        return {
            definition.activity
            for definition in self.actions.definitions.values()
            if definition.activity
        }

    def _action_for_activity(self, activity: str) -> str:
        """First owned action that declares this activity (seed-driven)."""
        if not activity:
            return ""
        for action_id, definition in self.actions.definitions.items():
            if definition.activity == activity:
                return action_id
        return ""

    async def submit_external(self, event: ExternalWorldEvent) -> bool:
        """Queue an outside fact (§9). Duplicate event_ids are refused (§19)."""
        accepted = self.external_queue.push(event)
        if accepted:
            await self._persist_external_state()
        return accepted

    async def wakeup(self) -> list[dict[str, Any]]:
        """§8: evaluate queued external events *now* instead of waiting for tick.

        Drains highest-urgency-first; each event flows through the same
        influence pipeline. Never mutates state directly — every effect goes
        through the Phase 2 mutation/event spine.
        """
        # Phase 14 §35: the same serialization point as ``tick`` — the two
        # entry points take turns, so no reader ever sees a half-updated world
        async with self._world_lock:
            return await self._drain_external_locked()

    async def ingest_external(self, event: ExternalWorldEvent) -> dict[str, Any] | None:
        """Return the influence for this event without another lane/tick taking its result."""
        async with self._world_lock:
            if not await self.submit_external(event):
                return None
            results = await self._drain_external_locked()
            return next(
                (result for result in results if result.get("event_id") == event.event_id), None
            )

    async def _drain_external_locked(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        while event := self.external_queue.pop():
            results.append(await self._process_external(event))
        if results:
            await self._persist_external_state()
        return results

    async def handle_external(self, event: ExternalEvent) -> dict[str, Any]:
        """Phase-2 compatibility entry: adapt → same pipeline as ``wakeup``."""
        world_event = from_legacy_event(event)
        self.external_queue.note_processed(world_event.event_id)
        result = await self._process_external(world_event)
        event.handled = True
        return result

    async def notify(self, event: ExternalEvent) -> dict[str, Any]:
        """Legacy alias: submit → immediate wakeup (Phase 3 semantics)."""
        world_event = from_legacy_event(event)
        queued = await self.submit_external(world_event)
        if not queued:
            return {"queued": False, "reason": "duplicate_event"}
        results = await self.wakeup()
        return results[0] if results else {"queued": True}

    # ------------------------------------------------------ the pipeline

    async def _process_external(self, event: ExternalWorldEvent) -> dict[str, Any]:
        """Influence → (wake/interrupt) → existing Action/Mutation spine (§7)."""
        definition = self.actions.definition(self.current_action)
        decision = self.influence.evaluate(
            event,
            available_activities=self._activity_index(),
            has_action=self.current_action is not None,
            interruptibility=definition.interruptibility if definition else 1.0,
        )
        received = self.events.publish(
            SandboxEventType.EXTERNAL_EVENT_RECEIVED,
            source=event.source.value,
            target=event.actor_id,
            payload={
                "event_type": event.event_type,
                "semantic_kind": event.semantic_kind,
                "urgency": event.urgency.value,
                "influence": decision.action.value,
                "reason": decision.reason_code,
                "content": event.content[:80],
                # R-28：稳定定位键（QQ 侧是 qq_<message_id>）。删除消息时按它摘除
                # 这条 payload 里的原话切片，不靠文本匹配。
                "source_event_id": str(getattr(event, "event_id", "") or ""),
            },
            correlation_id=event.correlation_id,
        )
        correlation = received.correlation_id if received else ""
        result: dict[str, Any] = {
            "meaning": legacy_meaning(event),
            "reason": decision.reason_code,
            "interrupt": False,
            "why": decision.reason_code,
            "influence": decision.action.value,
            "event_id": event.event_id,
        }
        if decision.action is InfluenceAction.REJECT:
            self.events.publish(
                SandboxEventType.EXTERNAL_EVENT_REJECTED,
                source=event.source.value,
                target=event.actor_id,
                payload={"reason": decision.reason_code, "semantic_kind": event.semantic_kind},
                causation_id=received.event_id if received else "",
                correlation_id=correlation,
            )
            await self._trace_external(event, decision, correlation)
            return result

        # accepted: the outside fact becomes a stimulus (§52 — never a command)
        pending_social = self._apply_influence_effects(event, decision, correlation)
        if pending_social:
            # §19A: the fact *this* event produced lands before any decision it
            # triggers is built — an invitation decision must see the newest
            # trust/closeness (the world revision is untouched by it, so this is
            # the only ordering that makes the context true)
            await asyncio.gather(*pending_social, return_exceptions=True)

        if decision.action is InfluenceAction.INTERRUPT and self._social_session_blocks(event):
            # Phase 16 §29/§90: a conversation session is already open with this
            # person/space — the message is handled *inside* it (facts + reply)
            # instead of pausing the world again (no nested interruptions §28)
            self.events.publish(
                SandboxEventType.SOCIAL_INTERRUPT_SUPPRESSED,
                source=event.source.value,
                target=event.actor_id,
                payload={
                    "reason": "social_session_active",
                    "semantic_kind": event.semantic_kind,
                    "space": str(event.metadata.get("social_space_id", "") or ""),
                },
                causation_id=received.event_id if received else "",
                correlation_id=correlation,
            )
            result["interrupt"] = False
            result["reason"] = "social_session_active"
        elif decision.action is InfluenceAction.INTERRUPT:
            # §14: the influence layer says "this matters"; the decision layer
            # (candidates → gate → model → validator) decides what happens.
            outcome = await self._run_invitation_decision(
                activity=decision.target_activity,
                from_core=event.actor_relationship == "core_friend",
                actor=event.actor_id,
                reason_code=decision.reason_code,
                received_id=received.event_id if received else "",
                correlation=correlation,
                hint_text=str(event.content or ""),
                audience=self.qq_audience(event.metadata, event.actor_id),
            )
            result["interrupt"] = bool(outcome.get("interrupt"))
            result["decision"] = outcome.get("decision")
            if outcome.get("action"):
                result["action"] = outcome["action"]
            if result["interrupt"]:
                self.touch_social_session(
                    person_id=self.persons.for_qq(str(event.actor_id)).person_id,
                    social_space_id=str(event.metadata.get("social_space_id", "") or ""),
                    interrupted=True,
                )
        elif (
            decision.action is InfluenceAction.WAKE
            and self.current_action is None
            and self.phase in (SandboxPhase.running, SandboxPhase.degraded)
        ):
            # §8: the wake is the *evaluation*, not a forced action; the
            # deterministic decision engine still chooses what (if anything).
            await self._decide_and_apply(space_id=self.character.location)

        await self._trace_external(event, decision, correlation)
        return result

    def _apply_influence_effects(
        self, event: ExternalWorldEvent, decision: Any, correlation: str
    ) -> list[Any]:
        """Non-action consequences of an accepted external fact.

        Returns the social tasks this event started, so a decision triggered by
        the *same* event can let them land first (§19A); everything else stays
        asynchronous (§19B).
        """
        pending: list[Any] = []
        if event.source is ExternalSource.qq:
            self._private_chat_until = float(self._clock()) + 1800.0
            familiar = bool(
                event.metadata.get("familiar", event.actor_relationship == "core_friend")
            )
            task = self._record_qq_interaction(event, familiar=familiar)
            if task is not None:
                pending.append(task)
            self._adjust_need(
                "social_need",
                -0.08 if familiar else -0.04,
                source=event.source.value,
                reason="external_stimulus",
            )
            self._touch_social_space(
                str(event.metadata.get("social_space_id", "") or ""),
                str(event.metadata.get("group_id", "") or ""),
            )
        if event.event_type == "delivery_arrived":
            package_id = next(
                (obj.id for obj in self.objects.all() if obj.id.startswith("package")),
                "",
            )
            if package_id:
                self.apply_object_effect(
                    f"object:{package_id}.present",
                    1.0,
                    reason="delivery_arrived",
                    correlation=correlation,
                )
            self._adjust_need(
                "household_maintenance",
                0.05,
                source=event.source.value,
                reason="delivery_arrived",
            )
        return pending

    @staticmethod
    def qq_audience(metadata: Any, actor: str = "") -> dict[str, str]:
        """The QQ audience a fact happened in: one group, or one private chat.

        R-18c：承诺必须绑创建受众。这里只从运输层事实里读（群号 / 会话 id），
        读不出就返回空 —— 空表示"受众未知"，由读取侧按不渲染处理，绝不默认私聊。
        """
        meta = dict(metadata or {}) if isinstance(metadata, dict) else {}
        group_id = str(meta.get("group_id", "") or "")
        if not group_id:
            space = str(meta.get("social_space_id", "") or "")
            if space.startswith("qq:"):
                group_id = space[3:]
        if group_id:
            return {"kind": "group", "group_id": group_id}
        if actor:
            return {"kind": "private", "user_id": str(actor)}
        return {}

    def _record_qq_interaction(self, event: Any, *, familiar: bool) -> Any:
        """QQ message → deterministic SocialInteractionFact (§9/§17/§18).

        Trivial small talk is classified as such and moves nothing; an
        invitation becomes a ``game_invitation`` fact — never a bond by itself
        (§19/§33: the invite is not the acceptance). Returns the task so the
        caller can settle it before a decision built from the same event (§19A).
        """
        person = self.persons.for_qq(
            event.actor_id, display_name=str(event.metadata.get("display_name", "") or "")
        )
        interaction_type = (
            "game_invitation"
            if event.semantic_kind in ("game_invitation", "activity_invitation")
            else "message_received"
        )
        significance = classify_significance(
            event.content, interaction_type=interaction_type, core_person=familiar
        )
        fact = SocialInteractionFact.create(
            character_id=self.character_id,
            person_id=person.person_id,
            interaction_type=interaction_type,
            source="qq",
            timestamp=float(event.timestamp or self._clock()),
            social_space_id=str(event.metadata.get("social_space_id", "") or ""),
            significance=significance,
            external_ids=dict(person.external_ids),  # real handles, never the id
            metadata={
                "display_name": person.display_name,
                # R-18c：这条事实发生在哪个受众里，承诺据此绑定（缺失=未知=不渲染）
                "audience": self.qq_audience(event.metadata, event.actor_id),
            },
        )
        task = asyncio.create_task(  # background unless a decision needs it (§19A)
            self.apply_social_interaction(fact, correlation_id=event.correlation_id or "")
        )
        self._track_background(task)
        return task

    def _track_background(self, task: Any) -> None:
        tasks = getattr(self, "_social_tasks", None)
        if tasks is None:
            tasks = set()
            self._social_tasks = tasks
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def wait_social(self) -> None:
        """Test/shutdown helper: let pending interaction facts land."""
        tasks = getattr(self, "_social_tasks", None)
        if tasks:
            await asyncio.gather(*list(tasks), return_exceptions=True)

    async def _trace_external(
        self, event: ExternalWorldEvent, decision: Any, correlation: str
    ) -> None:
        await self.store.append_trace(
            DecisionTrace(
                ts=float(self._clock()),
                kind="external_event",
                summary=(event.content or event.event_type)[:80],
                reason_code=decision.reason_code,
                factors=[
                    f"source:{event.source.value}",
                    f"urgency:{event.urgency.value}",
                    f"influence:{decision.action.value}",
                    *([f"semantic:{event.semantic_kind}"] if event.semantic_kind else []),
                ],
            )
        )
        await self._persist_deltas()
        await self.flush_experiences()

    def _touch_social_space(self, space_id: str, group_id: str) -> None:
        """A QQ message marks presence where it landed (generic, id-driven)."""
        target = space_id if space_id and space_id in self.social_spaces else ""
        if not target and group_id:
            candidate = f"qq:{group_id}"
            if candidate in self.social_spaces:
                target = candidate
        if target:
            self.update_social_space(
                target,
                presence="active",
                temperature_delta=0.05,
                source="external_event",
                reason="external_stimulus",
            )

    # ------------------------------------------------- external persistence

    async def _persist_external_state(self) -> None:
        await self.store.state_set(
            "external_queue_state",
            _json(self.external_queue.snapshot()),
        )

    async def _restore_external_state(self) -> None:
        raw = await self.store.state_get("external_queue_state")
        if not raw:
            return
        try:
            import json as _json_mod

            self.external_queue.restore(_json_mod.loads(raw))
        except (TypeError, ValueError):
            self._log.warning("[Sandbox] external queue state unreadable, starting empty")

    def _delivery_object_id(self) -> str:
        return next((obj.id for obj in self.objects.all() if obj.id.startswith("package")), "")

    async def _interrupt_action(self, why: str, *, resumable: bool = True) -> None:
        action = self.current_action
        if action is None:
            return
        definition = self.actions.definition(action)
        # §14: remember just enough to resume — never a runtime snapshot
        remaining = max(0.0, (action.planned_end_at - float(self._clock())) / 60.0)
        progress = self.actions.progress(action)
        # Phase 16 §28: a pause is a single layer — an existing paused context is
        # never overwritten by a second interruption (that would lose the first)
        if self._interrupted is not None:
            resumable = False
        if resumable and definition is not None and progress < 1.0 and remaining >= 1.0:
            self._interrupted = InterruptedActionContext(
                action_id=action.id,
                definition_id=action.definition_id,
                progress=progress,
                location=self.character.location,
                started_at=action.started_at,
                planned_end_at=action.planned_end_at,
                remaining_minutes=remaining,
                interrupt_reason=why,
                resumable=True,
            )
        else:
            self._interrupted = None
        await self._transaction(
            lambda: self.actions.finish(action, ActionStatus.interrupted),
            label=f"interrupt:{action.definition_id}",
        )
        self._note_action_finished(action)
        await self.store.save_action(action)
        self.events.publish(
            SandboxEventType.ACTION_INTERRUPTED,
            source="external",
            target=action.definition_id,
            payload={
                "action_id": action.definition_id,
                "action_instance_id": action.id,
                "reason": why,
                "progress": round(progress, 3),
                "resumable": bool(self._interrupted),
            },
            correlation_id=f"act_{action.id}",
        )
        await self._persist_external_state()
        await self._append_event(
            "action_interrupted",
            f"{definition.name if definition else action.definition_id}被打断",
            source=EventSource.external_event,
            level=EventLevel.normal,
            reason=why,
        )
        # R-30: the action she was doing *is* the one she had agreed to — that promise
        # is now unkeepable, so record it instead of letting it rot in memory and
        # suppress the audience proof of every later act she completes.
        await self._expire_accepted_invitation("interrupted", instance_id=action.id)
        self.current_action = None

    # -------------------------------------------------- initiative support

    def _day_key(self) -> str:
        import time as _time

        stamp = _time.localtime(float(self._clock()))
        return f"{stamp.tm_year}-{stamp.tm_mon}-{stamp.tm_mday}"

    async def background_budget_left(self) -> int:
        """Daily cap on *background messages* (separate from her life)."""
        cap = int(getattr(self.config, "max_background_messages_per_day", 3))
        key = await self.store.state_get("bg_msgs_day")
        used_raw = await self.store.state_get("bg_msgs_used")
        used = int(used_raw or 0) if key == self._day_key() else 0
        return max(0, cap - used)

    async def note_background_message(self) -> None:
        key = self._day_key()
        stored = await self.store.state_get("bg_msgs_day")
        used = int(await self.store.state_get("bg_msgs_used") or 0) if stored == key else 0
        await self.store.state_set("bg_msgs_day", key)
        await self.store.state_set("bg_msgs_used", str(used + 1))

    async def life_moment(self) -> tuple[str, str]:
        """A recent shareable life event (finished something / project news).

        Feeds the initiative topic pool — she may mention each moment at most
        once (surfaced ids ride ``sandbox_state``).
        """
        try:
            events = await self.store.recent_events(limit=12)
        except Exception:  # noqa: BLE001 - her life is an optional input
            events = []
        if not events:
            events = [
                {
                    "id": record.id,
                    "kind": record.kind,
                    "summary": record.summary,
                    "created_at": record.created_at,
                }
                for record in reversed(self._recent_memory[-12:])
            ]
        surfaced = await self._surfaced_moments()
        shareable = {"action_completed", "commission", "delivery", "sandbox_initialized"}
        for row in events:
            kind = str(row.get("kind", ""))
            event_id = str(row.get("id", ""))
            if kind in shareable and event_id not in surfaced:
                summary = str(row.get("summary", "")).strip()
                if summary:
                    return summary, event_id
        return "", ""

    async def _surfaced_moments(self) -> set[str]:
        raw = await self.store.state_get("surfaced_moments")
        if not raw:
            return set()
        try:
            import json as _json

            data = _json.loads(raw)
            return {str(item) for item in data} if isinstance(data, list) else set()
        except (TypeError, ValueError):
            return set()

    async def note_moment_surfaced(self, event_id: str) -> None:
        """A life moment became a message — never mention it twice."""
        if not event_id:
            return
        import json as _json

        surfaced = await self._surfaced_moments()
        surfaced.add(str(event_id))
        keep = list(surfaced)[-50:]
        await self.store.state_set("surfaced_moments", _json.dumps(keep))

    # ------------------------------------------------------------- facts

    def facts_for(self, text: str) -> Any:
        """Tag-driven world facts for this text (see app/sandbox/facts.py)."""
        from app.sandbox.facts import FactSelector

        selector = getattr(self, "_fact_selector", None)
        if selector is None:
            selector = FactSelector(self)
            self._fact_selector = selector
        return selector.select(text)

    def facts_block(self, text: str) -> str:
        """Facts + the must-not-invent constraint, narrated for the operator."""
        selection = self.facts_for(text)
        if selection.empty:
            self._log.debug("[Facts] no entity matched for %r", (text or "")[:40])
            return ""
        labels = "、".join(entry_id.split(":")[-1] for entry_id in selection.hits)
        narrate().say(
            "facts",
            f"命中标签 → 注入 {len(selection.lines)} 条世界事实",
            detail=f"{labels} · " + "；".join(selection.lines),
        )
        return selection.block()

    def audit_claims(self, text: str) -> str:
        """Strip sentences claiming something is gone while the sandbox says not."""
        from app.sandbox.facts import FactSelector

        selector = getattr(self, "_fact_selector", None)
        if selector is None:
            selector = FactSelector(self)
            self._fact_selector = selector
        cleaned, _violations = selector.audit_claims(text)
        return cleaned

    async def note_agent_result(
        self,
        *,
        task_type: str,
        status: str,
        summary: str,
        session_id: str = "",
        user_id: str = "",
    ) -> None:
        """An agent task finished — a life event, not a state command (§93-§94)."""
        done = status in ("completed", "partial")
        if done:
            self.adjust_need(
                "social_need",
                delta=-0.05,
                source="user_interaction",
                reason=f"agent:{task_type}:{status}",
            )
        self._notes.append(summary)
        await self._append_event(
            "agent_result",
            summary,
            source=EventSource.user_interaction,
            level=EventLevel.micro,
            reason=f"agent:{task_type}:{status}",
        )

    async def note_user_interaction(self, *, user_id: str, session_id: str) -> None:
        """A QQ user started talking: a social stimulus, not a command (§52)."""
        self.adjust_need(
            "social_need",
            delta=-0.05,
            source="user_interaction",
            reason="note_user_interaction",
        )
        self._private_chat_until = float(self._clock()) + 1800.0
        space_id = session_id.split(":", 1)[1] if ":" in session_id else ""
        if session_id.startswith("group:") and space_id:
            self.update_social_space(
                f"qq:{space_id}",
                presence="active",
                source="user_interaction",
                reason="note_user_interaction",
            )

    async def _process_pending_events(self) -> None:
        while self.pending_events:
            event = self.pending_events.pop(0)
            try:
                await self.handle_external(event)
            except Exception:  # noqa: BLE001 - an event must never kill the world
                self._log.exception("[Sandbox] pending event failed")

    # ----------------------------------------------------- recovery / replay

    async def _settle_gap(self, elapsed_minutes: float) -> None:
        """Bounded settle after downtime (§72): no per-tick replay."""
        hours = elapsed_minutes / 60.0
        assume_asleep = self._was_sleeping_through(elapsed_minutes)
        bands_before = self.needs.bands()
        self.needs.advance(min(elapsed_minutes, 24 * 60), rest=1.0 if assume_asleep else 0.0)
        self._note_need_drift(bands_before)
        if self.pet_system is not None:
            self.pet_system.advance(min(elapsed_minutes, 12 * 60))
        note: list[str] = [f"离线 {hours:.1f} 小时"]

        if self.current_action is not None:
            definition = self.actions.definition(self.current_action)
            leftover = (self.current_action.planned_end_at - self._last_tick) / 60.0
            if leftover <= elapsed_minutes:
                # It finished while offline: settle once, not N times.
                await self._complete_action()
                note.append(f"{definition.name if definition else '某件事'}在离线期间做完了")
                await self._decide_and_apply(space_id=self.character.location)
            else:
                self.current_action.started_at += elapsed_minutes * 60.0
                self.current_action.planned_end_at += elapsed_minutes * 60.0
                note.append("回来后接着做手上的事")

        # Morning recovery: slept long enough → awake, day starts (§73 Recovery / §72 恢复).
        hour = time.localtime(float(self._clock())).tm_hour
        if assume_asleep and not (2 <= hour < 5) and self.current_action is not None:
            definition = self.actions.definition(self.current_action)
            if definition is not None and "rest" in definition.tags:
                await self._complete_action()
                note.append("睡醒了")
                await self._decide_and_apply(space_id=self.character.location)

        self._last_tick = float(self._clock())
        await self._append_event(
            "recovery",
            "；".join(note),
            source=EventSource.system,
            level=EventLevel.normal,
            reason="bounded_recovery",
        )
        await self._snapshot()

    def _was_sleeping_through(self, elapsed_minutes: float) -> bool:
        if self.current_action is None:
            return False
        definition = self.actions.definition(self.current_action)
        return definition is not None and "rest" in definition.tags

    async def replay(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """§190: what happened, in order — from events + traces (no CoT)."""
        events = await self.store.recent_events(limit=limit)
        traces = await self.store.recent_traces(limit=limit)
        merged = [
            *(
                {
                    "ts": row["created_at"],
                    "kind": row["kind"],
                    "summary": row["summary"],
                    "reason": row["reason_code"],
                    "level": row["priority"],
                }
                for row in events
            ),
            *(
                {
                    "ts": row["ts"],
                    "kind": f"trace:{row['kind']}",
                    "summary": row["summary"],
                    "reason": row["reason_code"],
                    "level": "trace",
                }
                for row in traces
            ),
        ]
        merged.sort(key=lambda item: item["ts"])
        return merged

    async def simulate(self, hours: float, *, step_minutes: float = 10.0) -> dict[str, Any]:
        """Dry-run simulation (§169-§171): advances in memory, never QQ, no LLM.

        Used by tests and the WebUI simulator. State changes are real in-memory
        changes for the duration of the run — callers snapshot/restore if needed.
        """
        ticks = max(1, int(hours * 60 / step_minutes))
        completed = 0
        events: list[str] = []
        for _ in range(ticks):
            before = self.current_action.id if self.current_action else ""
            report = await self.tick(minutes=step_minutes)
            after = self.current_action.id if self.current_action else ""
            if report.get("completed"):
                completed += 1
            if before and after and before != after:
                definition = self.actions.definition(self.current_action)
                if definition is not None:
                    events.append(definition.name)
            if len(events) > 200:
                break
        return {
            "hours": hours,
            "ticks": ticks,
            "completed_actions": completed,
            "transitions": events[-40:],
        }

    # ------------------------------------------------------------- snapshot

    async def _snapshot(self, *, persist: bool = True) -> SandboxSnapshot:
        snapshot = SandboxSnapshot(
            created_at=float(self._clock()),
            elapsed_minutes=max(0.0, (float(self._clock()) - self._last_tick) / 60.0),
            phase=self.phase.value,
            location=self.character.location,
            character=self.character.model_dump(mode="json"),
            pet=(self.pet_system.snapshot() if self.pet_system else {}),
            needs={key: need.model_dump(mode="json") for key, need in self.needs.all().items()},
            action=(self.current_action.model_dump(mode="json") if self.current_action else None),
            modes=self.modes.snapshot(),
            spaces=[space.model_dump(mode="json") for space in self.spaces.all()],
            objects=[obj.model_dump(mode="json") for obj in self.objects.all()],
            inventories={
                key: inv.model_dump(mode="json") for key, inv in self.inventories.all().items()
            },
            social_spaces=[space.model_dump(mode="json") for space in self.social_spaces.values()],
            commissions=[c.model_dump(mode="json") for c in self.commissions.values()],
            knowledge=dict(self.knowledge),
            projects=dict(self.projects),
            bible_version=self.bible.version,
        )
        if persist:
            await self.store.save_snapshot(
                snapshot, keep=int(getattr(self.config, "snapshot_keep", 48))
            )
        return snapshot

    async def _restore(self) -> bool:
        """Restore the world, or refuse loudly (V35-03 D21).

        ``False`` now means one thing only: the snapshot table is empty, so this
        is a genuinely new world. A damaged world never reaches the seeding path —
        the newest readable snapshot is used with a ``RESTORE_FALLBACK`` trail, and
        when nothing is readable the boot is refused instead of silently reseeding
        over the player's world.
        """
        scan = max(1, int(getattr(self.config, "restore_scan_limit", 5)))
        found = await self.store.snapshot_restore(limit=scan)
        if found.empty:
            # "No snapshot rows" alone is NOT a new world: a database that still
            # carries world traces (phase / bible_version) has had its snapshots
            # deleted, and reseeding would overwrite a real world (D21).
            traces = await self._world_traces()
            if traces:
                await self.store.state_set(
                    "snapshot_damaged",
                    _json({"ids": [], "world_traces": traces, "at": float(self._clock())}),
                )
                self._log.error(
                    "[Sandbox] restore refused: no snapshots but world state exists (%s)",
                    ", ".join(traces),
                )
                raise SnapshotCorrupted("no snapshots but the world state remains", damaged_ids=[])
            self._log.info("[Sandbox] new world (no snapshot rows, no world state); seeding")
            return False
        damaged: list[tuple[int, str]] = []
        for row in found.rows:
            if row.snapshot is None:
                damaged.append((row.id, row.error))
                continue
            try:
                self._validate_snapshot(row.snapshot)
            except Exception as exc:  # noqa: BLE001 - a row that cannot apply
                damaged.append((row.id, f"apply:{type(exc).__name__}"))
                continue
            self._apply_snapshot(row.snapshot)
            self._restored = True
            if damaged:
                await self._note_restore_fallback(damaged, row.id, scanned=len(found.rows))
            else:
                self._log.info(
                    "[Sandbox] restored (location=%s, action=%s)",
                    self.character.location,
                    self.current_action.definition_id if self.current_action else "-",
                )
            return True
        if bool(getattr(self.config, "reseed_on_unreadable_snapshot", False)):
            self._log.error(
                "[Sandbox] reseeded: all %d newest snapshots unreadable and "
                "reseed_on_unreadable_snapshot is enabled (ids=%s)",
                len(damaged),
                [row_id for row_id, _ in damaged],
            )
            return False
        await self.store.state_set(
            "snapshot_damaged",
            _json({"ids": [row_id for row_id, _ in damaged], "at": float(self._clock())}),
        )
        self._log.error(
            "[Sandbox] restore refused: %d newest snapshots are unreadable (ids=%s)",
            len(damaged),
            [row_id for row_id, _ in damaged],
        )
        raise SnapshotCorrupted(
            f"world snapshots unreadable (checked {len(damaged)})",
            damaged_ids=[row_id for row_id, _ in damaged],
        )

    async def _world_traces(self) -> list[str]:
        """``sandbox_state`` keys proving a world existed here (V35-03 D21)."""
        found: list[str] = []
        for key in ("phase", "bible_version"):
            try:
                if await self.store.state_get(key):
                    found.append(key)
            except Exception:  # noqa: BLE001 - an unreadable state row is not "absent"
                found.append(f"{key}:unreadable")
        return found

    async def _note_restore_fallback(
        self, damaged: list[tuple[int, str]], used_id: int, *, scanned: int = 0
    ) -> None:
        """A world came back from an older snapshot: say so, and keep the evidence."""
        newest = damaged[0][0]
        marker = {
            "used_snapshot": used_id,
            "damaged_ids": [row_id for row_id, _ in damaged],
            "dropped_snapshots": len(damaged),
            "scanned": scanned,
            "k": max(1, int(getattr(self.config, "restore_scan_limit", 5))),
            "at": float(self._clock()),
        }
        try:
            await self.store.state_set("restore_fallback", _json(marker))
            await self.store.state_set(
                "snapshot_damaged",
                _json({"ids": marker["damaged_ids"], "at": marker["at"]}),
            )
        except Exception:  # noqa: BLE001 - the marker must not block the restore
            self._log.debug("[Sandbox] could not persist the restore-fallback marker")
        self._log.warning(
            "[Sandbox] RESTORE_FALLBACK used=%s newest_damaged=%s dropped=%d scanned=%d k=%d (%s)",
            used_id,
            newest,
            len(damaged),
            scanned,
            marker["k"],
            ", ".join(f"{row_id}:{why}" for row_id, why in damaged),
        )

    @staticmethod
    def _validate_snapshot(snapshot: SandboxSnapshot) -> None:
        """Prove a snapshot applies *before* mutating the runtime (D21).

        ``SandboxSnapshot`` accepts loosely typed members (e.g. ``objects`` as raw
        dicts), so a truncated-but-valid JSON payload only explodes while applying.
        Validating here keeps a bad row from half-applying and lets the restore
        path fall back to an older one cleanly.
        """
        CharacterEntity.model_validate(snapshot.character)
        if snapshot.action:
            ActionInstance.model_validate(snapshot.action)
        for space in snapshot.spaces or []:
            SpaceNode.model_validate(space)
        for obj in snapshot.objects or []:
            WorldObjectItem.model_validate(obj)
        if snapshot.inventories:
            from app.sandbox.models import Inventory

            for data in snapshot.inventories.values():
                Inventory.model_validate(data)
        for item in snapshot.social_spaces or []:
            SocialSpace.model_validate(item)
        for item in snapshot.commissions or []:
            Commission.model_validate(item)

    def _apply_snapshot(self, snapshot: SandboxSnapshot) -> None:
        self.character = CharacterEntity.model_validate(snapshot.character)
        if self.pet_system is not None and snapshot.pet:
            self.pet_system.restore(snapshot.pet)
        self.needs.restore(snapshot.needs)
        if snapshot.action:
            self.current_action = ActionInstance.model_validate(snapshot.action)
        else:
            self.current_action = None
        self.modes.restore(snapshot.modes)
        if snapshot.spaces:
            self.spaces = SpaceSystem([SpaceNode.model_validate(s) for s in snapshot.spaces])
        if snapshot.objects:
            # V35-03 D20: a domain is *system* knowledge, not live state — snapshots
            # written before the field existed must not switch clamping off, so any
            # object whose payload carries no domain inherits the seed's.
            seed_bounds = {
                obj.id: obj.state_bounds for obj in self.seed.objects if obj.state_bounds
            }
            restored: list[WorldObjectItem] = []
            for payload in snapshot.objects:
                item = WorldObjectItem.model_validate(payload)
                if not item.state_bounds and item.id in seed_bounds:
                    item.state_bounds = {
                        field: list(domain) for field, domain in seed_bounds[item.id].items()
                    }
                restored.append(item)
            self.objects = ObjectSystem(restored)
        if snapshot.inventories:
            from app.sandbox.models import Inventory

            self.inventories = InventorySystem(
                {key: Inventory.model_validate(data) for key, data in snapshot.inventories.items()}
            )
        # the decision engine holds direct references to these aggregates —
        # re-point them after a restore, or a restarted world would decide on
        # the stale (pre-snapshot) stock/spaces/objects
        self.engine.spaces = self.spaces
        self.engine.objects = self.objects
        self.engine.inventories = self.inventories
        if snapshot.social_spaces:
            self.social_spaces = {
                item["id"]: SocialSpace.model_validate(item) for item in snapshot.social_spaces
            }
        if snapshot.commissions:
            self.commissions = {
                item["id"]: Commission.model_validate(item) for item in snapshot.commissions
            }
        self.knowledge = dict(snapshot.knowledge)
        self.projects = dict(snapshot.projects or self.projects)
        created = snapshot.created_at or float(self._clock())
        self._last_tick = created
        # V35-04 G8: a doorway leg lasts one tick and is not part of the snapshot, so a
        # restart in that tick must not resume a stale trip from the restored world.
        self._doorway = None

    # ---------------------------------------------------------- persistence

    async def _persist_all(self) -> None:
        await self.store.save_entity(
            "character",
            type="character",
            name=self.character.name,
            space_id=self.character.location,
            data=self.character.model_dump(mode="json"),
        )
        if self.pet_system is not None:
            await self.store.save_entity(
                "pet",
                type="pet",
                name=self.pet_system.pet.name,
                space_id=self.pet_system.pet.location,
                data=self.pet_system.snapshot(),
            )
        for space in self.spaces.all():
            await self.store.save_space(
                space.id,
                name=space.name,
                parent_id=space.parent_id,
                kind=space.kind.value,
                data=space.model_dump(mode="json"),
            )
        for obj in self.objects.all():
            await self.store.save_object(
                obj.id,
                name=obj.name,
                space_id=obj.space_id,
                kind=obj.kind,
                data=obj.model_dump(mode="json"),
            )
        for key, inventory in self.inventories.all().items():
            await self.store.save_inventory(key, inventory.model_dump(mode="json"))
        for key, need in self.needs.all().items():
            await self.store.save_inventory(  # needs ride the same upsert
                f"need:{key}", need.model_dump(mode="json")
            )
        for social in self.social_spaces.values():
            await self.store.save_social_space(
                social.id,
                name=social.name,
                kind=social.kind,
                data=social.model_dump(mode="json"),
            )
        for commission in self.commissions.values():
            await self.store.save_commission(
                commission.id,
                kind=commission.kind,
                status=commission.status,
                progress=commission.progress,
                deadline=commission.deadline,
                reward=commission.reward,
                data=commission.model_dump(mode="json"),
            )
        for key, entry in self.knowledge.items():
            await self.store.save_knowledge(
                key,
                known=bool(entry.get("known")),
                source=str(entry.get("source", "")),
                learned_at=float(entry.get("learned_at", 0) or 0),
                data=dict(entry.get("data", {}) or {}),
            )
        await self.store.state_set("last_tick", str(self._last_tick))
        await self.store.state_set("projects", _json(self.projects))

    # ------------------------------------------------- memory foundation (§4)

    async def flush_experiences(self) -> list[Any]:
        """Drain buffered experiences → rows, then candidates → memories.

        Runs on the existing flush cadence (tick / external / completion) so
        the world never blocks on memory bookkeeping; the pipeline is strictly
        downstream — nothing here writes world state (§29).
        """
        records = self.experiences.sample()
        if not records:
            return []
        for record in records:
            status = await self.store.save_experience(record)
            if status == "existing":
                # §10.1 §7: the episode was already persisted (restart replay) —
                # the database owns idempotency, this is just the runtime's count
                self.duplicate_episodes_skipped += 1
        candidates = [
            candidate
            for record in records
            for candidate in self.candidates.from_experience(record, now=float(self._clock()))
        ]
        if candidates and self.memory.available:
            await self.memory.ingest_all(candidates)
        return records

    def _configured_owner_state(self) -> tuple[str, dict[str, str]]:
        """配置里写的「主人号 → 档案称呼」，**不经过校验**（用于空绑定时识别主人）。

        返回 ``(状态, 映射)``，状态区分三件事（审计 G9214）：

        * ``"none"``——配置读得通，就是没配主人（放行普通 QQ 是安全的）；
        * ``"ok"``——读到了主人名单（由调用方判断"恰好一位"）；
        * ``"error"``——**读配置本身失败了**，无法证明这条事实与主人无关。

        以前这两种情况都返回 ``{}``，于是"配置读崩了"被当成"没有主人"直接放行，
        主人关系照样增长。现在谁也说不清就不放行。
        """
        try:
            from app.config.settings import explicit_core_friends

            names = list(getattr(getattr(self, "seed", None), "core_friend_names", []) or [])
            raw = dict(explicit_core_friends(self.config, core_names=names))
        except Exception:  # noqa: BLE001 - 读配置失败 ≠ 没配主人
            return "error", {}
        if not raw:
            return "none", {}
        return "ok", raw

    def _fact_involves_owner(self, fact: SocialInteractionFact, raw: dict[str, str]) -> bool:
        """这条事实是不是在讲"配置里的那位主人"（本人或他当前映射到的人物）。"""
        try:
            from app.sandbox.relations import person_id_for

            owner_qqs = {str(qq) for qq in (raw or {})}
            owner_pids = {
                person_id_for(kind="bible", value=str(name))
                for name in (raw or {}).values()
                if str(name or "").strip()
            }
        except Exception:  # noqa: BLE001 - 算不出来就按"涉及"处理（宁可少记）
            return True
        audience = (fact.metadata or {}).get("audience") or {}
        actor = str(audience.get("user_id") or "") if isinstance(audience, dict) else ""
        handles = dict(fact.external_ids or {})
        if actor and actor in owner_qqs:
            return True
        if str(handles.get("qq") or "") in owner_qqs:
            return True
        return str(fact.person_id) in owner_pids

    async def _identity_allows_fact(self, fact: SocialInteractionFact) -> bool:
        """这条事实动到**主人那一位**之前，身份必须站得住（审计 G9145）。

        任何入口（QQ 入站、本机、衍生）在发布事实、改关系、写身份之前都过这里：
        冲突行不许被"顺手修好"，于是也不会在修好之后恢复受保护召回。
        非主人的人物照旧（普通 QQ 关系不受影响）；配置里没有主人时不动。
        """
        from app.memory.audience import identity_state, owner_learning_binding

        # **同号唯一**（审计 G9422）：一个 QQ 号在人物表里只能有一个主人。解绑
        # （显式清空或补偿残留空映射）之后配置里没有主人了，旧号会被解析成
        # ``person_qq_*``；如果档案人物行上仍写着这个号，放行就等于让同一个号
        # 长出第二个人物——两个「我」。这里在发布事实之前先按库判一次。
        #
        # 只拦**要新建临时身份**的那一种（审计 G9562）：落点是 ``person_qq_*``
        # 且这个号已经有人持有时拒。落点在档案人物（``person_bible_*``）时放行
        # ——库里可能还有旧版本留下的 ``person_qq_<同一个号>`` 行，那种历史重复
        # 行不该连主人本人正常说话一起拒掉；遗留行既不清也不改，只作为清理项提示。
        actor_qq = self._fact_qq(fact)
        landing = str(fact.person_id)
        if actor_qq and landing.startswith("person_qq_"):
            holder_state, holders = await self._qq_holders(actor_qq)
            if holder_state == "error":
                self._log.warning("[Sandbox] identity conflict: qq owner unreadable, fact refused")
                return False
            foreign = [pid for pid in holders if pid != landing]
            if foreign:
                self._log.warning(
                    "[Sandbox] identity conflict: qq already owned by another person,"
                    " fact refused (%d holder, landing=%s)",
                    len(foreign),
                    "person_qq",
                )
                return False

        binding = owner_learning_binding(self)
        if not binding:
            # **不能**把"解析不出绑定"当成"没有主人"（G9197）：配置里明明配了主人，
            # 只是当前身份表/快照不成立。这时涉及主人的事实（本人、以及这个号当前
            # 落到的旁支人物）一律拒；只有确实没配主人时才放行普通 QQ。
            state, raw = self._configured_owner_state()
            if state == "error":
                # 连原始配置都读不出来：无法证明这条事实与主人无关，按冲突拒绝
                # （审计 G9214）；普通 QQ 在配置读得通时不受影响。
                self._log.warning(
                    "[Sandbox] identity conflict: owner config unreadable, fact refused"
                )
                return False
            if state == "none":
                return True
            if len(raw) != 1:
                # 多位核心好友：不存在"那一位主人"，受保护记忆根本不会产生，
                # 此时按冲突拒绝只会误伤多核心好友的正常互动。
                return True
            # 配置里主人对应的**档案人物行上现在写着哪个号**（审计 G9334）：
            # 分裂时这一行可能还写着旧号，那个旧号也是同一个「我」——它不能被
            # 当成陌生路人去新建 person_qq_*。反过来，这一行**读不出来**时不能
            # 当作"没有旧号"：那正是上一版把旧号放行、重复建人的路径。
            row_state, row_qq = await self._owner_row_qq_for(raw)
            if row_state == "error":
                self._log.warning("[Sandbox] identity conflict: owner row unreadable, fact refused")
                return False
            split_qqs = {str(qq) for qq in raw} | ({row_qq} if row_qq else set())
            fact_qq = self._fact_qq(fact)
            if self._fact_involves_owner(fact, raw) or (fact_qq and fact_qq in split_qqs):
                self._log.warning(
                    "[Sandbox] identity conflict: owner fact refused (binding unresolved)"
                )
                return False
            return True
        audience = (fact.metadata or {}).get("audience") or {}
        audience_user = str(audience.get("user_id") or "") if isinstance(audience, dict) else ""
        handles = dict(fact.external_ids or {})
        targets_owner = str(fact.person_id) == str(binding.get("person_id") or "")
        owner_qq = str(binding.get("qq") or "")
        # 档案主人这一行上现在写着的号（正常时与 owner_qq 相同）。重启后如果磁盘
        # 配置指新主人、身份行还写着旧号，这里就拿到"旧号"——两个号都是同一个「我」
        # （审计 G9303）：谁都不许记账、不许顺手建出第二个 person_qq_*。
        # 读不出来时**不能**当成"没有旧号"（审计 G9334）：那样旧号会被当路人放行，
        # 于是分裂态下又建出第二个人物。这里按"无法核对"处理。
        row_state, stale_qq = await self._person_row_qq_state(str(binding.get("person_id") or ""))
        actor = audience_user or str(handles.get("qq") or "")
        split_qqs = {qq for qq in (owner_qq, stale_qq) if qq}
        involves_owner = (
            targets_owner or actor in split_qqs or str(handles.get("qq") or "") in split_qqs
        )
        state = await identity_state(
            getattr(getattr(self, "store", None), "database", None), binding
        )
        if state in ("ok", "init"):
            return True
        # 库里还留着旧版本产出的同号 ``person_qq_*`` 行时，identity_state 会因为
        # "这个号有两个人持有"报 conflict。主人本人落在**规范的档案人物行**上时
        # 应当照常记账（审计 G9562）：放行，但不碰那行遗留数据。
        if targets_owner and await self._landing_is_canonical_owner(binding):
            self._log.warning(
                "[Sandbox] identity: legacy duplicate qq row ignored for owner landing"
                " (记账照常；记忆仍不可用)"
            )
            return True
        # 到这里身份已经不成立（conflict / error）。能不能精确判断"这条是不是
        # 分裂的另一半"，取决于我们读不读得到那一行上写着的号：
        if row_state == "error":
            # 读不到 → 说不清谁是那个旧号。此时任何入站都可能是旧号回来建人物，
            # 一律拒绝（审计 G9334：宁可少记，也不能让同一个人出现两份身份）。
            self._log.warning(
                "[Sandbox] identity conflict: owner row unreadable, interaction refused"
            )
            return False
        if not involves_owner:
            return True  # 能核对，且这条与主人无关（真正的第三方）
        self._log.warning("[Sandbox] identity conflict: interaction refused state=%s", state)
        return False

    async def _qq_holders(self, qq: str) -> tuple[str, list[str]]:
        """库里现在有哪些人物持有这个 QQ 号：``("ok", [person_id...])`` / ``("error", [])``。

        查库失败**不能**返回空列表（审计 G9334/G9422 同型问题）：那会被当成
        "这个号没人要"，于是又建出第二个人物。读不到就是 ``error``，由调用方拒。
        """
        if not qq:
            return "ok", []
        database = getattr(getattr(self, "store", None), "database", None)
        if database is None:
            return "error", []
        try:
            rows = await database.fetchall("SELECT person_id, external_ids FROM sandbox_persons")
        except Exception:  # noqa: BLE001 - 读不到 ≠ 没人持有
            return "error", []
        from app.sandbox.relations import decode_external_ids

        return "ok", [
            str(row["person_id"])
            for row in rows
            if decode_external_ids(row["external_ids"]).get("qq") == str(qq)
        ]

    async def _person_row_ids_state(self, person_id: str) -> tuple[str, dict[str, str]]:
        """人物行的双映射：``("ok", ids)`` / ``("missing", {})`` / ``("error", {})``。

        读库失败与"确实没有这一行"必须分开（审计 G9334/G9422 同型问题）。
        """
        if not person_id:
            return "missing", {}
        database = getattr(getattr(self, "store", None), "database", None)
        if database is None:
            return "error", {}
        try:
            row = await database.fetchone(
                "SELECT external_ids FROM sandbox_persons WHERE person_id = ?",
                (person_id,),
            )
        except Exception:  # noqa: BLE001 - 读不到 ≠ 没有
            return "error", {}
        if row is None:
            return "missing", {}
        from app.sandbox.relations import decode_external_ids

        return "ok", dict(decode_external_ids(row["external_ids"]))

    async def _landing_is_canonical_owner(self, binding: dict[str, Any]) -> bool:
        """档案人物自己那一行是否**就是**配置说的那个号 + 那个档案称呼（审计 G9562）。

        库里可能还留着旧版本产出的 ``person_qq_<同一个号>`` 行。那种历史重复不该
        连主人本人正常说话一起拒掉——只要落点这一行本身是对的，就放行；遗留行
        既不清也不改，只在启动核对里作为清理项提示。
        """
        state, ids = await self._person_row_ids_state(str(binding.get("person_id") or ""))
        if state != "ok":
            return False
        return ids.get("qq") == str(binding.get("qq") or "") and ids.get("character_bible") == str(
            binding.get("name") or ""
        )

    async def _person_row_qq_state(self, person_id: str) -> tuple[str, str]:
        """人物行上写的 QQ 号：``("ok", qq)`` / ``("missing", "")`` / ``("error", "")``。

        **读库失败和"确实没有这一行"必须分开**（审计 G9334）：上一版两者都返回
        空串，于是分裂态下"读不到旧号"被当成"没有旧号"，旧号被当普通路人放行，
        又建出一个 ``person_qq_*``——同一个人出现两份身份。
        """
        if not person_id:
            return "missing", ""
        database = getattr(getattr(self, "store", None), "database", None)
        if database is None:
            return "error", ""
        try:
            row = await database.fetchone(
                "SELECT external_ids FROM sandbox_persons WHERE person_id = ?",
                (person_id,),
            )
        except Exception:  # noqa: BLE001 - 读不到 ≠ 没有
            return "error", ""
        if row is None:
            return "missing", ""
        from app.sandbox.relations import decode_external_ids

        return "ok", str(decode_external_ids(row["external_ids"]).get("qq") or "")

    async def _person_row_qq(self, person_id: str) -> str:
        """只要号（兼容旧调用点）：读不到与没有都返回空串。"""
        _state, qq = await self._person_row_qq_state(person_id)
        return qq

    async def _owner_row_qq_for(self, raw: dict[str, str]) -> tuple[str, str]:
        """配置里那位主人在档案中的人物行上写着的号（空绑定分支用）。"""
        if len(raw) != 1:
            return "missing", ""
        try:
            from app.sandbox.relations import person_id_for

            _qq, name = next(iter(raw.items()))
            person_id = person_id_for(kind="bible", value=str(name))
        except Exception:  # noqa: BLE001 - 算不出人物 id 就无法核对
            return "error", ""
        return await self._person_row_qq_state(person_id)

    def _fact_qq(self, fact: SocialInteractionFact) -> str:
        """这条事实里"说话的人"的 QQ 号（没有就空串）。"""
        audience = (fact.metadata or {}).get("audience") or {}
        if isinstance(audience, dict) and audience.get("user_id"):
            return str(audience["user_id"])
        return str((fact.external_ids or {}).get("qq") or "")

    async def check_owner_identity(self) -> str:
        """核对「配置里的主人」与「身份表里写的号」是否一致（审计 G9303）。

        返回 ``ok``（完全一致）/ ``ok_legacy_duplicate``（这一行本身对，但库里
        还有旧版本留下的同号 ``person_qq_*`` 行：**记账正常、记忆仍不可用**）/
        ``init``（库里还没有这位人物，合法初始化）/ ``split``（配置与身份行指向
        不同的号）/ ``no_owner``（没配主人）/ ``unresolved``（配置不成立）。

        启动时调用一次并留日志；入站闸每次都自己再判。
        ``ok_legacy_duplicate`` **不是** `ok`：受保护记忆的读写门只认
        ``identity_state == "ok"``，所以这一形态下记忆写入与召回仍然被挡——
        必须如实报告，不能报成“读写正常”（审计 G9571）。
        """
        from app.memory.audience import identity_state, owner_learning_binding

        state, raw = self._configured_owner_state()
        if state == "error":
            self._log.warning("[Sandbox] owner identity check: config unreadable")
            return "unresolved"
        if state == "none" or len(raw) != 1:
            return "no_owner"
        configured_qq, name = next(iter(raw.items()))
        binding = owner_learning_binding(self)
        if not binding:
            self._log.warning("[Sandbox] owner identity check: configured owner cannot be resolved")
            return "unresolved"
        database = getattr(getattr(self, "store", None), "database", None)
        verdict = await identity_state(database, binding)
        row_state, row_qq = await self._person_row_qq_state(str(binding.get("person_id") or ""))
        if verdict == "ok":
            return "ok"
        if verdict == "init" and row_state == "missing":
            return "init"
        if row_state == "error":
            self._log.warning(
                "[Sandbox] owner identity check: row unreadable, cannot prove consistency"
            )
            return "split"
        # 只是旧版本留下的同号 person_qq_* 行（这一行本身是对的）：聊天与关系
        # 记账照常，但**记忆写入与受保护召回仍然被挡**（库内唯一性不过），必须
        # 报成独立状态，不能报成 "ok" 让人以为一切正常（审计 G9571）。
        # 那行遗留数据需要**显式清理**，这里只提示、不自动删。
        if await self._landing_is_canonical_owner(binding):
            self._log.warning(
                "[Sandbox] owner identity duplicated: qq held by an extra legacy"
                " person_qq_* row — 聊天与关系记账正常，但记忆写入与受保护召回仍不可用；"
                "如需恢复请显式清理那行遗留数据（不会自动删除）"
            )
            return "ok_legacy_duplicate"
        self._log.warning(
            "[Sandbox] owner identity split: configured=%s row=%s bible=%s state=%s"
            " — 两个号都不会被记账，也不会新建人物；请重启软件并在设置里重新保存主人",
            "***" + configured_qq[-2:] if len(configured_qq) > 2 else "***",
            "***" + row_qq[-2:] if len(row_qq) > 2 else "***",
            str(name),
            verdict,
        )
        return "split"

    async def apply_social_interaction(
        self,
        fact: SocialInteractionFact,
        *,
        correlation_id: str = "",
        causation_id: str = "",
    ) -> Any:
        """The one canonical entry for a verified interaction fact (§9/§14).

        Emits SOCIAL_INTERACTION (the fact) and lets the deterministic engine
        produce RELATIONSHIP_CHANGED; the engine is the only writer of
        relationship state.
        """
        # 身份闸在**发布事实之前**：冲突行既不改关系、也不产生经历/记忆，
        # 更不会被后面那句 remember_person 顺手改写（审计 G9145）。
        if not await self._identity_allows_fact(fact):
            return None
        published = self.events.publish(
            ET.SOCIAL_INTERACTION,
            source=fact.source,
            target=fact.person_id,
            payload={
                "interaction_id": fact.interaction_id,
                # Preserve explicit participant/context claims for the audience
                # verifier. Do not silently discard an extra actor.
                "character_id": fact.character_id,
                "actors": fact.metadata.get("actors", []),
                # R-18c：承诺据此绑定创建受众（群 / 某个私聊）。
                "audience": fact.metadata.get("audience", {}),
                "interaction_type": fact.interaction_type,
                "significance": fact.significance.value,
                # 事实的真实来源（``qq`` / ``desktop`` / …）：经历据此记下是哪条
                # 入口学到的（``ExperienceRecord.external_source``）。以前这里不带
                # source，两条入口写下的经历都只能记成空串，provenance 分不清来源。
                "source": fact.source,
                "social_space_id": fact.social_space_id,
                "outcome": fact.outcome,
                # Phase 9 §34-§36: the arrangement material a detector may use —
                # the raw wording, the activity, how long the thing actually ran
                "time_hint": str(fact.metadata.get("time_hint", "") or ""),
                "target_activity": str(fact.metadata.get("target_activity", "") or ""),
                "duration_minutes": float(fact.metadata.get("duration_minutes", 0.0) or 0.0),
                "commitment_id": str(fact.metadata.get("commitment_id", "") or ""),
                "action_id": str(fact.metadata.get("action_id", "") or ""),
                "action_instance_id": str(fact.metadata.get("action_instance_id", "") or ""),
            },
            causation_id=causation_id,
            correlation_id=correlation_id,
        )
        state, crossed = await self.social.apply(
            fact,
            correlation_id=correlation_id,
            causation_id=published.event_id if published else causation_id,
        )
        await self.relationships_dyn.remember_person(
            fact.person_id,
            display_name=str(fact.metadata.get("display_name", "") or ""),
            external_ids=dict(fact.external_ids),
            source=fact.source,
        )
        return state

    async def record_first_party_interaction(
        self,
        *,
        person_id: str,
        actor_id: str,
        text: str,
        message_key: str = "",
        display_name: str = "",
        external_ids: dict[str, str] | None = None,
        correlation_id: str = "",
    ) -> SocialInteractionFact | None:
        """第一方（本机「聊天」）的一句话 → 与 QQ 私聊**同结构**的交互事实。

        S5 的口径（Chief 2026-12-12）是「同一条学习链，只是入口不同」，所以这里
        只做一件事：把本机这一句话交给 ``apply_social_interaction``——与 QQ 收到
        一条私聊消息走的是**同一个**入口、同一张规则表、同一个上游受众铸造点。

        四条边界，缺一条就不是它了：

        * **只认已验证的唯一主人**：绑定由 :func:`owner_learning_binding` 现场重算
          ——档案声明了这个称呼、映射恰好一位、这个号解析到 ``person_bible_*``。
          任一不成立就不记账（返回 ``None``），不看调用方转述的"我是主人"。
        * **同结构**：交互类型记 ``message_received``（与 QQ 私聊同一档，``direct_chat``
          在规则表里增量相同但全树没有生产者）；增量走同一张 ``INTERACTION_RULES``，
          同一句话在哪个入口说，对关系的推动一模一样。
        * **真实来源**：``source="desktop"``，不冒用 ``qq``；``message_key`` 进 metadata
          并把 ``interaction_id`` 变成它的确定性哈希——同一条已落库消息重投也只会
          得到同一个事实 id，审计能对得上，不像随机 id 那样每次都是新的一笔。
        * **首条不静默跳过**：人物行不存在时，用这个**已验证绑定的号**初始化唯一一份
          身份（``source='qq'``，``external_ids={"qq": …}``，R-32 保证不会被改源），
          再把关系行交给 ``ensure`` 建——绝不会多出第二个人物或第二条关系。

        记账失败只记日志、返回 ``None``：她没有因为「记不住账」就该说不出话。
        """

        from app.memory.audience import identity_state, owner_learning_binding

        binding = owner_learning_binding(self)
        if not binding:
            # 未验证 / 不唯一 / 解析不到档案人物：**零学习**。聊天照常，但这一句
            # 不产生关系、经历与记忆（审计 G9039 的要求）。
            return None
        if str(binding.get("person_id") or "") != str(person_id) or str(
            binding.get("qq") or ""
        ) != str(actor_id):
            # 调用方说的主人和运行时自己算出来的不是同一个：宁可零学习。
            self._log.warning("[Sandbox] first-party interaction refused: binding mismatch")
            return None
        database = getattr(getattr(self, "store", None), "database", None)
        state = await identity_state(database, binding)
        if state not in ("ok", "init"):
            # conflict / error：不改身份、不学、不产生受保护记忆（审计 G9145）。
            self._log.warning("[Sandbox] first-party interaction refused: identity state=%s", state)
            return None
        try:
            row = await self.relationships_dyn.person_row(str(person_id))
        except Exception as exc:  # noqa: BLE001 - 查库出错 ≠ 这个人不存在
            self._log.warning(
                "[Sandbox] first-party interaction refused: identity read failed type=%s",
                type(exc).__name__,
            )
            return None
        if row is None:
            if state != "init":
                # 没有行却不是 init（比如这个号已被别人占着）：绝不新建第二个人。
                self._log.warning("[Sandbox] first-party interaction refused: init not allowed")
                return None
            # 真正空库首条：按已验证绑定初始化**唯一**一份身份与关系。
            # 双映射（qq + character_bible）保留"这个号 = 档案里的这位"的完整证据。
            await self.relationships_dyn.remember_person(
                str(person_id),
                display_name=display_name or str(binding.get("name") or ""),
                external_ids={
                    "qq": str(actor_id),
                    "character_bible": str(binding.get("name") or ""),
                },
                source="qq",
            )
            try:
                row = await self.relationships_dyn.person_row(str(person_id))
            except Exception:  # noqa: BLE001
                row = None
            if row is None:
                return None
        elif state != "ok":
            # 已有行**只核对、不修复**（审计 G9145）：缺映射或写错就是冲突，
            # 拒绝学习/召回；只有明确的设置换绑才允许改身份行。这里以前会
            # 顺手"修好"，等于把冲突转成授权，已删除。
            self._log.warning("[Sandbox] first-party interaction refused: identity conflict")
            return None

        handles = dict(external_ids or {})
        if not handles:
            handles = dict(row.get("external_ids") or {})
        key = str(message_key or "").strip()
        interaction_id = (
            f"si_{hashlib.sha1(key.encode('utf-8')).hexdigest()[:12]}"  # noqa: S324 - 幂等键
            if key
            else ""
        )
        fact = SocialInteractionFact.create(
            **({"interaction_id": interaction_id} if interaction_id else {}),
            character_id=self.character_id,
            person_id=str(person_id),
            interaction_type="message_received",
            source="desktop",
            timestamp=float(self._clock()),
            social_space_id="",
            significance=classify_significance(
                text, interaction_type="message_received", core_person=True
            ),
            external_ids=handles,
            metadata={
                "display_name": display_name or str(row.get("display_name", "") or ""),
                # R-18c：这条事实发生在"与主人私聊"这个受众里，承诺据此绑定。
                "audience": {"kind": "private", "user_id": str(actor_id)},
                # 入口留痕：只用于证据与 provenance，不进任何对内文。
                "channel": "local",
                "message_key": key,
            },
        )
        try:
            await self.apply_social_interaction(fact, correlation_id=correlation_id)
            # 跨过里程碑时经历/记忆要当场落库，不能等她下一轮才想起来。
            await self.flush_experiences()
        except Exception as exc:  # noqa: BLE001 - bookkeeping never breaks the conversation
            # 只记固定事件与异常类型：这条路径的入参里有他这句话（可能带链接），
            # 堆栈与异常原文都可能把它带进日志（S4 日志卫生口径）。
            self._log.warning(
                "[Sandbox] first-party interaction could not be applied type=%s",
                type(exc).__name__,
            )
            return None
        return fact

    async def conversation_turn(
        self,
        *,
        message: str,
        actor_id: str,
        source: str = "qq",
        social_space_id: str = "",
        group_id: str = "",
        event_id: str = "",
        correlation_id: str = "",
        mode_ceiling: str = "reply",
        action_candidates: list[str] | None = None,
        request_scope: Any = None,
        shared_context: Any = None,
        media_context: str = "",
        sticker_candidates: list[dict[str, str]] | None = None,
    ) -> ConversationResponse:
        """One conversational response for this message (Phase 12).

        Language only: the world, the relationships, the promises, the goals and
        the memory are *read* — never written (§2/§32). Whether a turn may speak
        comes from the caller's deterministic policy (Phase 3 influence), never
        from the model.
        """
        return await self.conversation.respond(
            message=message,
            actor_id=actor_id,
            source=source,
            social_space_id=social_space_id,
            group_id=group_id,
            event_id=event_id,
            correlation_id=correlation_id,
            mode_ceiling=mode_ceiling,
            action_candidates=action_candidates,
            request_scope=request_scope,
            shared_context=shared_context,
            media_context=media_context,
            sticker_candidates=sticker_candidates,
        )

    def commit_conversation_response(self, response: ConversationResponse) -> ConversationResponse:
        """The only way a produced reply reaches a transport (Phase 12.1 §4/§8).

        Re-checks the character and both revisions; a stale reply comes back as
        a silent one with everything cleared, so an adapter can never send text
        that no longer matches the world.
        """
        return self.conversation.commit(response)

    async def relationship_for(self, actor_id: str) -> Any:
        """Relationship state of a QQ actor, or None when there is none yet.

        Read-only *by design* (§38): looking someone up (a chat turn, a
        decision context) never creates or persists a relationship — only
        verified interaction facts do, through the update engine.
        """
        try:
            person = self.persons.for_qq(str(actor_id))
            return await self.relationships_dyn.get(person.person_id)
        except Exception:  # noqa: BLE001 - social context is an aid
            return None

    async def cognitive_context(
        self,
        *,
        query: str = "",
        relationship_target: str = "",
        audience: Any = None,
    ) -> CognitiveContext:
        """Read-only view for one chat turn (Phase 5 §25).

        Reads world state, sandbox memories and the continuity snapshot; it
        never mutates anything and never calls an LLM. Retrieval failure
        degrades to an empty layer, never to a broken chat (§33).
        """
        return await self.cognition.build(
            query=query, relationship_target=relationship_target, audience=audience
        )

    async def build_continuity(self) -> ContinuitySnapshot:
        """Generate (and persist) the read-model continuity snapshot (§23).

        Named apart from ``self.continuity`` (the v1.2 ContinuityManager feed),
        which this read model deliberately does not touch.
        """
        snapshot = await self.continuity_snapshot.build()
        await self.continuity_snapshot.persist(snapshot)
        return snapshot

    async def _persist_deltas(self) -> None:
        await self.store.save_entity(
            "character",
            type="character",
            name=self.character.name,
            space_id=self.character.location,
            data=self.character.model_dump(mode="json"),
        )
        if self.pet_system is not None:
            await self.store.save_entity(
                "pet",
                type="pet",
                name=self.pet_system.pet.name,
                space_id=self.pet_system.pet.location,
                data=self.pet_system.snapshot(),
            )
        for key in self.inventories.all():
            inventory = self.inventories.get(key)
            await self.store.save_inventory(key, inventory.model_dump(mode="json"))
        for key in self.knowledge:
            entry = self.knowledge[key]
            await self.store.save_knowledge(
                key,
                known=bool(entry.get("known")),
                source=str(entry.get("source", "")),
                learned_at=float(entry.get("learned_at", 0) or 0),
                data=dict(entry.get("data", {}) or {}),
            )

    async def _append_event(
        self,
        kind: str,
        summary: str,
        *,
        source: EventSource,
        level: EventLevel,
        reason: str,
    ) -> None:
        record = SandboxEventRecord(
            id=f"evt_{uuid.uuid4().hex[:10]}",
            kind=kind,
            level=level,
            source=source,
            summary=summary,
            reason_code=reason,
            created_at=float(self._clock()),
        )
        await self.store.append_event(record)
        self._recent_memory.append(record)
        del self._recent_memory[:-30]
        # v1.2 §139: meaningful world events become her recent continuity.
        if (
            self.continuity is not None
            and level in (EventLevel.major, EventLevel.normal)
            and kind not in ("recovery",)
        ):
            try:
                await self.continuity.add_micro_event(
                    summary, kind="world", reason_code=reason or kind
                )
            except Exception:  # noqa: BLE001 - continuity must never break the world
                self._log.debug("[Sandbox] continuity feed failed", exc_info=True)

    # ---------------------------------------------------------- transaction

    async def _transaction(self, mutation: Callable[[], None], *, label: str) -> bool:
        """Atomic-ish mutation (§127/§128): rollback on failure."""
        backup = self._backup_state()
        try:
            mutation()
            return True
        except Exception:  # noqa: BLE001 - restore consistency, keep running
            self._log.exception("[Sandbox] transaction failed: %s — rolling back", label)
            self._restore_state(backup)
            return False

    def _backup_state(self) -> dict[str, Any]:
        return {
            "action": self.current_action.model_copy(deep=True) if self.current_action else None,
            "needs": {k: n.model_copy(deep=True) for k, n in self.needs.all().items()},
            "inventories": {k: v.model_copy(deep=True) for k, v in self.inventories.all().items()},
            "objects": [o.model_copy(deep=True) for o in self.objects.all()],
            "projects": {k: dict(v) for k, v in self.projects.items()},
            "pet": (self.pet_system.pet.model_copy(deep=True) if self.pet_system else None),
        }

    def _restore_state(self, backup: dict[str, Any]) -> None:
        self.current_action = backup["action"]
        for key, need in backup["needs"].items():
            self.needs.all()[key] = need
        for key, inv in backup["inventories"].items():
            self.inventories.all()[key] = inv
        self.objects = ObjectSystem(backup["objects"])
        self.projects = backup["projects"]
        if self.pet_system is not None and backup["pet"] is not None:
            self.pet_system.pet = backup["pet"]

    # ------------------------------------------------------------- helpers

    def _is_asleep(self) -> bool:
        if self.current_action is None:
            return False
        definition = self.actions.definition(self.current_action)
        return definition is not None and "rest" in definition.tags

    def is_asleep(self) -> bool:
        """Public answer for the presence layer: is her current life 'rest'?"""
        return self._is_asleep()

    def _rest_coefficient(self) -> float:
        if self.current_action is None:
            return 0.0
        definition = self.actions.definition(self.current_action)
        if definition is None or "rest" not in definition.tags:
            return 0.0
        return 1.0 if "core" in definition.tags else 0.5

    def _should_snapshot(self) -> bool:
        stride = max(1, int(60.0 / max(1.0, float(self.config.tick_seconds) / 60.0)))
        return int(self._rng.random() * stride) == 0

    async def _sync_state(self) -> None:
        """Project her life onto CharacterState (WebUI/prompt/timing agree)."""
        if self.state_sync is None:
            return
        definition = self.actions.definition(self.current_action)
        # remediation-3: the activity is the definition's own metadata
        activity = (definition.activity or definition.id) if definition else "idle"
        location = self.spaces.name(self.character.location)
        energy = max(0.0, min(1.0, 1.0 - self.needs.level("energy")))
        try:
            await self.state_sync(activity, location, energy)
        except Exception:  # noqa: BLE001 - projection must never break the world
            self._log.debug("[Sandbox] state sync failed", exc_info=True)

    def _derive_modes(self) -> list[str]:
        definition = self.actions.definition(self.current_action)
        hour = time.localtime(float(self._clock())).tm_hour
        social_active = (
            any(space.character_presence == "active" for space in self.social_spaces.values())
            or float(self._clock()) < self._private_chat_until
        )
        modes = self.modes.derive(
            space_id=self.character.location,
            hour=hour,
            definition=definition,
            social_active=social_active,
            is_home=self.spaces.is_home(self.character.location),
        )
        entered = self.modes.update(modes)
        # derived projection: ModeRuntime.derive() owns the mode set (from
        # location/time/action/social); the entity field only mirrors it
        self.character.modes = modes
        return entered

    def _advance_commission(self, amount: float) -> None:
        active = next(
            (c for c in self.commissions.values() if c.status in ("open", "active")),
            None,
        )
        if active is None:
            return
        active.status = "active"
        active.progress = min(1.0, active.progress + amount)
        if active.progress >= 1.0:
            active.status = "delivered"
            self.adjust_need(
                "work_need",
                relieve=1.0,
                source="character_action",
                reason="commission_delivered",
            )

    def _stock_container(self, room: list[Any]) -> Any:
        """Which container's stock the world line reports right now (V35-04 IN2).

        The old rule was "the first container in this room", which in this flat is
        always the fridge — so 猫粮碗 could never appear (``IN2``/``PT6`` had no
        reachable consumer at all). The pick is *need relevance*, never "list every
        container": what she is doing right now wins, then the contents that feed the
        most pressed need, then the pet's own food source while the cat matters.
        A calm room with nothing relevant still reports the first stocked container,
        exactly as before, so nothing got quieter by accident.
        """
        definition = self.actions.definition(self.current_action)
        pressures = {key: float(self.needs.pressure(key)) for key in self.needs.all()}
        pet_hunger = float(self.pet.hunger) if self.pet is not None else 0.0
        pet_key = self._pet_food[0] if self._pet_food else ""
        pet_effects = bool(
            definition is not None
            and (
                "pet" in {str(tag) for tag in definition.tags}
                or any(str(key).startswith("pet:") for key in definition.effects)
            )
        )
        best: tuple[float, Any] | None = None
        fallback: Any = None
        for obj in room:
            key = str(getattr(obj, "inventory_key", "") or "")
            inventory = self.inventories.all().get(key) if key else None
            if inventory is None or not inventory.items:
                continue
            if fallback is None:
                fallback = obj
            score = 0.0
            if definition is not None and key in definition.consumes:
                score += 3.0  # she is using this very container
            for action in self.actions.definitions.values():
                if key not in action.consumes:
                    continue
                for need_key, relief in action.need_relief.items():
                    score += float(relief) * pressures.get(need_key, 0.0)
            if pet_key and key == pet_key:
                score += 0.6 * pressures.get("pet_care", 0.0) + 0.4 * pet_hunger
                if pet_effects:
                    score += 2.0  # feeding / watching the cat: the bowl is the subject
            if best is None or score > best[0] + 1e-9:
                best = (score, obj)
        if best is not None and best[0] > 0.0:
            return best[1]
        return fallback

    # -------------------------------------------------------- context output

    def context(self) -> dict[str, Any]:
        """The current-world slice for the character prompt (§85-§87).

        Deliberately small: where she is, what she is doing (with detail),
        the mode, the cat, notable needs and the active project — never the
        whole sandbox (§86).
        """
        definition = self.actions.definition(self.current_action)
        action_line = ""
        if definition is not None:
            action_line = definition.name
            if self.current_action and self.current_action.detail:
                action_line += f"（{self.current_action.detail}）"
        elif self._is_asleep() is False and self.current_action is None:
            action_line = "闲着"
        location = self.spaces.name(self.character.location)
        pieces = [f"现在她在{location}"]
        if action_line:
            pieces.append(f"正在{action_line}")
        # V35-03 §2: factual phrases only. Both clauses below are things she could name
        # out loud — the room's objects and the stock of a container that is right
        # there — and each is attributable to a ``U1`` item (OB*/IN*). No need values,
        # no revisions, no debug fields: the prompt trace stays item-accountable.
        here = [
            obj.name
            for obj in self.objects.in_space(self.character.location)
            if str(getattr(obj, "name", "") or "").strip()
        ]
        if here:
            pieces.append("这里有" + "、".join(here[:4]))
        container = self._stock_container(self.objects.in_space(self.character.location))
        if container is not None:
            stock = list(self.inventories.all()[container.inventory_key].items.items())[:4]
            if stock:
                pieces.append(
                    f"{container.name}里有" + "、".join(f"{item}×{count}" for item, count in stock)
                )
        pet = self.pet_system.prompt_line() if self.pet_system else ""
        project = next(iter(self.projects.values()), None)
        goal = ""
        if project is not None:
            goal = f"{project['name']}：{project.get('next_action', '')}"
        commission = next(
            (c for c in self.commissions.values() if c.status in ("open", "active")),
            None,
        )
        if commission is not None:
            goal = f"{commission.title or commission.kind}（进度 {commission.progress:.0%}）"
        return {
            "state_line": "；".join(pieces + ([pet] if pet else [])),
            "mode_line": self.modes.prompt_line(),
            "need_line": self.needs.summary_line(),
            "goal": goal,
            "events": list(self._notes[-3:]),
            "location": location,
            "action": action_line,
            "modes": self.modes.ids(),
            "pet": pet,
            "interrupted": (self._interrupted.definition_id if self._interrupted else ""),
        }

    def status_line(self) -> str:
        definition = self.actions.definition(self.current_action)
        where = self.spaces.name(self.character.location)
        doing = definition.name if definition is not None else "闲着"
        return f"{doing}（{where}）"

    def snapshot_dict(self) -> dict[str, Any]:
        return self.context() | {"phase": self.phase.value}


def _json(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, default=str)
