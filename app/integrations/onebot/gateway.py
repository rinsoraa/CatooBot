"""Real external runtime gateway (Phase 13 §1-§66).

    transport event → normalize → dedupe → self-guard → lane (FIFO per social space)
        → Sandbox ingest (ExternalWorldEvent) → ConversationRuntime
        → Response Commit Guard → outbound queue → transport send

Boundaries this module keeps (§2/§3/§59):

* it is *outside* the sandbox: no sandbox module imports transport code, and
  this module never touches relationship/memory/commitment/goal state — it only
  feeds the existing sandbox entries and speaks what the sandbox produced;
* the sandbox is the world's authority: every message becomes an
  ``ExternalWorldEvent`` and flows through the existing influence pipeline;
* the only text that may leave is a **fresh, committed** ``ConversationResponse``
  (Phase 12.1) — retries resend that same response, never a new turn;
* delivery is honestly best-effort (§66): at-least-once inbound with a bounded
  dedupe cache, best-effort outbound with bounded retries and duplicate
  suppression. No exactly-once claim, no message database.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

from app.behavior.models import ResponsePlan
from app.character.shared_context import SharedQQContext
from app.continuity.scope import ContinuityScope
from app.conversation.contracts import InboundEvent
from app.conversation.delivery import Delivery
from app.conversation.models import ConversationTurn as ChatTurn
from app.conversation.models import DeliveryCancelled
from app.conversation.runtime import Generation
from app.conversation.topic_context import ContextAssembler
from app.integrations.onebot.normalize import (
    NormalizedMessageEvent,
    normalize_message_event,
    normalize_typed_event,
)
from app.integrations.onebot.transport import delivery_for_transport
from app.response.delivery import DeliveryTarget
from app.sandbox.events import SandboxEventType as ET
from app.sandbox.external_adapters import adapt_qq_message

#: QQ 侧链接诊断属性允许保留的字段（白名单）。
#: 网址、标题、正文一律不留：地址可能带私人查询参数，标题是外站可控内容，
#: 正文更不该为了"诊断"在进程里留一份副本（审计 2026-12-12 的中风险）。
_DIAG_LINK_FIELDS: tuple[str, ...] = ("state", "reason", "reason_text")


class ConnectionState(str, Enum):  # noqa: UP042 - §49, deliberately small
    connecting = "connecting"
    connected = "connected"
    disconnected = "disconnected"
    reconnecting = "reconnecting"
    stopped = "stopped"


class _DedupeCache:
    """Bounded TTL cache for transport event identities (§15-§18).

    Restart empties it — Phase 13 does not pretend to be permanently
    idempotent across processes; a transport that replays history must be
    handled in the transport configuration, not silently assumed away.
    """

    def __init__(self, *, ttl: float, max_size: int) -> None:
        self.ttl = float(ttl)
        self.max_size = int(max_size)
        self._entries: deque[tuple[str, float]] = deque()
        self._seen: set[str] = set()
        self.hits = 0

    def remember(self, key: str, *, now: float) -> bool:
        """True when ``key`` was already seen (duplicate); records otherwise."""
        self._evict(now)
        if key in self._seen:
            self.hits += 1
            return True
        self._seen.add(key)
        self._entries.append((key, float(now)))
        while len(self._entries) > self.max_size:
            old_key, _stamp = self._entries.popleft()
            self._seen.discard(old_key)
        return False

    def _evict(self, now: float) -> None:
        while self._entries and now - self._entries[0][1] > self.ttl:
            old_key, _stamp = self._entries.popleft()
            self._seen.discard(old_key)

    def __len__(self) -> int:
        return len(self._entries)


@dataclass
class _LaneItem:
    """One inbound message waiting for its turn in a lane."""

    event: NormalizedMessageEvent
    inbound: InboundEvent | None = None
    #: False = the overflow degraded this turn to a fact-only ingest (§3)
    respond: bool = True
    started: bool = False
    degraded: bool = False


class _Lane:
    """FIFO lane for one social space (§21-§24): ordered in, ordered out."""

    def __init__(self, key: str, *, max_pending: int, gateway: Any) -> None:
        self.key = key
        self.max_pending = int(max_pending)
        self._gateway = gateway
        self._pending: deque[_LaneItem] = deque()
        self._wakeup = asyncio.Event()
        self._worker: asyncio.Task[Any] | None = None
        self.processed = 0
        self.dropped = 0
        self.degraded = 0
        self.busy = False

    def start(self) -> None:
        if self._worker is None:
            self._worker = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._worker is None:
            return
        self._worker.cancel()
        try:
            await self._worker
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 - shutdown path
            pass
        self._worker = None

    @property
    def pending(self) -> int:
        return len(self._pending)

    def submit(self, item: _LaneItem) -> _LaneItem | None:
        """Queue one item; an overflow degrades the oldest turn, in place (§4).

        The degraded item is *not* removed from the lane: it keeps its
        position and is still ingested in order — only its response is
        cancelled. Dropping it out of the lane would let a later message
        reach the sandbox first, which §1/§10 forbid.
        """
        degraded: _LaneItem | None = None
        while len(self._pending) >= self.max_pending:
            candidate = next(
                (entry for entry in self._pending if not entry.started and entry.respond),
                None,
            )
            if candidate is None:
                # nothing conversational left to trade away: the remaining
                # items are cheap fact-only ingests and stay ordered
                break
            candidate.respond = False
            candidate.degraded = True
            degraded = candidate
            self.dropped += 1
        self._pending.append(item)
        self._wakeup.set()
        return degraded

    async def _run(self) -> None:
        while True:
            if not self._pending:
                self._wakeup.clear()
                await self._wakeup.wait()
                continue
            item = self._pending.popleft()
            item.started = True
            self.busy = True
            try:
                await self._gateway._handle_lane_item(item)  # noqa: SLF001 - same package
                if not item.respond:
                    self.degraded += 1
                self.processed += 1
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one bad turn never stops the lane (§62)
                self._gateway._log.exception(  # noqa: SLF001
                    "[OneBot] lane item failed (lane=%s)", self.key
                )
            finally:
                self.busy = False


@dataclass
class OutboundItem:
    """A committed, fresh response plus where it must go (§44)."""

    turn_id: str
    text: str
    mode: str
    message_type: str
    user_id: str = ""
    group_id: str = ""
    attempts: int = 0
    delivered: bool = False
    trace: dict[str, Any] = field(default_factory=dict)
    scope: ContinuityScope | None = None
    generation: Generation | None = None
    response: Any = None
    history_attempted: bool = False
    culture_guard: Any = field(default=None, repr=False)


class OneBotGateway:
    """Transport → sandbox → response → transport, with honest delivery semantics."""

    #: §50: bounded exponential backoff for reconnects (deterministic sequence)
    BACKOFF_SEQUENCE = (1.0, 2.0, 4.0, 8.0, 16.0)

    def __init__(  # noqa: PLR0913 - one gateway, explicit wiring
        self,
        runtime: Any,
        *,
        transport: Any,
        config: Any,
        clock: Any = time.time,
        logger: Any = None,
        retry_delay: float = 0.05,
        context_service: Any = None,
        baseline: Any = None,
        delivery: Delivery | None = None,
        d2_enabled: bool = True,
        group_context: ContextAssembler | None = None,
        recovery_ready=None,
        link_reader: Any = None,
    ) -> None:
        import logging

        self.runtime = runtime
        self.transport = transport
        self.baseline = baseline
        self.config = config
        self._clock = clock
        self._log = logger or getattr(runtime, "_log", None) or logging.getLogger("CatooBot.OneBot")
        self.state = ConnectionState.stopped
        self.dedupe = _DedupeCache(
            ttl=float(getattr(config, "dedupe_ttl", 600.0)),
            max_size=int(getattr(config, "dedupe_max_size", 2048)),
        )
        self._lanes: dict[str, _Lane] = {}
        self._outbound: deque[OutboundItem] = deque()
        self._outbound_wakeup = asyncio.Event()
        self._outbound_worker: asyncio.Task[Any] | None = None
        self._in_flight: set[asyncio.Task[Any]] = set()
        self._sent_turns: deque[str] = deque(maxlen=512)  # §48: bounded memory
        self._retry_delay = float(retry_delay)
        self.context_service = context_service
        self._recovery_ready = recovery_ready
        #: 受限网页正文抓取。与软件内第一方私聊**共用同一个实例**
        #: （app/media/link_reader.py）；不给就是关着的 reader，链接只说"没读到"。
        self.link_reader = link_reader
        #: 最近一次消息里链接的结构化状态（只供诊断，不外发）
        self.last_link_items: list[dict[str, Any]] = []
        self.delivery = delivery
        self._strict_receipts = bool(getattr(delivery, "requires_receipt", False))
        self.d2_enabled = d2_enabled and baseline is None
        self.group_context = group_context if self.d2_enabled else None
        self._delivery = delivery_for_transport(transport, self._log)
        self._generations: dict[str, Generation] = {}
        self._generation_counter = 0
        self._active_delivery = False
        self._attempted_turns: deque[str] = deque(maxlen=512)
        self.received = 0
        self.accepted = 0
        self.deduped = 0
        self.dropped = 0
        self.self_ignored = 0
        self.responses = 0
        self.sent = 0
        self.failed = 0
        #: clock of the last *accepted* inbound event (0.0 = never) — a
        #: read-only WebUI signal, never a world fact (W2 status topic)
        self.last_event_at: float = 0.0

    # ------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        """Connect the transport and start the outbound worker (§49)."""
        self.state = ConnectionState.connecting
        self._outbound_worker = asyncio.create_task(self._outbound_loop())
        set_lifecycle = getattr(self.transport, "set_lifecycle", None)
        if callable(set_lifecycle):
            # §22: the transport reports the socket's fate; the gateway owns state
            set_lifecycle(
                on_connected=self.on_transport_connected,
                on_disconnected=self.on_transport_disconnected,
            )
        await self.transport.start(self.handle_transport_event)
        if getattr(self.transport, "connected", True):
            self.state = ConnectionState.connected
        self._log.info(
            "[OneBot] gateway started (self_ids=%s)",
            list(getattr(self.config, "self_ids", []) or []) or ["<unset>"],
        )

    async def stop(self, *, timeout: float | None = None) -> None:
        """Graceful stop with a bounded budget (Phase 13.1 §11-§19).

        Stop accepting new inbound work, let already-started turns and already
        committed deliveries finish (bounded by ``shutdown_timeout``), then
        cancel whatever is left — never hang, never leave orphans.
        """
        was = self.state
        self.state = ConnectionState.stopped
        budget = float(
            timeout if timeout is not None else getattr(self.config, "shutdown_timeout", 5.0)
        )
        drained = await self.drain(timeout=budget)
        for lane in list(self._lanes.values()):
            await lane.stop()
        self._lanes.clear()
        if self._outbound_worker is not None:
            self._outbound_worker.cancel()
            try:
                await self._outbound_worker
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - shutdown path
                pass
            self._outbound_worker = None
        remaining = list(self._in_flight)
        for task in remaining:
            task.cancel()
        if remaining:
            await asyncio.gather(*remaining, return_exceptions=True)
        self._in_flight.clear()
        for generation in self._generations.values():
            generation.closed = True
        self._generations.clear()
        self._outbound.clear()
        await self.transport.stop()
        self._log.info("[OneBot] gateway stopped (was %s, drained=%s)", was.value, drained)

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._in_flight.add(task)
        task.add_done_callback(self._in_flight.discard)
        return task

    def backoff_delays(self) -> list[float]:
        """§50: the reconnect ladder, capped by configuration."""
        cap = float(getattr(self.config, "reconnect_max_seconds", 30.0))
        return [min(delay, cap) for delay in self.BACKOFF_SEQUENCE]

    async def handle_disconnect(self) -> None:
        """Report a dropped socket (kept for callers that poll transport state)."""
        self.on_transport_disconnected()

    # ------------------------------------------------- connection lifecycle

    def on_transport_connected(self) -> None:
        """A client (NapCat) connected again — resume serving (§23)."""
        if self.state is ConnectionState.stopped:
            return
        self.state = ConnectionState.connected
        self._log.info("[OneBot] transport connected")

    def on_transport_disconnected(self) -> None:
        """The socket dropped: transport state only, never a world fact (§27)."""
        if self.state is ConnectionState.stopped:
            return
        self.state = ConnectionState.disconnected
        self._log.warning("[OneBot] transport disconnected (waiting for the client)")
        task = asyncio.create_task(self._recover_connection())
        self._in_flight.add(task)
        task.add_done_callback(self._in_flight.discard)

    async def _recover_connection(self) -> None:
        """§26: bounded recovery *debounce* — never a client dial.

        In reverse-WebSocket mode NapCat reconnects to us; the ladder only
        keeps the gateway from flapping while the socket comes back.
        """
        for delay in self.backoff_delays():
            if self.state in (ConnectionState.connected, ConnectionState.stopped):
                return
            if getattr(self.transport, "can_dial", False):
                self.state = ConnectionState.reconnecting
                try:
                    await self.transport.reconnect(self.handle_transport_event)
                except Exception:  # noqa: BLE001 - keep waiting, bounded by the ladder
                    self._log.warning("[OneBot] reconnect attempt failed", exc_info=True)
                    continue
                if getattr(self.transport, "connected", False):
                    self.on_transport_connected()
                    return
                continue
            await asyncio.sleep(delay)  # passive: the client dials us back

    # --------------------------------------------------------------- inbound

    async def handle_transport_event(self, payload: Any) -> dict[str, Any]:
        """Entry point from the transport: raw dict or normalized event."""
        if self.state is ConnectionState.stopped:
            return {"accepted": False, "reason": "stopped"}
        if self._recovery_ready is not None and not await self._recovery_ready():
            return {"accepted": False, "reason": "receipt_recovery_quarantined"}
        self.received += 1
        if self.baseline is not None:
            # V35-01 §3.1: the transport filters first, but this entry point is
            # callable on its own. Refuse here — before scope, dedupe, lane or
            # any model call — and never trust a pre-normalized event that has
            # no protocol-level provenance to verify.
            reason = self._baseline_rejection(payload)
            if reason:
                self.dropped += 1
                self._trace(ET.EXTERNAL_TRANSPORT_DROPPED, {}, reason=reason)
                return {"accepted": False, "reason": reason}
        scope = self._transport_scope(payload)
        if scope is None:
            self.dropped += 1
            kind = (
                payload.get("message_type")
                if isinstance(payload, dict)
                else getattr(payload, "message_type", None)
            )
            reason = "invalid_scope" if kind in ("private", "group") else "malformed"
            self._trace(ET.EXTERNAL_TRANSPORT_DROPPED, {}, reason=reason)
            return {"accepted": False, "reason": reason}
        event = self._normalize(payload)
        if event is None:
            self.dropped += 1
            self._trace(ET.EXTERNAL_TRANSPORT_DROPPED, {}, reason="malformed")  # §92
            return {"accepted": False, "reason": "malformed"}
        if self.baseline is not None and not self.baseline.admits_normalized(event):
            # Normalized evidence must agree with the whitelist too: a payload
            # that parsed but lost its identity/text shape is refused here,
            # before dedupe, lane accounting and any model call.
            self.dropped += 1
            self._trace(
                ET.EXTERNAL_TRANSPORT_DROPPED, self._ids(event), reason="baseline_denied_normalized"
            )
            return {"accepted": False, "reason": "baseline_denied_normalized"}
        self._trace(
            ET.EXTERNAL_TRANSPORT_RECEIVED,
            {
                "transport_event_id": event.transport_event_id,
                "ingest_seq": event.ingest_seq,
                "message_type": event.message_type,
                "group_id": event.group_id,
            },
            target=event.user_id,
        )
        self_ids = tuple(str(item) for item in (getattr(self.config, "self_ids", []) or []))
        if event.user_id == event.self_id or (
            self_ids and event.self_id and event.self_id not in self_ids
        ):
            # §19/§20/§54: never answer ourselves, never serve an unknown account
            self.self_ignored += 1
            self.dropped += 1
            reason = "self_message" if event.user_id == event.self_id else "unknown_self_id"
            self._trace(ET.EXTERNAL_TRANSPORT_DROPPED, self._ids(event), reason=reason)
            return {"accepted": False, "reason": reason}
        inbound = None
        if self.delivery is not None or self.group_context is not None:
            try:
                inbound = InboundEvent.from_qq(
                    scope,
                    account=event.self_id,
                    message_id=event.message_id,
                    text=event.plain_text,
                    timestamp=event.raw_time or event.ingest_time,
                    display_name=event.display_name,
                    mentioned=event.mentioned_self,
                    reply_to_bot=event.reply_to_bot,
                    segments=event.segments,
                )
            except ValueError:
                if self.d2_enabled or self._strict_receipts:
                    return {"accepted": False, "reason": "invalid_scope"}
            if self.delivery is not None and inbound is not None:
                blocked = await self.delivery.replay_block(inbound.delivery_key)
                if blocked:
                    if blocked == "durable_duplicate":
                        self.deduped += 1
                        self._trace(ET.EXTERNAL_TRANSPORT_DEDUPED, {}, reason=blocked)
                    else:
                        self._trace(ET.EXTERNAL_TRANSPORT_DROPPED, {}, reason=blocked)
                    return {"accepted": False, "reason": blocked}
        key = f"{event.self_id}:{event.transport_event_id}"
        if self.dedupe.remember(key, now=float(self._clock())):  # §16 dedupe scope
            self.deduped += 1
            self._trace(ET.EXTERNAL_TRANSPORT_DEDUPED, self._ids(event), reason="duplicate")
            return {"accepted": False, "reason": "duplicate"}

        lane = self._lane_for(event.lane_id)
        degraded = lane.submit(
            _LaneItem(
                event=event, inbound=inbound if self.d2_enabled or self._strict_receipts else None
            )
        )
        if degraded is not None:
            # §30/§31 (Phase 13.1): the overflow loses its *reply*, never its
            # fact and never its lane position — it stays ordered and is
            # ingested right where it arrived
            self.dropped += 1
            self._trace(
                ET.EXTERNAL_TRANSPORT_DROPPED, self._ids(degraded.event), reason="lane_full"
            )
        self.accepted += 1
        self.last_event_at = float(self._clock())
        return {"accepted": True, "lane": lane.key, "transport_event_id": event.transport_event_id}

    @staticmethod
    def _transport_scope(payload: Any) -> ContinuityScope | None:
        return ContinuityScope.from_event(payload)

    def _baseline_rejection(self, payload: Any) -> str:
        """One reason string when the profile must refuse this payload, else ''."""
        if isinstance(payload, NormalizedMessageEvent):
            # A constructed event carries no verifiable source: refuse instead of
            # letting it through and relying on the outbound check afterwards.
            return "baseline_requires_raw_provenance"
        typed_raw = getattr(payload, "raw_event", None) if hasattr(payload, "message") else None
        if hasattr(payload, "message") and (not isinstance(typed_raw, dict) or not typed_raw):
            # A typed event without its raw payload cannot be verified either.
            return "baseline_requires_raw_provenance"
        return "" if self.baseline.admits(payload) else "baseline_denied"

    def _normalize(self, payload: Any) -> NormalizedMessageEvent | None:
        self_ids = tuple(str(item) for item in (getattr(self.config, "self_ids", []) or []))
        space_map = dict(
            getattr(getattr(self.runtime, "config", None), "social_space_map", {}) or {}
        )
        if isinstance(payload, NormalizedMessageEvent):
            return payload
        if isinstance(payload, dict):
            self._seq = getattr(self, "_seq", 0) + 1
            return normalize_message_event(
                payload,
                ingest_time=float(self._clock()),
                ingest_seq=self._seq,
                self_ids=self_ids,
                social_space_map=space_map,
            )
        self._seq = getattr(self, "_seq", 0) + 1
        return normalize_typed_event(
            payload,
            ingest_time=float(self._clock()),
            ingest_seq=self._seq,
            self_ids=self_ids,
            social_space_map=space_map,
        )

    def _lane_for(self, key: str) -> _Lane:
        lane = self._lanes.get(key)
        if lane is None:
            lane = _Lane(
                key,
                max_pending=int(getattr(self.config, "max_pending_per_lane", 20)),
                gateway=self,
            )
            lane.start()
            self._lanes[key] = lane
        return lane

    # ------------------------------------------------------------ the turn

    async def _handle_lane_item(self, item: _LaneItem) -> None:
        """Ingest first, then (maybe) reply — the two phases stay separate (§31).

        A degraded item (lane overflow) still ingests *in its lane position*;
        it simply never reaches the conversation runtime.
        """
        event = item.event
        if self.baseline is not None:
            # V35-01 §3.2 passive text profile: the message is *not* ingested as
            # a world event and the world is never woken — no life action, no
            # settlement, no media. The reply still uses the original
            # conversation/commit/MessageDelivery chain. An overflow item that
            # already traded its reply away stays silent.
            if not self.baseline.admits_normalized(event):
                # Defence in depth: never let a queued item reach the model.
                self.dropped += 1
                self._trace(ET.EXTERNAL_TRANSPORT_DROPPED, {}, reason="baseline_denied_normalized")
                return
            if not item.respond:
                return
            await self._respond(event, self._profile_world_event(event), "reply")
            return
        world_event = self._world_event(event)
        if item.inbound is not None:
            result = await self.runtime.ingest_external(world_event)
            if result is None:
                self._trace(ET.EXTERNAL_TRANSPORT_DROPPED, {}, reason="external_event_unverified")
                return
        else:
            await self.runtime.submit_external(world_event)
            results = await self.runtime.wakeup()
            result = next(
                (row for row in results if row.get("event_id") == world_event.event_id), {}
            )
        influence = str(result.get("influence", ""))
        cursor = None
        if (
            self.group_context is not None
            and item.inbound is not None
            and event.is_group
            and influence
            and influence != "reject"
        ):
            cursor = self.group_context.observe(item.inbound, event.ingest_time)
        if not item.respond:
            return  # the fact happened; the reply was traded away (§3)
        if item.inbound is not None and item.inbound.delivery_key is None:
            self._trace(ET.OUTBOUND_RESPONSE_FAILED, {}, reason="unstable_transport_id")
            return
        ceiling = self._mode_ceiling(event, influence)
        if ceiling == "silent":
            return
        await self._respond(event, world_event, ceiling, inbound=item.inbound, cursor=cursor)

    def _profile_world_event(self, event: NormalizedMessageEvent) -> Any:
        """Profile-only description of one message; never queued into the world.

        Pure construction from protocol fields: it reads no sandbox person,
        writes nothing and is only used for deterministic ids/context, so the
        profile cannot create or settle a world fact through ``submit_external``.
        """
        from app.sandbox.external_adapters import adapt_qq_message

        return adapt_qq_message(
            message_id=event.message_id or event.transport_event_id,
            actor_id=event.user_id,
            text=event.plain_text,
            display_name=event.display_name,
            is_group=event.is_group,
            group_id=event.group_id,
            mentioned=event.mentioned_self,
            reply_to_bot=event.reply_to_bot,
            is_core_actor=False,
            social_space_id=event.social_space_id,
            timestamp=event.raw_time or event.ingest_time,
        )

    def _world_event(self, event: NormalizedMessageEvent) -> Any:
        """§9/§10: the only shape the sandbox sees; identity stays a handle here."""
        core_ids = {}
        try:
            core_ids = self.runtime.persons.core_map()
        except Exception:  # noqa: BLE001 - an unknown account is a plain person
            core_ids = {}
        return adapt_qq_message(
            message_id=event.message_id or event.transport_event_id,
            actor_id=event.user_id,
            text=event.plain_text,
            display_name=event.display_name,
            is_group=event.is_group,
            group_id=event.group_id,
            mentioned=event.mentioned_self,
            reply_to_bot=event.reply_to_bot,
            is_core_actor=str(event.user_id) in core_ids,
            social_space_id=event.social_space_id,
            timestamp=event.raw_time or event.ingest_time,
        )

    def _mode_ceiling(self, event: NormalizedMessageEvent, influence: str) -> str:
        """§32/§36: the adapter-side *upper bound*, on top of the sandbox gate.

        The existing external-influence decision stays authoritative: a fact
        the sandbox rejected or decided to take no effect from never speaks,
        and this method can only lower the ceiling — it never raises it.
        Private chat and being addressed allow a full reply; an unaddressed
        group message is observed, not answered.
        """
        if influence in ("reject", "no_effect"):
            return "silent"
        if not event.is_group:
            return "reply"
        core_friend = False
        try:
            core_friend = str(event.user_id) in self.runtime.persons.core_map()
        except Exception:  # noqa: BLE001 - policy falls back to the plain gate
            core_friend = False
        if event.mentioned_self or event.reply_to_bot or core_friend:
            return "reply"
        return "silent"

    async def _link_context(self, text: str) -> str:
        """他这条 QQ 消息里的链接 → 喂提示的资料段。

        与软件内第一方私聊**同一个读取器**（``app/media/link_reader.py``）：
        默认关闭、允许名单为空即拒、正文作为不可信资料与他的原话分开。
        任何异常都只算这次没读到——打不开的链接不该让这条消息回不了。

        诊断属性 ``last_link_items`` 只留白名单里的三个字段（审计 2026-12-12 的中风险）：
        网址、标题、正文和原始明细都**不进内存**——地址里可能带私人查询参数，
        标题是外站可控的内容，留着等于给自己攒一份不该有的副本。每一轮先清空，
        所以「无链接 / 无读取器 / 异常」三种情况都不会残留上一轮的记录。
        """
        # 先清空：这一轮没有结果时，上一轮的记录不该还挂在这里
        self.last_link_items = []
        reader = self.link_reader
        if reader is None:
            return ""
        try:
            context, items = await reader.describe(text)
        except Exception as exc:  # noqa: BLE001 - 链接读取永不影响这一轮回复
            # 只记固定事件 + 异常类型：异常原文与堆栈都可能带网址和查询参数，
            # 落盘即泄（审计 2026-12-12 的低风险）。这里不写 str(exc)、不带 exc_info。
            self._log.warning("[OneBot] link read failed type=%s", type(exc).__name__)
            self.last_link_items = []
            return ""
        diagnosis = [
            {key: str(item.get(key) or "") for key in _DIAG_LINK_FIELDS}
            for item in (items or [])
            if isinstance(item, dict)
        ]
        self.last_link_items = diagnosis
        if diagnosis:
            # 只打白名单字段；日志里不再出现地址与标题
            self._log.debug("[OneBot] link diagnosis=%s", diagnosis)
        return context

    async def _respond(
        self,
        event: NormalizedMessageEvent,
        world_event: Any,
        ceiling: str,
        *,
        inbound: InboundEvent | None = None,
        cursor: int | None = None,
    ) -> None:
        scope = inbound.scope if inbound is not None else self._transport_scope(event)
        if scope is None:
            return
        self._generation_counter += 1
        generation = Generation(
            self._generation_counter,
            ChatTurn(
                turn_id=f"gateway_{self._generation_counter}",
                session_id=scope.session_id,
                user_id=scope.user_id,
                group_id=scope.group_id,
            ),
        )
        if inbound is not None:
            generation.turn.meta["_d2_inbound"] = inbound
            generation.turn.meta["_d2_cursor"] = cursor
        previous = self._generations.get(scope.session_id)
        if previous is not None:
            previous.stale = True
        self._generations[scope.session_id] = generation
        queued = False
        try:
            shared = None
            if self.context_service is not None:
                shared = await self.context_service.snapshot(scope, event.plain_text)
                if (
                    self.group_context is not None
                    and inbound is not None
                    and cursor is not None
                    and isinstance(shared, SharedQQContext)
                    and shared.matches(scope)
                ):
                    rows = self.group_context.assemble(
                        inbound, before=cursor, exclude={inbound.message_id}
                    )
                    shared = replace(shared, history=tuple(row.as_chat_message() for row in rows))
                    self._log.info(
                        "[D2] stage=context reason=same_room_discussion count=%d", len(rows)
                    )
                generation.turn.meta["user_history_status"] = "UNKNOWN"
                saved = await self.context_service.admit(scope, event.plain_text)
                generation.turn.meta["user_history_status"] = (
                    "UNKNOWN" if saved is False else "DISABLED" if saved is None else "CONFIRMED"
                )
            # V35-02: the stranger ceiling comes from the same shared context the
            # sampler reads, and it can only *lower* what the policy already allowed.
            stranger_ceiling = str(getattr(shared, "mode_ceiling", "") or "")
            if stranger_ceiling:
                from app.sandbox.conversation import MODE_RANK

                if MODE_RANK.get(stranger_ceiling, 0) < MODE_RANK.get(str(ceiling), 0):
                    ceiling = stranger_ceiling
            response = await self.runtime.conversation_turn(
                message=event.plain_text,
                actor_id=event.user_id,
                source="qq",
                social_space_id=event.social_space_id,
                group_id=event.group_id,
                event_id=world_event.event_id,
                correlation_id=world_event.correlation_id,
                mode_ceiling=ceiling,
                request_scope=scope,
                shared_context=shared,
                media_context=await self._link_context(event.plain_text),
            )
            if not generation.is_current():
                return
            culture_guard = getattr(shared, "culture_guard", None)
            role = getattr(shared, "role_snapshot", None)
            if role is not None and role.culture:
                if culture_guard is None:
                    return
                async with culture_guard() as allowed:
                    if not allowed or not generation.is_current():
                        return
            committed = self.runtime.commit_conversation_response(response)
            if committed.mode == "silent" or not committed.text:
                return
            self.responses += 1
            item = OutboundItem(
                turn_id=committed.turn_id,
                text=committed.text,
                mode=committed.mode,
                message_type="group" if event.is_group else "private",
                user_id=event.user_id,
                group_id=event.group_id,
                scope=scope,
                generation=generation,
                response=committed,
                culture_guard=culture_guard,
            )
            self._outbound.append(item)
            queued = True
            self._outbound_wakeup.set()
            self._trace(
                ET.OUTBOUND_RESPONSE_QUEUED,
                {
                    "turn_id": item.turn_id,
                    "response_mode": item.mode,
                    "message_type": item.message_type,
                    "transport_event_id": event.transport_event_id,
                },
                target=item.user_id,
            )
        finally:
            if not queued:
                generation.closed = True
                if self._generations.get(scope.session_id) is generation:
                    self._generations.pop(scope.session_id, None)

    # -------------------------------------------------------------- outbound

    def stats(self) -> dict[str, Any]:
        """Read-only counter + lane snapshot for the WebUI (W5 §7.4).

        Pure projection: it never mutates a counter, a lane or the schedule,
        so polling it changes nothing about delivery behaviour.
        """
        self_ids = [str(item) for item in (getattr(self.config, "self_ids", []) or [])]
        lanes = [
            {"lane": lane.key, "pending": int(lane.pending), "busy": bool(lane.busy)}
            for lane in sorted(self._lanes.values(), key=lambda item: item.key)
        ]
        return {
            "state": self.state.value,
            "connected": self.state is ConnectionState.connected,
            "self_id": self_ids[0] if self_ids else None,
            "last_event_at": float(self.last_event_at) or None,
            "received": int(self.received),
            "accepted": int(self.accepted),
            "deduped": int(self.deduped),
            "dropped": int(self.dropped),
            "self_ignored": int(self.self_ignored),
            "responses": int(self.responses),
            "sent": int(self.sent),
            "failed": int(self.failed),
            "pending_outbound": int(self.pending_outbound()),
            "busy": bool(self.busy()),
            "lanes": lanes,
        }

    def pending_outbound(self) -> int:
        return len(self._outbound)

    def busy(self) -> bool:
        return (
            any(lane.busy or lane.pending for lane in self._lanes.values())
            or bool(self._in_flight)
            or self._active_delivery
        )

    async def drain(self, *, timeout: float = 5.0, idle_rounds: int = 3) -> bool:
        """Wait until every lane item and outbound send has finished (§60).

        Returns True when the gateway went idle inside the timeout; a *slow*
        turn (a real model call) is waited for, never cancelled — the work that
        already started is allowed to complete.
        """
        deadline = asyncio.get_running_loop().time() + timeout
        idle = 0
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.002)
            if self.busy() or self.pending_outbound():
                idle = 0
                continue
            idle += 1
            if idle >= idle_rounds:
                return True
        return not (self.busy() or self.pending_outbound())

    async def _outbound_loop(self) -> None:
        while True:
            if not self._outbound:
                self._outbound_wakeup.clear()
                await self._outbound_wakeup.wait()
                continue
            item = self._outbound.popleft()
            try:
                await self._deliver(item)
            except asyncio.CancelledError:
                # _deliver has already preserved receipts and closed its generation.
                # Only Gateway.stop owns worker shutdown; a cancelled send is not it.
                if self.state is ConnectionState.stopped:
                    raise
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    task.uncancel()
                continue

    async def _deliver(self, item: OutboundItem) -> None:
        if item.turn_id in self._attempted_turns:
            return  # UNKNOWN is not permission to replay an attempted response
        self._attempted_turns.append(item.turn_id)
        self._active_delivery = True
        generation = item.generation
        inbound = generation.turn.meta.get("_d2_inbound") if generation is not None else None
        cancelled = None

        def current() -> bool:
            if generation is not None and not generation.is_current():
                return False
            if inbound is not None and str(self.transport.self_id) != inbound.account:
                return False
            if item.response is not None:
                fresh = self.runtime.commit_conversation_response(item.response)
                if fresh.mode == "silent" or not fresh.text:
                    if generation is not None:
                        generation.stale = True
                    return False
            return True

        async def send():
            return await self._delivery.deliver_result(
                DeliveryTarget(group_id=int(item.group_id))
                if item.message_type == "group"
                else DeliveryTarget(user_id=int(item.user_id)),
                ResponsePlan(chunks=[item.text]),
                is_current=current,
                delivery_guard=item.culture_guard,
            )

        try:
            item.attempts = 1
            try:
                if self.delivery is not None and (
                    (self.d2_enabled and inbound is not None) or self._strict_receipts
                ):
                    key = inbound.delivery_key if inbound is not None else None
                    result = await self.delivery.send(
                        [key] if key else [], send, is_current=current
                    )
                else:
                    result = await send()
            except DeliveryCancelled as exc:
                result, cancelled = exc.result, exc
            item.trace = result.as_summary()
            if generation is not None:
                item.trace["user_history_status"] = generation.turn.meta.get(
                    "user_history_status", "NOT_CONFIGURED"
                )
            item.delivered = result.complete
            if generation is not None:
                generation.delivered = result.complete
                generation.closed = True
            if result.any_confirmed:
                cursor = generation.turn.meta.get("_d2_cursor") if generation is not None else None
                if self.group_context is not None and inbound is not None and cursor is not None:
                    self.group_context.confirmed(cursor, inbound, result.items, self._clock())
                self.sent += 1
                self._sent_turns.append(item.turn_id)
                if (
                    self.context_service is not None
                    and item.scope is not None
                    and not item.history_attempted
                ):
                    item.history_attempted = True
                    item.trace["history_status"] = "UNKNOWN"
                    try:
                        saved = await self.context_service.commit(item.scope, result)
                        item.trace["history_status"] = (
                            "UNKNOWN"
                            if saved is False
                            else "DISABLED"
                            if saved is None
                            else "CONFIRMED"
                        )
                    except Exception:  # noqa: BLE001 - never resend a physically ACKed reply
                        self._log.exception("[Gateway] confirmed history write UNKNOWN")
                self._trace(
                    ET.OUTBOUND_RESPONSE_SENT,
                    {
                        "turn_id": item.turn_id,
                        "delivery_status": result.status,
                        "attempts": 1,
                        "response_mode": item.mode,
                    },
                    target=item.user_id,
                )
            if not result.complete:
                self.failed += 1
                self._trace(
                    ET.OUTBOUND_RESPONSE_FAILED,
                    {
                        "turn_id": item.turn_id,
                        "delivery_status": result.status,
                        "delivery_reason": result.reason,
                        "attempts": 1,
                    },
                    target=item.user_id,
                )
            if cancelled is not None:
                raise cancelled
        finally:
            if generation is not None:
                generation.closed = True
                if (
                    item.scope is not None
                    and self._generations.get(item.scope.session_id) is generation
                ):
                    self._generations.pop(item.scope.session_id, None)
            self._active_delivery = False

    # ------------------------------------------------------------- plumbing

    @staticmethod
    def _ids(event: NormalizedMessageEvent) -> dict[str, Any]:
        return {
            "transport_event_id": event.transport_event_id,
            "ingest_seq": event.ingest_seq,
            "self_id": event.self_id,
            "social_space_id": event.social_space_id,
            "group_id": event.group_id,
        }

    def _trace(
        self, event_type: ET, payload: dict[str, Any], *, reason: str = "", target: str = ""
    ) -> Any:
        """§64/§65: transport traces — never a world fact, never a revision."""
        return self.runtime.events.publish(
            event_type,
            source="onebot",
            target=target,
            payload={**payload, "reason": reason} if reason else dict(payload),
        )
