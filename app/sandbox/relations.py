"""Social & Relationship Dynamics (v2.1 Phase 8 §4-§38).

    ExternalWorldEvent → SocialInteractionFact → RelationshipUpdateEngine
        → StateMutation → RELATIONSHIP_CHANGED → (Context / Decision / Memory)

Design boundaries this module holds:

* the bible's ``relationships`` section is the *canonical initial* definition
  (§4/§28) — runtime state never writes back to it;
* a **person** is not a QQ id (§7): ``PersonIdentity.external_ids`` maps
  platform handles onto a stable ``person_id``;
* relationship state is **character-scoped** (§6): the same person in two
  worlds is two states, and there is no global relationship map;
* every change is a deterministic, small, reversible step produced by an
  *interaction fact* — never by a model, never by memory retrieval
  (§10/§14/§25/§35/§38);
* an invitation is not an accepted activity (§19/§33): the invite, the
  acceptance and the shared activity are three separate facts.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

from app.config.settings import explicit_core_friends
from app.sandbox.events import SandboxEventType as ET
from app.sandbox.mutations import StateMutation
from app.sandbox.prompt_trace import log_mask_for_bindings

logger = logging.getLogger("CatooBot.Sandbox")


class InteractionSignificance(str, Enum):  # noqa: UP042 - §18
    trivial = "trivial"
    normal = "normal"
    meaningful = "meaningful"
    major = "major"


class PersonIdentity(BaseModel):
    """A person, independent of any single platform (§7/§31)."""

    person_id: str
    display_name: str = ""
    #: platform handle → id, e.g. {"qq": "424242"}
    external_ids: dict[str, str] = Field(default_factory=dict)
    source: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class RelationshipState(BaseModel):
    """Dynamic relationship state for one (character, person) pair (§5)."""

    character_id: str = ""
    person_id: str = ""
    relation_type: str = "acquaintance"
    trust: float = Field(default=0.3, ge=0.0, le=1.0)
    familiarity: float = Field(default=0.1, ge=0.0, le=1.0)
    closeness: float = Field(default=0.1, ge=0.0, le=1.0)
    social_comfort: float = Field(default=0.3, ge=0.0, le=1.0)
    positive_interactions: int = 0
    negative_interactions: int = 0
    interaction_count: int = 0
    last_interaction_at: float = 0.0
    source: str = "runtime"
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: float = 0.0
    updated_at: float = 0.0

    @property
    def key(self) -> str:
        return f"{self.character_id}|{self.person_id}"


class SocialInteractionFact(BaseModel):
    """One *verified* interaction — the only input relationship accepts (§9)."""

    interaction_id: str
    character_id: str = ""
    person_id: str = ""
    interaction_type: str = "message_received"
    source: str = "qq"
    timestamp: float = 0.0
    social_space_id: str = ""
    outcome: str = ""
    significance: InteractionSignificance = InteractionSignificance.normal
    importance: float = Field(default=0.3, ge=0.0, le=1.0)
    #: the platform handles this fact proves — persisted with the person so a
    #: later surface can resolve the same person without guessing (§7/§31)
    external_ids: dict[str, str] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def create(cls, **kwargs: Any) -> SocialInteractionFact:
        kwargs.setdefault("interaction_id", f"si_{uuid.uuid4().hex[:12]}")
        return cls(**kwargs)


#: deterministic deltas per interaction type (§11-§13) — small on purpose
INTERACTION_RULES: dict[str, dict[str, float]] = {
    "message_received": {"familiarity": 0.01},
    "direct_chat": {"familiarity": 0.01},
    "group_interaction": {"familiarity": 0.005},
    "game_invitation": {"familiarity": 0.01},  # the invite itself is not a bond
    "invitation_accepted": {"familiarity": 0.02, "closeness": 0.02},
    "invitation_declined": {"social_comfort": -0.01},
    "shared_activity": {
        "familiarity": 0.03,
        "closeness": 0.03,
        "trust": 0.01,
        "social_comfort": 0.02,
    },
    "game_played": {"familiarity": 0.03, "closeness": 0.03, "trust": 0.01, "social_comfort": 0.02},
    "help_received": {"trust": 0.03, "closeness": 0.02},
    "help_given": {"trust": 0.01, "closeness": 0.01},
    "interaction_ignored": {"social_comfort": -0.015, "closeness": -0.01},
    "no_response": {"trust": -0.01, "social_comfort": -0.01},
    # Phase 9 §22/§46: a promise's outcome reaches the relationship *only* as a
    # fact — the deltas stay small and live here with every other social rule
    "commitment_fulfilled": {"trust": 0.02, "closeness": 0.01, "social_comfort": 0.01},
    "commitment_broken": {"trust": -0.03, "social_comfort": -0.02},
    "commitment_rescheduled": {"social_comfort": -0.005},
}

#: significance scales a fact's deltas — trivial traffic moves nothing (§18)
SIGNIFICANCE_MULTIPLIER: dict[InteractionSignificance, float] = {
    InteractionSignificance.trivial: 0.0,
    InteractionSignificance.normal: 1.0,
    InteractionSignificance.meaningful: 1.5,
    InteractionSignificance.major: 2.0,
}

#: inertia: no single fact may move a dimension further than this (§12)
MAX_DELTA_PER_FACT = 0.05

#: crossing one of these marks a *major* relationship change (§27)
MILESTONES = (0.5, 0.7, 0.85)

#: messages with no social substance never move the relationship (§18)
_TRIVIAL_RE = re.compile(r"^(哈+|呵+|嗯+|哦+|噢+|在吗|在不在|？+|\?+|\.{3,}|…+)$")


def classify_significance(
    content: str, *, interaction_type: str, core_person: bool = False
) -> InteractionSignificance:
    """Deterministic significance for a chat-derived fact (§18)."""
    if interaction_type not in ("message_received", "direct_chat", "group_interaction"):
        return InteractionSignificance.meaningful
    text = (content or "").strip()
    if len(text) <= 2 or _TRIVIAL_RE.match(text):
        return InteractionSignificance.trivial
    if core_person and len(text) >= 8:
        return InteractionSignificance.meaningful
    return InteractionSignificance.normal


def person_id_for(*, kind: str, value: str) -> str:
    """Stable id from one platform handle (deterministic across restarts)."""
    digest = hashlib.sha1(f"{kind}:{value}".encode()).hexdigest()[:10]  # noqa: S324 - identity, not security
    return f"person_{kind}_{digest}" if kind != "bible" else f"person_bible_{digest}"


def decode_external_ids(raw: Any) -> dict[str, str]:
    """Stored ``external_ids`` JSON → mapping, dropping legacy fake entries.

    Phase 8 rows could hold ``{"person_id": "person_qq_x"}``: the person id is
    already its own column, so that value maps nowhere and is reported empty
    (§5) — never guessed into a QQ identity.
    """
    try:
        data = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except Exception:  # noqa: BLE001 - a corrupt cell is simply "no mapping"
        return {}
    if set(data) == {"person_id"}:
        return {}
    return {str(key): str(value) for key, value in data.items() if value}


class PersonIdentityResolver:
    """Maps platform handles (qq today, more later) onto person ids (§7/§31).

    A QQ id only reaches a bible core friend through an *explicit* mapping
    (§9): ``core_friend_identities: {"123456": 示例好友}`` (or the mapping form of
    ``core_friend_ids``). The legacy one-entry list keeps working while it is
    unambiguous — one id and one bible core friend; anything ambiguous falls
    back to a plain ``person_qq_*`` identity **and warns** instead of guessing.
    """

    def __init__(self, runtime: Any) -> None:
        self._rt = runtime
        self._warned: set[str] = set()

    # ---------------------------------------------------------------- entry

    def for_qq(self, qq_id: str, *, display_name: str = "") -> PersonIdentity:
        """QQ handle → identity; only an explicit mapping reaches a core friend."""
        qq = str(qq_id)
        name = self._core_name_for(qq)
        if name:
            person = self._bible_person(name)
            if person is not None:
                identity = person.model_copy(deep=True)
                identity.external_ids.setdefault("qq", qq)
                identity.display_name = identity.display_name or display_name
                return identity
            self._warn(
                f"missing:{name}",
                f"core-friend mapping names {name!r}, but the bible declares no such"
                f" person — QQ {qq} stays a plain person_qq identity",
            )
        if self._legacy_ambiguous(qq):
            self._warn(
                f"ambiguous:{qq}",
                f"core-friend configuration cannot express which bible friend QQ {qq} is"
                " — using a plain person_qq identity; configure core_friend_identities"
                " (or core_friend_ids as a mapping) to bind them explicitly",
            )
        return PersonIdentity(
            person_id=person_id_for(kind="qq", value=qq),
            display_name=display_name,
            external_ids={"qq": qq},
            source="qq",
        )

    # -------------------------------------------------------------- mapping

    def core_map(self) -> dict[str, str]:
        """QQ id → bible core friend name, from *explicit* configuration only.

        Delegates to :func:`app.config.settings.explicit_core_friends` so the
        sandbox, the relationship table and the proactive-chat gate can never
        disagree about who is a core friend.
        """
        cfg = self._live_config()
        if cfg is None:
            return {}
        return explicit_core_friends(cfg, core_names=self._core_names())

    def _live_config(self) -> Any:
        """The sandbox config that is live *now*, not the boot snapshot.

        ``SandboxRuntime.config`` is the ``SandboxConfig`` handed in at start.
        Saving 「主人」 writes ``sandbox.core_friend_identities`` and replaces
        ``bot.config`` (``ConfigAdminService.apply``), but the sandbox keeps the
        object it was built with — so reading ``rt.config`` here would keep
        answering with the pre-save mapping until the process restarts, and a
        just-bound owner stayed a ``person_qq_*`` stranger on the chat page
        while the settings page already showed the new binding.
        """
        bot = getattr(self._rt, "bot", None)
        live = getattr(getattr(bot, "config", None), "sandbox", None)
        if live is not None:
            return live
        return getattr(self._rt, "config", None)

    def _core_name_for(self, qq: str) -> str:
        name = self.core_map().get(qq, "")
        if name and name not in self._core_names():
            self._warn(
                f"unknown:{qq}",
                f"core-friend mapping for QQ {qq} names {name!r}, which is not a bible"
                " core friend — the mapping is ignored",
            )
            return ""
        return name

    def _legacy_ambiguous(self, qq: str) -> bool:
        """True when the old list form claims this QQ but cannot express the map."""
        cfg = self._live_config()
        explicit = getattr(cfg, "core_friend_identities", None) or {}
        if isinstance(explicit, dict) and any(explicit.values()):
            # 显式映射已经给了「谁是主人」的答案，旧列表不在生效范围内：
            # 再为它告警只会把一串号原样打进日志，并且把「被替换掉的旧号」说成歧义。
            return False
        raw = getattr(cfg, "core_friend_ids", []) or []
        if not isinstance(raw, (list, tuple)):
            return False
        ids = [str(item) for item in raw]
        if qq not in ids or self._core_name_for(qq):
            return False
        if len(ids) > 1:
            return True  # several ids with no names: never bind them all to one
        return len(self._core_names()) != 1  # one id, but which bible friend?

    def _core_names(self) -> list[str]:
        return [str(name) for name in getattr(self._rt.seed, "core_friend_names", []) or []]

    def _bible_person(self, name: str) -> PersonIdentity | None:
        state = self._rt.relationships_dyn.initial_for_name(name)
        if state is None:
            return None
        return PersonIdentity(
            person_id=state.person_id,
            display_name=name,
            external_ids={"character_bible": name},
            source="bible",
        )

    def _warn(self, key: str, message: str) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        log = getattr(self._rt, "_log", logger)
        # 这些告警是**另一个日志出口**，它们会拼接 QQ 号：与路由控制台走同一份遮罩，
        # 名单为空时同样 fail-closed（审计 2026-11-25 高危②）。
        log.warning("[Sandbox] %s", self._log_mask()(message))

    def _log_mask(self) -> Any:
        try:
            ids = tuple(self.core_map())
        except Exception:  # noqa: BLE001 - a broken config must never print raw ids
            ids = ()
        return log_mask_for_bindings(ids)


def _initial_value(configured: Any, field: str, default: float) -> float:
    """配置里的初始值优先（None = 用档案默认），并夹在 0..1。"""
    value = getattr(configured, field, None)
    if value is None:
        return default
    return max(0.0, min(1.0, float(value)))


def initial_states(
    definition: Any, *, character_id: str, clock: Any, core_relationship: Any = None
) -> list[RelationshipState]:
    """Bible relationships → initial dynamic states (§28, no name matching).

    ``core_relationship``（``sandbox.core_friend_relationship``）只覆盖
    **core 好友**的起始数值；留空即档案默认档位。
    """
    now = float(clock())
    states: list[RelationshipState] = []
    for relationship in getattr(definition, "relationships", []) or []:
        name = str(getattr(relationship, "name", "") or "")
        if not name:
            continue
        relation_type = str(getattr(relationship, "type", "acquaintance") or "acquaintance")
        core = bool(getattr(relationship, "core", False))
        if core:
            # 起始数值：core 档默认 0.7/0.5/0.6/0.8，可被 sandbox.core_friend_relationship 覆盖
            trust = _initial_value(core_relationship, "trust", 0.7)
            familiarity = _initial_value(core_relationship, "familiarity", 0.5)
            closeness = _initial_value(core_relationship, "closeness", 0.6)
            social_comfort = _initial_value(core_relationship, "social_comfort", 0.8)
        else:
            trust, familiarity, closeness, social_comfort = 0.3, 0.1, 0.1, 0.3
        states.append(
            RelationshipState(
                character_id=character_id,
                person_id=person_id_for(kind="bible", value=name),
                relation_type=relation_type,
                trust=trust,
                familiarity=familiarity,
                closeness=closeness,
                social_comfort=social_comfort,
                source="character_bible",
                metadata={"name": name},
                created_at=now,
                updated_at=now,
            )
        )
    return states


class RelationshipUpdateEngine:
    """InteractionFact → deterministic deltas → canonical mutation (§11-§14)."""

    def __init__(self, runtime: Any) -> None:
        self._rt = runtime
        self.applied = 0
        self.milestones = 0
        #: facts whose state change could not be persisted (reported, never hidden)
        self.persist_failures = 0

    def deltas_for(self, fact: SocialInteractionFact) -> dict[str, float]:
        base = dict(INTERACTION_RULES.get(fact.interaction_type, {}))
        if not base:
            return {}
        multiplier = SIGNIFICANCE_MULTIPLIER[fact.significance]
        if multiplier <= 0.0:
            return {}
        out: dict[str, float] = {}
        for field, delta in base.items():
            value = delta * multiplier
            out[field] = max(-MAX_DELTA_PER_FACT, min(MAX_DELTA_PER_FACT, value))
        return out

    async def apply(
        self, fact: SocialInteractionFact, *, correlation_id: str = "", causation_id: str = ""
    ) -> tuple[RelationshipState, bool]:
        """Apply one fact; returns (state, milestone_crossed).

        Order (§26): read before → compute after → apply → *record the mutation*
        → persist → announce. The mutation trail's ``before``/``after`` are the
        values that end up persisted; a failed write is reported, never
        silently promoted to "committed" (§27) and never rolled back — the
        in-memory relationship stays the truth the world keeps using.
        """
        state = await self._rt.relationships_dyn.ensure(fact.person_id)
        mutation_facts = self.deltas_for(fact)
        positive = any(delta > 0 for delta in mutation_facts.values())
        negative = any(delta < 0 for delta in mutation_facts.values())
        crossed = False
        changes: list[tuple[str, float, float]] = []
        for field, delta in mutation_facts.items():
            before = float(getattr(state, field))
            after = max(0.0, min(1.0, before + delta))
            if after == before:
                continue
            changes.append((field, before, after))
            if any(before < mark <= after for mark in MILESTONES):
                crossed = True
        for field, _before, after in changes:
            setattr(state, field, after)
        state.interaction_count += 1
        state.last_interaction_at = float(fact.timestamp or self._rt._clock())  # noqa: SLF001
        state.updated_at = float(self._rt._clock())  # noqa: SLF001
        if positive:
            state.positive_interactions += 1
        if negative:
            state.negative_interactions += 1

        significance = "major" if crossed else fact.significance.value
        for field, before, after in changes:
            self._rt.mutations.record(  # canonical mutation trail (§14)
                StateMutation(
                    target=f"relationship:{fact.person_id}",
                    field=field,
                    before=before,
                    after=after,
                    source=fact.source,
                    reason=fact.interaction_type,
                    # a relationship moves *alongside* the world, never inside
                    # it: it must not invalidate a decision already in flight
                    # for world-legality reasons — see cognitive_revision (§13)
                    affects_world=False,
                )
            )
        # one fact, one cognitive step (§13): what she knows changed, whether
        # that moved one dimension or four
        self._rt.note_cognitive_change(reason=fact.interaction_type)
        persisted = await self._rt.relationships_dyn.save(state)
        if not persisted and self._rt.relationships_dyn.available:
            self.persist_failures += 1
            log = getattr(self._rt, "_log", logger)
            log.warning(  # §27: bookkeeping never crashes the world, but never lies
                "[Sandbox] relationship state for %s could not be persisted"
                " (in-memory state kept, world continues)",
                fact.person_id,
            )
        self.applied += 1
        if crossed:
            self.milestones += 1
        self._rt.events.publish(
            ET.RELATIONSHIP_CHANGED,
            source=fact.source,
            target=fact.person_id,
            payload={
                "person_id": fact.person_id,
                "interaction_type": fact.interaction_type,
                "interaction_id": fact.interaction_id,
                "significance": significance,
                # 事实的真实来源（``qq`` / ``desktop`` / …）：经历记录据此写下
                # ``external_source``（这条关系变化是哪条入口学到的）。缺了它，
                # 两条入口的经历都只能记成空串，provenance 分不清来源。
                "source": fact.source,
                "fields": [field for field, _b, _a in changes],
                "trust": round(state.trust, 3),
                "familiarity": round(state.familiarity, 3),
                "closeness": round(state.closeness, 3),
                "social_comfort": round(state.social_comfort, 3),
                "relation_type": state.relation_type,
                "persisted": bool(persisted),
                # R-33：真正跨过里程碑（0.5/0.7/0.85）才算 major 关系变更；
                # 事实直接声明 major 但没跨里程碑的是另一回事，不得据此铸受众。
                "crossed": bool(crossed),
                # R-33 文字面：事实携带的 QQ 昵称（若有），供经历摘要用正常称呼，
                # 而不是 person_qq_… 这种内部 id。
                "display_name": str(fact.metadata.get("display_name", "") or ""),
            },
            causation_id=causation_id,
            correlation_id=correlation_id,
        )
        return state, crossed


class RelationshipStore:
    """Persistence + in-memory cache for dynamic relationship states (§30).

    Reuses the shared SQLite database (``sandbox_relationships`` /
    ``sandbox_persons``); character isolation is enforced by every query.
    """

    def __init__(self, runtime: Any) -> None:
        self._rt = runtime
        self._db = runtime.store.database
        self._cache: dict[str, RelationshipState] = {}
        self._initial: list[RelationshipState] = []

    @property
    def available(self) -> bool:
        return self._db is not None

    # ------------------------------------------------------------ initial

    def seed_initial(self) -> list[RelationshipState]:
        """Bible relationships → canonical starting states (§28)."""
        self._initial = initial_states(
            self._rt.definition,
            character_id=self._rt.character_id,
            clock=self._rt._clock,
            core_relationship=getattr(
                getattr(self._rt, "config", None), "core_friend_relationship", None
            ),
        )
        return list(self._initial)

    def initial_for_name(self, name: str) -> RelationshipState | None:
        for state in self._initial:
            if state.metadata.get("name") == name:
                return state
        return None

    def initial_for_person(self, person_id: str) -> RelationshipState | None:
        """The bible-side state of a canon friend (labels for other layers)."""
        for state in self._initial:
            if state.person_id == person_id:
                return state
        return None

    async def seed_persisted(self) -> None:
        """Persist the canonical states that are not in the database yet."""
        for state in self._initial:
            existing = await self.get(state.person_id)
            if existing is None:
                self._cache[state.person_id] = state
                await self.save(state)

    # -------------------------------------------------------------- access

    async def _peek(self, person_id: str) -> RelationshipState | None:
        """The cached/loaded instance — for the engine and ``ensure`` only."""
        if person_id in self._cache:
            return self._cache[person_id]
        if not self.available:
            return None
        row = await self._db.fetchone(
            "SELECT data FROM sandbox_relationships WHERE character_id = ? AND person_id = ?",
            (self._rt.character_id, person_id),
        )
        if row is None:
            return None
        state = RelationshipState.model_validate(json.loads(row["data"]))
        self._cache[person_id] = state
        return state

    async def get(self, person_id: str) -> RelationshipState | None:
        """Read a state as a *copy*: reads are not a way to write (§38).

        Handing out the cached instance would let a caller (a prompt builder,
        a decision, a memory query) mutate the relationship in place, without
        a mutation record and without persistence. Only
        :meth:`RelationshipUpdateEngine.apply` writes, via ``ensure`` + ``save``.
        """
        state = await self._peek(person_id)
        return state.model_copy(deep=True) if state is not None else None

    async def ensure(self, person_id: str) -> RelationshipState:
        """The live state for the single writer path — engine/apply only.

        Loads, or starts a fresh neutral state (someone new); never persisted
        until :meth:`save` is called.
        """
        state = await self._peek(person_id)
        if state is not None:
            return state
        now = float(self._rt._clock())
        state = RelationshipState(
            character_id=self._rt.character_id, person_id=person_id, created_at=now, updated_at=now
        )
        self._cache[person_id] = state
        return state

    async def save(self, state: RelationshipState) -> bool:
        self._cache[state.person_id] = state
        if not self.available:
            return False
        now = float(self._rt._clock())
        state.updated_at = now
        try:
            await self._db.execute(
                """INSERT INTO sandbox_relationships (character_id, person_id, data, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(character_id, person_id) DO UPDATE SET
                       data = excluded.data, updated_at = excluded.updated_at""",
                (state.character_id, state.person_id, json.dumps(state.model_dump()), now),
            )
        except Exception:  # noqa: BLE001 - relationship bookkeeping never breaks the world
            return False
        return True

    async def forget(self, person_id: str, *, reason: str = "user_revoked") -> dict[str, Any]:
        """遗忘一个人的关系状态（P3/I-04），返回状态迁移记录。

        硬删那一行并把缓存清掉：只清缓存会“重启后又回来”，那不算遗忘。
        迁移记录只含 ``before_digest``（旧状态的 sha256）与是否存在，不回吐内容。
        """
        record: dict[str, Any] = {
            "person_id": person_id,
            "reason": reason,
            "existed": False,
            "before_digest": "",
            "deleted": False,
        }
        row = None
        if self.available:
            row = await self._db.fetchone(
                "SELECT data FROM sandbox_relationships WHERE character_id = ? AND person_id = ?",
                (self._rt.character_id, person_id),
            )
        if row is not None:
            record["existed"] = True
            record["before_digest"] = hashlib.sha256(str(row["data"]).encode("utf-8")).hexdigest()
        elif person_id in self._cache:
            record["existed"] = True
            record["before_digest"] = hashlib.sha256(
                json.dumps(self._cache[person_id].model_dump(), sort_keys=True).encode("utf-8")
            ).hexdigest()
        self._cache.pop(person_id, None)
        if row is not None:
            await self._db.execute(
                "DELETE FROM sandbox_relationships WHERE character_id = ? AND person_id = ?",
                (self._rt.character_id, person_id),
            )
            record["deleted"] = True
        return record

    async def important(self, *, limit: int = 3) -> list[RelationshipState]:
        """Most relevant states for continuity/context (never the whole DB, §24/§26)."""
        states = list(self._cache.values())
        if self.available:
            rows = await self._db.fetchall(
                "SELECT data FROM sandbox_relationships WHERE character_id = ?"
                " ORDER BY updated_at DESC LIMIT 50",
                (self._rt.character_id,),
            )
            cached = set(self._cache)
            for row in rows:
                state = RelationshipState.model_validate(json.loads(row["data"]))
                if state.person_id in cached:
                    continue
                self._cache[state.person_id] = state
                states.append(state)
        states.sort(key=lambda s: (-(s.closeness + s.trust), -s.last_interaction_at, s.person_id))
        return [state.model_copy(deep=True) for state in states[:limit]]

    async def remember_person(
        self,
        person_id: str,
        *,
        display_name: str = "",
        external_ids: dict[str, str] | None = None,
        source: str = "runtime",
        allow_rebind: bool = False,
    ) -> None:
        """Keep the platform→person mapping (§7/§31). Best-effort.

        ``external_ids`` stores the *real* handles (``{"qq": "123456"}``) —
        never the person id: ``person_id`` is already its own column and a fake
        self-mapping would be worthless to any future surface (§4). An empty
        mapping never overwrites a known one.
        """
        if not self.available:
            return
        # 冲突不覆盖（审计 G9145）：入站消息、本机消息、衍生事实都**不是**授权，
        # 已有的非空映射与来者不一致时不改写——否则"改坏的行"会被下一轮顺手修成
        # 合法身份，等于把冲突转成授权。只有明确的设置换绑传 ``allow_rebind=True``。
        #
        # 普通入站也**不许丢字段**（审计 G9562）：来者只带 ``{"qq": ...}`` 时，
        # 若整块替换，档案行的 ``character_bible`` 会被抹掉——档案人物当场变成
        # "映射不完整"，受保护记忆再也读不到，等于普通消息夺取了档案身份。
        # 所以非换绑路径做**合并**：已有键保留，来者只补不删。
        if not allow_rebind:
            try:
                existing = await self.person_row(person_id)
            except Exception:  # noqa: BLE001 - 读不到就不覆盖（fail-closed）
                return
            if existing is not None:
                current = dict(existing.get("external_ids") or {})
                incoming = {k: v for k, v in (external_ids or {}).items() if v}
                for key in ("qq", "character_bible"):
                    if current.get(key) and incoming.get(key) and current[key] != incoming[key]:
                        return
                merged_ids = dict(current)
                merged_ids.update(incoming)
                external_ids = merged_ids
        payload = json.dumps(
            {str(key): str(value) for key, value in (external_ids or {}).items() if value}
        )
        try:
            await self._db.execute(
                """INSERT INTO sandbox_persons
                       (person_id, display_name, external_ids, source, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(person_id) DO UPDATE SET
                       display_name = CASE
                           WHEN excluded.display_name <> '' THEN excluded.display_name
                           ELSE sandbox_persons.display_name END,
                       external_ids = CASE
                           WHEN excluded.external_ids <> '{}' THEN excluded.external_ids
                           ELSE sandbox_persons.external_ids END,
                       source = CASE
                           -- R-32: the platform binding is the trust root; an internal
                           -- or derived fact may never overwrite it (a kept promise
                           -- used to relabel a QQ-bound person as "commitment" and the
                           -- audience gate then refused their shared memories).
                           -- QQ outranks a character-action binding, so a later world
                           -- fact cannot replace a real handle either.
                           WHEN excluded.source = 'qq'
                               AND sandbox_persons.source <> 'qq' THEN excluded.source
                           WHEN sandbox_persons.source IN ('qq', 'character_action')
                               THEN sandbox_persons.source
                           WHEN excluded.source <> '' THEN excluded.source
                           ELSE sandbox_persons.source END,
                       updated_at = excluded.updated_at""",
                (
                    person_id,
                    display_name,
                    payload,
                    source,
                    float(self._rt._clock()),
                ),
            )
        except Exception:  # noqa: BLE001 - identity bookkeeping never breaks the world
            pass

    async def person_row(self, person_id: str) -> dict[str, Any] | None:
        """The stored identity, with legacy mappings decoded away (§5).

        Phase 8 rows could contain ``{"person_id": ...}`` in ``external_ids``;
        that is *not* a platform mapping and is reported as empty rather than
        mistaken for a QQ identity.
        """
        if not self.available:
            return None
        row = await self._db.fetchone(
            "SELECT person_id, display_name, external_ids, source, updated_at"
            " FROM sandbox_persons WHERE person_id = ?",
            (person_id,),
        )
        if row is None:
            return None
        return {
            "person_id": str(row["person_id"]),
            "display_name": str(row["display_name"]),
            "external_ids": decode_external_ids(row["external_ids"]),
            "source": str(row["source"]),
            "updated_at": float(row["updated_at"]),
        }

    async def rebind_person_atomic(
        self,
        person_id: str,
        *,
        expected_external_ids: dict[str, str] | None,
        expected_display_name: str | None,
        new_external_ids: dict[str, str],
        new_display_name: str,
    ) -> str:
        """换绑的唯一**原子**写入（审计 G9233）。

        预检/快照读到的旧值与真正写入之间原来是一条普通 upsert：中间被别人改过
        的行会被直接覆盖。这里把「核旧映射 + 核显示名 + 核新号唯一 + 条件更新」
        放进同一个 ``BEGIN IMMEDIATE`` 事务，读和写之间没有缝：

        返回 ``"ok"`` / ``"missing"``（目标行没了）/ ``"stale"``（旧映射或显示名
        已被改动）/ ``"taken"``（新号已被别的人物占用）/ ``"failed"``（条件更新
        未命中，什么都没写）。查库异常向上抛，由调用方按失败补偿。
        """
        if not self.available:
            return "failed"
        payload = json.dumps(
            {str(key): str(value) for key, value in (new_external_ids or {}).items() if value}
        )
        new_qq = str((new_external_ids or {}).get("qq") or "")
        expected_qq = str((expected_external_ids or {}).get("qq") or "")
        expected_bible = str((expected_external_ids or {}).get("character_bible") or "")
        now = float(self._rt._clock())

        def _work(conn: Any) -> str:
            row = conn.execute(
                "SELECT person_id, display_name, external_ids FROM sandbox_persons"
                " WHERE person_id = ?",
                (person_id,),
            ).fetchone()
            if row is None:
                return "missing"
            current = decode_external_ids(row["external_ids"])
            row_display = str(row["display_name"] or "")
            if expected_external_ids is not None:
                if current.get("qq") != expected_qq:
                    return "stale"
                if expected_bible and current.get("character_bible") != expected_bible:
                    return "stale"
            if expected_display_name is not None and row_display != str(expected_display_name):
                return "stale"
            if new_qq:
                for other in conn.execute(
                    "SELECT person_id, external_ids FROM sandbox_persons WHERE person_id <> ?",
                    (person_id,),
                ).fetchall():
                    if decode_external_ids(other["external_ids"]).get("qq") == new_qq:
                        return "taken"
            cursor = conn.execute(
                "UPDATE sandbox_persons SET external_ids = ?, display_name = ?,"
                " source = 'qq', updated_at = ?"
                " WHERE person_id = ? AND external_ids = ? AND display_name = ?",
                (
                    payload,
                    new_display_name,
                    now,
                    person_id,
                    row["external_ids"],
                    row["display_name"],
                ),
            )
            return "ok" if int(cursor.rowcount or 0) == 1 else "failed"

        result = await self._db.run_in_transaction(_work, immediate=True)
        if result == "ok":
            self._cache.pop(person_id, None)
        return str(result)

    def describe(self, state: RelationshipState) -> str:
        """Neutral one-liner for prompts/decision context (§23)."""
        return (
            f"{state.metadata.get('name') or state.person_id}："
            f"{state.relation_type}，信任 {state.trust:.2f}，"
            f"熟悉 {state.familiarity:.2f}，亲近 {state.closeness:.2f}"
        )
