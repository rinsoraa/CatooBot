"""Request-bound continuity visibility. This is not a conversation store.

Only trusted application code may label state public or grant explicit scopes.
Missing provenance is UNKNOWN, never an implicit public permission.
"""

from __future__ import annotations

import math
import re
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field

_ID = re.compile(r"[1-9][0-9]{0,19}\Z")
_SCOPE = re.compile(r"(?:private|group):[1-9][0-9]{0,19}\Z")


class ContinuityVisibility(str, Enum):  # noqa: UP042
    PUBLIC_CHARACTER_STATE = "PUBLIC_CHARACTER_STATE"
    PRIVATE_CONVERSATION = "PRIVATE_CONVERSATION"
    GROUP_CONVERSATION = "GROUP_CONVERSATION"
    AUTHORIZED_SHARED_MEMORY = "AUTHORIZED_SHARED_MEMORY"
    UNKNOWN_LEGACY_STATE = "UNKNOWN_LEGACY_STATE"


class ContinuityScope(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    session_id: str
    user_id: str
    group_id: str | None = None

    @classmethod
    def resolve(
        cls,
        session_id: object,
        user_id: object,
        *,
        group_id: object = None,
        is_group: bool = False,
    ) -> ContinuityScope | None:
        if not isinstance(is_group, bool):
            return None
        if isinstance(user_id, bool) or not isinstance(user_id, (int, str)):
            return None
        user = str(user_id)
        if not _ID.fullmatch(user) or not isinstance(session_id, str):
            return None
        if is_group:
            if isinstance(group_id, bool) or not isinstance(group_id, (int, str)):
                return None
            group = str(group_id)
            if not _ID.fullmatch(group) or session_id != f"group:{group}":
                return None
            return cls(session_id=session_id, user_id=user, group_id=group)
        if group_id is not None or session_id != f"private:{user}":
            return None
        return cls(session_id=session_id, user_id=user)

    @property
    def storage_key(self) -> str:
        # Reserved provenance version: never interpret old plausible keys as grants.
        return f"continuity:v1:{self.session_id}"

    @property
    def profile_key(self) -> str:
        return (
            f"{self.storage_key}:user:{self.user_id}"
            if self.group_id is not None
            else self.storage_key
        )

    @classmethod
    def from_event(
        cls, event: object, *, message_type: str | None = None
    ) -> ContinuityScope | None:
        """Validate transport IDs before typed-event coercion can erase conflicts."""

        def resolve(data: object, *, kind: str | None, typed: bool) -> ContinuityScope | None:
            get = data.get if isinstance(data, dict) else lambda k, d=None: getattr(data, k, d)
            actual_kind = get("message_type", kind)
            if actual_kind not in ("private", "group") or (kind and actual_kind != kind):
                return None
            user, group = get("user_id"), get("group_id")
            if typed and group == "":
                group = None  # normalized-event empty optional group, not raw transport
            session = f"group:{group}" if actual_kind == "group" else f"private:{user}"
            return cls.resolve(session, user, group_id=group, is_group=actual_kind == "group")

        current = resolve(event, kind=message_type, typed=not isinstance(event, dict))
        raw = getattr(event, "raw_event", None) or getattr(event, "raw", None)
        if isinstance(raw, dict) and ("user_id" in raw or "group_id" in raw):
            kind = message_type or getattr(event, "message_type", None)
            if resolve(raw, kind=kind, typed=False) != current:
                return None
        return current

    def is_valid(self) -> bool:
        return self == self.resolve(
            self.session_id,
            self.user_id,
            group_id=self.group_id,
            is_group=self.group_id is not None,
        )


class ContinuityContextEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    field: str
    value: str
    visibility: ContinuityVisibility = ContinuityVisibility.UNKNOWN_LEGACY_STATE
    scopes: tuple[str, ...] = ()
    source: str = ""
    updated_at: float = 0.0
    expires_at: float = 0.0
    #: R-24：这条状态是从哪条消息派生来的（``turn_id`` / ``message_ids``）。
    #: 删除消息时按它精确清理；历史条目没有这一格，改用"按字段切片精确等值"兜底。
    provenance: dict[str, str] = Field(default_factory=dict)

    def visible_to(self, scope: ContinuityScope, now: float) -> bool:
        if (
            not scope.is_valid()
            or not self.source
            or not math.isfinite(self.expires_at)
            or self.expires_at <= now
        ):
            return False
        if self.visibility == ContinuityVisibility.PUBLIC_CHARACTER_STATE:
            return not self.scopes
        if not self.scopes or any(not _SCOPE.fullmatch(key) for key in self.scopes):
            return False
        if self.visibility == ContinuityVisibility.PRIVATE_CONVERSATION:
            return (
                len(self.scopes) == 1
                and self.scopes[0].startswith("private:")
                and scope.session_id in self.scopes
            )
        if self.visibility == ContinuityVisibility.GROUP_CONVERSATION:
            return (
                len(self.scopes) == 1
                and self.scopes[0].startswith("group:")
                and scope.session_id in self.scopes
            )
        if self.visibility == ContinuityVisibility.AUTHORIZED_SHARED_MEMORY:
            return scope.session_id in self.scopes
        return False


class ContinuityContextView(BaseModel):
    """Immutable, detached snapshot bound to one request, not the global state."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    scope: ContinuityScope
    current_interest: str = ""
    current_focus: str = ""
    unfinished_thought: str = ""
    recent_emotion: str = ""
    last_response_context: str = ""
    next_natural_direction: str = ""
    recent_events: tuple[str, ...] = ()
    open_loops: tuple[str, ...] = ()
    shared_experiences: tuple[str, ...] = ()
    profile_json: str = ""

    def matches(self, scope: ContinuityScope | None) -> bool:
        return isinstance(scope, ContinuityScope) and scope.is_valid() and self.scope == scope

    def prompt_fields(self) -> dict:
        # A new dict every time: concurrent requests never share a mutable view.
        return self.model_dump(exclude={"scope", "profile_json", "shared_experiences"})
