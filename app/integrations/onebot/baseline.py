"""Opt-in passive text baseline policy. No I/O, sender or authorization grants."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_ID = re.compile(r"[1-9][0-9]*", re.ASCII)


def canonical_id(value: Any) -> str:
    """Protocol integers or canonical ASCII decimal strings; never bool/float."""
    if type(value) is int:
        value = str(value)
    if type(value) is not str or _ID.fullmatch(value) is None:
        raise ValueError("text baseline requires canonical positive decimal identity")
    return value


def plain_text(value: Any) -> bool:
    # Conservatively reject CQ even when bracket-escaped or embedded in text.
    return type(value) is str and bool(value.strip()) and "cq:" not in value.lower()


def text_segments(segments: Any) -> bool:
    if type(segments) is not list or not segments:
        return False
    texts = []
    for segment in segments:
        if not isinstance(segment, dict) or set(segment) != {"type", "data"}:
            return False
        data = segment.get("data")
        if segment.get("type") != "text" or not isinstance(data, dict) or set(data) != {"text"}:
            return False
        text = data["text"]
        if type(text) is not str or "cq:" in text.lower():
            return False
        texts.append(text)
    return plain_text("".join(texts))


@dataclass(frozen=True)
class TextBaselinePolicy:
    audience_user_id: str
    self_id: str
    #: One optional group where that same audience may speak. ``""`` refuses all
    #: group traffic; the group-participation engine stays disabled either way.
    audience_group_id: str = ""

    def __post_init__(self) -> None:
        canonical_id(self.audience_user_id)
        canonical_id(self.self_id)
        if self.audience_user_id == self.self_id:
            raise ValueError("text baseline audience must differ from bot identity")
        if self.audience_group_id:
            canonical_id(self.audience_group_id)
            if self.audience_group_id == self.self_id:
                raise ValueError("text baseline audience group must differ from bot identity")

    def _group_scope(self, message_type: Any, group_id: Any) -> bool:
        """True only for the profile's private chat or its one optional group."""
        if message_type == "private":
            return group_id in (None, 0, "")
        if message_type == "group":
            if not self.audience_group_id:
                return False
            try:
                return canonical_id(group_id) == self.audience_group_id
            except ValueError:
                return False
        return False

    def admits(self, event: Any) -> bool:
        """A typed OneBot event is admitted only with verifiable raw provenance."""
        if getattr(event, "post_type", None) != "message":
            return False
        message_type = getattr(event, "message_type", None)
        if not self._group_scope(message_type, getattr(event, "group_id", None)):
            return False
        message = getattr(event, "message", None)
        if message is None or not hasattr(message, "to_onebot"):
            return False
        if not text_segments(message.to_onebot()):
            return False
        raw_text = getattr(event, "raw_message", "")
        if type(raw_text) is not str or "cq:" in raw_text.lower():
            return False
        # A typed protocol event always carries its raw payload; without it the
        # sender cannot be verified, so it is refused rather than trusted.
        raw = getattr(event, "raw_event", None)
        if not isinstance(raw, dict) or not raw:
            return False
        try:
            if (
                raw.get("post_type") != "message"
                or raw.get("message_type") != message_type
                or not self._group_scope(message_type, raw.get("group_id"))
                or canonical_id(raw.get("user_id")) != self.audience_user_id
                or canonical_id(raw.get("self_id")) != self.self_id
                # typed and raw must describe the same sender/bot
                or canonical_id(raw.get("user_id")) != canonical_id(getattr(event, "user_id", None))
                or canonical_id(raw.get("self_id")) != canonical_id(getattr(event, "self_id", None))
            ):
                return False
        except ValueError:
            return False
        original = raw.get("message")
        return plain_text(original) if type(original) is str else text_segments(original)

    def admits_normalized(self, event: Any) -> bool:
        """The same rule for the gateway's *normalized* event.

        ``ServerTransport`` already filters before handing anything to the
        gateway, but the gateway entry point is callable on its own (tests,
        future routes); this second, independent check keeps a direct call from
        reaching the lane, the model or the world.
        """
        if getattr(event, "post_type", "message") != "message" or not self._group_scope(
            getattr(event, "message_type", ""), getattr(event, "group_id", "")
        ):
            return False
        try:
            if (
                canonical_id(getattr(event, "user_id", None)) != self.audience_user_id
                or canonical_id(getattr(event, "self_id", None)) != self.self_id
            ):
                return False
        except ValueError:
            return False
        if not text_segments(getattr(event, "segments", None)):
            return False
        return plain_text(getattr(event, "plain_text", None))

    def check_outbound(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            raise PermissionError("text baseline outbound denied")
        try:
            private_ok = (
                payload.get("message_type") == "private"
                and payload.get("group_id") in (None, "")
                and canonical_id(payload.get("user_id")) == self.audience_user_id
                and text_segments(payload.get("message"))
            )
            group_ok = (
                payload.get("message_type") == "group"
                and bool(self.audience_group_id)
                and canonical_id(payload.get("group_id")) == self.audience_group_id
                and text_segments(payload.get("message"))
            )
            permitted = bool(private_ok or group_ok)
        except ValueError:
            permitted = False
        if not permitted:
            raise PermissionError("text baseline outbound denied")


def validate_text_baseline_config(config: Any) -> TextBaselinePolicy | None:
    """Validate parsed configuration, also called at construction/start boundaries.

    Never silently turn unsafe features off: the operator must select a separate
    explicit profile. Missing required fields fail closed, including test stubs.
    """
    onebot = config.onebot
    profile = getattr(onebot, "text_baseline", None)
    if profile is None or profile.enabled is False:
        return None
    if profile.enabled is not True:
        raise ValueError("text baseline enabled must be a boolean")
    if (
        onebot.enabled is not True
        or onebot.gateway_enabled is not True
        or config.sandbox.enabled is not True
    ):
        raise ValueError("text baseline requires a single enabled Gateway and sandbox")
    ids = onebot.self_ids
    if type(ids) is not list or len(ids) != 1:
        raise ValueError("text baseline requires exactly one bot identity")
    audience_group_id = getattr(profile, "audience_group_id", "") or ""
    policy = TextBaselinePolicy(
        canonical_id(profile.audience_user_id),
        canonical_id(ids[0]),
        canonical_id(audience_group_id) if audience_group_id else "",
    )
    disabled = (
        "media.enabled",
        "media.background_vision_enabled",
        "media.auto_collect",
        "media.expression_enabled",
        "media.indexer_enabled",
        "tools.enabled",
        "agent.enabled",
        "behavior.initiative.enabled",
        "behavior.initiative.core_friend.enabled",
        "behavior.group.participation_enabled",
        "runtime.enabled",
        "minecraft.enabled",
        "agent_plans.enabled",
        "skills.enabled",
        "world.activity.enabled",
        "world.initiative.enabled",
        "world.proposals.enabled",
        "expression.enabled",
        "logging.watchdog_enabled",
        "logging.watch_config_enabled",
        "web.enabled",
        "memory.consolidation.enabled",
        "memory.extraction.enabled",
        "memory.semantic.enabled",
    )
    for path in disabled:
        value = config
        for name in path.split("."):
            value = getattr(value, name, None)
        if value is not False:
            raise ValueError("text baseline requires disabled " + path)
    return policy
