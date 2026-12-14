"""Character-memory audience proof. Unknown history is never inferred to be solo.

The trust root is the live SandboxRuntime and its persisted ExperienceRecord,
not a boolean supplied by a memory row, a nickname, or the summary text.
"""

from __future__ import annotations

import json
from typing import Any

from app.memory.model import Memory

#: 可信的**事实铸造入口**：只有这些 source 能铸出受众证明。
#:
#: 这是一张白名单，不是黑名单——不在表里的来源（插件、衍生事实、任何以后新增的
#: 通道）一律铸不出证明，于是它写下的记忆对谁都不显现，宁可少记也不误记。
#:
#: ``desktop``（2026-12-12，S5 第一方）：本机「聊天」这一路由我们自己的进程发布
#: 事实，身份是**已校验的主人**，伪造面比 QQ 入站还小；缺了它，本机跨过里程碑
#: 学到的那条记忆就铸不出受众，连它关于的那个人在 QQ 私聊里也读不到——「一份
#: 记忆」会在写侧被静默掐断。所以它进白名单，而强烈要求：**只有 desktop 这一路
#: 的 ``FirstParty`` 事实用它**，别给它派第二个用途。
_TRUSTED_FACT_SOURCES = frozenset({"qq", "character_action", "runtime", "desktop"})

#: 本机记忆在 ``provenance`` 里的归属标记（服务端写，模型不能指定）。
#:
#: 只给**本机入口抽出来的**记忆打这个标记；普通 QQ 记忆没有它，继续按原受众规则
#: 读取，一个字都不改。换绑保护只作用于带标记的行——不能把所有 ``source=conversation``
#: 一刀切，也不能拿内容去倒推历史行的归属。
FIRST_PARTY_ORIGIN = "first_party"


def owner_learning_binding(runtime: Any) -> dict[str, Any]:
    """当前**唯一且已验证**的主人绑定；任一条件不成立就返回 ``{}``。

    写侧（本机学习）与读侧（本机记忆召回）都调这一个函数，所以"谁能学"和"谁能读"
    永远同一个答案，换绑之后旧归属当场失效：

    * 档案必须声明核心好友名单，且配置的名字在里面（与启动时 ``validate_core_friend_binding``
      同一口径；坏配置在那里会直接拒启动，这里只返回空，宁可零学习）；
    * 映射必须恰好一位（多一位就不猜）；
    * 这个号必须解析到**档案人物**（``person_bible_*``），不是临时 ``person_qq_*``。
    """
    try:
        config = getattr(runtime, "config", None)
        names = list(getattr(getattr(runtime, "seed", None), "core_friend_names", []) or [])
        if config is None or not names:
            return {}
        from app.config.settings import validate_core_friend_binding

        binding = validate_core_friend_binding(config, bible_core_names=names)
    except Exception:  # noqa: BLE001 - 身份读不出来就等于"没有合法主人"
        return {}
    if binding.get("verified") is not True:
        return {}
    bound = dict(binding.get("bound") or {})
    if len(bound) != 1:
        return {}
    qq, name = next(iter(bound.items()))
    try:
        identity = runtime.persons.for_qq(str(qq))
    except Exception:  # noqa: BLE001
        return {}
    person_id = str(getattr(identity, "person_id", "") or "")
    if not person_id.startswith("person_bible_"):
        return {}
    return {
        "qq": str(qq),
        "person_id": person_id,
        "name": str(name),
        "verified": True,
    }


async def identity_state(database: Any, binding: dict[str, Any]) -> str:
    """当前绑定在**库里的身份状态**：``ok`` / ``init`` / ``conflict`` / ``error``。

    这是写入与召回共用的唯一判据。四个结果的含义：

    * ``ok``：库里恰好有一位持有这个号，且它的双映射（``qq`` + ``character_bible``）
      与配置完全一致——可以学、可以读；
    * ``init``：**真正空库**（没有任何人物持有这个号、也没有这个人物的行），
      只有这种情况允许初始化；
    * ``conflict``：已有行被别人占着、双映射缺失或写错、或配置本身不成立——
      **谁都不许改写身份**，也不许学、不许读受保护记忆；
    * ``error``：查库失败——按 conflict 对待（"读不到"不等于"不存在"）。

    关键区别（审计 G9145）：``init`` 只认"行根本不存在"；只要行在，映射不对就是
    ``conflict``，绝不在入站或本机消息里顺手"修好"成合法身份——那等于把冲突转成授权。
    """
    qq = str((binding or {}).get("qq") or "")
    person_id = str((binding or {}).get("person_id") or "")
    name = str((binding or {}).get("name") or "")
    if not qq or not person_id or not name or database is None:
        return "conflict"
    try:
        from app.sandbox.relations import decode_external_ids

        rows = await database.fetchall("SELECT person_id, external_ids FROM sandbox_persons")
    except Exception:  # noqa: BLE001 - 查不到就是"不成立"
        return "error"
    decoded = [(str(row["person_id"]), decode_external_ids(row["external_ids"])) for row in rows]
    owners = [pid for pid, handles in decoded if handles.get("qq") == qq]
    if len(owners) > 1:
        return "conflict"
    if owners and owners[0] != person_id:
        return "conflict"
    row = next(((pid, handles) for pid, handles in decoded if pid == person_id), None)
    if row is None:
        return "init" if not owners else "conflict"
    handles = row[1]
    if handles.get("qq") == qq and handles.get("character_bible") == name:
        return "ok"
    return "conflict"


async def learning_binding_is_unique(database: Any, binding: dict[str, Any]) -> bool:
    """读侧判据：只有 ``ok`` 才放行受保护记忆（``init`` 也不行）。"""
    return await identity_state(database, binding) == "ok"


def first_party_memory_allows(memory: Memory, *, binding: dict[str, Any] | None) -> bool:
    """一条记忆在当前绑定下是否还能读。

    * 没有本机归属标记 → **一律放行**（普通 QQ 记忆保持原样）；
    * 带了标记 → 必须"当前唯一已验证的主人"就是写它时的那一位，且档案人物一致。
      于是换绑之后：旧号读不到（当前主人不是它）、新号也读不到（归属不是它）。

    缺上下文（绑定读不出来、标记缺字段）一律拒读：这条链路 fail-closed。
    """
    provenance = getattr(memory, "provenance", None) or {}
    if not isinstance(provenance, dict):
        return False
    if str(provenance.get("origin") or "") != FIRST_PARTY_ORIGIN:
        return True
    owner_qq = str(provenance.get("owner_qq") or "")
    person_id = str(provenance.get("person_id") or "")
    if not owner_qq or not person_id:
        return False
    current = binding or {}
    return bool(
        current.get("verified") is True
        and str(current.get("qq") or "") == owner_qq
        and str(current.get("person_id") or "") == person_id
    )


def runtime_matches(runtime: Any, character_id: str, database: Any) -> bool:
    from app.sandbox.runtime import SandboxRuntime

    return (
        isinstance(runtime, SandboxRuntime)
        and bool(character_id)
        and runtime.character_id == character_id
        and runtime.store.database is database
        and getattr(runtime.persons, "_rt", None) is runtime
    )


def pending_invitation_for(runtime: Any, action: Any) -> dict | None:
    """R-30: the accepted invitation bound to *this very* action instance.

    Before R-30 the minting guard only asked "is an invitation pending?" — so an
    invitation whose action had already been interrupted suppressed the audience
    proof of every later, unrelated act, and those memories became invisible to
    everyone. A promise can only speak for the act it accepted: the instance id is
    the binding, and a pending dict without one (pre-R-30 shape) never matches.
    """
    invitation = getattr(runtime, "_accepted_invitation", None)
    if not isinstance(invitation, dict):
        return None
    bound = str(invitation.get("instance_id", "") or "")
    instance = str(getattr(action, "id", "") or "")
    if not bound or not instance or bound != instance:
        return None
    return invitation


def experience_audience(runtime: Any, event: Any, kind: Any, metadata: dict) -> dict:
    """Mint proof only while observing a canonical runtime event, never on load."""
    from app.sandbox.events import SandboxEventType as ET
    from app.sandbox.models import ActionStatus
    from app.sandbox.runtime import SandboxRuntime

    if not isinstance(runtime, SandboxRuntime) or not any(
        item is event for item in runtime.events.recent(limit=256)
    ):
        return {}
    character = runtime.character_id
    participants = [character]
    owner = ""
    involvement = ""
    if event.event_type is ET.ACTION_COMPLETED:
        action = runtime.current_action
        definition = runtime.actions.definitions.get(event.target_entity_id)
        # R-30: an act she accepted *with one specific person* is a private fact about
        # that pair — the write side mints the proof here, so the episode (which the
        # shared-activity fact then merges into) carries an audience at all. Without
        # it the merged episode stayed unproven and neither of them could recall it.
        invitation = pending_invitation_for(runtime, action) if action is not None else None
        if (
            invitation is not None
            and definition is not None
            and action is not None
            and action.status is ActionStatus.completed
            and action.id == metadata.get("action_instance_id")
            and action.definition_id == definition.id
            and event.source_entity_id == "character"
        ):
            invitee = str(invitation.get("person_id", "") or "")
            if invitee and invitee != character:
                return {
                    "version": 1,
                    "producer": "sandbox_runtime_v1",
                    "character_id": character,
                    "participants_complete": True,
                    "participants": [character, invitee],
                    "audience": "private",
                    "person_id": invitee,
                    "involvement": "accepted_invitation",
                    "event_id": event.event_id,
                }
        if (
            action is None
            or definition is None
            or action.status is not ActionStatus.completed
            or action.id != metadata.get("action_instance_id")
            or action.definition_id != definition.id
            or event.source_entity_id != "character"
            or action.source not in {"decision", "seed", "recovery"}
            or definition.social_space
            or any(actor not in {"character", character} for actor in action.involved_entities)
            or pending_invitation_for(runtime, action) is not None
            or runtime._commitment_step_shared(action, definition) is not None
        ):
            return {}
    elif event.event_type is ET.SOCIAL_INTERACTION:
        owner = str(metadata.get("person_id", "") or "")
        if (
            str(kind.value) != "shared_activity"
            or not owner
            or event.target_entity_id != owner
            or event.source_entity_id not in _TRUSTED_FACT_SOURCES
            or event.payload.get("character_id") != character
        ):
            return {}
        # This event contract describes one verified pair. Extra participants
        # invalidate it; hitting any one actor is NOT an audience intersection.
        extra = event.payload.get("actors", [])
        if not isinstance(extra, list) or any(
            actor not in {"character", character, owner} for actor in extra
        ):
            return {}
        participants.append(owner)
    elif event.event_type is ET.RELATIONSHIP_CHANGED:
        # R-33: a *major* relationship change — the milestone the fact actually
        # crossed, not a fact merely declaring "major" — is a fact about this pair
        # alone. It carries the other person as its target, so mint a private
        # certificate for them; without it the derived memory had no audience and
        # even the person it was about could not recall it.
        owner = str(metadata.get("person_id", "") or "")
        if (
            not owner
            or event.target_entity_id != owner
            or event.source_entity_id not in _TRUSTED_FACT_SOURCES
            or event.payload.get("crossed") is not True
        ):
            return {}
        participants.append(owner)
        involvement = "relationship_changed"
    else:
        return {}  # no completeness claim for other event contracts yet
    return {
        "version": 1,
        "producer": "sandbox_runtime_v1",
        "character_id": character,
        "participants_complete": True,
        "participants": participants,
        "audience": "private" if owner else "solo",
        "person_id": owner,
        "involvement": involvement,
        "event_id": event.event_id,
    }


async def _authority_root(memory: Memory, database: Any, character_id: str) -> Memory | None:
    """Which row actually holds the audience proof for this row?

    A correction (``force_supersede``) changes the text, so it cannot carry the
    original ``audience_v1`` (that proof is bound to the episode's deterministic
    content). It carries ``audience_inherited_from`` instead, and that link is only
    honoured when it is the row's real supersede source, in the same character and
    the same scope. Anything else — a fabricated link, a foreign character, a
    different audience — resolves to ``None`` and is denied.
    """
    current = memory
    seen: set[int] = set()
    for _hop in range(8):
        provenance = current.provenance or {}
        if isinstance(provenance.get("audience_v1"), dict):
            return current
        origin = provenance.get("audience_inherited_from")
        if origin is None or current.id in seen:
            return None
        try:
            origin_id = int(origin)
            supersedes = int(current.supersedes_id or 0)
        except (TypeError, ValueError):
            return None
        if origin_id <= 0 or supersedes != origin_id:
            return None
        seen.add(current.id)
        row = await database.fetchone(
            "SELECT * FROM memories WHERE id = ? AND character_id = ? AND scope_key = ?",
            (origin_id, character_id, current.scope_key),
        )
        if row is None:
            return None
        current = Memory.model_validate(dict(row))
    return None


async def _verify_root(root: Memory, database: Any, character_id: str) -> dict | None:
    """Validate an ``audience_v1`` proof against the persisted episode it claims."""
    if root.character_id != character_id or root.source != "sandbox":
        return None
    proof = (root.provenance or {}).get("audience_v1")
    if not isinstance(proof, dict) or proof.get("participants_complete") is not True:
        return None
    if (
        proof.get("producer") != "sandbox_runtime_v1"
        or proof.get("version") != 1
        or proof.get("character_id") != character_id
    ):
        return None
    ids = root.provenance.get("source_experience_ids")
    if not isinstance(ids, list) or len(ids) != 1:
        return None
    row = await database.fetchone(
        "SELECT * FROM sandbox_experiences WHERE id = ? AND character_id = ?",
        (ids[0], character_id),
    )
    if row is None:
        return None
    metadata = json.loads(row["metadata"] or "{}")
    if metadata.get("audience_v1") != proof:
        return None
    events = json.loads(row["source_event_ids"] or "[]")
    actors = json.loads(row["actors"] or "[]")
    if (
        proof.get("event_id") not in events
        or root.provenance.get("source_event_ids") != events
        or actors != proof.get("participants")
        or root.provenance.get("actors") != actors
        or root.summary != row["summary"]
    ):
        return None
    # Validate the promoted content against the persisted episode, too: a
    # memory row cannot borrow a solo proof and substitute someone else's text.
    from app.sandbox.experience import ExperienceRecord
    from app.sandbox.memory_foundation import MemoryCandidateBuilder

    fields = dict(row)
    fields.update(
        timestamp=fields.pop("created_at"),
        actors=actors,
        source_event_ids=events,
        metadata=metadata,
    )
    # `store` persists an empty episode identity as NULL; the model wants "".
    # A kind with no stable identity (e.g. a relationship change) is a valid
    # episode to verify — its identity just falls back inside the builder.
    fields["episode_key"] = str(fields.get("episode_key") or "")
    episode = ExperienceRecord.model_validate(fields)
    candidates = MemoryCandidateBuilder().from_experience(episode, now=episode.timestamp)
    if not candidates or candidates[0].content != root.content:
        return None
    return proof


async def character_memory_allows(
    memory: Memory,
    *,
    runtime: Any,
    database: Any,
    character_id: str,
    qq_id: str,
    is_group: bool,
) -> bool:
    """One fail-closed gate, shared by scoped and legacy retrieval."""
    if not runtime_matches(runtime, character_id, database):
        return False
    if memory.character_id != character_id or memory.scope_key != f"character:{character_id}":
        return False
    try:
        root = await _authority_root(memory, database, character_id)
        if root is None:
            return False
        proof = await _verify_root(root, database, character_id)
        if proof is None:
            return False
        participants = list(proof.get("participants") or [])
        owner = str(proof.get("person_id", "") or "")
        provenance = memory.provenance or {}
        # 修正行可以换正文，但**不能换参与人**：谁在这条经历里出现过仍由原行证明。
        if [str(actor) for actor in (provenance.get("actors") or [])] != participants:
            return False
        if str(provenance.get("person_id", "") or "") != owner:
            return False
        if proof.get("audience") == "solo":
            return not owner and participants == [character_id]
        if (
            proof.get("audience") != "private"
            or is_group
            or not owner
            or participants != [character_id, owner]
        ):
            return False
        # Resolve from the actual character's resolver, and require a unique
        # persisted binding plus a relationship in this character. Never hash,
        # strip prefixes or match display names here.
        person = runtime.persons.for_qq(str(qq_id))
        if person.person_id != owner or person.external_ids.get("qq") != str(qq_id):
            return False
        from app.sandbox.relations import decode_external_ids

        rows = await database.fetchall(
            "SELECT person_id, external_ids, source FROM sandbox_persons"
        )
        matches = [
            r for r in rows if decode_external_ids(r["external_ids"]).get("qq") == str(qq_id)
        ]
        if (
            len(matches) != 1
            or matches[0]["person_id"] != owner
            or matches[0]["source"] not in {"qq", "character_action", "runtime"}
        ):
            return False
        relation = await database.fetchone(
            "SELECT character_id FROM sandbox_relationships"
            " WHERE character_id = ? AND person_id = ?",
            (character_id, owner),
        )
        return relation is not None
    except (ValueError, TypeError, KeyError, AttributeError):
        return False
