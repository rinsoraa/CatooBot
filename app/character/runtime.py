"""CharacterRuntime: the face users talk to.

One entry point for the chat surface::

    reply = await runtime.respond(event, text, history_provider=...)

It composes persona + narrative state + relationship + relevant memories
into a prompt (ContextBuilder), gets a reply from the AIEngine, screens it
(ResponseProcessor), then hands back text. Memory extraction is scheduled by
the caller after the reply is delivered.

Degrade rules (spec v0.3 §53): memory unavailable → chat without memories;
state unavailable → defaults; persona reload failure → keep last persona.

本文件同时引用 v0.3 / v0.6 / v0.7 / v0.8 §n（角色+工具+Agent 混版）。"""

from __future__ import annotations

import json
import logging
import time
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from app.ai.errors import AIError
from app.ai.models import AIRequest, AIResponse, ChatMessage
from app.character.context import CharacterContextBuilder
from app.character.relationship import Relationship, RelationshipManager
from app.character.response import CharacterResponseProcessor
from app.character.role_context import (
    GUIDANCE_RULE,
    DesktopAudience,
    LifeView,
    RoleContextService,
    rendered_memory_ids,
)
from app.character.state import MOOD_LEVELS, CharacterState, StateManager
from app.character.turn import TurnOrigin
from app.continuity.scope import ContinuityContextView, ContinuityScope
from app.memory.manager import MemoryManager
from app.tasks.resource_intent import is_non_action_collection_turn
from app.tools.models import RouteJournal, RouteTarget, RouteTrace, new_route_id
from app.utils.narrator import narrate

if TYPE_CHECKING:
    from app.ai.engine import AIEngine
    from app.character.persona import Persona
    from app.character.persona_manager import PersonaManager
    from app.memory.extraction import MemoryExtractor

__all__ = ["CharacterRuntime"]


class _TurnScope:
    """Just enough for ``scope_hash()``: the audience of one character turn.

    The prompt trace salts and hashes these three fields; nothing else about the
    turn is exposed here, so no plain id ever reaches a trace record.
    """

    __slots__ = ("character_id", "group_id", "user_id")

    def __init__(self, *, character_id: str = "", user_id: str = "", group_id: str = "") -> None:
        self.character_id = str(character_id or "")
        self.user_id = str(user_id or "")
        self.group_id = str(group_id or "")


def _turn_sections(
    messages: list[ChatMessage],
    history: list[ChatMessage] | None,
    user_text: str,
    media_context: str,
) -> dict[str, str]:
    """The segments of the *real* QQ prompt, taken from the very messages sent.

    Why coarse (system / history / user / media): ``CharacterContextBuilder.build``
    joins every system block into **one** string, so per-segment attribution
    (``S4``/``S7``…, the ids the sandbox path uses) simply does not exist here.
    Rather than re-splitting the joined text — which would be a second truth —
    this reports what is actually known, and the record says so explicitly.
    """
    sections: dict[str, str] = {}
    if messages:
        sections["system"] = str(getattr(messages[0], "content", "") or "")
    if history:
        sections["history"] = "\n".join(str(getattr(m, "content", "") or "") for m in history)
    sections["user"] = str(user_text or "")
    if media_context:
        sections["media"] = str(media_context)
    return sections


#: intent class -> console phrasing (structured decision, never raw thoughts)
THOUGHT_TEXT = {
    "simple": "这句就是聊天，自己回",
    "tool_assisted": "这句要用一下工具",
    "multi_step": "这句得拆成几步来做",
    "long_running": "这句像是长期的事",
}


class CharacterTurnMode(StrEnum):
    """单回合能力模式（Phase 8E Follow-up 2）。

    **只在这一次 respond() 调用内生效**，不写回任何共享配置：
      * NORMAL    —— 既有完整能力路径（Agent + 工具编排都可用）；
      * CHAT_ONLY —— 只生成自然语言：**不调用** Agent，**不调用** ToolOrchestrator，
                     本回合不产生工具调用、action_id 或任务创建。
    """

    NORMAL = "normal"
    CHAT_ONLY = "chat_only"


def _sandbox_enabled(sandbox: Any) -> bool:
    """Is the sandbox switch actually on for this runtime?

    V35-03 后续修复：这五处原来写的是 ``getattr(sandbox, "enabled", False)``，但
    ``SandboxRuntime`` 把开关放在 ``config.enabled`` 上、自己并没有 ``enabled``
    属性 —— 于是这五道门**永远为假**：她的生活状态、生活记忆、世界上下文、交互
    记账从来进不了这条路径的对话，也不会在回复后同步状态。改成先看对象自身是否
    真有该属性（测试替身/将来包装器仍能直接给），否则读它的 config。
    """
    if sandbox is None:
        return False
    if hasattr(sandbox, "enabled"):
        return bool(sandbox.enabled)
    return bool(getattr(getattr(sandbox, "config", None), "enabled", False))


def _chat_only_text(text: str) -> str:
    """CHAT_ONLY 回合的安全文本（§4.2）：疑似工具调用的 JSON 也不能被路由成工具请求。"""
    stripped = str(text or "").strip()
    if stripped.startswith("{") and (
        '"tool"' in stripped or '"arguments"' in stripped or '"tool_calls"' in stripped
    ):
        return "这回合我只跟你聊两句，不动手。"
    return text


class CharacterRuntime:
    def __init__(
        self,
        persona_manager: PersonaManager,
        engine: AIEngine,
        memory_manager: MemoryManager | None = None,
        extractor: MemoryExtractor | None = None,
        database: Any = None,
        topics: Any = None,
        tools: Any = None,
        agent: Any = None,
        logger: logging.Logger | None = None,
        clock: Any = time.time,
    ) -> None:
        self._log = logger or logging.getLogger("CatooBot.Character")
        self.personas = persona_manager
        self.engine = engine
        self.memory = memory_manager
        self.extractor = extractor
        self.states = StateManager(database, logger=self._log, clock=clock)
        self.relationships = RelationshipManager(database, logger=self._log, clock=clock)
        self.topics = topics  # optional TopicManager: boosts related memories
        self.tools = tools  # optional ToolRuntime: enables contextual tool use
        self.agent = agent  # optional AgentRuntime: enables multi-step goals
        self.sandbox: Any = None  # optional SandboxRuntime (v2.0): her life
        # Phase 3E：Minecraft Agent Bridge（LLM Tool 的唯一入口；Bot 装配）
        self.minecraft_agent: Any = None
        # Phase 5C：Minecraft 身份桥 + 持久世界记忆（Bot 装配；只提供上下文）
        self.minecraft_memory: Any = None
        # Phase 8B：只读跨平台身份解析器（Bot 装配）。**只提供上下文，不参与权限**；
        # 没有它就降级为未知身份 —— 绝不按昵称猜人、绝不跨服务器复用绑定。
        self.identity_resolver: Any = None
        # Phase 6A：世界活动（只读：她"现在在做什么"由 Bot 装配的 ActivityRuntime 提供）
        self.activity: Any = None
        # Phase 7A §五十：只读的 LifeIntent 服务（拿不到就不加意图上下文）
        self.initiative: Any = None
        self.builder = CharacterContextBuilder()
        self.processor = CharacterResponseProcessor(logger=self._log)
        self.expression_store: Any = None  # optional ExpressionStore (Task 22)
        self.role_context: RoleContextService | None = None
        self.role_context_enabled = False
        self.expression_config: Any = None  # optional ExpressionConfig (Task 22)
        self.metrics: Any = None  # optional Metrics (Task 22 counters)
        self._clock = clock
        # Phase 8A：进程内**有界**的路由证据环（结构化、可关联、不含原文/思维链）。
        self.routes = RouteJournal(max_traces=64)

    # ------------------------------------------------------------- bootstrap

    async def start(self) -> None:
        await self.personas.load()
        await self.states.load()
        persona = self.personas.persona
        if persona.is_configured():
            self._log.info("Character active: %s", persona.identity.name or persona.name)
        else:
            self._log.info("Character persona is empty — configure it in the WebUI (/character)")

    # ------------------------------------------------------------ main chat

    async def respond_desktop(
        self, audience: DesktopAudience, text: str, history: list[ChatMessage]
    ) -> AIResponse:
        """Render the same character on a strictly local, text-only audience."""
        if not audience.is_valid():
            raise ValueError("invalid desktop audience")
        scope_key = f"desktop:{audience.installation}"
        persona = self.personas.persona
        persisted = await self.states.load()
        state = CharacterState(
            mood=persisted.mood if persisted.mood in MOOD_LEVELS else "neutral",
            energy=persisted.energy,
        )
        # Only the committed room name crosses channels. Activity detail,
        # commitments, cognition and relationship observations may contain QQ data.
        world = None
        sandbox = self.sandbox
        if sandbox is not None and _sandbox_enabled(sandbox):
            try:
                room = sandbox.spaces.name(sandbox.character.location)
                world = {"state_line": f"现在她在{room}"} if room else None
            except Exception:
                self._log.debug("Desktop sandbox location unavailable")
        memories = []
        if self.memory is not None:
            try:
                memories = [
                    item.memory
                    for item in await self.memory.retrieve_scored(text, scope_keys=[scope_key])
                    if item.memory.scope_key == scope_key
                    and (
                        item.memory.provenance.get("domain") == "capability"
                        or (
                            item.memory.source == "explicit"
                            and item.memory.provenance.get("domain") == "desktop_owner"
                        )
                    )
                    and item.memory.provenance.get("verification") == "confirmed"
                ]
            except Exception:
                self._log.debug("Desktop memories unavailable")
        trace: dict[str, Any] = {}
        messages = self.builder.build(
            persona,
            state,
            Relationship(user_id=scope_key),
            memories,
            history,
            text,
            world=world,
            context_trace=trace,
        )
        if self.role_context_enabled and self.role_context is not None:
            role = await self.role_context.snapshot(
                audience,
                text,
                canon_ids=[
                    str(key)
                    for items in (persona.prompt_section_items or {}).values()
                    for key in items
                ],
                life=LifeView(
                    "sandbox" if world else "character_state",
                    mood=state.mood,
                    energy=state.energy,
                    mood_source="character_state",
                    energy_source="character_state",
                    world_line=world["state_line"] if world else "",
                    revision=sandbox.world_revision if world else None,
                ),
                memories=memories,
                visible_memory_ids=rendered_memory_ids(trace.get("injected_items", {})),
                history_count=len(history),
            )
            messages[0] = ChatMessage.system(messages[0].content + "\n" + GUIDANCE_RULE)
            messages[-1] = ChatMessage.user(messages[-1].content + role.user_data())
        response = await self.engine.chat(
            AIRequest(
                messages=messages,
                metadata={"purpose": "desktop_chat", "prompt_trace": False},
            )
        )
        return response.model_copy(update={"content": self.processor.sanitize(response.content)})

    async def respond(
        self,
        session_id: str,
        user_id: int | str,
        user_text: str,
        *,
        turn_origin: TurnOrigin,
        origin_metadata: dict[str, str] | None = None,
        history: list[ChatMessage] | None = None,
        user_name: str | None = None,
        is_group: bool = False,
        temperature: float | None = None,
        time_context=None,
        extra_instruction: str | None = None,
        record_interaction: bool = True,
        media_context: str = "",
        continuity: ContinuityContextView | dict | None = None,
        interaction_profile: Any = None,
        shared_experiences: list | None = None,
        context_trace: dict | None = None,
        facts_query: str | None = None,
        mode: CharacterTurnMode = CharacterTurnMode.NORMAL,
        trace_sink: dict[str, Any] | None = None,
    ) -> str:
        """Generate one character reply (already screened). Raises AIError.

        ``turn_origin``（Phase 3E.1）是**必填**的回合来源：工具层的 LOW Minecraft 动作
        只允许在 :attr:`TurnOrigin.USER` 回合里执行，而来源绝不能从 ``user_text`` 猜
        （主动发言的文本长得跟用户消息一样）。调用方必须如实声明；不确定就传
        :attr:`TurnOrigin.BACKGROUND`（fail-closed）。

        ``origin_metadata``（Phase 4A）是**运输层事实**（例如「这条消息来自游戏内玩家
        ExamplePlayer」）：它会进工具上下文，供信任门等策略使用。它**不能**覆盖由
        ``turn_origin`` 派生的意图键（派生值最后写入，见 :meth:`_tool_context`）。
        """
        if not isinstance(session_id, str) or not session_id:
            raise AIError("Missing conversation scope")
        group_id = session_id.removeprefix("group:") if is_group else None
        request_scope = ContinuityScope.resolve(
            session_id, user_id, group_id=group_id, is_group=is_group
        )
        minecraft_scope = session_id.startswith("minecraft:")
        if (
            request_scope is None
            and not minecraft_scope
            and (
                turn_origin is TurnOrigin.USER
                or session_id.startswith(("private:", "group:", "user:"))
            )
        ):
            raise AIError("Invalid conversation scope")
        persona = self.personas.persona
        state = await self.states.load()
        # Phase 8B §四：先解析「这一轮说话的人是谁」（只读、fail-closed、永不抛）。
        identity = await self._identity_context(
            session_id=session_id,
            user_id=user_id,
            user_name=user_name,
            is_group=is_group,
            origin_metadata=origin_metadata,
        )
        # 关系/连续性用**稳定人物键**：已核验的同一个人（QQ 与游戏内）共用同一条关系；
        # 未核验时就是调用方原本的 user_id —— 行为不变，绝不按名字合并身份。
        relationship_key: int | str = identity.relationship_key or user_id if identity else user_id
        if record_interaction:
            relationship = await self.relationships.record_interaction(relationship_key)
            await self._note_world_interaction(session_id, user_id)
            # Phase 6A §八：把"有人在跟她说话"记成一次观察（**只记录**，不改活动 ——
            # QQ / 游戏内聊天都不能控制 Activity，§三十八/§三十九）。
            await self._note_activity_interaction(session_id)
        else:
            relationship = await self.relationships.get(relationship_key)
        memories = (
            await self._safe_memories(
                session_id, user_text, relationship.stage, scope=request_scope
            )
            if request_scope is not None or minecraft_scope
            else []
        )

        facts = ""
        sandbox = getattr(self, "sandbox", None)
        if sandbox is not None and _sandbox_enabled(sandbox):
            query = facts_query if facts_query is not None else user_text
            try:
                facts = sandbox.facts_block(query)
            except Exception:  # noqa: BLE001 - facts are an aid, never a blocker
                self._log.debug("Sandbox facts unavailable", exc_info=True)

        role_active = (
            self.role_context_enabled
            and request_scope is not None
            and turn_origin is TurnOrigin.USER
        )
        expressions, expression_ids = (
            ("", []) if role_active else await self._expression_context(session_id, is_group)
        )

        # Phase 5: the sandbox half of cognition (read-only; sandbox off → None).
        # The retrieval query follows the same hint as the facts lookup, so a
        # proactive opener (topic/motivation) retrieves from her own life too.
        sandbox_context = None
        withheld_counts: dict[str, int] = {}
        if sandbox is not None and _sandbox_enabled(sandbox):
            bridge_query = facts_query if facts_query is not None else user_text
            # R-23：承诺只在本回合的受众里渲染。受众来自运输事实（群号/私聊对端），
            # 不是从"当前对话者是谁"推的——同一个人在不同场合也是不同受众。
            turn_audience = (
                {"kind": "group", "group_id": str(group_id)}
                if is_group and group_id
                else {"kind": "private", "user_id": str(user_id)}
            )
            try:
                cognitive = await sandbox.cognitive_context(
                    query=bridge_query,
                    relationship_target=str(relationship_key),
                    audience=turn_audience,
                )
                if request_scope is not None:
                    cognitive = cognitive.public_qq_projection()
                sandbox_context = cognitive.as_prompt_payload()
                # R-23：把"本轮挡下了几条承诺、为什么"带进 trace 的 counts
                # （只是数字，任何一条正文都不进）。
                withheld_counts = dict(getattr(cognitive, "commitments_withheld", {}) or {})
            except Exception:  # noqa: BLE001 - the bridge must never break chat
                self._log.debug("Cognitive context unavailable", exc_info=True)

        # Phase 5C：把她「记得的 Minecraft 事情」接在世界处境后面（≤5 条、检索时
        # 用只读工具复核过）。**只是上下文** —— 它不参与任何权限判断（§二/§五十二）。
        minecraft_context = self._minecraft_context()
        memory_block = await self._minecraft_memory_context(
            session_id=session_id, user_id=user_id, text=user_text, identity=identity
        )
        # Phase 6A §四十：她"现在在做什么"（活动上下文；预算 1 条 + ≤3 条变化）
        activity_context = await self._activity_context()
        # Phase 6C §五十九：她"接下来打算做什么"（计划上下文；≤3 条，措辞上明确"不是现状"）
        plan_context = await self._plan_context()
        # Phase 7A §五十：她最近冒出来的念头（当前 1 条 + 最近 ≤3 条；措辞上明确"只是念头"）
        initiative_context = await self._initiative_context()
        if memory_block:
            minecraft_context = (
                f"{minecraft_context}\n{memory_block}" if minecraft_context else memory_block
            )

        world = await self._world_context()
        role_world_revision = (
            getattr(sandbox, "world_revision", None) if role_active and world else None
        )
        role_world_energy = (
            getattr(getattr(sandbox, "character", None), "energy", None)
            if role_active and world
            else None
        )
        if role_active and context_trace is None:
            context_trace = {}
        messages = self.builder.build(
            persona,
            state,
            relationship,
            memories,
            history or [],
            user_text,
            user_name=user_name,
            is_group=is_group,
            time_context=time_context,
            extra_instruction=extra_instruction,
            world=world,
            minecraft=minecraft_context,
            # Phase 8B §四 6：只注入最小、只读、无权限效果的身份事实（VERIFIED/已解除/
            # 冲突/服务器不匹配/降级才有一句话；未绑定什么都不加）。
            identity=identity.facts() if identity is not None else "",
            activity=activity_context,
            plan=plan_context,
            initiative=initiative_context,
            media_context=media_context,
            facts=facts,
            expressions=expressions,
            expression_ids=expression_ids,
            continuity=continuity,
            request_scope=request_scope,
            interaction_profile=interaction_profile,
            shared_experiences=shared_experiences,
            context_trace=context_trace,
            sandbox_context=sandbox_context,
        )
        if (
            role_active
            and self.role_context is not None
            and context_trace is not None
            and request_scope is not None
        ):
            observed = context_trace.get("injected_items", {})
            persisted = await self.states.read_for_admission()
            life = None
            if world or persisted is not None:
                sandbox_energy = (
                    isinstance(role_world_energy, (int, float)) and 0 <= role_world_energy <= 1
                )
                sandbox_activity = (world or {}).get("action")
                life = LifeView(
                    "sandbox" if world else "character_state",
                    mood=persisted.mood if persisted and persisted.mood in MOOD_LEVELS else "",
                    mood_source="character_state"
                    if persisted and persisted.mood in MOOD_LEVELS
                    else "",
                    energy=role_world_energy
                    if sandbox_energy
                    else (persisted.energy if persisted else None),
                    energy_source="sandbox"
                    if sandbox_energy
                    else ("character_state" if persisted else ""),
                    activity=str(sandbox_activity or (persisted.activity if persisted else ""))[
                        :120
                    ],
                    activity_source="sandbox" if sandbox_activity else "character_state",
                    world_line=str((world or {}).get("state_line") or "")[:250],
                    revision=role_world_revision,
                )
            role = await self.role_context.snapshot(
                request_scope,
                user_text,
                canon_ids=[
                    str(item)
                    for ids in (persona.prompt_section_items or {}).values()
                    for item in ids
                ],
                life=life,
                memories=memories,
                visible_memory_ids=rendered_memory_ids(observed),
                history_count=len(history or []),
            )
            messages[0] = ChatMessage.system(messages[0].content + "\n\n" + GUIDANCE_RULE)
            messages[-1] = ChatMessage.user(messages[-1].content + role.user_data())
            context_trace["injected_items"] = role.merge_audit(observed)
            if trace_sink is not None:
                trace_sink["culture_snapshot"] = role
        temp = temperature if temperature is not None else self.engine.config.default_temperature
        started = time.perf_counter()
        where = f"（{state.location}）" if state.location else ""
        narrate().thought(
            "在想着怎么回",
            detail=(
                f"历史 {len(history or [])} 条 · 记忆 {len(memories)} 条"
                f" · 她正在{state.activity or '发呆'}{where}"
                f" · 心情 {state.mood} · 精力 {state.energy:.0%}"
            ),
        )
        # V35-04 批次 B / OI-01：真实 QQ 路径的提示词留痕（每个 AIRequest 一行）。
        # 分段取自**这一份 messages 本身**，不重新拼一遍，避免“正文一次、分段又一次”
        # 的第二真值。逐段归因（S4/S7…）在真实路径上做不到——builder 把系统提示拼成
        # 单个 blob——记录里如实写明这个粒度，不假装有。
        prompt_trace_ctx: dict[str, Any] = {
            "scope": _TurnScope(
                character_id=str(getattr(self, "character_id", "") or ""),
                user_id=str(user_id),
                group_id=str(session_id) if is_group else "",
            ),
            "sections": _turn_sections(messages, history, user_text, media_context),
            # 这些人设条目来自 ``build_persona_payload`` 的**观测**映射（装配时真正进了
            # 提示词的那些），不是 ``section_item_map()`` 那种声明式区间。
            "items": [
                str(item)
                for ids in (getattr(persona, "prompt_section_items", {}) or {}).values()
                for item in ids
            ],
            "modes": [
                str(mode_id) for mode_id in (getattr(persona, "prompt_section_modes", ()) or ())
            ],
            "examples": [str(item) for item in (getattr(persona, "examples_ids", ()) or ())],
            "context_layers": (
                context_trace.get("layers") if isinstance(context_trace, dict) else None
            ),
            # C.3：装配处登记的"这次具体注入了哪些条目"（只 id 与 kind）。没有装配就
            # 不下发这个键——不拿空列表冒充"注入了 0 条"。
            **(
                {"injected_items": context_trace["injected_items"]}
                if isinstance(context_trace, dict) and "injected_items" in context_trace
                else {}
            ),
            # R-23：被受众挡下的承诺条数（按原因分，拍平成 int）——可见的一半与
            # 可核算的一半必须同时在。没有挡下就不下发这个键，不拿 0 冒充证据。
            **(
                {
                    "counts": {
                        f"commitments_withheld_{reason}": int(value)
                        for reason, value in withheld_counts.items()
                    }
                }
                if withheld_counts
                else {}
            ),
        }
        content_text = await self._generate(
            messages,
            temp,
            session_id=session_id,
            user_id=user_id,
            user_text=user_text,
            is_group=is_group,
            time_context=time_context,
            turn_origin=turn_origin,
            origin_metadata=origin_metadata,
            mode=mode,
            prompt_trace=prompt_trace_ctx,
            trace_sink=trace_sink,
        )
        content = self.processor.sanitize(content_text.strip())
        if content and sandbox is not None and _sandbox_enabled(sandbox):
            try:
                content = sandbox.audit_claims(content)
            except Exception:  # noqa: BLE001 - audit must never break a reply
                self._log.debug("Sandbox claim audit failed", exc_info=True)
        if not content:
            self._log.warning("[AI] Empty response for session=%s", session_id)
            narrate().warn("模型返回了空内容", detail=f"session={session_id}")
            raise AIError("Empty AI response")
        narrate().flow(
            "想法成形",
            detail=f"{time.perf_counter() - started:.1f}s · {len(content)} 字"
            + (
                f" · 心情 {await self._current_mood()}"
                if getattr(self, "sandbox", None) is not None
                else ""
            ),
        )
        return content

    async def _current_mood(self) -> str:
        try:
            return self.states.state.mood
        except Exception:  # noqa: BLE001 - cosmetic only
            return ""

    # ---------------------------------------------------------- generation

    async def _generate(
        self,
        messages: list[ChatMessage],
        temperature: float,
        *,
        session_id: str,
        user_id: int | str,
        user_text: str,
        is_group: bool,
        turn_origin: TurnOrigin,
        origin_metadata: dict[str, str] | None = None,
        time_context: Any = None,
        mode: CharacterTurnMode = CharacterTurnMode.NORMAL,
        prompt_trace: dict[str, Any] | None = None,
        trace_sink: dict[str, Any] | None = None,
    ) -> str:
        """One AI turn; when tools are on, the bounded tool loop runs here.

        Tool failures never propagate: the model is told the tool failed and
        answers honestly (spec v0.6 §65/§66). Tool results are never written to
        memory (v0.6 §29/§61) — only the reply text returns.
        """
        started = time.perf_counter()
        # Phase 8A §五：本回合的**结构化路由证据**。只记决策与结果，不记原文/思维链。
        route = RouteTrace(
            route_id=new_route_id(),
            session_id=str(session_id),
            source=str((origin_metadata or {}).get("source") or ""),
            turn_origin=str(getattr(turn_origin, "value", turn_origin) or ""),
            text_chars=len(str(user_text or "")),
        )
        # R-11：把本回合的 trace_id 显式交回调用方，供同一回合的派生调用（记忆抽取）
        # 继承。不靠读 ``last_route`` 那种全局状态——并发下会认错父回合。
        if trace_sink is not None:
            trace_sink["trace_id"] = route.route_id
            trace_sink["session_id"] = str(session_id)
        # Phase 8E Follow-up 2 §4.2：**单回合能力模式必须在任何能力分支之前生效**。
        # CHAT_ONLY：只生成自然语言 —— 绝不进入 Agent、绝不进入 ToolOrchestrator，
        # 本回合不产生工具调用 / action_id / 任务创建。这是**每回合参数**，不写回共享配置。
        non_action_wood = mode is CharacterTurnMode.NORMAL and is_non_action_collection_turn(
            user_text
        )
        if mode is CharacterTurnMode.CHAT_ONLY or non_action_wood:
            route.route_target = RouteTarget.CHAT_ONLY.value
            route.reason_code = "minecraft_non_action_turn" if non_action_wood else "chat_only_turn"
            response = await self._traced_chat(
                AIRequest(messages=messages, temperature=temperature),
                prompt_trace,
                turn_id=route.route_id,
            )
            self._narrate_thinking(response)
            return self.record_route(route, _chat_only_text(response.content), started=started)

        tool_context = self._tool_context(
            session_id=session_id,
            user_id=user_id,
            time_context=time_context,
            is_group=is_group,
            turn_origin=turn_origin,
            origin_metadata=origin_metadata,
        )
        if self.agent is not None and getattr(self.agent, "enabled", False):
            agent_text = await self._try_agent(
                messages,
                temperature,
                session_id=session_id,
                user_id=user_id,
                user_text=user_text,
                context=tool_context,
                route=route,
                prompt_trace=prompt_trace,
            )
            if agent_text is not None:
                return self.record_route(route, agent_text, started=started)

        if self.tools is None or not getattr(self.tools, "enabled", False):
            # Phase 8A：这条分支以前**没有任何诊断痕迹** —— 表面是"只聊天"，真实原因是
            # 运行时工具总开关关闭（§3/§5.2 要求这种情况与"模型没选工具"可区分）。
            route.route_target = RouteTarget.CHAT_ONLY.value
            route.reason_code = "tool_runtime_disabled"
            response = await self._traced_chat(
                AIRequest(messages=messages, temperature=temperature),
                prompt_trace,
                turn_id=route.route_id,
            )
            self._narrate_thinking(response)
            return self.record_route(route, response.content, started=started)

        clarify_reason = (
            route.reason_code if route.route_target == RouteTarget.CLARIFY.value else ""
        )
        try:
            text, results = await self.tools.orchestrator.run(
                self.engine,
                messages,
                context=tool_context,
                query=user_text,
                temperature=temperature,
                route=route,
                # R-20：工具回合发出去的就是这一轮的提示词，注入登记必须跟着走。
                trace_detail=self._trace_detail(prompt_trace),
            )
        except AIError:
            route.route_target = RouteTarget.BLOCKED.value
            route.reason_code = "ai_error"
            self.record_route(route, "", started=started)
            raise
        except Exception:  # noqa: BLE001 - a tool path bug must not break chat
            self._log.exception("Tool orchestration failed; falling back to plain chat")
            route.route_target = RouteTarget.CHAT_ONLY.value
            route.reason_code = "tool_path_error"
            route.note_fallback("tool_orchestration_failed")
            response = await self._traced_chat(
                AIRequest(messages=messages, temperature=temperature),
                prompt_trace,
                turn_id=route.route_id,
            )
            self._narrate_thinking(response)
            return self.record_route(route, response.content, started=started)
        if results:
            self._log.info(
                "[Tool] turn used %d tool call(s): %s",
                len(results),
                ", ".join(f"{r.tool_name}={'ok' if r.success else 'err'}" for r in results),
            )
        if clarify_reason and not results:
            # 没有任何工具真的执行 -> 保留"需要澄清"这个更准确的结论（§4.4）。
            route.route_target = RouteTarget.CLARIFY.value
            route.reason_code = clarify_reason
        return self.record_route(route, text, started=started)

    # ------------------------------------------------ prompt trace (OI-01, V35-04)

    async def _traced_chat(
        self,
        request: AIRequest,
        prompt_trace: dict[str, Any] | None,
        *,
        turn_id: str = "",
    ):
        """Attach this turn's trace context, then the real provider call.

        埋点在 ``AIEngine.chat``（全仓唯一收口，**默认开启**）：二十多个调用点逐个包一层
        必然再漏，生产上已经漏过一次（工具循环那条路）。这里只负责把“这一轮”的细分段与
        受众打进请求元数据，由引擎统一发射——两处各写一份格式，迟早漂成两行日志。
        """
        metadata = dict(getattr(request, "metadata", None) or {})
        metadata["purpose"] = str(metadata.get("purpose") or "character_turn")
        metadata["trace_id"] = str(metadata.get("trace_id") or turn_id or "")
        metadata["prompt_trace_detail"] = self._trace_detail(prompt_trace)
        request = request.model_copy(update={"metadata": metadata})
        return await self.engine.chat(request)

    def _trace_detail(self, prompt_trace: dict[str, Any] | None) -> dict[str, Any]:
        """The one normalized detail for this turn (R-20: shared by both paths).

        工具循环那条分支不走 :meth:`_traced_chat`，但**发出去的提示词是同一份**，
        所以它必须拿到同一个 detail——否则生产日志只剩粗粒度切段，注入登记整块丢失。
        """
        context = dict(prompt_trace or {})
        # ``scope`` 是运行期对象，不进元数据（元数据会被复制/记录）。受众以
        # **user_id/group_id 两个字段**交给记录层：``scope_hash`` 与 ``audience_scope``
        # 都由同一处从这两个字段派生（R-10-c），不在这里另拼一个字符串。
        scope = context.pop("scope", None)
        if scope is not None:
            context["user_id"] = str(getattr(scope, "user_id", "") or "")
            context["group_id"] = str(getattr(scope, "group_id", "") or "")
        layers = context.pop("context_layers", None)
        context.setdefault("prompt_path", "character")
        # 真实路径的段粒度**如实标注**：builder 把系统提示拼成单个 blob，
        # 逐段 id（S4/S7…）在这条路上并不存在，不能假装有。
        context.setdefault(
            "segment_attribution",
            "coarse: system/history/user/media; the builder joins the system prompt "
            "into one blob, so per-segment ids (S4/S7…) do not exist on this path",
        )
        context["character_id"] = str(getattr(self, "character_id", "") or "")
        if layers:
            context.setdefault("extras", {})["context_layers"] = list(layers)[:24]
        return context

    def record_route(self, route: RouteTrace, text: str = "", *, started: float = 0.0) -> str:
        """记录一条结构化路由证据，并返回原文本（Phase 8A §五）。

        * **只记结构化决策与事件证据**：不记聊天原文、不记 Prompt、不记思维链、不记凭据；
        * 记录环**进程内有界**（RouteJournal），并额外打一条结构化日志便于检索；
        * 这个方法是纯记账 —— 不改变执行语义：不重试、不放宽、不伪造成功终态。
        """
        if started:
            route.duration_ms = (time.perf_counter() - started) * 1000.0
        route.text_chars = route.text_chars or len(str(text or ""))
        self.routes.record(route)
        self._log.info("[Route] %s", json.dumps(route.as_log_fields(), ensure_ascii=False))
        return text

    @staticmethod
    def _narrate_thinking(response: Any) -> None:
        """Show the model's thinking excerpt in the terminal (console only).

        Never written to the log file and never persisted — hidden
        chain-of-thought stays out of storage (project policy).
        """
        excerpt = str(getattr(response, "reasoning", "") or "").strip()
        if not excerpt:
            return
        one_line = " ".join(excerpt.split())
        if len(one_line) > 220:
            one_line = one_line[:220] + "…"
        narrate().thinking(one_line, detail="模型自述（仅控制台，不落盘）")

    # --------------------------------------------------------------- agent

    def _tool_context(
        self,
        *,
        session_id: str,
        user_id: int | str,
        time_context: Any,
        is_group: bool,
        turn_origin: TurnOrigin,
        origin_metadata: dict[str, str] | None = None,
        group_id: int | None = None,
    ) -> Any:
        """Tool context carries only what a tool legitimately needs (spec v0.6 §30).

        ``turn_origin``（Phase 3E.1）在这里落成两个键：``turn_origin``（日志/排查）
        与派生的 ``minecraft_explicit_intent``（意图门唯一读的那个布尔）。

        ``origin_metadata``（Phase 4A）是运输层事实（如 ``minecraft_player``）。它在
        **派生键之前**合并：调用方塞进来的任何意图标记都会被派生值覆盖 —— 授权不可能
        靠参数伪造。
        """
        from app.tools.models import ToolContext

        metadata: dict[str, Any] = dict(self._life_metadata())
        metadata.update(origin_metadata or {})
        if self.memory is not None:
            # read-only retrieval handle for query_image_memory — the tool goes
            # through the manager, never the raw database.
            metadata["memory"] = self.memory
        bridge = getattr(self, "minecraft_agent", None)
        if bridge is not None:
            # 延迟导入：Minecraft 模块（aiohttp/桥接）只在真的接了游戏时才进这条路径
            from app.integrations.minecraft.agent import INTENT_KEY, TURN_ORIGIN_KEY

            # Phase 3E：六个 Minecraft Tool 的唯一入口（判定 → Service → 结构化结果）
            metadata["minecraft"] = bridge
            # 意图门（§十五）：**只有用户回合**算"用户明确要求"（Phase 3E.1）。
            # 这个布尔由 turn_origin 派生，调用方无法手写；主动发言/后台/系统回合
            # 一律为 False → LOW 动作被拒（fail-closed）。
            metadata[TURN_ORIGIN_KEY] = turn_origin.value  # 仅日志/排查，不进 LLM
            metadata[INTENT_KEY] = turn_origin.is_user
        return ToolContext(
            user_id=str(user_id),
            group_id=str(group_id) if group_id is not None else None,
            session_id=session_id,
            character_name=self.personas.persona.identity.name,
            locale="zh-CN",
            timezone=getattr(time_context, "timezone", "") or "Asia/Shanghai",
            current_datetime=getattr(time_context, "local_time", ""),
            is_group=is_group,
            # Read-only view of her life for tools/agent (v0.6 §18): they may know
            # what she is doing, but only the sandbox ever writes it.
            metadata=metadata,
        )

    def _life_metadata(self) -> dict[str, str]:
        sandbox = getattr(self, "sandbox", None)
        if sandbox is None or not _sandbox_enabled(sandbox):
            return {}
        try:
            line = sandbox.context().get("state_line", "")
        except Exception:  # noqa: BLE001 - her life is an optional input
            self._log.debug("Sandbox metadata unavailable", exc_info=True)
            return {}
        return {"world": line} if line else {}

    async def _try_agent(
        self,
        messages: list[ChatMessage],
        temperature: float,
        *,
        session_id: str,
        user_id: int | str,
        user_text: str,
        context: Any,
        route: RouteTrace | None = None,
        prompt_trace: dict[str, Any] | None = None,
    ) -> str | None:
        """Run the agent when the message is genuinely multi-step.

        Returns the user-facing text, or None when the agent should not handle
        this turn (simple chat / tool-assisted / not eligible).
        """
        agent = self.agent
        try:
            control = await agent.handle_control(user_text, session_id)
            if control:
                # 控制意图（取消/暂停/继续）走的是**对话确认**，不是世界动作。
                if route is not None:
                    route.route_target = RouteTarget.CHAT_ONLY.value
                    route.reason_code = "control_reply"
                return await self._control_reply(
                    messages, temperature, control, prompt_trace=prompt_trace
                )

            candidates = self.tools.registry.candidates(user_text) if self.tools is not None else []
            classification = agent.classifier.classify(user_text, tool_candidates=len(candidates))
            narrate().thought(
                THOUGHT_TEXT.get(classification.kind, classification.kind),
                detail=(
                    f"相关工具 {len(candidates)} 个 · {classification.reason}"
                    if candidates
                    else classification.reason
                ),
            )
            if classification.kind != "multi_step" or not agent.can_handle("multi_step"):
                if route is not None:
                    route.note_fallback("agent_not_multi_step:" + str(classification.kind))
                return None

            self._log.info(
                "[Agent] routing to agent runtime (%s): %.60s",
                classification.reason,
                user_text,
            )
            result = await agent.run(
                user_text,
                session_id=session_id,
                user_id=str(user_id),
                context=context,
                classification=classification,
            )
            await self._note_agent_result(result, session_id=session_id, user_id=user_id)
            if route is not None:
                route.route_target = RouteTarget.TASK.value
                route.reason_code = "agent_multi_step"
                route.task_id = str(getattr(result, "task_id", "") or "")
            if result.status == "failed" and result.error_type in (
                "planning_failed",
                "plan_invalid",
            ):
                # The goal was unclear (e.g. no location): let the character ask
                # the clarifying question instead of announcing a failure (v0.7 §111).
                self._log.info(
                    "[Agent] goal unclear (%s); answering as normal chat",
                    result.error_type,
                )
                narrate().task("目标不够清楚，改成直接问她", detail=result.error_type)
                if route is not None:
                    # 目标不清楚 → 这条回合的性质是"需要澄清"，不是"走普通聊天"。
                    route.route_target = RouteTarget.CLARIFY.value
                    route.reason_code = "agent_goal_unclear"
                    route.note_fallback("agent_goal_unclear")
                return None
            if not result.is_usable:
                narrate().task("这次没查出东西，按普通聊天回", detail=result.status)
                if route is not None:
                    route.note_fallback("agent_no_result")
                return None  # nothing to say beyond the normal reply
            prompt = (  # facts travel as untrusted reference data (spec v0.7 §109)
                result.to_prompt_block() + "\n\n请基于以上结果，用你自己的语气自然地回答用户。"
                "不要提及工具、计划、步骤或任务。"
            )
            response = await self._traced_chat(
                AIRequest(
                    messages=[*messages, ChatMessage.user(prompt)],
                    temperature=temperature,
                ),
                prompt_trace,
                turn_id=str(getattr(route, "route_id", "") or ""),
            )
            self._narrate_thinking(response)
            return response.content
        except AIError:
            raise
        except Exception:  # noqa: BLE001 - agent trouble must never break chat
            self._log.exception("Agent turn failed; falling back to plain chat")
            narrate().warn("规划这条路走不通，退回普通聊天")
            if route is not None:
                route.note_fallback("agent_failed")
            return None

    async def _control_reply(
        self,
        messages: list[ChatMessage],
        temperature: float,
        control: str,
        *,
        prompt_trace: dict[str, Any] | None = None,
    ) -> str:
        """Natural acknowledgement of cancel/pause/resume (spec v0.7 §97/§98/§99)."""
        hints = {
            "cancel": (
                "用户刚打断了你正在做的事（不用继续了）。用一句话自然回应，不要再执行任何任务。"
            ),
            "pause": "用户让你先停一下。用一句话自然回应，表示可以先放一放。",
        }
        key = control.split(":")[0]
        hint = hints.get(key, "用户让你继续刚才的事。用一句话自然回应，表示你接着去看。")
        response = await self._traced_chat(
            AIRequest(
                messages=[*messages, ChatMessage.user(f"（系统提示：{hint}）")],
                temperature=temperature,
            ),
            prompt_trace,
            turn_id="",
        )
        self._narrate_thinking(response)
        return response.content

    # ---------------------------------------------------- proactive speech

    async def compose_initiative(
        self,
        *,
        session_id: str,
        user_id: int | str,
        reason: str,
        topic: str = "",
    ) -> str:
        """Generate a proactive opener the character has a *reason* to send.

        Returns "" when nothing sensible could be produced — the caller then
        skips sending (spec v0.8 §60: no reason, no message).
        """
        reason_hint = {
            "unfinished_topic": "你想接着上次没聊完的话题说一句话",
            "long_absence": "你们有段时间没聊了，你想随口打个招呼",
            "life_event": "你自己生活里刚发生了点小事，想随口跟对方提一句",
        }.get(reason, "你想主动找对方说句话")
        instruction_parts = [
            "[主动发言] 这是你自己主动找对方说话，不是回复。",
            f"动机：{reason_hint}。",
        ]
        if topic:
            instruction_parts.append(f"话题：{topic}。自然地提起来，别像客服回访。")
        instruction_parts.append(
            "只说这件事本身；不要补充库存、数量或其他世界状态（除非上面的世界事实里有）。"
        )
        instruction_parts.append(
            "只发一句话，非常短（20 字以内），像随手发的一条消息，不要提问式结尾堆叠。"
        )
        history = await self.engine.conversations.get_context(session_id)
        try:
            text = await self.respond(
                session_id,
                user_id,
                "（主动发起）",
                # §八：她是自己开的口，不是用户请求 —— 哪怕正文里出现"过来"也不放行 LOW
                turn_origin=TurnOrigin.INITIATIVE,
                history=history,
                extra_instruction="".join(instruction_parts),
                record_interaction=False,
                facts_query=f"{topic} {reason_hint}",
            )
        except AIError as exc:
            self._log.warning("[Initiative] Generation failed (%s): %s", reason, exc)
            return ""
        if len(text) > 60:  # proactive messages stay short
            text = text[:60].rstrip()
        return text

    # ---------------------------------------------------------------- admin

    async def reload_persona(self) -> Persona:
        return await self.personas.load()

    async def set_activity(
        self, activity: str | None = None, current_focus: str | None = None
    ) -> None:
        await self.states.update(activity=activity, current_focus=current_focus)

    # ---------------------------------------------------------------- world

    @staticmethod
    def _memory_platform(session_id: str) -> str:
        """会话 → 身份平台名（和 :data:`PLATFORMS` 同口径）。"""
        return "minecraft_chat" if str(session_id).startswith("minecraft:") else "qq"

    async def _identity_context(
        self,
        *,
        session_id: str,
        user_id: int | str,
        user_name: str | None = None,
        is_group: bool = False,
        origin_metadata: dict[str, str] | None = None,
    ) -> Any:
        """Phase 8B：解析一轮的身份上下文（**只读**；失败一律降级为未知身份）。

        解析器由 Bot 装配（:attr:`identity_resolver`）。它不写 ``origin_metadata``——
        那是给 Policy 读的运输层事实，往里塞身份事实等于变相扩权（§七）。
        没有装配解析器/解析抛错时返回 ``None``，调用方按「未知身份」继续正常聊天。
        """
        resolver = self.identity_resolver
        if resolver is None:
            return None
        try:
            context = await resolver.resolve(
                session_id=session_id,
                user_id=user_id,
                user_name=user_name or "",
                is_group=is_group,
                origin_metadata=origin_metadata,
            )
        except Exception:  # noqa: BLE001 - 身份解析绝不影响对话
            self._log.debug("Identity context unavailable", exc_info=True)
            return None
        try:
            self._log.info("[Identity] %s", context.log_fields())
        except Exception:  # noqa: BLE001 - 日志失败不影响对话
            self._log.debug("Identity logging failed", exc_info=True)
        return context

    async def _minecraft_memory_context(
        self, *, session_id: str, user_id: int | str, text: str, identity: Any = None
    ) -> str:
        """一次 turn 的「相关 Minecraft 记忆」块（没有记忆/不在世界里 → 空串）。

        Phase 8B：身份已核验时用**对手平台的身份键**检索 —— 于是游戏内说话也能取到
        「这个人在 QQ 这边」的既有记忆（同一个人，同一条连续性）；未核验时沿用
        本地键（行为与 Phase 8A 完全一致）。这只是上下文，绝不参与权限（§七）。
        """
        bridge = getattr(self, "minecraft_memory", None)
        if bridge is None:
            return ""
        platform = self._memory_platform(session_id)
        identity_user = str(user_id or "")
        if identity is not None:
            platform, identity_user = identity.memory_identity(
                platform=platform, user_id=identity_user
            )
        try:
            return str(
                await bridge.context_block(
                    text=text,
                    platform=platform,
                    user_id=identity_user,
                )
            )
        except Exception:  # noqa: BLE001 - 记忆只是上下文，绝不拖垮对话
            self._log.debug("Minecraft memory context unavailable", exc_info=True)
            return ""

    async def _activity_context(self) -> str:
        """她此刻的活动（Phase 6A §四十）。拿不到就什么都不加，绝不拖垮对话。"""
        runtime = getattr(self, "activity", None)
        if runtime is None:
            return ""
        try:
            return str(await runtime.context_block())
        except Exception:  # noqa: BLE001 - 活动上下文只是上下文
            self._log.debug("Activity context unavailable", exc_info=True)
            return ""

    async def _plan_context(self) -> str:
        """她"接下来打算做什么"（Phase 6C §五十九）——**计划**，不是现状。

        与 :meth:`_activity_context` 分开取：§七十二 要求"我现在还在处理 Minecraft 任务"
        和"计划完成后休息一下"是两个答案，所以两块上下文各自成型、绝不合写。
        拿不到（没有计划/活动层关了）就什么都不加，绝不拖垮对话。
        """
        runtime = getattr(self, "activity", None)
        if runtime is None:
            return ""
        try:
            return str(await runtime.plan_context_block())
        except Exception:  # noqa: BLE001 - 计划上下文只是上下文
            self._log.debug("Plan context unavailable", exc_info=True)
            return ""

    async def _initiative_context(self) -> str:
        """她最近冒出来的念头（Phase 7A §五十）—— **只是念头**，不是现状也不是计划。

        拿不到（意图层关了 / 没装配）就什么都不加，绝不拖垮对话。
        """
        service = getattr(self, "initiative", None)
        if service is None:
            return ""
        try:
            return str(await service.context_block())
        except Exception:  # noqa: BLE001 - 意图上下文只是上下文
            self._log.debug("Initiative context unavailable", exc_info=True)
            return ""

    def _minecraft_context(self) -> str:
        """她此刻在 Minecraft 里的一行处境（Phase 3E §十九；没有就完全静默）。"""
        bridge = getattr(self, "minecraft_agent", None)
        if bridge is None or not getattr(bridge, "enabled", False):
            return ""
        try:
            return bridge.context_line()
        except Exception:  # noqa: BLE001 - 游戏状态绝不拖垮聊天
            self._log.debug("Minecraft context unavailable", exc_info=True)
            return ""

    async def _world_context(self) -> dict | None:
        """Everything the prompt legitimately needs about her own life.

        The v2.0 sandbox is the source of truth (``sandbox.context()``).
        """
        sandbox = getattr(self, "sandbox", None)
        if sandbox is None or not _sandbox_enabled(sandbox):
            return None
        try:
            return sandbox.context()
        except Exception:  # noqa: BLE001 - sandbox trouble must not affect chat
            self._log.debug("Sandbox context unavailable", exc_info=True)
            return None

    async def _expression_context(self, session_id: str, is_group: bool) -> tuple[str, list[int]]:
        """Task 22: this group's learned phrases, injected as an advisory note.

        返回 ``(block, used_ids)``：``used_ids`` 是**这次真的被渲染进去**的口癖 id，
        供 ``injected_items`` 记账（C.3）——报告"注入了什么"要用装配处的真值，
        不许事后从候选列表另算一份。
        """
        if not is_group or self.expression_store is None or self.expression_config is None:
            return "", []
        if not session_id.startswith("group:"):
            return "", []
        try:
            from app.expression import expression_context

            block, used = await expression_context(
                self.expression_store,
                self.expression_config,
                session_id.split(":", 1)[-1],
                now=int(self._clock()),
                metrics=self.metrics,
            )
            ids = [int(item) for item in (used or []) if int(item or 0)]
            return block, ids
        except Exception:  # noqa: BLE001 - learning is advisory, never a blocker
            self._log.debug("Expression context unavailable", exc_info=True)
            return "", []

    async def _note_world_interaction(self, session_id: str, user_id: int | str) -> None:
        sandbox = getattr(self, "sandbox", None)
        if sandbox is None or not _sandbox_enabled(sandbox):
            return
        try:
            await sandbox.note_user_interaction(user_id=str(user_id), session_id=session_id)
        except Exception:  # noqa: BLE001
            self._log.debug("Sandbox interaction note failed", exc_info=True)

    async def _note_activity_interaction(self, session_id: str) -> None:
        """把一次用户交互交给 Activity 层（只写观察；失败绝不影响聊天，§三十八）。"""
        runtime = getattr(self, "activity", None)
        if runtime is None:
            return
        try:
            await runtime.observe(
                {
                    "user_interaction_at": time.time(),
                    "last_interaction_source": "qq",
                    "last_interaction_session": session_id,
                }
            )
        except Exception:  # noqa: BLE001 - 交互记录失败绝不能影响回复
            self._log.debug("Activity interaction note failed", exc_info=True)

    async def _note_agent_result(self, result: Any, *, session_id: str, user_id: int | str) -> None:
        """Task finished → her life notes it; the agent never writes state."""
        sandbox = getattr(self, "sandbox", None)
        if sandbox is None or not _sandbox_enabled(sandbox):
            return
        status = getattr(result, "status", "")
        done = status in ("completed", "partial")
        text = "帮人把一件事办完了" if done else "有件事折腾半天没办成"
        try:
            await sandbox.note_agent_result(
                task_type=getattr(result, "goal_id", "") or "agent_task",
                status=status,
                summary=text,
                session_id=session_id,
                user_id=str(user_id),
            )
        except Exception:  # noqa: BLE001
            self._log.debug("Sandbox agent-result note failed", exc_info=True)

    # ------------------------------------------------------------ internals

    async def _safe_memories(
        self,
        session_id: str,
        query: str,
        relationship_stage: str = "",
        *,
        scope: ContinuityScope | None = None,
    ) -> list:
        """Hybrid retrieval with topic + relationship signals; never raises."""
        if self.memory is None:
            return []
        topic_titles: list[str] = []
        if self.topics is not None:
            try:
                key = session_id.replace("private:", "user:")
                topics = await self.topics.get_active_topics(key, limit=5)
                topic_titles = [topic.title for topic in topics]
            except Exception:  # noqa: BLE001 - topics are an optional signal
                self._log.debug("Topic lookup for retrieval failed", exc_info=True)
        try:
            # R-17：把她"角色本人"的记忆并进检索（并逐条按 person/actors 过滤）。
            # character_id 由沙盒运行时持有（``名字@bible哈希``）；沙盒关着就没有身份，
            # 此时不并集——宁可少召回，也不拿错的身份去开一条受众通道。
            character_id = str(getattr(getattr(self, "sandbox", None), "character_id", "") or "")
            if scope is not None:
                return await self.memory.retrieve_for_scope(
                    scope,
                    query,
                    relationship_stage=relationship_stage,
                    topic_titles=topic_titles,
                    character_id=character_id,
                    character_runtime=getattr(self, "sandbox", None),
                )
            return await self.memory.retrieve_for_session(
                session_id,
                query,
                relationship_stage=relationship_stage,
                topic_titles=topic_titles,
                character_id=character_id,
                character_runtime=getattr(self, "sandbox", None),
            )
        except Exception:  # noqa: BLE001 - memory trouble must not break chat
            self._log.exception("Memory retrieval failed; continuing without")
            return []
