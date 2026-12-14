"""Long-term memory data model (v0.5: layers, status, temporal validity).

``layer`` separates *episodic* ("something happened") from *semantic*
("stable facts distilled from many interactions"); ``status`` keeps history
instead of deleting it — a superseded memory stays readable in the WebUI.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field, field_validator

# Business categories (kept from v0.3/v0.4, extended with episode/semantic hints)
CATEGORIES = (
    "fact",
    "preference",
    "profile",
    "project",
    "interest",
    "habit",
    "event",
    "relationship",
    "instruction",
)

LAYERS = ("semantic", "episodic")

STATUSES = (
    "active",
    "archived",
    "superseded",
    "expired",
    "deleted",
    # Phase 5C：Minecraft 世界是动态的 —— 事实会"过时 / 被现实推翻"，
    # 但历史记录绝不删除（`invalidated` = 当前世界已经和它矛盾）。
    "stale",
    "invalidated",
)

SOURCES = (
    "explicit",
    "conversation",
    "inferred",
    "imported",
    "system",
    "vision",
    "sandbox",
    # Phase 5C：Minecraft 域的语义记忆（身份桥 / 世界观察 / 任务经验）
    "minecraft",
)

TEMPORAL_SCOPES = ("long_term", "short_term", "event")

SCOPES = ("user", "group", "character", "global", "desktop")

# Relation names used in ``memory_relations`` (spec v0.5 §8 — not a full graph).
RELATION_TYPES = ("related_to", "supersedes", "caused_by", "conflicts_with", "compressed_from")

#: §15 r2 的极性封闭集合。缺省 ``unknown`` = "没标注" = 不可比、并存；
#: 不许引入第四种值，也不许拿它当"中性偏好"来合并。
POLARITIES = ("positive", "negative", "unknown")


def scope_key(scope: str, ref: str) -> str:
    """``user:123`` / ``group:456`` — the isolation boundary for memories."""
    if scope not in SCOPES:
        raise ValueError(f"Invalid memory scope: {scope!r}")
    return f"{scope}:{ref}"


class Memory(BaseModel):
    id: int = 0
    scope_key: str
    user_id: str | None = None
    group_id: str | None = None
    category: str = "fact"
    content: str
    importance: float = Field(default=0.5, ge=0.0, le=1.0)
    confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    use_count: int = 0
    created_at: int = 0
    updated_at: int = 0
    last_used_at: int | None = None

    # v0.5 additions
    layer: str = "semantic"
    summary: str = ""
    source: str = "conversation"
    status: str = "active"
    supersedes_id: int | None = None
    conflicts_with_id: int | None = None
    valid_from: int | None = None
    valid_until: int | None = None
    event_at: int | None = None

    # Phase 4 (sandbox experience → memory): ownership + provenance + dedupe.
    #: isolation boundary — memories belong to exactly one character
    character_id: str = ""
    #: where this memory came from (candidate/experience/event ids) — §10
    provenance: dict[str, Any] = Field(default_factory=dict)
    #: deterministic identity for de-duplication (§15)
    dedupe_key: str = ""

    # V35-04 C.4 §15 r2：冲突四键。**空串 / "unknown" 表示"没标注"**，
    # 没标注的记忆按规格是"不可比 → 并存"，绝不允许被猜成某个值。
    #: 这条讲的是谁/什么（``user:<id>`` / ``group:<id>`` / ``character`` / ``world`` / ""）
    subject_key: str = ""
    #: 这条讲的是哪一类属性（§15 的封闭词表 v1；空串 = 不可比）
    predicate: str = ""
    #: 属性指向的对象，最小归一（去空白/小写/去量词标点），不做同义词合并
    object: str = ""
    #: 正反极性；缺省 ``unknown``（缺省时按规格"并存"，不许猜）
    polarity: str = "unknown"

    @field_validator("category")
    @classmethod
    def _valid_category(cls, value: str) -> str:
        if value not in CATEGORIES:
            raise ValueError(f"Invalid memory category: {value!r} (expected one of {CATEGORIES})")
        return value

    @field_validator("provenance", mode="before")
    @classmethod
    def _decode_provenance(cls, value: Any) -> dict[str, Any]:
        """Rows carry the provenance as JSON text; the model exposes a dict."""
        if isinstance(value, str):
            try:
                decoded = json.loads(value) if value.strip() else {}
            except ValueError:
                return {}
            return decoded if isinstance(decoded, dict) else {}
        if value is None:
            return {}
        return dict(value)

    @field_validator("layer")
    @classmethod
    def _valid_layer(cls, value: str) -> str:
        if value not in LAYERS:
            raise ValueError(f"Invalid memory layer: {value!r} (expected one of {LAYERS})")
        return value

    @field_validator("polarity")
    @classmethod
    def _valid_polarity(cls, value: str) -> str:
        """§15 r2：``positive`` / ``negative`` / ``unknown``，其余一律落到 unknown。

        不抛错的原因：抽取是模型驱动的，它偶尔会给出奇怪的值；宁可这条降级成
        "没标注 → 不可比 → 并存"，也不能让一次抽取把整轮记忆写入炸掉。
        """
        text = str(value or "").strip().lower()
        return text if text in POLARITIES else "unknown"

    @field_validator("status")
    @classmethod
    def _valid_status(cls, value: str) -> str:
        if value not in STATUSES:
            raise ValueError(f"Invalid memory status: {value!r} (expected one of {STATUSES})")
        return value

    @field_validator("source")
    @classmethod
    def _valid_source(cls, value: str) -> str:
        if value not in SOURCES:
            raise ValueError(f"Invalid memory source: {value!r} (expected one of {SOURCES})")
        return value

    @property
    def display_text(self) -> str:
        """What goes into the prompt: the short summary when we have one."""
        return self.summary.strip() or self.content

    @property
    def is_active(self) -> bool:
        return self.status == "active"

    def to_json(self) -> str:
        return json.dumps(self.model_dump(), ensure_ascii=False)
