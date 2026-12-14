"""Persona and character identity models.

The persona is *data*, never code: identity, personality, speaking style and
behavior rules are edited through the WebUI and persisted as JSON. Default
values are deliberately empty — the operator fills them in; CatooBot does not
ship a canned character.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class CharacterIdentity(BaseModel):
    """Who the character is. Empty by default; the operator defines it."""

    name: str = ""
    nickname: str = ""
    age: str = ""
    birthday: str = ""
    gender: str = ""
    occupation: str = ""
    location: str = ""
    background: str = ""


#: V35-04 OI-02（D25）：提示词实际携带的身份字段，顺序与 ``_persona_blocks`` 一致。
#: 日志面只打印**字段名与来源**，绝不打印值——身份文本是私人内容。
IDENTITY_LOG_FIELDS: tuple[str, ...] = (
    "name",
    "nickname",
    "age",
    "birthday",
    "gender",
    "occupation",
    "location",
    "height",
    "background",
)

#: 身份文本的来源：这一次启动是否用 bible 重建了 persona。
IDENTITY_SOURCE_BIBLE = "bible"
IDENTITY_SOURCE_STORED = "stored_persona"


def identity_fields_present(persona: Any) -> list[str]:
    """哪些身份字段真的有内容（按提示词顺序返回字段名，不返回值）。"""
    identity = getattr(persona, "identity", None)
    return [
        field for field in IDENTITY_LOG_FIELDS if str(getattr(identity, field, "") or "").strip()
    ]


def identity_log_line(persona: Any, *, source: str, bible_version: str = "") -> str:
    """只含结构的一行：身份**来自哪里**（bible / 已存 persona）**带了哪些字段**。

    为什么需要它（OI-02）：M2 双面扫描在 ``identity_background`` 上是 ``410/0``——
    证据面反复在讨论身份文本，日志面一次都没出现过，于是“重建会不会把身份文本弄丢”
    这件事只有声明、没有观察。D25 原有的两行只在“重建发生且确实丢了字段”时才打，
    绝大多数启动没有可对照的日志面，等于没有。

    隐私：只写字段名、来源与 bible 版本，**不写任何值**。
    """
    fields = ",".join(identity_fields_present(persona)) or "-"
    return (
        f"[Persona] identity_background source={source or '-'} "
        f"fields={fields} bible={bible_version or '-'}"
    )


class Personality(BaseModel):
    traits: list[str] = Field(default_factory=list)
    likes: list[str] = Field(default_factory=list)
    dislikes: list[str] = Field(default_factory=list)
    habits: list[str] = Field(default_factory=list)
    interests: list[str] = Field(default_factory=list)


class SpeakingStyle(BaseModel):
    language: str = "zh-CN"
    tone: str = "casual"
    emoji: bool = True
    kaomoji: bool = False
    length_preference: str = "mixed"  # short | mixed | long
    notes: str = ""


class BehaviorRules(BaseModel):
    """Hard rules the character must follow (identity boundary etc.)."""

    rules: list[str] = Field(default_factory=list)


class Persona(BaseModel):
    """The full character definition, versioned and hot-reloadable."""

    name: str = "default"
    identity: CharacterIdentity = Field(default_factory=CharacterIdentity)
    personality: Personality = Field(default_factory=Personality)
    speaking_style: SpeakingStyle = Field(default_factory=SpeakingStyle)
    behavior_rules: BehaviorRules = Field(default_factory=BehaviorRules)
    system_prompt: str = ""  # free-form extra prompt on top of the structured parts
    #: V35-02: the same prompt split by Life's segment ids (``S4``…``S9``). Populated
    #: by ``sandbox.persona.build_persona_payload``; empty for hand-written personas.
    prompt_sections: dict[str, str] = Field(default_factory=dict)
    prompt_provenance: dict[str, str] = Field(default_factory=dict)
    #: V35-02 fix round: segment → the item ids **observed** in that segment when the
    #: persona was assembled (``sandbox.persona.observed_section_items``). The trace
    #: reads this instead of the declared range, so an absent segment reports nothing.
    prompt_section_items: dict[str, list[str]] = Field(default_factory=dict)
    #: V35-02 fix round: the mode ids whose style line really reached ``S7``. The
    #: trace takes ``modes_used`` from this, so a static mode catalogue and the
    #: runtime's active-mode set can no longer disagree about the same record.
    prompt_section_modes: list[str] = Field(default_factory=list)
    #: V35-02 fix round: mode id → its own style line, and mode id → its ``M<n>``
    #: atom id. ``S7`` carries only the *active* modes (Chief's ruling (b)), so the
    #: per-turn rebuild needs both the text and the item id of each mode.
    prompt_mode_styles: dict[str, str] = Field(default_factory=dict)
    prompt_mode_items: dict[str, str] = Field(default_factory=dict)
    examples_ids: list[str] = Field(default_factory=list)
    relationship_notes: list[str] = Field(default_factory=list)

    def is_configured(self) -> bool:
        """False while the operator has not defined anything yet."""
        return bool(
            self.identity.name
            or self.identity.background
            or self.personality.traits
            or self.system_prompt
        )

    def to_json(self) -> str:
        import json

        return json.dumps(self.model_dump(), ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> Persona:
        import json

        return cls.model_validate(json.loads(raw))

    @classmethod
    def from_config(cls, data: dict[str, Any] | None) -> Persona:
        """Build from the ``character:`` section of config.yaml."""
        if not data:
            return cls()
        normalized = dict(data)
        rules = normalized.get("behavior_rules")
        if isinstance(rules, list):
            # config.yaml carries rules as a plain list; the model wraps them
            normalized["behavior_rules"] = {"rules": rules}
        return cls.model_validate(normalized)
