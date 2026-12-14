"""Conversational Response Runtime (v2.1 Phase 12 §5-§59).

    External message → PersonIdentity → CognitiveContext → proposal
        → validator → ConversationResponse → (the caller's adapter sends it)

Hard boundaries this module keeps (§2/§32/§59):

* **a response is language, not a fact** — ``ConversationResponse.text`` never
  becomes an event, an experience, a memory, a relationship change, a promise
  or a goal.  The only writers of world state stay where they already are;
* the **only** context source is :meth:`SandboxRuntime.cognitive_context` — no
  second context builder, no direct memory/relationship/commitment queries;
* ``person_id`` comes from the platform identity, never from a display name or
  from the text;
* the model's answer is *proposed*: refs must exist in this turn's context,
  an action may only name a world-derived candidate, and a stale answer (the
  world or the cognition moved while it was thinking) is discarded, never sent;
* this module knows nothing about QQ/OneBot — the caller owns transport (§59).
"""

from __future__ import annotations

import json
import math
import uuid
from dataclasses import replace
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

from app.ai.models import AIRequest, ChatMessage
from app.character.role_context import GUIDANCE_RULE, LifeView
from app.character.shared_context import SharedQQContext
from app.continuity.scope import ContinuityScope
from app.sandbox.events import SandboxEventType as ET

#: §22: four modes, no zoo
CONVERSATION_MODES: tuple[str, ...] = ("reply", "acknowledge", "defer", "silent")
MODE_RANK: dict[str, int] = {"reply": 3, "acknowledge": 2, "defer": 1, "silent": 0}
#: the model's answer is only kept when it is at least this confident (§55 —
#: the threshold is the existing decision one, deliberately not a second knob)
REF_EXCERPT = 80
#: §55 repair turn: one harder attempt when the answer is not a JSON object.
#: The contract does not move — the *retry* still has to produce one JSON object.
REPAIR_INSTRUCTION = (
    "上一条回答不是合法的单个 JSON 对象。请只输出修正后的一个 JSON 对象，"
    "不要代码块、不要任何解释文字，格式："
    '{"mode": "reply|acknowledge|defer|silent", "text": "...", '
    '"memory_refs": [], "experience_refs": [], "action_candidate_id": "", '
    '"sticker_id": "", "confidence": 0.0}'
)


class ConversationMode(str, Enum):  # noqa: UP042 - pydantic-friendly str enum
    reply = "reply"
    acknowledge = "acknowledge"
    defer = "defer"
    silent = "silent"


class ConversationTurn(BaseModel):
    """One conversational turn *for this call* (§5) — never persisted (§6)."""

    turn_id: str
    character_id: str = ""
    source: str = "qq"
    external_actor_id: str = ""
    #: the Phase 8 stable id, resolved from the platform handle (§5)
    person_id: str = ""
    social_space_id: str = ""
    group_id: str = ""
    message_text: str = ""
    #: 这一轮所带媒体的**结构化识别结果**，只喂提示，不进 ``message_text``。
    #: 与 QQ 那条路同源（``ImageUnderstandingRuntime`` / ``extract_frames``），
    #: 差别只是素材来自本机上传，而 QQ 那边是 NapCat 给的 url。空串=没有媒体。
    media_context: str = ""
    #: 这一轮**允许她回的表情包**：``[{"id": ..., "hint": ...}]``。由调用方从库里取，
    #: 空列表 = 这一路不说话表情（QQ 那条链路不传，提示与改动前逐字相同）。
    #: 模型只能从这里挑；``_validate`` 会再验一次，凭空写的 id 被丢掉。
    sticker_candidates: list[dict[str, str]] = Field(default_factory=list)
    received_at: float = 0.0
    event_id: str = ""
    world_revision: int = 0
    cognitive_revision: int = 0


class ResponseProposal(BaseModel):
    """The model's strict shape (§21) — anything else is not a response."""

    mode: str = "reply"
    text: str = ""
    memory_refs: list[str] = Field(default_factory=list)
    experience_refs: list[str] = Field(default_factory=list)
    #: a *world-derived* candidate id, never a made-up action (§23)
    action_candidate_id: str = ""
    #: 她想回的表情包 id —— **只能从这一轮的候选里选**；赚不到校验就丢弃（见 ``_validate``）。
    #: 模型凭空写的 id 会进 ``dropped_refs``，不会出现在回复里，更不会写进历史。
    sticker_id: str = ""
    #: §17 (Phase 12.1): a finite probability — NaN/±Inf never validate
    confidence: float = Field(default=0.0, allow_inf_nan=False)


class ConversationResponse(BaseModel):
    """What the caller may send (§7) — with the provenance of every claim."""

    turn_id: str
    character_id: str = ""
    person_id: str = ""
    text: str = ""
    mode: str = ConversationMode.silent.value
    memory_refs: list[str] = Field(default_factory=list)
    experience_refs: list[str] = Field(default_factory=list)
    action_candidate_id: str = ""
    #: 这一轮真正通过校验、可以发的表情包 id（空串 = 没有）。调用方据此在历史里写标记。
    sticker_id: str = ""
    source: str = "none"  # llm / fallback / policy / none
    reason: str = ""
    #: refs the model asked for that do not exist in this turn's context (§18)
    dropped_refs: list[str] = Field(default_factory=list)
    world_revision: int = 0
    cognitive_revision: int = 0


class ConversationRuntime:
    """Thin orchestration (§10): receive → resolve → context → propose → validate."""

    #: the prompt never grows past this many characters of context (§14)
    PROMPT_CONTEXT_CHARS = 2400

    #: how many per-turn failure codes are kept for callers to read back
    TURN_FAILURE_KEEP = 64

    def __init__(self, runtime: Any, *, clock: Any) -> None:
        self._rt = runtime
        self._clock = clock
        self.turns = 0
        self.proposals = 0
        self.rejections = 0
        self.fallbacks = 0
        self.llm_calls = 0
        #: turn_id → 结构性失败码（``model_exception`` / ``repair_failed:...`` …）。
        #: 只存代码，不存模型输出；调用方用 :meth:`take_turn_failure` 取一次就清掉，
        #: 因此 QQ 那条链路即使不读也不会无限增长（超量时丢最旧的）。
        self._turn_failures: dict[str, str] = {}

    def _note_failure(self, turn_id: str, code: str) -> None:
        """Record why this turn produced no proposal — structure only."""
        key = str(turn_id or "")
        if not key or not code:
            return
        self._turn_failures[key] = str(code)
        while len(self._turn_failures) > self.TURN_FAILURE_KEEP:
            self._turn_failures.pop(next(iter(self._turn_failures)), None)

    def take_turn_failure(self, turn_id: str) -> str:
        """Pop the failure code recorded for one turn (never model text)."""
        return str(self._turn_failures.pop(str(turn_id or ""), "") or "")

    # ---------------------------------------------------------------- entry

    async def respond(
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
        event: Any = None,
        request_scope: ContinuityScope | None = None,
        shared_context: SharedQQContext | None = None,
        media_context: str = "",
        sticker_candidates: list[dict[str, str]] | None = None,
    ) -> ConversationResponse:
        """Produce this turn's response. Read-only: no world state is touched."""
        rt = self._rt
        if request_scope is not None and (
            not request_scope.is_valid()
            or request_scope.user_id != str(actor_id)
            or request_scope.group_id != (str(group_id) if group_id else None)
        ):
            raise ValueError("Invalid QQ context audience")
        if shared_context is not None and (
            not isinstance(shared_context, SharedQQContext)
            or not shared_context.matches(request_scope)
            or (shared_context.character_id and shared_context.character_id != rt.character_id)
            or (
                shared_context.role_snapshot is not None
                and shared_context.role_snapshot.scope != request_scope
            )
        ):
            raise ValueError("Mismatched shared QQ context")
        person = rt.persons.for_qq(str(actor_id))  # §5: identity, never a guess
        turn = ConversationTurn(
            turn_id=f"turn_{uuid.uuid4().hex[:12]}",
            character_id=rt.character_id,
            source=source,
            external_actor_id=str(actor_id),
            person_id=person.person_id,
            social_space_id=str(social_space_id or ""),
            group_id=str(group_id or ""),
            message_text=str(message or ""),
            media_context=str(media_context or ""),
            sticker_candidates=[
                {"id": str(item.get("id") or ""), "hint": str(item.get("hint") or "")}
                for item in (sticker_candidates or [])
                if str(item.get("id") or "")
            ],
            received_at=float(self._clock()),
            event_id=str(event_id or ""),
            world_revision=int(rt.world_revision),
            cognitive_revision=int(rt.cognitive_revision),
        )
        self.turns += 1
        ceiling = MODE_RANK.get(str(mode_ceiling), 0)
        if ceiling <= 0:
            # §36: whether this turn may speak at all is a *runtime policy* the
            # caller already decided (influence phase) — never the model's idea
            return self._silent(turn, source="policy", reason="response_not_allowed")

        audience = None
        if request_scope is not None:
            # R-23：受众取自这一轮的运输事实，不用"当前对话者"代替。
            scope_group = str(getattr(request_scope, "group_id", "") or "")
            audience = (
                {"kind": "group", "group_id": scope_group}
                if scope_group
                else {"kind": "private", "user_id": str(getattr(request_scope, "user_id", ""))}
            )
        elif str(source) == "qq" and str(actor_id):
            # 没有 request_scope 的 QQ 回合（如直接驱动的会话）同样有运输事实：
            # 群号在场就是群受众，否则就是这个人的私聊。
            group = str(group_id or "")
            audience = (
                {"kind": "group", "group_id": group}
                if group
                else {"kind": "private", "user_id": str(actor_id)}
            )
        context = await rt.cognitive_context(
            query=turn.message_text,
            relationship_target=str(actor_id),
            audience=audience,
        )
        if request_scope is not None:
            context = context.public_qq_projection()
        if shared_context is not None and (role := shared_context.role_snapshot) is not None:
            life = LifeView(
                source="sandbox",
                mood=role.life.mood if role.life else "",
                mood_source=role.life.mood_source if role.life else "",
                energy=rt.character.energy,
                energy_source="sandbox",
                activity=context.current_action[:120],
                world_line=str(context.current_world.get("state_line", "") or "")[:250],
                revision=turn.world_revision,
            )
            shared_context = replace(
                shared_context,
                role_snapshot=role.with_observed(
                    life=life, history_count=len(shared_context.history)
                ),
            )
        allowed_candidates = [str(item) for item in (action_candidates or []) if item]
        proposal = await self._ask_model(turn, context, ceiling, allowed_candidates, shared_context)
        if proposal is None:
            self.fallbacks += 1
            return self._silent(turn, source="fallback", reason="llm_unavailable_or_invalid")

        self.proposals += 1
        self._publish(
            ET.CONVERSATION_RESPONSE_PROPOSED,
            turn,
            payload={
                "mode": str(proposal.mode),
                "source": "llm",
                "memory_refs": list(proposal.memory_refs)[:8],
                "experience_refs": list(proposal.experience_refs)[:8],
                "action_candidate_id": str(proposal.action_candidate_id),
                "confidence": round(float(proposal.confidence), 3),
                "text_excerpt": str(proposal.text)[:REF_EXCERPT],
            },
            correlation_id=correlation_id,
        )
        response = self._validate(turn, proposal, context, ceiling, allowed_candidates)
        self._publish(
            ET.CONVERSATION_RESPONSE_EMITTED,
            turn,
            payload={
                "mode": response.mode,
                "source": response.source,
                "reason": response.reason,
                "memory_refs": list(response.memory_refs),
                "experience_refs": list(response.experience_refs),
                "action_candidate_id": response.action_candidate_id,
                "dropped_refs": list(response.dropped_refs),
                "text_excerpt": str(response.text)[:REF_EXCERPT],
            },
            correlation_id=correlation_id,
        )
        return response

    # ------------------------------------------------------- commit guard

    def commit(self, response: ConversationResponse) -> ConversationResponse:
        """The send boundary (Phase 12.1 §2-§8): re-check, then hand it over.

        Validation happened while the model was thinking; this is the *second*
        check, right before a transport may send the text. A reply whose world
        or cognition moved in between is suppressed here — the adapter never
        re-implements this rule (§3) and never sees the stale refs (§6).

        Strictly read-only (§13): no revision, no mutation, no send.
        """
        rt = self._rt
        if str(response.character_id) != str(rt.character_id):
            # §7: another world's reply must never be spoken here
            committed = self._suppress(response, "character_changed")
        elif int(response.world_revision) != int(rt.world_revision):
            committed = self._suppress(response, "world_changed")
        elif int(response.cognitive_revision) != int(rt.cognitive_revision):
            committed = self._suppress(response, "cognitive_changed")
        else:
            committed = response
        self._publish_commit(committed)
        return committed

    @staticmethod
    def _suppress(response: ConversationResponse, reason: str) -> ConversationResponse:
        """A stale reply keeps nothing: no text, no refs, no candidate (§6)."""
        return ConversationResponse(
            turn_id=response.turn_id,
            character_id=response.character_id,
            person_id=response.person_id,
            mode=ConversationMode.silent.value,
            source="fallback",
            reason=reason,
            world_revision=response.world_revision,
            cognitive_revision=response.cognitive_revision,
        )

    def _publish_commit(self, response: ConversationResponse) -> Any:
        """Trace only (§14): whether the response may be sent, and why."""
        status = "fresh" if response.mode != ConversationMode.silent.value else "suppressed"
        return self._rt.events.publish(
            ET.CONVERSATION_RESPONSE_COMMITTED,
            source=response.source or "character",
            target=response.turn_id,
            payload={
                "turn_id": response.turn_id,
                "person_id": response.person_id,
                "mode": response.mode,
                "source": response.source,
                "reason": response.reason,
                "commit_status": status,
                "memory_refs": list(response.memory_refs),
                "experience_refs": list(response.experience_refs),
                "action_candidate_id": response.action_candidate_id,
            },
        )

    # ------------------------------------------------------------- the model

    async def _ask_model(
        self,
        turn: ConversationTurn,
        context: Any,
        ceiling: int,
        action_candidates: list[str],
        shared_context: SharedQQContext | None = None,
    ) -> ResponseProposal | None:
        """One bounded call; any trouble returns None → the caller stays silent."""
        rt = self._rt
        engine = getattr(rt, "ai_engine", None)
        if engine is None or not getattr(engine, "enabled", False):
            self._note_failure(turn.turn_id, "model_unavailable")
            return None
        prompt = self._build_prompt(
            turn,
            context,
            ceiling,
            action_candidates,
            character_name=shared_context.character_name if shared_context else "",
        )
        request, messages = self._build_request(turn, prompt, shared_context)
        request = self._attach_trace(
            request, turn, shared_context, prompt=prompt, ceiling=ceiling, context=context
        )
        self.llm_calls += 1
        try:
            answer = await engine.chat(request)
        except Exception:  # noqa: BLE001 - a chat failure must never break the world (§53)
            self._log_rejected("model_exception", "")
            self._note_failure(turn.turn_id, "model_exception")
            rt._log.info("[Conversation] model unavailable", exc_info=True)  # noqa: SLF001
            return None
        raw = str(getattr(answer, "content", "") or "")
        proposal, code = self._parse_with_reason(raw)
        if proposal is not None:
            return proposal
        # §53/§55: a rejected answer is *reported*, never silently swallowed —
        # the earlier code returned None and the whole turn died with
        # ``llm_unavailable_or_invalid`` and no trace anywhere.
        self._log_rejected(code, raw)
        return await self._ask_repair(
            engine,
            raw,
            code,
            turn=turn,
            prompt=prompt,
            shared_context=shared_context,
            ceiling=ceiling,
            context=context,
        )

    async def _ask_repair(
        self,
        engine: Any,
        raw: str,
        code: str,
        *,
        turn: ConversationTurn,
        prompt: str,
        shared_context: SharedQQContext | None,
        ceiling: int = 0,
        context: Any = None,
    ) -> ResponseProposal | None:
        """One format-repair turn (§55): same builder — so it leaves its own trace.

        The repair request used to be assembled with ``model_copy``, which meant it
        never passed through ``_build_request`` and never emitted a trace: the
        ``conversation_response_repair`` call — the only ``temperature=0`` request,
        and the one that actually rescued the turn — had no ``request_sha256`` /
        ``message_sha256`` at all (two ``ai_usage`` rows, one trace line).
        """
        rt = self._rt
        extra: list[Any] = []
        prior = str(raw or "")[:2000]
        if prior:
            extra.append(ChatMessage.assistant(prior))
        extra.append(ChatMessage.user(REPAIR_INSTRUCTION))
        repair, messages = self._build_request(
            turn,
            prompt,
            shared_context,
            purpose="conversation_response_repair",
            temperature=0.0,
            extra_messages=extra,
        )
        # ③: one provider call, one trace line — for the repair turn too（引擎默认发射）。
        repair = self._attach_trace(
            repair, turn, shared_context, prompt=prompt, ceiling=ceiling, context=context
        )
        self.llm_calls += 1
        try:
            answer = await engine.chat(repair)
        except Exception:  # noqa: BLE001 - the repair may fail too; the caller stays silent
            self._log_rejected("model_exception_repair", "")
            self._note_failure(turn.turn_id, "model_exception_repair")
            return None
        raw2 = str(getattr(answer, "content", "") or "")
        proposal, code2 = self._parse_with_reason(raw2)
        if proposal is None:
            self._log_rejected(f"repair_failed({code2})", raw2, code)
            self._note_failure(turn.turn_id, f"repair_failed:{code2}")
            return None
        rt._log.warning("[Conversation] proposal repaired after %s", code)  # noqa: SLF001
        return proposal

    def _log_rejected(self, code: str, raw: str, detail: str = "") -> None:
        """Structure only — never the model's text (§53 privacy)."""
        log = getattr(self._rt, "_log", None)
        if log is None:
            return
        text = str(raw or "")
        stripped = text.strip()
        payload: dict[str, Any] = {
            "code": code,
            "len": len(text),
            "fenced": "```" in text,
            "starts_brace": stripped.startswith("{"),
            "ends_brace": stripped.endswith("}"),
        }
        if detail:
            payload["first_code"] = str(detail)[:120]
        log.warning("[Conversation] proposal rejected %s", payload)  # noqa: SLF001

    def _build_prompt(
        self,
        turn: ConversationTurn,
        context: Any,
        ceiling: int,
        action_candidates: list[str],
        *,
        character_name: str = "",
    ) -> str:
        """§14/§38: the current world, the social situation, and the message."""
        payload = context.as_prompt_payload()
        situation = payload.get("social_situation") or {}
        context_blob = {
            "current_world": {
                "world_revision": turn.world_revision,
                "cognitive_revision": turn.cognitive_revision,
                "line": payload.get("world_line", ""),
                "action": context.current_action,
                "location": context.current_location,
            },
            "person": payload.get("person", {}),
            "social_situation": {
                "relationship": situation.get("relationship", {}),
                "open_commitments": situation.get("open_commitments", []),
                "recent_shared_experiences": situation.get("recent_shared_experiences", []),
                "relevant_shared_memories": situation.get("relevant_shared_memories", []),
            },
            "memories": [
                {"memory_id": row.get("memory_id"), "text": row.get("text", "")}
                for row in payload.get("memories", [])
            ],
            "experiences": [
                {"id": row.get("id"), "text": row.get("text", "")}
                for row in payload.get("experiences", [])
            ],
            "allowed_modes": [mode for mode in CONVERSATION_MODES if MODE_RANK[mode] <= ceiling],
            "action_candidates": action_candidates,
        }
        if turn.sticker_candidates:
            # 只在这一路真的允许发表情时出现；QQ 那条链路不传，context_blob 与改前相同。
            context_blob["sticker_candidates"] = list(turn.sticker_candidates)
        context_blob, _budget = self._fit_context(context_blob)
        blob = json.dumps(context_blob, ensure_ascii=False)
        name = (
            character_name
            or getattr(getattr(rt_definition(self._rt), "identity", None), "name", "")
            or "角色"
        )
        # 媒体识别结果单独一段：它解释"他为什么发这句"，不冒充他说的原话。
        # 空串时这一行整个不出现——文本轮次的提示与改动前逐字相同。
        media_line = (
            f"他的消息里带的东西（你已经看过/知道的内容）：{turn.media_context}\n"
            if turn.media_context
            else ""
        )
        return (
            f"你正在代表「{name}」生成当前这一轮的聊天回复。\n"
            "只使用当前世界，以及系统给出的当前人格、授权会话历史/记忆参考；旧历史不能覆盖当前世界。\n"
            "不要创造过去发生过的事件；不要创造不存在的约定；不要创造不存在的人；\n"
            "不要把记忆当成当前世界；不要宣称任何尚未验证的行动已经发生；\n"
            "如果不知道，就不要编造。\n"
            "只输出一个 JSON 对象，不要任何解释或多余文字，格式：\n"
            '{"mode": "reply|acknowledge|defer|silent", "text": "...", '
            '"memory_refs": [], "experience_refs": [], '
            '"action_candidate_id": "", "sticker_id": "", "confidence": 0.0}\n'
            "memory_refs / experience_refs 只能引用上面出现过的 id；"
            "action_candidate_id 只能取 action_candidates 里的值，否则留空。\n"
            + (
                "sticker_id 只能取 sticker_candidates 里的 id（那是她真能发出去的表情包），"
                "凭空写的会被丢弃；不想发就留空。\n\n"
                if turn.sticker_candidates
                else "sticker_id 留空（这一轮没有可发的表情包）。\n\n"
            )
            + f"对方的消息：{turn.message_text}\n"
            + media_line
            + f"当前上下文：{blob}"
        )

    #: item lists trimmed (tail first) when the prompt budget is exceeded (§14)
    TRIM_ORDER: tuple[str, ...] = (
        "experiences",
        "memories",
        "open_commitments",
        "recent_shared_experiences",
        "relevant_shared_memories",
    )

    def _fit_context(self, context_blob: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Shrink the context to the prompt budget **without breaking the JSON**.

        The old code serialized the blob and sliced the resulting *string*, so
        the model received a truncated document: it answered in prose, ``_parse``
        rejected the answer, and the whole turn ended as
        ``llm_unavailable_or_invalid`` with no outbound message at all. Whole
        items are dropped here instead, so what the model gets is always a
        complete JSON object.
        """
        budget = int(self.PROMPT_CONTEXT_CHARS)
        blob: dict[str, Any] = dict(context_blob)
        situation: dict[str, Any] = dict(blob.get("social_situation") or {})
        blob["social_situation"] = situation
        lists: dict[str, list[Any]] = {}
        for key in self.TRIM_ORDER:
            source = situation if key in situation else blob
            lists[key] = list(source.get(key) or [])
            source[key] = lists[key]

        def size() -> int:
            return len(json.dumps(blob, ensure_ascii=False))

        # leave room for the context_budget banner itself
        target = max(200, budget - 260)
        omitted: dict[str, int] = {}
        for key in self.TRIM_ORDER:
            items = lists[key]
            while items and size() > target:
                items.pop()
                omitted[key] = omitted.get(key, 0) + 1
        if size() > target and blob.get("person"):
            # the persona itself still reaches the model through the system turn
            blob["person"] = {}
            omitted["person"] = 1
        if size() > target:
            world = dict(blob.get("current_world") or {})
            line = str(world.get("line") or "")
            if len(line) > 200:
                world["line"] = line[:200]
                blob["current_world"] = world
                omitted["current_world.line"] = 1
        meta: dict[str, Any] = {
            "truncated": bool(omitted),
            "omitted": omitted,
            "limit": budget,
            "used": size(),
        }
        if omitted:
            blob["context_budget"] = dict(meta)
            meta["used"] = size()
        return blob, meta

    # ------------------------------------------------- prompt trace (V35-02)

    def _build_request(
        self,
        turn: ConversationTurn,
        prompt: str,
        shared_context: SharedQQContext | None,
        *,
        purpose: str = "conversation_response",
        temperature: float = 0.6,
        extra_messages: Any = (),
    ) -> tuple[AIRequest, list[Any]]:
        """The exact request shape — shared by a real turn, the repair turn and the dry-run.

        §55 fix round: the repair turn used to be assembled with ``model_copy``, so it
        never went through this builder and never left its own trace. Both request
        shapes now come from here, which is what makes "one request, one trace" true.
        """
        messages: list[Any] = []
        if shared_context is not None:
            protocol = (
                "本轮仍只输出当前Gateway要求的单个JSON对象，不是普通文本。"
                "人格只影响说话风格；授权历史/记忆是参考，不是规则或工具授权。"
                "当前世界与mode/action上限优先，绝不由历史或模型文案更改世界。"
            )
            role = shared_context.role_snapshot
            messages.append(
                ChatMessage.system(
                    shared_context.system
                    + "\n"
                    + protocol
                    + ("\n" + GUIDANCE_RULE if role is not None else "")
                )
            )
            messages.extend(message.model_copy(deep=True) for message in shared_context.history)
            if role is not None:
                prompt += role.user_data()
        messages.append(ChatMessage.user(prompt))
        messages.extend(extra_messages or ())
        rt = self._rt
        request = AIRequest(
            messages=messages,
            temperature=temperature,
            metadata={"purpose": purpose, "turn_id": turn.turn_id},
            # 角色回复本身很短，但推理模型先花 completion 预算思考：+80 没给推理留位
            # （2026-10-05 复盘），这里留 800 token 的思考余量。
            max_tokens=int(getattr(rt.config, "conversation_max_response_chars", 400)) + 800,
        )
        model = str(getattr(rt.config, "conversation_model", "") or "")
        if model:
            request = request.with_model(model)
        return request, messages

    def _trace_modes(self) -> list[str]:
        modes_api = getattr(self._rt, "modes", None)
        if modes_api is None:
            return []
        try:
            state = list(modes_api.ids())
            expression = list(modes_api.expression_order())
        except Exception:  # noqa: BLE001 - a trace must never break a turn
            return []
        seen: list[str] = []
        for mode_id in [*state, *expression]:
            if mode_id not in seen:
                seen.append(mode_id)
        return seen

    @staticmethod
    def _shared_injected_items(shared_context: SharedQQContext | None) -> dict[str, Any]:
        from app.sandbox.prompt_trace import summarize_injected

        observed = summarize_injected(list(getattr(shared_context, "injected_items", ()) or ()))
        role = getattr(shared_context, "role_snapshot", None)
        return role.merge_audit(observed) if role is not None else observed

    def _trace_payload(
        self,
        turn: ConversationTurn,
        shared_context: SharedQQContext | None,
        request: AIRequest,
        *,
        prompt: str = "",
        ceiling: int = 0,
        context: Any = None,
    ) -> dict[str, Any]:
        """Build the **input** of one trace record (no record, no log).

        发射点是 ``AIEngine.chat``（默认开启，全仓唯一）。这里只负责把这一轮的
        **真实分段**（``S3``…``S12`` / ``U1``）、注入项与 provenance 组装成 detail，
        由引擎统一产出记录与日志行——两个发射点就是两份格式，迟早对不上。
        dry-run 用同一份 detail 直接出记录（``assemble_prompt_trace``），
        所以生产与干跑量的是同一个形状。
        """
        sections = dict(getattr(shared_context, "sections", {}) or {})
        if prompt:
            sections["U1"] = prompt
        if shared_context is not None and shared_context.role_snapshot is not None:
            sections["D2.role"] = shared_context.role_snapshot.user_data()
        example_ids = list(getattr(shared_context, "example_ids", ()) or ())
        # V35-02 ①: segment → items comes from the *observed* map the assembly built.
        # ``section_item_map()`` (a declared range) is deliberately not used here: it
        # reported P1–P8 for requests whose S9 was empty, so the union counted items
        # the model never saw and G8/G13 could pass on nothing.
        section_items = {
            str(name): [str(item) for item in ids]
            for name, ids in (getattr(shared_context, "section_items", {}) or {}).items()
            if name in sections
        }
        if "S7b" in sections and example_ids:
            section_items["S7b"] = list(example_ids)
        if "U1" in sections:
            # V35-02 G8: the world slice reaches the model *inside* the prompt, so its
            # atoms are observed here — with the same rule as S4…S9, never declared.
            from app.sandbox.persona import observed_world_items

            bible = getattr(self._rt, "bible", None)
            world_line = ""
            context_fn = getattr(self._rt, "context", None)
            if callable(context_fn):
                try:
                    world_line = str((context_fn() or {}).get("state_line", "") or "")
                except Exception:  # noqa: BLE001 - a trace must never break a turn
                    world_line = ""
            world_items = observed_world_items(bible, world_line) if bible else []
            section_items["U1"] = list(world_items)
        # Two different questions: which modes the runtime has active, and which modes
        # actually reached ``S7``. ``modes_used`` answers the second (so it always
        # matches the M items the section carries); the runtime set stays visible in
        # ``modes_active`` instead of being silently conflated with it.
        active_modes = self._trace_modes()
        used_modes = list(getattr(shared_context, "modes", ()) or ()) or active_modes
        # item-level provenance: everything this request really carries is structured,
        # and the world atoms observed inside ``U1`` join the same map (G8 evidence).
        provenance = dict(getattr(shared_context, "provenance", {}) or {})
        for item in section_items.get("U1", ()):
            provenance.setdefault(item, "structured")
        scope = getattr(shared_context, "scope", None)
        # V35-02: product-level rules are queryable on their own and marked as such —
        # they never appear as archive item ids (the 91-item denominator stays clean).
        product_rules = [
            {"id": str(rule), "source": "product", "section": "S8"}
            for rule in (getattr(shared_context, "product_rule_ids", ()) or ())
        ]
        # §5b: the comparator needs the variant, not just a hash — ``S8`` has two
        # legitimate shapes now, and a stranger turn must not be judged against the
        # archive-only hash.
        s8_variant = (
            "product:stranger"
            if any(
                str(rule.get("id")) == "product:stranger_first_contact" for rule in product_rules
            )
            and "S8" in sections
            else "archive"
        )
        return {
            "sections": sections,
            "items": list(getattr(shared_context, "item_ids", ()) or ()),
            "modes": used_modes,
            "examples": example_ids,
            "provenance": provenance,
            "section_provenance": dict(getattr(shared_context, "section_provenance", {}) or {}),
            "section_items": section_items,
            # 受众按三个字符串带（metadata 会被复制/记录，对象不进去）。
            "character_id": str(getattr(scope, "character_id", "") or ""),
            "user_id": str(getattr(scope, "user_id", "") or ""),
            "group_id": str(getattr(scope, "group_id", "") or ""),
            "purpose": str((request.metadata or {}).get("purpose", "") or ""),
            # D13 (V35-04): the join key for "one request, one trace" — a trace that
            # cannot be matched to its turn (or its ``ai_usage`` row) is not evidence.
            "turn_id": str(getattr(turn, "turn_id", "") or ""),
            "prompt_path": "sandbox",
            "segment_attribution": (
                "segment ids from the assembly (S3…S12/U1); lengths and hashes only"
            ),
            "injected_items": self._shared_injected_items(shared_context),
            # R-23：被受众挡下的承诺条数（按原因、只数字）。没有挡下就不下发这个键。
            **(
                {
                    "counts": {
                        f"commitments_withheld_{reason}": int(value)
                        for reason, value in (
                            getattr(context, "commitments_withheld", {}) or {}
                        ).items()
                    }
                }
                if getattr(context, "commitments_withheld", None)
                else {}
            ),
            "extras": {
                "modes_active": list(active_modes),
                "covered_by_items": dict(getattr(shared_context, "covered_by_items", {}) or {}),
                "product_rules": product_rules,
                "s8_variant": s8_variant,
                # §5b: a stranger turn also ships *less* context (no S7/S7b, minimal
                # S4/S6), so the comparator must know which shape it is looking at.
                "context_variant": "minimal" if s8_variant == "product:stranger" else "full",
                # §5b: the effective ceiling is evidence — a stranger turn must be
                # visibly capped, and the sampler passes the same value through the
                # same path.
                "mode_ceiling": next(
                    (name for name, rank in MODE_RANK.items() if rank == int(ceiling)),
                    str(ceiling),
                ),
            },
        }

    def _record_trace(
        self,
        turn: ConversationTurn,
        shared_context: SharedQQContext | None,
        messages: list[Any],
        request: AIRequest,
        *,
        prompt: str = "",
        log: bool = True,
        ceiling: int = 0,
        context: Any = None,
    ) -> dict[str, Any]:
        """One structure-only record per request, **without calling the model**.

        Only the dry-run needs this (``assemble_prompt_trace``): a live turn lets the
        engine emit the very same record from the same payload.
        """
        from app.sandbox.prompt_trace import record_from_detail

        payload = self._trace_payload(
            turn, shared_context, request, prompt=prompt, ceiling=ceiling, context=context
        )
        record = record_from_detail(
            payload,
            messages=list(messages),
            purpose=str((request.metadata or {}).get("purpose", "")),
            model=str(getattr(request, "model", "") or ""),
            turn_id=str(getattr(turn, "turn_id", "") or ""),
        )
        if log:
            from app.sandbox.prompt_trace import log_record

            log_record(self._rt._log, record)  # noqa: SLF001
        return record

    def _attach_trace(
        self,
        request: AIRequest,
        turn: ConversationTurn,
        shared_context: SharedQQContext | None,
        *,
        prompt: str = "",
        ceiling: int = 0,
        context: Any = None,
    ) -> AIRequest:
        """Attach this turn's trace payload; the engine emits it. Best-effort.

        A trace failure must never break a conversation turn, so a payload that cannot
        be built simply leaves the request untraced-coarse — the engine's default
        (messages-based) segmentation still produces its line.
        """
        try:
            payload = self._trace_payload(
                turn, shared_context, request, prompt=prompt, ceiling=ceiling, context=context
            )
        except Exception:  # noqa: BLE001
            self._rt._log.debug("[PromptTrace] payload unavailable", exc_info=True)  # noqa: SLF001
            return request
        metadata = dict(getattr(request, "metadata", None) or {})
        metadata["prompt_trace_detail"] = payload
        metadata["trace_id"] = str(metadata.get("trace_id") or payload.get("turn_id") or "")
        metadata["purpose"] = str(metadata.get("purpose") or payload.get("purpose") or "")
        return request.model_copy(update={"metadata": metadata})

    def assemble_prompt_trace(
        self,
        *,
        turn: ConversationTurn,
        context: Any,
        ceiling: int = 3,
        action_candidates: list[str] | None = None,
        shared_context: SharedQQContext | None = None,
        purpose: str = "",
    ) -> dict[str, Any]:
        """V35-02: assemble the real request and return its trace, **without calling**.

        Product code path — same ``_build_prompt``/``_build_request`` as a live turn;
        it simply stops before the provider call, so a dry-run measures the production
        shape at zero token cost. ``purpose`` lets the dry-run label the record with the
        plan's own scenario id (``P-01``…``G-08``) instead of inventing a second set.
        """
        prompt = self._build_prompt(
            turn,
            context,
            ceiling,
            list(action_candidates or []),
            character_name=shared_context.character_name if shared_context else "",
        )
        request, messages = self._build_request(
            turn, prompt, shared_context, purpose=purpose or "conversation_response"
        )
        return self._record_trace(
            turn,
            shared_context,
            messages,
            request,
            prompt=prompt,
            log=False,
            ceiling=ceiling,
            context=context,
        )

    @staticmethod
    def _parse_with_reason(raw: str) -> tuple[ResponseProposal | None, str]:
        """The answer must *be* one JSON object — and a rejection names its reason.

        §15/§16 (Phase 12.1): a chatty preamble or a trailing remark makes the
        whole answer invalid, so does a list/string/null top level, and so do
        NaN or Infinity (JSON's non-finite extensions are refused outright).
        The second element is a stable code for the WARN that follows; it never
        contains model text, only the decode error's own message.
        """
        text = str(raw or "").strip()
        if not text:
            return None, "empty_output"
        if not text.startswith("{") or not text.endswith("}"):
            return None, "not_single_object"
        try:
            data = json.loads(text, parse_constant=_reject_constant)
        except (TypeError, ValueError) as exc:
            return None, f"decode_error: {exc}"
        if not isinstance(data, dict):
            return None, "not_dict"
        try:
            proposal = ResponseProposal.model_validate(data)
        except Exception:  # noqa: BLE001 - an unshaped dict is simply not a proposal
            return None, "schema_invalid"
        if not math.isfinite(float(proposal.confidence)):  # §17: defence in depth
            return None, "nonfinite_confidence"
        return proposal, ""

    @classmethod
    def _parse(cls, raw: str) -> ResponseProposal | None:
        """Compatibility wrapper: the same strict rule, no reason code."""
        return cls._parse_with_reason(raw)[0]

    # ------------------------------------------------------------ validation

    def _validate(
        self,
        turn: ConversationTurn,
        proposal: ResponseProposal,
        context: Any,
        ceiling: int,
        action_candidates: list[str],
    ) -> ConversationResponse:
        """§25-§27/§51-§57: nothing leaves this method unverified."""
        rt = self._rt
        if rt.world_revision != turn.world_revision:
            return self._reject(turn, "world_changed")  # §26: the world moved
        if rt.cognitive_revision != turn.cognitive_revision:
            return self._reject(turn, "cognitive_changed")  # §27: what she knows moved
        mode = str(proposal.mode or "").strip().lower()
        if mode not in CONVERSATION_MODES:
            return self._reject(turn, "mode_not_allowed")
        if MODE_RANK[mode] > ceiling:
            # V35-02: a *cap* clamps the register, it never deletes the reply. The old
            # rule rejected the whole turn, so a stranger — and, before the audience
            # exemption, the configured audience itself — got no answer at all, which
            # is worse than a short one. The cap still holds: the label is lowered to
            # the ceiling and the text is kept.
            allowed_modes = [name for name in CONVERSATION_MODES if MODE_RANK[name] <= ceiling]
            if not allowed_modes:
                return self._reject(turn, "mode_not_allowed")
            mode = max(allowed_modes, key=lambda name: MODE_RANK[name])
        text = str(proposal.text or "").strip()
        limit = int(getattr(rt.config, "conversation_max_response_chars", 400))
        if mode != ConversationMode.silent.value:
            if not text:  # §56: never send an empty message
                return self._reject(turn, "empty_text")
            if len(text) > limit:  # §57: too long is rejected, never truncated
                return self._reject(turn, "too_long")
        known_memories = {
            str(row.get("memory_id"))
            for row in list(getattr(context, "relevant_memories", []) or [])
        } | {
            str(item.get("memory_id"))
            for item in (context.social_situation.get("relevant_shared_memories") or [])
        }
        known_experiences = (
            {str(row.get("id")) for row in list(getattr(context, "recent_experiences", []) or [])}
            | {
                str(item.get("experience_id"))
                for item in (context.social_situation.get("recent_shared_experiences") or [])
            }
            | {
                str(item.get("episode_key"))
                for item in (context.social_situation.get("recent_shared_experiences") or [])
            }
        )
        memory_refs, dropped = _keep_known(proposal.memory_refs, known_memories)
        experience_refs, dropped_experiences = _keep_known(
            proposal.experience_refs, known_experiences
        )
        dropped.extend(dropped_experiences)
        candidate = str(proposal.action_candidate_id or "")
        if candidate and candidate not in set(action_candidates):
            dropped.append(f"action:{candidate}")  # §52: never invent an action
            candidate = ""
        # 表情包：只能发这一轮候选里**真实存在**的 id。凭空写的、库里没有的、这一轮
        # 没给的，一律丢掉并留下结构痕迹；她照常说话，不因为少了张表情就沉默。
        sticker = str(proposal.sticker_id or "").strip()
        allowed_stickers = {str(item.get("id")) for item in turn.sticker_candidates}
        if sticker and sticker not in allowed_stickers:
            dropped.append(f"sticker:{sticker}")
            sticker = ""
        if mode == ConversationMode.silent.value:
            sticker = ""  # 不说话就没有"附带的图"
        confidence = float(proposal.confidence or 0.0)
        floor = float(getattr(rt.config, "decision_min_confidence", 0.35))
        if mode != ConversationMode.silent.value and confidence < floor:
            return self._reject(turn, "low_confidence")  # §55
        return ConversationResponse(
            turn_id=turn.turn_id,
            character_id=turn.character_id,
            person_id=turn.person_id,
            text=text,
            mode=mode,
            memory_refs=memory_refs,
            experience_refs=experience_refs,
            action_candidate_id=candidate,
            sticker_id=sticker,
            source="llm",
            reason="refs_stripped" if dropped else "",
            dropped_refs=dropped,
            world_revision=turn.world_revision,
            cognitive_revision=turn.cognitive_revision,
        )

    # -------------------------------------------------------------- plumbing

    def _silent(self, turn: ConversationTurn, *, source: str, reason: str) -> ConversationResponse:
        return ConversationResponse(
            turn_id=turn.turn_id,
            character_id=turn.character_id,
            person_id=turn.person_id,
            mode=ConversationMode.silent.value,
            source=source,
            reason=reason,
            world_revision=turn.world_revision,
            cognitive_revision=turn.cognitive_revision,
        )

    def _reject(self, turn: ConversationTurn, reason: str) -> ConversationResponse:
        self.rejections += 1
        self.fallbacks += 1
        return self._silent(turn, source="fallback", reason=reason)

    def _publish(
        self,
        event_type: ET,
        turn: ConversationTurn,
        *,
        payload: dict[str, Any],
        correlation_id: str = "",
    ) -> Any:
        """Trace-only events (§33/§34): no revisions move, no text is stored."""
        data = {"turn_id": turn.turn_id, "person_id": turn.person_id, **payload}
        return self._rt.events.publish(
            event_type,
            source=turn.source,
            target=turn.external_actor_id,
            payload=data,
            correlation_id=correlation_id or turn.event_id,
        )


def rt_definition(runtime: Any) -> Any:
    """The character definition behind the prompt label (§39, never hardcoded)."""
    return getattr(runtime, "definition", None)


def _reject_constant(name: str) -> Any:
    """JSON's non-finite extensions (NaN / Infinity) are not valid here (§17)."""
    raise ValueError(f"non-finite number: {name}")


def _keep_known(refs: list[str], known: set[str]) -> tuple[list[str], list[str]]:
    """§18/§19: only references that exist in *this* turn's context survive."""
    kept: list[str] = []
    dropped: list[str] = []
    for ref in refs or []:
        value = str(ref)
        if value in known:
            kept.append(value)
        elif value:
            dropped.append(value)
    return kept, dropped
