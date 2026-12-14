"""ConversationTurnRuntime: messages become turns, turns become one response.

Core structure (v1.2 §7-§22, §164-§167):

* per-session buffer + dynamic debounce (a burst is one turn, never N replies)
* rule-based classification at flush time
* per-session worker — at most ONE generation in flight per session
* generation ids + staleness: a correction/interruption arriving mid-flight
  marks the in-flight reply stale; it is never sent
* response callback is injected (adapter pattern): this package knows nothing
  about the character runtime, the AI engine or QQ.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.conversation.classifier import classify
from app.conversation.contracts import InboundEvent
from app.conversation.delivery import Delivery
from app.conversation.models import (
    ConversationTurn,
    DeliveryCancelled,
    DeliveryResult,
    TurnClassification,
    TurnMessage,
    TurnStatus,
)
from app.conversation.topic_context import ContextAssembler, TopicDecision, TopicParticipation
from app.conversation.transport_dedupe import TransportDedupe
from app.utils.narrator import narrate

Logger = logging.Logger

# Messages that classify as a mid-flight cancel get flushed almost instantly.
_CANCEL_FLUSH_SECONDS = 0.15


@dataclass
class Generation:
    """One response generation attempt (v1.2 §16)."""

    id: int
    turn: ConversationTurn
    stale: bool = False
    delivered: bool = False
    closed: bool = False

    def is_current(self) -> bool:
        return not self.stale and not self.delivered and not self.closed


@dataclass
class _Session:
    session_id: str
    is_group: bool = False
    open_turn: ConversationTurn | None = None
    flush_task: asyncio.Task | None = None
    worker_task: asyncio.Task | None = None
    queue: asyncio.Queue[ConversationTurn | None] = field(default_factory=asyncio.Queue)
    active_generation: Generation | None = None
    processing: bool = False  # worker picked a turn, decision in flight
    last_turn_text: str = ""
    last_generation_id: int = 0
    consecutive_questions: int = 0  # bot asked; user replied without new question
    momentum: float = 0.5  # structured input, never a dice (v1.2 §66/§67)
    last_activity: float = 0.0
    opened_monotonic: float = 0.0


SubmitPayload = dict[str, Any]
RespondCallback = Callable[[ConversationTurn, Any, Generation], Awaitable[Any]]
DeliverCallback = Callable[[Any, ConversationTurn, Callable[[], bool]], Awaitable[Any]]
PostReplyCallback = Callable[[ConversationTurn, Any, str], Awaitable[None]]
TurnFinishedCallback = Callable[[ConversationTurn], Awaitable[bool | None]]
SocialProvider = Callable[[ConversationTurn], Awaitable[Any]]


class ConversationTurnRuntime:
    def __init__(
        self,
        config: Any,
        decision_engine: Any,
        *,
        logger: Logger | None = None,
        clock: Any = time.time,
        respond_callback: RespondCallback | None = None,
        deliver_callback: DeliverCallback | None = None,
        post_reply_callback: PostReplyCallback | None = None,
        turn_finished_callback: TurnFinishedCallback | None = None,
        social_provider: SocialProvider | None = None,
        delivery: Delivery | None = None,
        draw: Callable[[], float] | None = None,
    ) -> None:
        self.config = config
        from app.config.settings import ConversationD2Config

        self.d2: ConversationD2Config = getattr(config, "d2", None) or ConversationD2Config()
        self.d2_enabled = bool(getattr(self.d2, "enabled", False))
        self.delivery = delivery
        self.topic_policy = (
            TopicParticipation(self.d2, draw or random.random) if self.d2_enabled else None
        )
        self.context_assembler = (
            ContextAssembler(
                self.d2.active_seconds + self.d2.cooling_seconds, self.d2.context_limit
            )
            if self.d2_enabled
            else None
        )
        self.decision_engine = decision_engine
        self._log = logger or logging.getLogger("CatooBot.Conversation")
        self._clock = clock
        self._respond_callback = respond_callback
        self._deliver_callback = deliver_callback
        self._post_reply_callback = post_reply_callback
        self._turn_finished = turn_finished_callback
        self._social_provider = social_provider
        #: Who bound the callbacks above ("system" until a plugin binds them).
        self._owner: str = "system"
        self._sessions: dict[str | tuple[str, str, str], _Session] = {}
        self._counter = 0
        #: R-29：对话层的 transport id 幂等（gateway 去重在生产未启用）
        self._dedupe = TransportDedupe(
            max_keys=int(getattr(config, "transport_dedupe_max_keys", 2048) or 2048),
            logger=self._log,
        )
        self._closing = False
        self._shutdown_complete = asyncio.Event()

    # ------------------------------------------------------------------ api

    def bind(
        self,
        *,
        owner: str = "system",
        respond: RespondCallback | None = None,
        deliver: DeliverCallback | None = None,
        post_reply: PostReplyCallback | None = None,
        turn_finished: TurnFinishedCallback | None = None,
        social_provider: SocialProvider | None = None,
    ) -> None:
        """Attach the adapter callbacks (chat plugin wires the real pipeline).

        ``owner`` records *who* bound them, so a plugin can be detached without
        guessing which callbacks are its own: ``app.plugins.api`` always injects
        ``plugin:<manifest id>``; direct (non-plugin) callers keep ``"system"``.
        """
        self._owner = owner
        if respond is not None:
            self._respond_callback = respond
        if deliver is not None:
            self._deliver_callback = deliver
        if post_reply is not None:
            self._post_reply_callback = post_reply
        if turn_finished is not None:
            self._turn_finished = turn_finished
        if social_provider is not None:
            self._social_provider = social_provider

    @property
    def bound_owner(self) -> str:
        """Who currently holds the callbacks ("system" when nobody bound them)."""
        return self._owner

    def unbind(self, owner: str) -> bool:
        """Detach the callbacks bound by ``owner``; False when it is not the owner.

        Detaching is fail-closed, not fail-open: every call site guards for
        ``None``, so a turn arriving after ``unbind`` is cancelled instead of
        reaching a released plugin instance (V35-08 D10/D11).
        """
        if owner != self._owner:
            return False
        self._respond_callback = None
        self._deliver_callback = None
        self._post_reply_callback = None
        self._turn_finished = None
        self._social_provider = None
        self._owner = "system"
        self._log.info("[Conversation] callbacks detached by %s", owner)
        return True

    async def wait_idle(self, timeout: float = 10.0) -> None:
        """Wait until no session is buffering, queued or generating (tests/WebUI)."""

        async def _idle() -> None:
            while True:
                if self._busy():
                    await asyncio.sleep(0.02)
                    continue
                pending_flush = [
                    session.flush_task
                    for session in self._sessions.values()
                    if session.flush_task is not None and not session.flush_task.done()
                ]
                if not pending_flush:
                    return
                await asyncio.sleep(0.02)

        await asyncio.wait_for(_idle(), timeout)

    def _busy(self) -> bool:
        return any(
            session.open_turn is not None
            or session.active_generation is not None
            or session.processing
            or not session.queue.empty()
            for session in self._sessions.values()
        )

    def session_snapshot(self) -> list[dict[str, Any]]:
        """WebUI dashboard facts (v1.2 §132) — structured, no internals leaked."""
        out = []
        for session in self._sessions.values():
            gen = session.active_generation
            out.append(
                {
                    "session_id": session.session_id,
                    "is_group": session.is_group,
                    "buffered_messages": (
                        len(session.open_turn.messages) if session.open_turn else 0
                    ),
                    "queued_turns": session.queue.qsize(),
                    "active_generation": gen.id if gen else None,
                    "generation_stale": gen.stale if gen else False,
                    "momentum": round(session.momentum, 3),
                    "consecutive_questions": session.consecutive_questions,
                }
            )
        return out

    def dedupe_snapshot(self) -> dict[str, Any]:
        """R-29：对话层 transport id 去重的计数（只有计数与 id 数，没有正文）。"""
        return self._dedupe.snapshot()

    # --------------------------------------------------------------- submit

    async def submit_event(
        self,
        event: InboundEvent,
        *,
        media_count: int = 0,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        scope = event.scope
        key = event.delivery_key
        if self.delivery is not None:
            blocked = (
                "unstable_transport_id" if key is None else await self.delivery.replay_block(key)
            )
            if blocked:
                self._log.info("[D2] stage=ingress reason=%s", blocked)
                return False
        return await self.submit(
            {
                "session_id": scope.session_id,
                "is_group": scope.group_id is not None,
                "group_id": scope.group_id,
                "user_id": scope.user_id,
                "nickname": event.display_name,
                "message_id": event.message_id,
                "text": event.text,
                "mentioned": event.mentioned,
                "reply_to_bot": event.reply_to_bot,
                "media_count": media_count,
                "meta": metadata or {},
                "_inbound": event,
            }
        )

    def decide_group(
        self,
        turn: ConversationTurn,
        *,
        enabled: bool,
        ambient_enabled: bool,
        ambient_block: str = "",
        media_summary: str = "",
        media_source_id: str = "",
    ) -> TopicDecision:
        topic_policy, context_assembler = self.topic_policy, self.context_assembler
        if topic_policy is None or context_assembler is None:
            return TopicDecision(False, "group_topic_unavailable")
        inputs = turn.meta["_d2_events"]
        event, last_cursor = next(
            ((event, cursor) for event, cursor in reversed(inputs) if topic_policy.direct(event)),
            inputs[-1],
        )
        now = self._clock()
        result = topic_policy.decide(
            event,
            turn.text.strip(),
            now,
            enabled=enabled,
            ambient_enabled=ambient_enabled,
            ambient_block=ambient_block,
        )
        turn.meta["_d2_topic"] = event, result, last_cursor
        for previous, cursor in inputs:
            if media_source_id and previous.message_id == media_source_id:
                context_assembler.annotate(cursor, media_summary)
        if result.reply:
            context = context_assembler.assemble(
                event,
                before=inputs[0][1],
                follow_up=result.reason == "active_follow_up",
                exclude={item.message_id for item, _ in inputs},
            )
            turn.meta["_d2_context"] = context
            self._trace_d2(turn, "context", "same_room_discussion", len(context))
        self._trace_d2(turn, "participation", f"{result.state.value}:{result.reason}", len(inputs))
        return result

    async def submit(self, payload: SubmitPayload) -> bool:
        """Buffer one incoming message; a flush produces at most one response."""
        if self._closing:
            return False
        inbound = payload.get("_inbound")
        if not isinstance(inbound, InboundEvent):
            inbound = None
        session = self._session(
            payload["session_id"],
            is_group=payload.get("is_group", False),
            key=inbound.room if inbound is not None and self.d2_enabled else None,
        )
        transport_id = str(payload.get("message_id", "") or "")
        # R-29：同一条消息在同一会话内只认一次——重投不许再长出回合、历史或第二句回复。
        # 命中只留痕（session/transport id + 计数），不记正文；空 id 不去重但会计数。
        if self._dedupe.is_duplicate(
            ":".join(inbound.room) if inbound is not None else session.session_id,
            inbound.message_id
            if inbound is not None and inbound.delivery_key
            else ("" if inbound is not None else transport_id),
            now=float(self._clock()),
        ):
            return False
        message = TurnMessage(
            message_id=str(payload.get("message_id", "") or ""),
            user_id=str(payload["user_id"]),
            nickname=str(payload.get("nickname", "") or ""),
            text=str(payload.get("text", "") or ""),
            mentioned=bool(payload.get("mentioned", False)),
            reply_to_bot=bool(payload.get("reply_to_bot", False)),
            media_count=int(payload.get("media_count", 0) or 0),
            created_at=inbound.timestamp
            if inbound is not None and inbound.timestamp > 0
            else float(self._clock()),
        )

        direct = (
            message.mentioned
            or message.reply_to_bot
            or (
                inbound is not None
                and session.is_group
                and self.topic_policy is not None
                and self.topic_policy.direct(inbound)
            )
        )
        cancels = self._cancels_in_flight(session, message) and (
            not self.d2_enabled
            or not session.is_group
            or (
                session.active_generation is not None
                and session.active_generation.turn.user_id == message.user_id
            )
        )
        if cancels and session.active_generation is not None:
            stale = session.active_generation
            stale.stale = True
            stale.turn.status = TurnStatus.stale
            narrate().quiet(
                "旧回复作废",
                detail=f"generation #{stale.id} · 用户改口/打断了",
            )
            self._log.info(
                "[Conversation] generation #%d marked stale by user correction (session=%s)",
                stale.id,
                session.session_id,
            )
            self._trace_d2(stale.turn, "cancel", "superseded")

        if (
            self.d2_enabled
            and session.open_turn is not None
            and (
                session.is_group
                and session.open_turn.user_id != message.user_id
                or not session.is_group
                and asyncio.get_running_loop().time()
                >= session.opened_monotonic + self.d2.private_max_wait_ms / 1000
            )
        ):
            await self._flush(session)

        if session.open_turn is None:
            session.opened_monotonic = asyncio.get_running_loop().time()
            session.open_turn = ConversationTurn(
                turn_id=self._next_turn_id(),
                session_id=session.session_id,
                user_id=message.user_id,
                nickname=message.nickname,
                group_id=payload.get("group_id"),
                status=TurnStatus.open,
            )
        session.open_turn.messages.append(message)
        session.open_turn.media_count += message.media_count
        extras = payload.get("meta")
        if isinstance(extras, dict):
            if self.d2_enabled and inbound is not None:
                self._merge_d2_metadata(session.open_turn, extras)
            else:
                session.open_turn.meta.update(extras)
        assembler = self.context_assembler
        if self.d2_enabled and inbound is not None and assembler is not None:
            cursor = assembler.observe(inbound, self._clock()) if session.is_group else 0
            if cursor and isinstance(extras, dict) and extras.get("media_note"):
                assembler.annotate(cursor, str(extras["media_note"]))
            session.open_turn.meta.setdefault("_d2_events", []).append((inbound, cursor))
            self._trace_d2(session.open_turn, "merge", "buffered", len(session.open_turn.messages))
        elif inbound is not None and getattr(self.delivery, "requires_receipt", False):
            session.open_turn.meta.setdefault("_authority_inputs", []).append((inbound, 0))
        session.last_activity = float(self._clock())

        # Direct address and mid-flight corrections flush almost immediately —
        # making someone wait a debounce window after "@" feels broken.
        if direct or cancels:
            await self._flush(session)
        else:
            self._schedule_flush(session)
        return True

    @staticmethod
    def _merge_d2_metadata(turn: ConversationTurn, extras: dict[str, Any]) -> None:
        turn.meta.update(
            {
                key: extras[key]
                for key in ("continuity_audience", "continuity_is_group")
                if key in extras
            }
        )
        for key in ("media_items", "deferred_images"):
            existing = turn.meta.setdefault(key, [])
            existing.extend(list(extras.get(key, []))[: max(0, 12 - len(existing))])
        if note := extras.get("media_note"):
            turn.meta["media_note"] = "；".join(filter(None, (turn.meta.get("media_note"), note)))[
                :1200
            ]
        if extras.get("recognition") is not None and "recognition" not in turn.meta:
            turn.meta["recognition"] = extras["recognition"]

    def _trace_d2(self, turn: ConversationTurn, stage: str, reason: str, count: int = 0) -> None:
        if self.d2_enabled:
            self._log.info(
                "[D2] turn=%s stage=%s reason=%s count=%s", turn.turn_id, stage, reason, count
            )

    # -------------------------------------------------------------- buffer

    def _debounce_seconds(self, session: _Session) -> float:
        """Dynamic window (v1.2 §12): never a fixed wait for its own sake."""
        if self.d2_enabled and not session.is_group:
            remaining = self.d2.private_max_wait_ms / 1000 - (
                asyncio.get_running_loop().time() - session.opened_monotonic
            )
            return max(0.0, min(self.d2.private_observe_ms / 1000, remaining))
        cfg = self.config.debounce
        base_ms = cfg.group_message_ms if session.is_group else cfg.direct_message_ms
        delay = base_ms / 1000.0
        turn = session.open_turn
        if turn and turn.messages:
            last = turn.messages[-1].text
            if len(last) >= 30:
                delay *= 0.6  # long message: user is probably done typing
            elif len(last) <= 4:
                delay *= 1.4  # "在吗" — give them a beat to continue
        return max(0.05, delay)

    def _schedule_flush(self, session: _Session) -> None:
        if session.flush_task is not None:
            session.flush_task.cancel()
        delay = self._debounce_seconds(session)
        loop = asyncio.get_running_loop()
        session.flush_task = loop.create_task(self._flush_later(session, delay))

    async def _flush_later(self, session: _Session, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        await self._flush(session)

    async def _flush(self, session: _Session) -> None:
        turn = session.open_turn
        if turn is None or not turn.messages:
            return
        session.open_turn = None
        if session.flush_task is not None:
            if session.flush_task is not asyncio.current_task():
                session.flush_task.cancel()
            session.flush_task = None

        turn.classification = classify(turn, previous_turn_text=session.last_turn_text)
        turn.status = TurnStatus.pending
        turn.ended(self._clock)
        self._trace_d2(turn, "flush", turn.classification.value, len(turn.messages))
        session.queue.put_nowait(turn)
        if session.worker_task is None or session.worker_task.done():
            session.worker_task = asyncio.create_task(self._worker(session))

    # -------------------------------------------------------------- worker

    async def _worker(self, session: _Session) -> None:
        while True:
            turn = await session.queue.get()
            if turn is None:
                session.queue.task_done()
                return
            session.processing = True
            cancelled = False
            try:
                await self._process_turn(session, turn)
            except asyncio.CancelledError:
                cancelled = True
                if turn.status in (TurnStatus.open, TurnStatus.pending, TurnStatus.generating):
                    turn.status = TurnStatus.cancelled
                raise
            except Exception:  # noqa: BLE001 - a failed turn never kills the next one
                self._log.exception("[Conversation] turn %s failed", turn.turn_id)
                if turn.status in (TurnStatus.open, TurnStatus.pending, TurnStatus.generating):
                    turn.status = TurnStatus.error
            finally:
                generation = session.active_generation
                if generation is not None and generation.turn is turn:
                    generation.closed = True
                    session.active_generation = None
                try:
                    await self._finish_turn(turn)
                finally:
                    session.processing = False  # wait_idle includes finishing/persistence
                    session.queue.task_done()
                    task = asyncio.current_task()
                    interrupted = cancelled or (task is not None and task.cancelling() > 0)
                    if interrupted and not self._closing and not session.queue.empty():
                        session.worker_task = asyncio.create_task(self._worker(session))

    async def _process_turn(self, session: _Session, turn: ConversationTurn) -> None:
        # Group participation is decided once per turn, on the merged burst
        # (v1.2 §82/§83) — by the v0.9 Social Cognition via the injected provider.
        generation = self._begin_generation(session, turn) if self.d2_enabled else None
        social_decision = None
        if self._social_provider is not None:
            try:
                social_decision = await self._social_provider(turn)
            except Exception:  # noqa: BLE001
                self._log.exception("[Conversation] social provider failed")
                if self.d2_enabled and turn.group_id:
                    turn.meta["hard_block"] = "group_decision_unavailable"
        elif turn.group_id and turn.meta.get("_d2_events"):
            turn.meta["hard_block"] = "group_decision_unavailable"
        if generation is not None and not generation.is_current():
            return

        decision = await self.decision_engine.decide(
            turn,
            previous_turn_text=session.last_turn_text,
            momentum=session.momentum,
            consecutive_questions=session.consecutive_questions,
            social_decision=social_decision,
            hard_block=turn.meta.get("hard_block"),
        )
        turn.topic = decision.intent
        self._trace_d2(
            turn, "decision", "reply" if decision.respond else decision.silence_reason or "silent"
        )
        if not decision.respond:
            turn.status = TurnStatus.silent
            turn.silence_reason = decision.silence_reason or "low_conversational_value"
            narrate().quiet(
                "这轮先不接",
                detail=str(turn.meta.get("silence_text") or turn.silence_reason),
            )
            self._log.info(
                "[Conversation] turn silent (%s) session=%s",
                turn.silence_reason,
                session.session_id,
            )
            return
        narrate().judge(
            "这一轮要回",
            detail=f"{turn.classification.value} · {len(turn.messages)} 条"
            + (f" · {decision.intent}" if decision.intent != "chat" else ""),
        )

        generation = generation or self._begin_generation(session, turn)
        turn.status = TurnStatus.generating
        turn.generation_id = generation.id

        try:
            plan = None
            if self._respond_callback is not None:
                plan = await self._respond_callback(turn, decision, generation)
            if generation.stale or plan is None:
                turn.status = TurnStatus.stale if generation.stale else TurnStatus.cancelled
                self._trace_d2(turn, "delivery", "not_sent")
                return
            cancelled: asyncio.CancelledError | None = None
            try:
                deliver = self._deliver_callback
                if deliver is None:
                    result = DeliveryResult(reason="no_sender")
                else:
                    strict = getattr(self.delivery, "requires_receipt", False)
                    inputs = turn.meta.get("_d2_events") or turn.meta.get("_authority_inputs") or ()
                    if self.delivery is not None and ((self.d2_enabled and inputs) or strict):
                        keys = [event.delivery_key for event, _ in inputs]
                        result = await self.delivery.send(
                            [key for key in keys if key is not None] if all(keys) else [],
                            lambda: deliver(plan, turn, generation.is_current),
                            is_current=generation.is_current,
                        )
                    else:
                        result = await deliver(plan, turn, generation.is_current)
                    if isinstance(result, list):
                        result = DeliveryResult.from_legacy(result)
                    elif not isinstance(result, DeliveryResult):
                        result = DeliveryResult(
                            "unknown", reason="sender_did_not_confirm", uncertain=True
                        )
            except DeliveryCancelled as exc:
                result, cancelled = exc.result, exc
            except asyncio.CancelledError as exc:
                result = DeliveryResult("unknown", reason="cancelled", uncertain=True)
                cancelled = exc
            except Exception:  # noqa: BLE001 - unacknowledged is not definitely unsent
                self._log.exception("[Conversation] delivery result unknown")
                result = DeliveryResult("unknown", reason="sender_exception", uncertain=True)
            turn.meta["delivery"] = result.as_summary()
            self._trace_d2(turn, "delivery", f"{result.status}:{result.reason}", len(result.items))
            turn.meta["_confirmed_attachments"] = result.confirmed_attachments
            turn.meta["delivery_aborted"] = generation.stale or result.reason in (
                "stale",
                "cancelled",
            )
            if result.uncertain:
                turn.status = TurnStatus.unknown
            elif generation.stale or result.reason == "stale":
                turn.status = TurnStatus.stale
            elif result.reason == "cancelled":
                turn.status = TurnStatus.cancelled
            elif result.complete:
                turn.status = TurnStatus.delivered
            elif result.any_confirmed:
                turn.status = TurnStatus.partial
            else:
                turn.status = (
                    TurnStatus.error if result.status == "failed" else TurnStatus.cancelled
                )
            generation.delivered = result.complete
            generation.closed = True
            if session.active_generation is generation:
                session.active_generation = None
            if result.any_confirmed:
                topic_policy, context_assembler = self.topic_policy, self.context_assembler
                if (topic := turn.meta.get("_d2_topic")) and topic_policy and context_assembler:
                    event, participation, cursor = topic
                    now = self._clock()
                    topic_policy.confirmed(event, participation, now)
                    context_assembler.confirmed(cursor, event, result.items, now)
                burst = len(turn.messages)
                low_info = len(turn.text) <= 4
                session.momentum = max(
                    0.0, min(1.0, session.momentum + 0.1 * burst - (0.25 if low_info else 0.0))
                )
                session.consecutive_questions = (
                    session.consecutive_questions + 1
                    if decision.should_ask and result.complete
                    else 0
                )
                session.last_turn_text = turn.text
                if self._post_reply_callback is not None:
                    try:
                        await self._post_reply_callback(turn, decision, result.confirmed_text)
                    except asyncio.CancelledError:
                        turn.meta["post_reply_status"] = "UNKNOWN"
                        raise
                    except Exception:  # noqa: BLE001 - confirmed sends are never replayed
                        turn.meta["post_reply_status"] = "UNKNOWN"
                        self._log.exception("[Conversation] post-reply failed; not resending")
            if cancelled is not None:
                raise cancelled
        finally:
            generation.closed = True
            if session.active_generation is generation:
                session.active_generation = None

    @staticmethod
    def _begin_generation(session: _Session, turn: ConversationTurn) -> Generation:
        session.last_generation_id += 1
        generation = Generation(id=session.last_generation_id, turn=turn)
        session.active_generation = generation
        return generation

    async def _finish_turn(self, turn: ConversationTurn) -> None:
        if turn.meta.get("_finish_attempted"):
            return
        turn.meta["_finish_attempted"] = True
        if turn.ended_at is None:
            turn.ended(self._clock)
        if self._turn_finished is not None:
            try:
                turn.meta["turn_persistence"] = "UNKNOWN"
                saved = await self._turn_finished(turn)
                turn.meta["turn_persistence"] = (
                    "CONFIRMED"
                    if saved is True
                    else "UNKNOWN"
                    if saved is False
                    else "NOT_VERIFIED"
                )
            except Exception:  # noqa: BLE001 - never resend on a storage failure
                turn.meta["turn_persistence"] = "UNKNOWN"
                self._log.exception("[Conversation] turn persistence failed")

    # ------------------------------------------------------------- helpers

    @staticmethod
    def _cancels_in_flight(session: _Session, message: TurnMessage) -> bool:
        """True when this message alone is a correction / interruption (v1.2 §15)."""
        if session.active_generation is None:
            return False
        probe = ConversationTurn(
            turn_id="probe",
            session_id=session.session_id,
            user_id=message.user_id,
            messages=[message],
        )
        kind = classify(probe)
        return kind in (TurnClassification.correction, TurnClassification.interruption)

    def _next_turn_id(self) -> str:
        self._counter += 1
        return f"turn_{int(self._clock())}_{self._counter:04d}"

    def _session(
        self,
        session_id: str,
        *,
        is_group: bool,
        key: tuple[str, str, str] | None = None,
    ) -> _Session:
        session = self._sessions.get(key or session_id)
        if session is None:
            session = _Session(session_id=session_id, is_group=is_group)
            self._sessions[key or session_id] = session
        return session

    async def shutdown(self) -> None:
        if self._closing:
            await self._shutdown_complete.wait()
            return
        self._closing = True
        workers = []
        flushes = []
        buffered = []
        try:
            for session in self._sessions.values():
                if session.flush_task is not None:
                    session.flush_task.cancel()
                    flushes.append(session.flush_task)
                    session.flush_task = None
                if session.open_turn is not None:
                    buffered.append(session.open_turn)
                    session.open_turn = None
                if session.worker_task is not None and not session.worker_task.done():
                    session.queue.put_nowait(None)
                    workers.append(session.worker_task)
            if flushes:
                await asyncio.gather(*flushes, return_exceptions=True)
            # Preserve FIFO draining of admitted queued/in-flight work.
            if workers:
                await asyncio.gather(*workers, return_exceptions=True)
        except asyncio.CancelledError:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            raise
        finally:
            try:
                for session in self._sessions.values():
                    while not session.queue.empty():
                        pending = session.queue.get_nowait()
                        session.queue.task_done()
                        if pending is not None:
                            buffered.append(pending)
                    generation = session.active_generation
                    if generation is not None:
                        generation.closed = True
                        session.active_generation = None
                    session.processing = False
                for turn in buffered:
                    turn.status = TurnStatus.cancelled
                    await self._finish_turn(turn)
            finally:
                self._shutdown_complete.set()
