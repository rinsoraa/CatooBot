"""Conversation turn data models (v1.2).

Everything here is structured state with a reason code — never hidden chain
of thought (spec v1.2 §113). A turn is the unit of conversation: one user burst,
one classification, one decision, at most one response generation.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class TurnClassification(str, Enum):  # noqa: UP042 - pydantic serializes .value via str
    """What kind of exchange this turn is (spec v1.2 §14)."""

    single = "single"  # one ordinary message
    multi_message = "multi_message"  # one user burst merged into one turn
    continuation = "continuation"  # user kept talking (follow-up folding)
    follow_up = "follow_up"  # short追问 of the previous exchange
    correction = "correction"  # "不是，我说的是另一个" — stale the old reply
    interruption = "interruption"  # "等等" — abort what is being generated
    topic_shift = "topic_shift"  # "对了还有个事"
    closing = "closing"  # "晚安" / "先这样"


class TurnStatus(str, Enum):  # noqa: UP042
    open = "open"  # buffering messages
    pending = "pending"  # queued, waiting for the session worker
    generating = "generating"  # a response generation is in flight
    delivered = "delivered"
    partial = "partial"
    unknown = "unknown"
    silent = "silent"  # decision said don't respond (reason kept)
    stale = "stale"  # superseded before/while sending
    cancelled = "cancelled"
    error = "error"


@dataclass(frozen=True)
class ConfirmedDelivery:
    """One physical send acknowledged by the sender, never a generated plan."""

    kind: str
    text: str = ""
    message_id: int | None = None
    attachment: Any = None
    step_index: int = 0


@dataclass(frozen=True)
class DeliveryResult:
    status: str = "not_sent"
    items: tuple[ConfirmedDelivery, ...] = ()
    reason: str = ""
    uncertain: bool = False

    @property
    def confirmed_texts(self) -> tuple[str, ...]:
        groups: list[str] = []
        previous_step = None
        for item in self.items:
            if item.kind != "text" or not item.text:
                continue
            if groups and item.step_index == previous_step:
                groups[-1] += item.text  # physical hard-split parts were contiguous
            else:
                groups.append(item.text)
            previous_step = item.step_index
        return tuple(groups)

    @property
    def confirmed_text(self) -> str:
        return "\n".join(self.confirmed_texts)

    @property
    def confirmed_attachments(self) -> tuple[Any, ...]:
        return tuple(item.attachment for item in self.items if item.kind == "attachment")

    @property
    def message_ids(self) -> tuple[int, ...]:
        return tuple(item.message_id for item in self.items if item.message_id is not None)

    @property
    def any_confirmed(self) -> bool:
        return bool(self.items)

    @property
    def complete(self) -> bool:
        return self.status == "delivered"

    def as_summary(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "uncertain": self.uncertain,
            "confirmed_texts": list(self.confirmed_texts),
            "confirmed_attachments": len(self.confirmed_attachments),
            "message_ids": list(self.message_ids),
        }

    @classmethod
    def from_legacy(cls, texts: list[str]) -> DeliveryResult:
        """Compatibility for injected callbacks whose contract is actually-sent text."""
        items = tuple(
            ConfirmedDelivery("text", str(text), step_index=i)
            for i, text in enumerate(texts)
            if str(text)
        )
        return cls("delivered" if items else "not_sent", items, "legacy_sender_report")


class DeliveryCancelled(asyncio.CancelledError):
    """Cancellation propagated together with any already acknowledged prefix."""

    def __init__(self, result: DeliveryResult) -> None:
        super().__init__("Delivery cancelled")
        self.result = result


class TurnMessage(BaseModel):
    """One raw QQ message inside a turn."""

    message_id: str = ""
    user_id: str
    nickname: str = ""
    text: str = ""
    mentioned: bool = False
    reply_to_bot: bool = False
    media_count: int = 0
    created_at: float = Field(default_factory=time.time)


class ConversationTurn(BaseModel):
    """One conversational exchange unit (spec v1.2 §20/§21)."""

    turn_id: str
    generation_id: int = 0
    session_id: str  # private:<uid> / group:<gid>
    user_id: str
    nickname: str = ""
    group_id: str | None = None
    messages: list[TurnMessage] = Field(default_factory=list)
    started_at: float = Field(default_factory=time.time)
    ended_at: float | None = None
    classification: TurnClassification = TurnClassification.single
    topic: str = ""
    status: TurnStatus = TurnStatus.open
    silence_reason: str = ""  # structured reason when status=silent
    media_count: int = 0
    # In-memory extras from the plugin (media items, deferred images, hard
    # block, context trace). Never persisted with the turn.
    meta: dict[str, Any] = Field(default_factory=dict)

    @property
    def text(self) -> str:
        """The user's side of the turn: burst messages folded with line breaks."""
        return "\n".join(m.text for m in self.messages if m.text)

    @property
    def mentioned(self) -> bool:
        return any(m.mentioned for m in self.messages)

    @property
    def reply_to_bot(self) -> bool:
        return any(m.reply_to_bot for m in self.messages)

    def ended(self, clock: Any = time.time) -> None:
        self.ended_at = float(clock())


class ConversationDecision(BaseModel):
    """Structured answer to "should I respond, and how?" (spec v1.2 §60).

    Produced by rules + state + social context (v1.2 §61) — never a dice roll.
    """

    respond: bool = True
    intent: str = "chat"  # chat / follow_up / correction / closing / ...
    engagement: float = Field(default=0.5, ge=0.0, le=1.0)
    response_style: str = "casual"  # casual / brief / engaged
    message_shape: str = "auto"  # auto / short / single / text_and_sticker
    should_ask: bool = False  # may attach one natural follow-up question
    should_continue: bool = False  # topic has momentum worth carrying
    expression_opportunity: bool = False
    silence_reason: str = ""  # v1.2 §81 structured reasons when respond=False
    reasons: list[str] = Field(default_factory=list)


class ResponseStep(BaseModel):
    """One step of an outgoing sequence (spec v1.2 §72/§73): text / sticker / pause."""

    type: str  # text | sticker | pause
    text: str = ""
    attachment: Any = None  # StickerAsset | NativeFace when type=sticker
    duration: float = 0.0  # pause seconds
