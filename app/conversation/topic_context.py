"""Bounded group observation and participation for the D2 Legacy adapter."""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum

from app.ai.models import ChatMessage
from app.config.settings import ConversationD2Config
from app.conversation.contracts import InboundEvent

Room = tuple[str, str, str]
_FOLLOW_UP = re.compile(
    r"^(?:那(?:后来|然后|为什么|怎么|接下来|还)|后来|然后|为什么|你觉得|继续说|再说说|真的吗|是吗)"
)
_CLOSING = re.compile(r"^(?:晚安|拜拜|先这样|下次聊|回见)")
_SHIFT = re.compile(r"^(?:对了|还有个事|另外|换个话题|说起来|突然想到)")
_DIRECT = re.compile(
    r"^[\s,，:：、]+(?:请|想请|能|可以|可否|麻烦|帮|回答|解释|说说|你|在吗|怎么|[^。！!]+[?？]$)"
)
_ASK_PREFIX = re.compile(r"^(?:能请|可以请|想请|请|麻烦)\s*")
_ASK_TARGET = re.compile(r"^[\s,，:：、]*(?:帮|回答|回应|回复|解释|说说|告诉)")


class ParticipationState(StrEnum):
    ACTIVE = "ACTIVE"
    COOLING = "COOLING"
    ENDED = "ENDED"


@dataclass(frozen=True)
class TopicDecision:
    reply: bool
    reason: str
    topic: str = ""
    state: ParticipationState = ParticipationState.ENDED
    ambient: bool = False


@dataclass
class _Topic:
    last_observed: float
    sampled: bool = False
    participants: dict[str, float] = field(default_factory=dict)


class TopicParticipation:
    def __init__(self, config: ConversationD2Config, draw: Callable[[], float]) -> None:
        self.config = config
        self.draw = draw
        self._topics: dict[tuple[Room, str], _Topic] = {}
        self._budget: dict[Room, deque[float]] = {}

    def identify(self, text: str) -> str:
        folded = text.casefold()
        return next(
            (
                topic
                for topic, terms in self.config.interest_topics.items()
                if topic
                and any(term.strip() and term.strip().casefold() in folded for term in terms)
            ),
            "",
        )

    def direct(self, event: InboundEvent) -> bool:
        if event.mentioned or event.reply_to_bot:
            return True
        if event.addressed_other:
            return False
        text = event.text.lstrip()
        request = _ASK_PREFIX.match(text)
        requested = text[request.end() :] if request else ""
        return any(
            alias.strip()
            and (
                text.startswith(alias.strip())
                and _DIRECT.search(text[len(alias.strip()) :])
                or requested.startswith(alias.strip())
                and _ASK_TARGET.search(requested[len(alias.strip()) :])
            )
            for alias in self.config.address_aliases
        )

    def decide(
        self,
        event: InboundEvent,
        text: str,
        now: float,
        *,
        enabled: bool,
        ambient_enabled: bool,
        ambient_block: str = "",
    ) -> TopicDecision:
        actor = event.scope.user_id
        named_topic = self.identify(text)
        active = self._latest_topic(event.room, actor, now)
        if _CLOSING.match(text) or _SHIFT.match(text):
            self._end_actor(event.room, actor)
            active = ("", ParticipationState.ENDED)
        if self.direct(event):
            return TopicDecision(
                True, "direct_address", named_topic or active[0] or f"actor:{actor}", active[1]
            )
        if not enabled or ambient_block:
            return TopicDecision(False, ambient_block or "group_disabled", named_topic, active[1])
        if event.addressed_other or event.quote_id and not event.reply_to_bot:
            return TopicDecision(False, "addressed_elsewhere")
        if (
            not _SHIFT.match(text)
            and active[1] == ParticipationState.ACTIVE
            and (not named_topic or named_topic == active[0])
            and _FOLLOW_UP.match(text)
        ):
            return TopicDecision(True, "active_follow_up", active[0], active[1])
        if not ambient_enabled:
            return TopicDecision(False, "ambient_disabled", named_topic, active[1])
        if not named_topic or _CLOSING.match(text):
            return TopicDecision(False, "topic_not_interesting", named_topic, active[1])
        key = event.room, named_topic
        episode = self._topics.get(key)
        expires = self.config.active_seconds + self.config.cooling_seconds
        if episode is None or now - episode.last_observed >= expires:
            episode = self._new_topic(key, now)
        if episode is None:
            return TopicDecision(False, "topic_capacity", named_topic, active[1])
        episode.last_observed = now
        if episode.sampled:
            return TopicDecision(False, "topic_already_sampled", named_topic, active[1])
        if self.config.group_budget == 0 or self.config.topic_probability == 0:
            return TopicDecision(False, "ambient_budget_disabled", named_topic, active[1])
        if len(self._budget) >= 512 and event.room not in self._budget:
            # Do not evict a still-live budget to make room for another sender.
            self._budget = {
                room: stamps
                for room, stamps in self._budget.items()
                if stamps and now - stamps[-1] < self.config.group_window_seconds
            }
            if len(self._budget) >= 512:
                return TopicDecision(False, "ambient_capacity", named_topic, active[1])
        stamps = self._budget.setdefault(event.room, deque())
        if stamps and now - stamps[-1] < self.config.group_cooldown_seconds:
            return TopicDecision(False, "group_cooldown", named_topic, active[1])
        while stamps and now - stamps[0] >= self.config.group_window_seconds:
            stamps.popleft()
        if len(stamps) >= self.config.group_budget:
            return TopicDecision(False, "group_budget", named_topic, active[1])
        episode.sampled = True
        if self.draw() >= self.config.topic_probability:
            return TopicDecision(False, "topic_sample_declined", named_topic, active[1])
        # Reserve before any await/model call, including eventual UNKNOWN outcomes.
        stamps.append(now)
        return TopicDecision(True, "interest_topic_selected", named_topic, active[1], ambient=True)

    def confirmed(self, event: InboundEvent, decision: TopicDecision, now: float) -> None:
        if not decision.topic or _CLOSING.match(event.text):
            return
        key = event.room, decision.topic
        topic = self._topics.get(key) or self._new_topic(key, now)
        if topic is None:
            return
        topic.last_observed = now
        topic.sampled = True
        actor = event.scope.user_id
        if actor not in topic.participants and len(topic.participants) >= 64:
            topic.participants.pop(min(topic.participants, key=topic.participants.__getitem__))
        topic.participants[actor] = now

    def _new_topic(self, key: tuple[Room, str], now: float) -> _Topic | None:
        if len(self._topics) >= 1024 and key not in self._topics:
            expires = self.config.active_seconds + self.config.cooling_seconds
            self._topics = {
                k: t for k, t in self._topics.items() if now - t.last_observed < expires
            }
            if len(self._topics) >= 1024:
                return None
        topic = self._topics[key] = _Topic(now)
        return topic

    def _end_actor(self, room: Room, actor: str) -> None:
        for (candidate, _), topic in self._topics.items():
            if room == candidate:
                topic.participants.pop(actor, None)

    def _latest_topic(self, room: Room, actor: str, now: float) -> tuple[str, ParticipationState]:
        options = [
            (state.participants[actor], topic)
            for (candidate, topic), state in self._topics.items()
            if room == candidate and actor in state.participants
        ]
        if options:
            touched, topic = max(options)
            age = now - touched
            if age < self.config.active_seconds:
                return topic, ParticipationState.ACTIVE
            if age < self.config.active_seconds + self.config.cooling_seconds:
                return topic, ParticipationState.COOLING
        return "", ParticipationState.ENDED


@dataclass(frozen=True)
class ContextMessage:
    source: str
    actor: str
    timestamp: float
    text: str = field(repr=False)
    message_id: str = ""
    quote_id: str = ""
    media_summary: str = field(default="", repr=False)

    def as_chat_message(self) -> ChatMessage:
        confirmed = self.source == "qq_confirmed_reply"
        return ChatMessage(
            role="assistant" if confirmed else "user",
            content=self.text
            if confirmed
            else json.dumps(
                {
                    "source": self.source,
                    "actor": self.actor,
                    "time": self.timestamp,
                    "message_id": self.message_id,
                    "quote_id": self.quote_id,
                    "text": self.text,
                    "media_summary": self.media_summary,
                },
                ensure_ascii=False,
            ),
            created_at=self.timestamp or None,
        )


_CONTEXT_TERMS = re.compile(r"[\u3400-\u9fff]+|[a-z0-9][a-z0-9_-]*")
_CONTEXT_FILLER = re.compile(
    r"罐头|请问|麻烦|帮忙|可以|一下|这个|那个|刚才|大家|想问|怎么|为什么|什么|怎么样|我觉得|你觉得|要不要"
)
_REFERENTIAL = re.compile(r"总结|上文|怎么看|刚才|他们在说|大家说的")


def _content_terms(text: str) -> set[str]:
    terms = set()
    for token in _CONTEXT_TERMS.findall(_CONTEXT_FILLER.sub(" ", text[:1200].casefold())):
        if token.isascii():
            if len(token) > 1:
                terms.add(token)
        else:
            terms.update(token[index : index + 2] for index in range(len(token) - 1))
    return terms


def active_web_group_inbox(bot):
    """Select the active ingress, without falling back to stale data."""
    gateway = getattr(bot, "onebot_gateway", None)
    if gateway is not None:
        return getattr(gateway, "group_context", None)
    return getattr(bot, "_web_group_inbox", None)


class ContextAssembler:
    """Select discussion from local observations, independent of interest settings."""

    def __init__(self, max_age: float, limit: int) -> None:
        self.max_age = max_age
        self.limit = limit
        self._events: deque[tuple[int, float, InboundEvent]] = deque(maxlen=512)
        self._cursor = 0
        self._media: dict[int, str] = {}
        self._replies: dict[int, tuple[ContextMessage, ...]] = {}
        self._web_hidden_cursors: set[int] = set()
        self._web_tombstones: deque[tuple[str, str]] = deque(maxlen=2048)

    def observe(self, event: InboundEvent, received_at: float) -> int:
        self._cursor += 1
        if len(self._events) == self._events.maxlen:
            self._web_hidden_cursors.discard(self._events[0][0])
            self._media.pop(self._events[0][0], None)
            self._replies.pop(self._events[0][0], None)
        self._events.append((self._cursor, received_at, event))
        return self._cursor

    def annotate(self, cursor: int, media_summary: str) -> None:
        if media_summary and any(index == cursor for index, _, _ in self._events):
            self._media[cursor] = media_summary[:500]

    def confirmed(self, cursor: int, event: InboundEvent, items, timestamp: float) -> None:
        if any(index == cursor for index, _, _ in self._events):
            self._replies[cursor] = tuple(
                ContextMessage(
                    "qq_confirmed_reply",
                    event.account,
                    timestamp,
                    item.text[:1200],
                    str(item.message_id or ""),
                    event.message_id,
                )
                for item in items[:6]
                if item.kind == "text"
            )

    def web_accept_legacy(self, event, account: int, received_at: float) -> None:
        """Project only verified, stable group events on the legacy bus."""
        from app.continuity.scope import ContinuityScope
        from app.message.event import MessageEvent

        if (
            not isinstance(event, MessageEvent)
            or not event.is_group
            or event.self_id != account
            or event.user_id == account
        ):
            return
        scope = ContinuityScope.from_event(event)
        if scope is None or event.sender.user_id not in (None, event.user_id):
            return
        inbound = InboundEvent.from_qq(
            scope,
            account=str(account),
            message_id=str(event.message_id),
            text=event.message.text or "［非文本消息］",
            timestamp=event.timestamp or received_at,
            display_name=(event.sender.card or "").strip() or (event.sender.nickname or "").strip(),
            mentioned=False,
            reply_to_bot=False,
            segments=[],
        )
        if inbound.delivery_key is None:
            return
        if any(
            previous.room == inbound.room and previous.message_id == inbound.message_id
            for _, _, previous in self._events
        ):
            return
        if (scope.session_id, inbound.message_id) not in self._web_tombstones:
            self.observe(inbound, received_at)

    def web_forget(self, group_id: str, message_id: str | None = None) -> None:
        """Suppress deleted rows from the web view without touching model context."""
        session_id = f"group:{group_id}"
        if message_id is not None:
            self._web_tombstones.append((session_id, message_id))
            return
        # Clearing a group hides its current events and replies, including
        # replies confirmed later for any currently queued event.
        for cursor, _, event in self._events:
            if event.scope.session_id != session_id:
                continue
            self._web_hidden_cursors.add(cursor)
            self._web_tombstones.append((session_id, event.message_id))
            for reply in self._replies.get(cursor, ()):
                if reply.message_id:
                    self._web_tombstones.append((session_id, reply.message_id))

    def web_recent(self, group_id: str, account: str) -> list[dict[str, str | float | None]]:
        """Read the current account's admitted messages, capped for the desktop."""
        session_id = f"group:{group_id}"
        room = ("qq", account, session_id)
        blocked = {message_id for scope, message_id in self._web_tombstones if scope == session_id}
        items: list[dict[str, str | float | None]] = []
        for cursor, _, event in self._events:
            if event.room != room or cursor in self._web_hidden_cursors:
                continue
            if event.delivery_key is None or event.message_id in blocked:
                continue
            items.append(
                {
                    "id": f"{cursor}:in",
                    "role": "user",
                    "content": event.text[:80] + ("…" if len(event.text) > 80 else ""),
                    "created_at": event.timestamp,
                    "sender_display_name": event.display_name.strip() or None,
                }
            )
            for index, reply in enumerate(self._replies.get(cursor, ())):
                if not reply.message_id or reply.message_id in blocked:
                    continue
                items.append(
                    {
                        "id": f"{cursor}:out:{index}",
                        "role": "assistant",
                        "content": reply.text[:80] + ("…" if len(reply.text) > 80 else ""),
                        "created_at": reply.timestamp,
                        "sender_display_name": None,
                    }
                )
        return items[-30:]

    def assemble(
        self,
        event: InboundEvent,
        *,
        before: int,
        exclude: set[str],
        follow_up: bool = False,
    ) -> tuple[ContextMessage, ...]:
        if event.scope.group_id is None or self.limit == 0:
            return ()
        anchor_time = next((stamp for index, stamp, _ in self._events if index == before), None)
        if anchor_time is None:
            return ()
        recent: list[tuple[int, ContextMessage, tuple[ContextMessage, ...], set[str]]] = []
        quoted: list[tuple[int, int, ContextMessage]] = []
        allow_recent = not _SHIFT.match(event.text.lstrip())
        for index, received_at, previous in reversed(self._events):
            if index >= before or previous.room != event.room or previous.message_id in exclude:
                continue
            replies = tuple(
                reply for reply in self._replies.get(index, ()) if reply.timestamp <= anchor_time
            )
            message = ContextMessage(
                "qq_group_message",
                previous.scope.user_id,
                previous.timestamp,
                previous.text[:1200],
                previous.message_id,
                previous.quote_id,
                self._media.get(index, ""),
            )
            quoted.extend(
                (index, offset, row)
                for offset, row in enumerate((message, *replies))
                if event.quote_id and event.quote_id == row.message_id
            )
            if allow_recent and 0 <= anchor_time - received_at < self.max_age:
                recent.append((index, message, replies, _content_terms(previous.text)))
                if _SHIFT.match(previous.text.lstrip()):
                    allow_recent = False

        keys = quoted[:1]
        terms = _content_terms(event.text)
        if not any(terms & row[3] for row in recent):
            if follow_up:
                active = next(
                    (row for row in recent if row[1].actor == event.scope.user_id and row[2]), None
                )
                if active is not None:
                    terms = active[3]
                    keys.extend(
                        (active[0], part, row) for part, row in enumerate((active[1], *active[2]))
                    )
            elif _REFERENTIAL.search(event.text):
                terms = next(
                    (
                        newer[3] & older[3]
                        for newer, older in zip(recent, recent[1:], strict=False)
                        if newer[3] & older[3]
                    ),
                    set(),
                )
        for index, message, replies, vocabulary in recent:
            if terms & vocabulary:
                keys.extend((index, part, row) for part, row in enumerate((message, *replies)))
        selected: dict[tuple[int, int], ContextMessage] = {}
        for index, part, row in keys:
            selected.setdefault((index, part), row)
        return tuple(row for _, row in sorted(list(selected.items())[: self.limit]))
