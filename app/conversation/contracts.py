"""D2 compatibility interfaces shared by the existing QQ adapters."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.continuity.scope import ContinuityScope

_ACCOUNT_ID = re.compile(r"[1-9][0-9]{0,19}\Z")
_MESSAGE_ID = re.compile(r"-?[1-9][0-9]{0,19}\Z")


@dataclass(frozen=True)
class InboundEvent:
    """Admitted transport data. Authority and speaker originate in the adapter."""

    scope: ContinuityScope
    account: str
    message_id: str
    text: str = field(repr=False)
    timestamp: float = 0.0
    display_name: str = field(default="", repr=False)
    mentioned: bool = False
    reply_to_bot: bool = False
    quote_id: str = ""
    addressed_other: bool = False
    channel: str = "qq"

    def __post_init__(self) -> None:
        if (
            not self.scope.is_valid()
            or self.channel != "qq"
            or not _ACCOUNT_ID.fullmatch(self.account)
        ):
            raise ValueError("invalid inbound account or audience")
        if self.scope.user_id == self.account:
            raise ValueError("self message")

    @property
    def room(self) -> tuple[str, str, str]:
        return self.channel, self.account, self.scope.session_id

    @property
    def delivery_key(self) -> str | None:
        if self.message_id == "-1" or not _MESSAGE_ID.fullmatch(self.message_id):
            return None
        data = json.dumps((*self.room, self.message_id), separators=(",", ":"))
        return hashlib.sha256(data.encode()).hexdigest()

    @classmethod
    def from_qq(
        cls,
        scope: ContinuityScope,
        *,
        account: str,
        message_id: str,
        text: str,
        timestamp: float,
        display_name: str,
        mentioned: bool,
        reply_to_bot: bool,
        segments: list[dict[str, Any]],
    ) -> InboundEvent:
        quote_id = ""
        addressed_other = False
        for segment in segments:
            if not isinstance(segment, dict) or not isinstance(data := segment.get("data"), dict):
                continue
            if segment.get("type") == "reply":
                value = str(data.get("id", ""))
                if value != "-1" and _MESSAGE_ID.fullmatch(value):
                    quote_id = value
            if segment.get("type") == "at" and str(data.get("qq", "")) not in ("", account):
                addressed_other = True
        return cls(
            scope,
            account,
            message_id,
            text,
            timestamp,
            display_name,
            mentioned,
            reply_to_bot,
            quote_id,
            addressed_other,
        )


class ConversationEngine(Protocol):
    async def submit_event(
        self, event: InboundEvent, *, media_count: int = 0, metadata: dict[str, Any] | None = None
    ) -> bool: ...
