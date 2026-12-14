"""Group Observer (v0.9 §24-§28/§45/§77-§80).

Every ``batch_size`` external messages, the observer takes one *structured*
pass over the group: it decides whether the character has a natural reason to
join — ``reply`` / ``observe`` / ``ignore`` / ``defer``. It never generates the
final reply (that is the main chat model's job, v0.9 §40/§80) and it never emits a
hidden chain of thought (v0.9 §39).

When the AI engine is unavailable the observer falls back to the rule-based
:class:`~app.social.relevance.RelevanceEvaluator` + thresholds, so the feature
degrades gracefully instead of vanishing.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from app.ai.errors import AIError
from app.ai.models import AIRequest, ChatMessage
from app.config.settings import SocialConfig
from app.social.models import (
    PARTICIPATION_REASONS,
    GroupMessage,
    ParticipationDecision,
)
from app.utils.logger import describe_text

OBSERVER_PROMPT = """你正在帮助一个虚拟角色判断"是否应该自然加入当前群聊"。
你判断的是"这个角色此刻有没有自然参与这段对话的理由"，而不是"模型要不要生成回复"。

综合以下信息判断：
- 最近群聊内容与发言者
- 当前话题
- 角色当前活动与关注点
- 角色兴趣
- 角色与参与者的关系
- 相关长期记忆
- 是否已经有人在充分讨论、插入是否会突兀

只输出 JSON，不要输出思维过程，格式：
{"decision":"reply|observe|ignore|defer","reason_code":"...","confidence":0.0,"topic":"...","response_goal":"简短说明打算自然说什么","target_message_ids":[]}

reason_code 只能取：
topic_interest / current_activity_relevance / memory_relevance / helpful_contribution /
shared_interest / humor_opportunity / user_relationship /
no_relevance / already_discussed / conversation_too_fast / low_contribution_value / poor_timing
"""


def audience_scope_for(group_id: Any) -> str:
    """The **one** audience-scope algorithm for social observations (V35-04 M3).

    Life §12: ``derived ⊆ audience = source`` and the audience is the boundary the
    observation came from — the group itself — never a topic name. Kept as a
    module-level function so the log line and the DB row cannot drift apart: both
    call this, neither re-derives the string.
    """
    return f"group:{str(group_id)}"


class GroupObserver:
    def __init__(
        self,
        *,
        config: SocialConfig,
        engine: Any = None,
        relevance: Any = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._config = config
        self._engine = engine
        self._relevance = relevance
        self._log = logger or logging.getLogger("CatooBot.Social")
        #: R-21c: observer batches are background work with no parent turn; the
        #: process-local counter is the substitute correlation key (no PII).
        self._calls = 0

    # ---------------------------------------------------------------- decide

    async def observe(
        self,
        *,
        group_id: str,
        batch: list[GroupMessage],
        recent_context: list[GroupMessage],
        character_block: str,
        topic: str,
    ) -> ParticipationDecision:
        """Decide whether to join, given the accumulated external messages."""
        # 模型路径成功时会返回决策，指纹随决策走；失败时（AIError / JSON 不可解析）
        # 它没有返回值，但**日志行已经写出去了** —— 那份指纹从这里带回来。
        pending_scope: list[str] = []
        if self._engine is not None and getattr(self._engine, "enabled", False):
            decision = await self._model_decision(
                group_id,
                batch,
                recent_context,
                character_block,
                topic,
                scope_sink=pending_scope,
            )
            if decision is not None:
                return decision
        decision = await self._rule_decision(batch, topic)
        # 受众边界是确定的，任何路径都照实写上，让 DB 面永远有受众可读。
        if not decision.audience_scope:
            decision.audience_scope = audience_scope_for(group_id)
        if pending_scope:
            # 有 prompt、有日志行，只是这一轮判不了（模型失败或输出不是 JSON），
            # 决策回退到规则。把同一份指纹带回来，日志行与 DB 行才能配对；
            # 否则会出现“日志有一行、DB 无对应行”的错配，而那正是 M2 要交叉的对象。
            decision.scope_hash = pending_scope[0]
        else:
            # 引擎不可用/未启用：压根没组装 prompt、也没写日志行。
            # 空值必须带具名原因，否则“空白”会被当成漏写（Life §12.7 / R-ABSENT-REASON）。
            decision.scope_hash = ""
            decision.scope_hash_absent_reason = "rule_fallback_no_prompt"
        return decision

    async def _model_decision(
        self,
        group_id: str,
        batch: list[GroupMessage],
        recent_context: list[GroupMessage],
        character_block: str,
        topic: str,
        scope_sink: list[str] | None = None,
    ) -> ParticipationDecision | None:
        prompt = "\n\n".join(
            [
                OBSERVER_PROMPT,
                f"当前话题：{topic or '（未确定）'}",
                character_block,
                self._transcript(batch, title="本批新消息"),
                self._transcript(recent_context, title="最近上下文"),
                "请输出 JSON：",
            ]
        )
        self._calls += 1
        request = AIRequest(
            messages=[ChatMessage.user(prompt)],
            temperature=0.1,
            # reasoning models burn output tokens on thinking before the JSON;
            # a 300 cap truncated every response (finish=length) and the
            # observer silently degraded to rules on every call.
            max_tokens=900,
            # Tag the call so the model page can break out observer latency /
            # tokens instead of lumping it under an empty purpose.
            # R-21c：观察器的受众是设计里明确的（这次观察来自哪个群）。以前只给
            # purpose，日志面就成了"空受众 + 违规"，把真漏传洗成噪音。
            # 观察是后台批次，没有父回合：同时要带白名单原因与替代关联键，
            # 否则受众过了、trace 归属那一半仍然判违规（上一批就栽在只补一半）。
            metadata={
                "purpose": "social_observer",
                "group_id": str(group_id),
                "trace_id_absent_reason": "scheduler_without_turn",
                "job_id": f"observer:{group_id}:{self._calls}",
            },
        )
        # V35-04 M2 dual-face: 证据面/日志面必须能按同一个哈希交叉。
        # `scope_hash` 是本次观察输入的指纹（同一话题+同一批消息 → 同一值），
        # `audience_projection` 说明这条观察是**给谁**做的投影（哪个群/哪个话题），
        # 不写聊天内容本身。
        # Life §12（2026-11-03）：`audience` 是**边界**，不是话题名。
        # `SocialConfig` 没有 `scope_id` 字段（只有 `topic`），原写法恒回落话题名 —— 实质错误。
        # 受众 = 这次观察的来源群；派生件不得出这个边界（derived ⊆ audience = source）。
        source_scope = audience_scope_for(group_id)
        # 输入指纹只在这里算一次（V35-04 M3）：日志行、DB 行引用的是同一个字符串，
        # 不在落库侧重算 —— 重算就会在 prompt 组装改动时静默错位。
        scope_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
        # 先把指纹交给调用方：即使下面的模型调用失败，日志行也已带着它写出去了，
        # 失败回退的决策必须能把它带回来配对。
        if scope_sink is not None:
            scope_sink.append(scope_hash)
        audience_projection = {
            "source_scope": source_scope,
            "audience_scope": source_scope,
            "derived_scope": source_scope,
            "purpose": "social_observer",
            "batch": len(batch),
            "chars": len(prompt),
            # 人类可读标签，**不参与**受众判定（Life §12：topic 不能填进 audience）
            "topic_label": str(topic or "")[:40],
        }
        self._log.info(
            "[Social] observer call purpose=social_observer scope_hash=%s audience_projection=%s",
            scope_hash,
            audience_projection,
        )
        if self._config.decision_model:
            request = request.with_model(self._config.decision_model)
        try:
            response = await self._engine.chat(request)
        except AIError as exc:
            self._log.warning("[Social] observer model failed, using rules: %s", exc)
            return None
        status, parsed = self._parse(response.content)
        if status != "ok" or parsed is None:
            # Same three-state contract as memory extraction: a *parse* failure
            # is reported so prompt drift stays visible instead of silently
            # degrading to rules — but **structure only** (V35-04 脱敏): this
            # prompt carries other members' message transcripts, and the old
            # 200-character excerpt put group chat body into the log file.
            self._log.warning(
                "[Social] observer returned no valid JSON（结构：%s）",
                describe_text(response.content),
            )
            return None
        decision = self._from_json(parsed, [m.message_id for m in batch])
        # 把与日志行同一份的指纹/受众带回去，供 _record_observation 原样落库。
        decision.scope_hash = scope_hash
        decision.audience_scope = source_scope
        return decision

    async def _rule_decision(self, batch: list[GroupMessage], topic: str) -> ParticipationDecision:
        if self._relevance is None:
            return ParticipationDecision(decision="ignore", reason_code="no_relevance")
        # Minimal character signals when the engine is offline (tests / fallback).
        scores = await self._relevance.evaluate(
            messages=batch,
            topic=topic,
            interests=[],
            activity_text="",
            focus="",
        )
        t = self._config.thresholds
        if (
            scores.topic_relevance >= t.topic_relevance
            and scores.contribution_value >= t.contribution_value
            and scores.social_fit >= t.social_fit
        ):
            return ParticipationDecision(
                decision="reply",
                reason_code="topic_interest",
                confidence=max(scores.topic_relevance, scores.contribution_value),
                topic=topic,
                target_message_ids=[m.message_id for m in batch],
                scores=scores,
            )
        if scores.topic_relevance >= 0.4:
            # Mid-range relevance with too little contribution/social-fit to
            # reply *now*: defer rather than ignore. This is the *offline*
            # fallback only — with the AI engine on, poor_timing comes from the
            # model's JSON, whose surface is governed by the prompt, not here.
            return ParticipationDecision(
                decision="defer",
                reason_code="poor_timing",
                confidence=scores.topic_relevance,
                topic=topic,
                scores=scores,
            )
        return ParticipationDecision(
            decision="ignore",
            reason_code="no_relevance",
            confidence=0.0,
            topic=topic,
            scores=scores,
        )

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _transcript(messages: list[GroupMessage], *, title: str, limit: int = 20) -> str:
        lines = [f"{title}："]
        for message in list(messages)[-limit:]:
            speaker = (
                "（我）"
                if message.is_bot_message
                else (message.nickname or f"用户{message.user_id}")
            )
            lines.append(f"{speaker}：{message.content}")
        return "\n".join(lines)

    @staticmethod
    def _parse(content: str) -> tuple[str, dict[str, Any] | None]:
        """Tolerant JSON extraction from the model reply.

        Returns ``(status, data)``:

        * ``parse_failed`` — no JSON / invalid JSON / top-level not a dict;
        * ``ok`` — a usable decision object.
        """
        text = (content or "").strip()
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            return "parse_failed", None
        try:
            data = json.loads(text[start : end + 1])
        except ValueError:
            return "parse_failed", None
        if not isinstance(data, dict):
            return "parse_failed", None
        return "ok", data

    @staticmethod
    def _from_json(data: dict[str, Any], target_ids: list[str]) -> ParticipationDecision:
        decision = str(data.get("decision", "ignore"))
        if decision not in ("reply", "observe", "ignore", "defer"):
            decision = "ignore"
        reason = str(data.get("reason_code", "no_relevance"))
        if reason not in PARTICIPATION_REASONS:
            reason = "no_relevance"
        try:
            confidence = float(data.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        return ParticipationDecision(
            decision=decision,  # type: ignore[arg-type]
            reason_code=reason,
            confidence=max(0.0, min(1.0, confidence)),
            topic=str(data.get("topic", "")),
            response_goal=str(data.get("response_goal", ""))[:120],
            target_message_ids=[str(i) for i in (data.get("target_message_ids") or target_ids)],
        )
