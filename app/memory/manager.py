"""MemoryManager: the write path (dedup / merge / conflict) + retrieval facade.

v0.5 upgrades:

* every memory carries a ``layer`` (semantic vs episodic) and a ``status``;
  conflicts mark the old row ``superseded`` instead of deleting it (v0.5 §11);
* retrieval goes through the hybrid retriever (semantic + keyword + metadata);
* quota enforcement archives the least valuable rows instead of growing
  without bound (v0.5 §72/§73);
* a relevance guard prevents vaguely-similar memories from reaching the prompt.
"""

from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from app.memory.embedding import EmbeddingService
from app.memory.keyword_index import KeywordIndex
from app.memory.model import SOURCES, Memory
from app.memory.model import scope_key as make_scope_key
from app.memory.outbox import Outbox
from app.memory.patterns import _FORBIDDEN_PATTERNS, _INJECTION_PATTERNS
from app.memory.repository import MemoryRepository
from app.memory.retrieval import HybridRetriever, ScoredMemory, bigrams
from app.memory.vector_store import SqliteVectorStore, VectorStore

if TYPE_CHECKING:
    from app.config.settings import MemoryConfig
    from app.database.database import Database


#: §15.5（C.3）：来源可信度次序——**数字越大越可信**。
#: 冲突裁决顺序是：先受众（不同永不合并）→ 再主体/谓词（缺任一并存，C.4）→ 再按"型"
#: （互斥看时间、可叠加看更新标记，C.4）→ **最后**才用这份来源次序。
#: ``confidence`` 因此降级为**同来源内**的微调，不再跨来源当主判据（那是 I-09 的一半）。
SOURCE_TRUST_RANK: dict[str, int] = {
    "explicit": 8,
    "conversation": 7,
    "vision": 6,
    "system": 5,
    "imported": 4,
    "sandbox": 3,
    "minecraft": 2,
    "inferred": 1,
}

#: 未登记来源按最低可信处理：它不许覆盖任何已知来源（fail-safe，不 fail-open 成覆盖）。
UNKNOWN_SOURCE_RANK = 0


def source_rank(source: str) -> int:
    """来源可信度（纯函数；未知来源 = 0，比 ``inferred`` 还低）。"""
    return SOURCE_TRUST_RANK.get(str(source or "").strip(), UNKNOWN_SOURCE_RANK)


#: §15 r2 的封闭谓词表 v1 —— **互斥族**：同主体同谓词只能有一个当前值。
#: 两个不同值不可能同时为真，所以时间新者优先（旧行留史）。
EXCLUSIVE_PREDICATES = frozenset(
    {
        "residence",
        "occupation",
        "name_pref",
        "relationship.stage",
        "location.current",
        "schedule.one_off",
    }
)

#: §15 r2 的**可叠加族**前缀：人可以有多个喜好/兴趣/习惯/物品/特质，所以默认并存。
#: 但"同对象 + 极性相反"是**改主意**（后者 supersede 前者）——这是本规格的关键区分。
ADDITIVE_PREDICATE_PREFIXES = ("preference.", "interest.", "habit.", "possession.", "trait.")

#: 对象归一时要丢掉的字符（空白与标点/量词标点）；**不做同义词合并**。
_OBJECT_NOISE = " \t\r\n，。、；：！？!?.,;:\"'“”‘’（）()【】[]《》<>~～·…—-"


def normalize_object(value: str) -> str:
    """§15 r2 的对象最小归一：去空白/小写/去标点，**不合并同义词**。

    "猫" 与 "小猫" 是两个 object，宁可并存——合并同义词要靠模型/词典，
    那会把"改主意"和"多一个喜好"又混在一起。
    """
    text = str(value or "").lower()
    return "".join(char for char in text if char not in _OBJECT_NOISE).strip()


def normalize_predicate(value: str) -> str:
    """谓词最小归一：小写、去空白，把模型常写的通配形态收敛到族级键。

    实测（§15.10 探针）模型会照抄提示里的 ``preference.*``、或只写族名 ``preference``。
    这些都不是"词表外的新谓词"，而是同一个可叠加族的另一种写法，所以归一成
    ``preference.any`` —— 具体对象仍然由 ``object`` 区分，不会因此把不同喜好合并。
    真正词表外的词（例如 ``mood``）保持原样，交给 ``predicate_kind`` 判成"不可比"。
    """
    name = str(value or "").strip().lower()
    if not name:
        return ""
    if name in _ADDITIVE_FAMILIES:
        return f"{name}.any"
    if name.endswith(".*"):
        return f"{name[:-2]}.any"
    return name


_ADDITIVE_FAMILIES = ("preference", "interest", "habit", "possession", "trait")


def predicate_kind(predicate: str) -> str | None:
    """``exclusive`` / ``additive`` / ``None``（词表外 = 未知，按"不可比"处理）。"""
    name = normalize_predicate(predicate)
    if not name:
        return None
    if name in EXCLUSIVE_PREDICATES:
        return "exclusive"
    if name.startswith(ADDITIVE_PREDICATE_PREFIXES):
        return "additive"
    return None


def _origin_of(memory: Memory) -> str:
    """一条记忆的**来源归属**标签（``first_party`` / 空串=普通来源）。

    合并与四键裁决都必须先看这一项：同文不同归属是两条事实，不是一条的两次表达。
    """
    provenance = getattr(memory, "provenance", None) or {}
    if not isinstance(provenance, dict):
        return ""
    return str(provenance.get("origin") or "")


_ID_RUN = re.compile(r"\d{5,}")


def _mask_ids(value: Any) -> str:
    """日志里的标识不落号码：连续 5 位以上数字一律打码（审计 G9088）。"""
    return _ID_RUN.sub("***", str(value or ""))


#: 词表内谓词形如 ``prefers_nickname``；其余形态一律不落原文。
_PREDICATE_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def _mask_predicate(value: Any) -> str:
    """日志里只记谓词的**类别**，永不记原始字符串。

    连"词表内的谓词"也不原样记录（审计 G9172）：``predicate_kind`` 支持
    ``preference.`` 这类前缀匹配，``preference.qa_7788_secret`` 会整段通过形状
    与词表检查。只记类别，动态后缀就没有任何出口。
    """
    text = str(value or "").strip()
    try:
        kind = predicate_kind(text)
    except Exception:  # noqa: BLE001 - 判定失败按未知处理
        kind = None
    return f"kind:{kind}" if kind else "<predicate>"


class MemoryManager:
    def __init__(
        self,
        config: MemoryConfig,
        database: Database,
        logger: logging.Logger | None = None,
        clock: Any = time.time,
        embeddings: EmbeddingService | None = None,
        vector_store: VectorStore | None = None,
        outbox: Outbox | None = None,
    ) -> None:
        self._config = config
        self._db = database
        self._log = logger or logging.getLogger("CatooBot.Memory")
        self._clock = clock
        #: C.3/§15.5：冲突裁决的可观测计数（只计数，不含正文）。
        #: 键形如 ``lowtrust_blocked`` / ``superseded_bysource``，日志与报告都读它。
        self.conflict_counts: dict[str, int] = {}
        #: 低可信不得覆盖高可信时，新行要带的 ``conflicts_with_id``（一次调用内有效）。
        self._pending_conflict_with: int | None = None
        #: §15 r2 裁决出的"这条取代了哪一条"（一次调用内有效）。
        self._pending_supersedes: int | None = None
        self.outbox = outbox  # optional: queue writes the database refused (Task 14)
        self.repository = MemoryRepository(database, logger=self._log, clock=clock)
        self.keyword_index = KeywordIndex(database, self._log)
        self.embeddings = embeddings
        self.vectors = vector_store or SqliteVectorStore(database, logger=self._log, clock=clock)
        self.retriever = HybridRetriever(
            config.retrieval,
            vector_store=self.vectors if embeddings is not None else None,
            embeddings=embeddings,
            logger=self._log,
            clock=clock,
        )

    # ---------------------------------------------------------------- write

    async def remember(
        self,
        scope: str,
        ref: str,
        content: str,
        *,
        category: str = "fact",
        importance: float = 0.5,
        confidence: float = 0.7,
        user_id: str | None = None,
        group_id: str | None = None,
        layer: str | None = None,
        summary: str = "",
        source: str = "conversation",
        temporal_scope: str = "long_term",
        event_at: int | None = None,
        # Phase 5C：域专用元数据（Minecraft 域用它带 server_id/kind/observed_at 等结构化事实）
        character_id: str = "",
        provenance: dict[str, Any] | None = None,
        dedupe_key: str = "",
        #: V35-04 C.4 §15 r2 的冲突四键；缺失即"没标注"，按规格不可比、并存。
        subject_key: str = "",
        predicate: str = "",
        object: str = "",
        polarity: str = "unknown",
    ) -> Memory | None:
        """Store one memory; a database failure queues it in the outbox.

        The intent (not the row) is queued, so replay re-runs the full write
        path — dedup, conflicts, quota, embedding included. A rejected memory
        (too short, forbidden pattern) is *not* queued: that is a decision, not
        a failure.
        """
        inputs: dict[str, Any] = {
            "scope": scope,
            "ref": ref,
            "content": content,
            "category": category,
            "importance": importance,
            "confidence": confidence,
            "user_id": user_id,
            "group_id": group_id,
            "layer": layer,
            "summary": summary,
            "source": source,
            "temporal_scope": temporal_scope,
            "event_at": event_at,
            "character_id": character_id,
            "provenance": provenance,
            "dedupe_key": dedupe_key,
            "subject_key": subject_key,
            "predicate": predicate,
            "object": object,
            "polarity": polarity,
        }
        try:
            return await self._remember_now(**inputs)
        except (ValidationError, ValueError) as exc:
            # 永久非法（枚举/字段/scope 不合法）不是“数据库暂时不可用”：把它塞进
            # outbox 只会让一条永远写不进去的请求留在重放队列里，将来枚举一放宽
            # 就真落盘。这里具名拒绝、不入队、不静默返回 None。
            self._log.error(
                "[Memory] rejected invalid memory write (%s: %s); not queued",
                type(exc).__name__,
                exc,
            )
            raise
        except Exception as exc:  # noqa: BLE001 - never lose a memory to a DB outage
            await self._defer_write("remember", inputs, exc)
            raise

    async def _defer_write(self, kind: str, payload: dict[str, Any], exc: Exception) -> None:
        if self.outbox is None:
            self._log.error(
                "[Memory.Outbox] write failed (%s: %s) and no outbox is configured — data lost",
                type(exc).__name__,
                exc,
            )
            return
        queued = await self.outbox.enqueue(kind, payload)
        self._log.warning(
            "[Memory.Outbox] write failed (%s: %s) — %s",
            type(exc).__name__,
            exc,
            "queued for replay" if queued else "could not be queued, data lost",
        )

    async def replay_outbox(self, *, limit: int = 200) -> dict[str, Any]:
        """Re-run queued writes (scheduled; safe to call any time)."""
        if self.outbox is None:
            return {"replayed": 0, "failed": 0, "remaining": 0, "dropped": 0}
        report = await self.outbox.replay(self._replay_entry, limit=limit)
        return report.to_dict()

    async def _replay_entry(self, entry: Any) -> None:
        if entry.kind != "remember":
            raise ValueError(f"unknown outbox entry kind: {entry.kind!r}")
        await self.remember(**entry.payload)

    async def outbox_stats(self) -> dict[str, Any]:
        if self.outbox is None:
            return {"enabled": False, "pending": 0}
        return {"enabled": True, **(await self.outbox.stats())}

    async def _remember_now(
        self,
        scope: str,
        ref: str,
        content: str,
        *,
        category: str = "fact",
        importance: float = 0.5,
        confidence: float = 0.7,
        user_id: str | None = None,
        group_id: str | None = None,
        layer: str | None = None,
        summary: str = "",
        source: str = "conversation",
        temporal_scope: str = "long_term",
        event_at: int | None = None,
        character_id: str = "",
        provenance: dict[str, Any] | None = None,
        dedupe_key: str = "",
        subject_key: str = "",
        predicate: str = "",
        object: str = "",
        polarity: str = "unknown",
    ) -> Memory | None:
        """Store one memory with dedup/merge/conflict logic. None = skipped."""
        content = content.strip()
        if len(content) < self._config.extraction.min_content_length:
            return None
        if _FORBIDDEN_PATTERNS.search(content):
            self._log.warning("[Memory.Semantic] Rejected sensitive judgement memory")
            return None

        layer = layer or self._infer_layer(category)
        if _INJECTION_PATTERNS.search(content):
            # Keep it, but only as a user wish — never as a rule (spec v0.5 §50).
            category = "instruction"
            confidence = min(confidence, 0.5)
            importance = min(importance, 0.4)

        if layer == "episodic" and event_at is None:
            event_at = int(self._clock())  # an episode happened "now" by default
        valid_from, valid_until = self._temporal_bounds(temporal_scope, event_at)

        key = make_scope_key(scope, ref)
        # 归属必须先于合并判断：同文不同来源（本机受保护 vs 普通 QQ）**不合并**，
        # 各存一条——否则普通来源的副本会把受保护行的归属改写/吞掉（审计 G9088）。
        origin_tag = str((provenance or {}).get("origin") or "")
        # 归属放进查询里取（不是取一行再过滤）：同文两行并存时，先取到另一来源
        # 会让"同来源已有行"被漏掉，于是第三次写入变成第三条（审计 G9xxx）。
        existing = await self.repository.find_same(key, content, origin=origin_tag)
        if existing is not None and _origin_of(existing) != origin_tag:
            existing = None
        if (
            existing is not None
            and scope == "group"
            and (existing.user_id or None) != (user_id or None)
        ):
            # Equal words are not proof that two group subjects are one person.
            return None
        if existing is not None:
            merged = existing.model_copy(
                update={
                    "confidence": min(0.99, existing.confidence + self._reinforce_step(source)),
                    "importance": max(existing.importance, importance),
                    "status": "active",
                }
            )
            await self.repository.update(merged)
            self.retriever.invalidate_cache()
            self._log.debug("[Memory.Semantic] reinforced #%d", existing.id)
            return merged

        stored: Memory | None = None
        self._pending_conflict_with = None
        self._pending_supersedes = None
        # §15 r2：先按四键裁决（受众 → 主体/谓词 → 型 → 来源次序）。
        # 键不全时它只计 ``unkeyed`` 并返回 None，交回下面的旧文本相似路径兜底
        # （见 ``_resolve_by_keys`` 的说明：这是过渡期的 legacy 通道，不是第二套真值）。
        keyed = await self._resolve_by_keys(
            scope_key=key,
            content=content,
            importance=importance,
            confidence=confidence,
            source=source,
            subject_key=subject_key,
            predicate=predicate,
            object_text=object,
            polarity=polarity,
            origin=origin_tag,
        )
        if keyed is not None:
            stored = keyed
        # 注意：**这里不再回落到旧的文本相似路径**。§15 r2 对"键不全"的规定是
        # 「不可比 → 并存」；而旧路径靠 bigram 重叠 + ``_looks_like_update`` 直接
        # supersede，正是 I-09 的另一半（措辞像就合并、措辞不像就并存）。
        # 保留它等于给 unkeyed 行留一条"看着像就删掉对的"的后门。
        # ``_resolve_similar`` 因此只服务显式调用方（当前无默认路径调用者）。

        if stored is None:
            stored = await self.repository.add(
                Memory(
                    scope_key=key,
                    user_id=user_id,
                    group_id=group_id,
                    character_id=character_id,
                    provenance=dict(provenance or {}),
                    dedupe_key=dedupe_key,
                    category=category,
                    content=content,
                    summary=summary.strip(),
                    importance=importance,
                    confidence=confidence,
                    layer=layer,
                    source=source,
                    valid_from=valid_from,
                    valid_until=valid_until,
                    event_at=event_at,
                    # C.3：低可信来源遇到高可信旧条目时，两条都留，新行标出与谁冲突。
                    conflicts_with_id=self._pending_conflict_with,
                    # C.4 §15 r2：四键落库；以及本批裁决出的"取代哪一条"。
                    supersedes_id=self._pending_supersedes,
                    subject_key=subject_key,
                    predicate=normalize_predicate(predicate),
                    object=normalize_object(object),
                    polarity=polarity,
                )
            )
            if self._pending_conflict_with is not None:
                await self.repository.add_relation(
                    stored.id, self._pending_conflict_with, "conflicts_with"
                )
            if self._pending_supersedes is not None:
                await self.repository.add_relation(
                    stored.id, self._pending_supersedes, "supersedes"
                )
            self._log.info(
                "[Memory.Semantic] stored #%d (%s/%s)",
                stored.id,
                _mask_ids(key),
                layer,
            )

        await self._ensure_embedding(stored)
        await self._enforce_quota(key)
        self.retriever.invalidate_cache()
        return stored

    async def _resolve_by_keys(
        self,
        *,
        scope_key: str,
        content: str,
        importance: float,
        confidence: float,
        source: str,
        subject_key: str,
        predicate: str,
        object_text: str,
        polarity: str,
        origin: str = "",
    ) -> Memory | None:
        """§15 r2 的四键裁决。返回 ``None`` = "这条应由调用方作为**新行**写入"。

        判定次序（与 §15.5 一致，不另起一套）：

        1. **受众**：由 ``scope_key`` 保证——不同受众的候选根本不在同一个查询里；
        2. **主体/谓词**：任一为空 → 不可比、并存（计 ``unkeyed``）；
           词表外的谓词 → 同样按不可比处理（计 ``predicate_unknown``，不猜、不兜底）；
        3. **型**：互斥族看时间（新者 supersede 旧者）；可叠加族看
           ``(object, polarity)``——同对象反极性 = 改主意（flip），不同对象 = 并存；
        4. **来源次序**：只在"要覆盖别人"这一步生效；低可信不得覆盖高可信
           （两条都留 + ``conflicts_with_id`` + 计 ``lowtrust_blocked``）。

        **过渡期说明**：老行的四键都是空串 → 永远走第 2 步的 unkeyed 分支，
        即"不可比、并存"，与规格一致；它随后会落到旧的文本相似路径（legacy 通道）。
        那条通道只在 unkeyed 时生效，不是第二套裁决真值，且 ``unkeyed`` 计数会暴露
        到底有多少条还在走它。
        """
        subject = str(subject_key or "").strip()
        pred = normalize_predicate(predicate)
        obj = normalize_object(object_text)
        pol = str(polarity or "").strip().lower()
        pol = pol if pol in ("positive", "negative") else "unknown"

        if not subject or not pred:
            self._bump_conflict("unkeyed")
            return None
        kind = predicate_kind(pred)
        if kind is None:
            self._bump_conflict("predicate_unknown")
            self._log.info(
                "[Memory.Conflict] key=%s|%s decision=kept_additive reason=predicate_unknown",
                _mask_ids(subject),
                _mask_predicate(pred),
            )
            return None
        rows = await self.repository.by_conflict_key(scope_key, subject, pred)
        # 四键裁决同样按归属隔离：普通来源的候选不得 supersede/flip 一条受保护的本机
        # 事实，反之亦然。跨归属一律视为"没有可比对象" → 作为新行并存。
        rows = [row for row in rows if _origin_of(row) == str(origin or "")]
        if not rows:
            return None
        if kind == "exclusive":
            return await self._resolve_exclusive(
                rows,
                content=content,
                importance=importance,
                confidence=confidence,
                source=source,
                subject=subject,
                pred=pred,
            )
        return await self._resolve_additive(
            rows,
            content=content,
            importance=importance,
            confidence=confidence,
            source=source,
            subject=subject,
            pred=pred,
            obj=obj,
            pol=pol,
        )

    async def _resolve_exclusive(
        self,
        rows: list[Memory],
        *,
        content: str,
        importance: float,
        confidence: float,
        source: str,
        subject: str,
        pred: str,
    ) -> Memory | None:
        """互斥族：同一主体同一谓词只能有一个当前值 → 时间新者优先。"""
        newest = rows[-1]
        if newest.content == content:
            merged = newest.model_copy(
                update={
                    "confidence": min(0.99, newest.confidence + self._reinforce_step(source)),
                    "importance": max(newest.importance, importance),
                }
            )
            await self.repository.update(merged)
            self._bump_conflict("kept_additive")
            return merged
        if source_rank(source) < source_rank(newest.source):
            self._pending_conflict_with = newest.id
            self._bump_conflict("lowtrust_blocked")
            self._log.info(
                "[Memory.Conflict] key=%s|%s decision=kept_both reason=lowtrust_blocked",
                _mask_ids(subject),
                _mask_predicate(pred),
            )
            return None
        for row in rows:
            await self.repository.set_status(row.id, "superseded")
        self._pending_supersedes = newest.id
        self._bump_conflict("superseded_exclusive")
        self._log.info(
            "[Memory.Conflict] key=%s|%s decision=supersede reason=exclusive_newer",
            _mask_ids(subject),
            _mask_predicate(pred),
        )
        return None

    async def _resolve_additive(
        self,
        rows: list[Memory],
        *,
        content: str,
        importance: float,
        confidence: float,
        source: str,
        subject: str,
        pred: str,
        obj: str,
        pol: str,
    ) -> Memory | None:
        """可叠加族：不同对象并存；同对象反极性 = 改主意（后者 supersede）。"""
        if not obj:
            self._bump_conflict("object_unknown")
            return None
        if pol == "unknown":
            self._bump_conflict("polarity_unknown")
            return None
        same_object = [row for row in rows if normalize_object(row.object) == obj]
        if not same_object:
            # 多一个喜好：这不是冲突，两条都留。
            self._bump_conflict("kept_additive")
            return None
        for row in same_object:
            if row.polarity == "unknown":
                # 旧行没标极性 → 不可比，不许因为"看起来相反"就删掉它。
                self._bump_conflict("polarity_unknown")
                return None
        flipped = [row for row in same_object if row.polarity != pol]
        if flipped:
            newest = same_object[-1]
            if source_rank(source) < source_rank(newest.source):
                self._pending_conflict_with = newest.id
                self._bump_conflict("lowtrust_blocked")
                self._log.info(
                    "[Memory.Conflict] key=%s|%s decision=kept_both reason=lowtrust_blocked",
                    _mask_ids(subject),
                    _mask_predicate(pred),
                )
                return None
            for row in same_object:
                await self.repository.set_status(row.id, "superseded")
            self._pending_supersedes = newest.id
            self._bump_conflict("flip")
            self._log.info(
                "[Memory.Conflict] key=%s|%s decision=supersede reason=polarity_flip",
                _mask_ids(subject),
                _mask_predicate(pred),
            )
            return None
        # 同对象同极性：同一件事重复说 → 强化，不新增行。
        newest = same_object[-1]
        merged = newest.model_copy(
            update={
                "confidence": min(0.99, newest.confidence + self._reinforce_step(source)),
                "importance": max(newest.importance, importance),
            }
        )
        await self.repository.update(merged)
        self._bump_conflict("kept_additive")
        return merged

    async def _resolve_similar(
        self,
        similar: Memory,
        *,
        content: str,
        category: str,
        importance: float,
        confidence: float,
        layer: str,
        summary: str,
        source: str,
    ) -> Memory | None:
        """Same-topic memory: supersede it when the new statement updates it.

        C.3/§15.5 的裁决次序（这里只负责最后一级——来源次序；受众由 key 保证，
        主体/谓词/型是 C.4）：

        1. 新来源**更可信** → 可以取代旧条目（supersede）；
        2. 新来源**更不可信** → **不许覆盖**：两条都留，新行带 ``conflicts_with_id``，
           计 ``lowtrust_blocked``。低可信的"更正"不能把用户亲口说的事抹掉；
        3. 同来源 → 沿用原逻辑（``_looks_like_update`` 判更新，否则 ``confidence`` 微调）。

        ``confidence`` 只在第 3 步里起作用，不再跨来源当主判据。
        """
        if similar.scope_key.startswith("character:"):
            # R-18b：这条路径靠文本相似 + 来源次序裁决，完全不看逐条受众证明。
            # 用它取代角色经历就等于用"措辞像"绕过受众收口，所以直接并存。
            return None
        old_rank = source_rank(similar.source)
        new_rank = source_rank(source)
        if new_rank < old_rank:
            self._pending_conflict_with = similar.id
            self._bump_conflict("lowtrust_blocked")
            self._log.info(
                "[Memory.Conflict] key=%s decision=kept_both reason=lowtrust_blocked"
                " old_source=%s new_source=%s old_id=%d",
                _mask_ids(similar.scope_key),
                similar.source or "-",
                source or "-",
                similar.id,
            )
            return None
        if (
            new_rank == old_rank
            and not self._looks_like_update(similar.content, content)
            and (similar.confidence > confidence)
        ):
            # Compatible statements ("喜欢 A" + "也喜欢 B") coexist for now.
            return None
        if new_rank > old_rank:
            self._bump_conflict("superseded_bysource")
            self._log.info(
                "[Memory.Conflict] key=%s decision=supersede reason=source_order"
                " old_source=%s new_source=%s",
                _mask_ids(similar.scope_key),
                similar.source or "-",
                source or "-",
            )

        await self.repository.set_status(similar.id, "superseded")
        new_memory = await self.repository.add(
            Memory(
                scope_key=similar.scope_key,
                user_id=similar.user_id,
                group_id=similar.group_id,
                category=category if category != "fact" else similar.category,
                content=content,
                summary=summary.strip(),
                importance=max(similar.importance, importance),
                confidence=min(0.99, confidence + 0.05),
                layer=layer,
                source=source,
                supersedes_id=similar.id,
            )
        )
        await self.repository.add_relation(new_memory.id, similar.id, "supersedes")
        self._log.info("[Memory.Semantic] superseded #%d -> #%d", similar.id, new_memory.id)
        return new_memory

    async def _find_similar(
        self,
        key: str,
        content: str,
        category: str,
        *,
        actor_user_id: str | None = None,
    ) -> Memory | None:
        candidates = await self.repository.candidates([key], limit=100)
        content_tokens = bigrams(content)
        if not content_tokens:
            return None
        best: tuple[float, Memory] | None = None
        for candidate in candidates:
            if key.startswith("group:") and (candidate.user_id or None) != (actor_user_id or None):
                continue  # semantic similarity cannot transfer a group actor identity
            if candidate.content == content or candidate.category != category:
                continue
            overlap = len(content_tokens & bigrams(candidate.content)) / max(
                1, min(len(content_tokens), len(bigrams(candidate.content)))
            )
            if overlap >= 0.6 and (best is None or overlap > best[0]):
                best = (overlap, candidate)
        return best[1] if best else None

    def _bump_conflict(self, name: str) -> None:
        """§15.5：冲突裁决计数（只计数，不记正文）。"""
        self.conflict_counts[name] = self.conflict_counts.get(name, 0) + 1

    @staticmethod
    def _looks_like_update(old: str, new: str) -> bool:
        """'现在/改成/不再/更喜欢' style statements replace the old fact."""
        markers = ("现在", "改成", "不再", "更喜欢", "其实是", "已经", "换了")
        return any(marker in new for marker in markers) and old != new

    @staticmethod
    def _infer_layer(category: str) -> str:
        return "episodic" if category == "event" else "semantic"

    @staticmethod
    def _reinforce_step(source: str) -> float:
        """Confidence only moves on real evidence (spec v0.5 §43)."""
        return 0.08 if source == "explicit" else 0.05

    def _temporal_bounds(
        self, temporal_scope: str, event_at: int | None
    ) -> tuple[int | None, int | None]:
        now = int(self._clock())
        if temporal_scope == "event":
            return event_at or now, None
        if temporal_scope == "short_term":
            return now, now + 14 * 86400
        return None, None

    # ------------------------------------------------------------ embedding

    async def _ensure_embedding(self, memory: Memory) -> None:
        if self.embeddings is None or not self.embeddings.available or not memory.id:
            return
        vector = await self.embeddings.embed_one(memory.display_text)
        if not vector:
            return
        model = str(self.embeddings.snapshot().get("model") or "unknown")
        await self.vectors.upsert(memory.id, vector, model)

    async def backfill_embeddings(self, limit: int = 50) -> int:
        """Embed memories that have no vector yet (rebuild path, spec v0.5 §57)."""
        if self.embeddings is None or not self.embeddings.available:
            return 0
        store = self.vectors
        missing = (
            await store.missing_memory_ids(limit=limit)
            if hasattr(store, "missing_memory_ids")
            else []
        )
        done = 0
        for memory_id in missing:
            memory = await self.repository.get(memory_id)
            if memory is None:
                continue
            await self._ensure_embedding(memory)
            done += 1
        if done:
            self._log.info("[Memory.Embedding] backfilled %d embedding(s)", done)
        return done

    # -------------------------------------------------------------- quotas

    async def _enforce_quota(self, scope_key: str) -> None:
        policy = self._config.policy
        if not policy.enabled:
            return
        limit = (
            policy.max_active_per_group
            if scope_key.startswith("group:")
            else policy.max_active_per_user
        )
        if limit <= 0:
            return
        active = await self.repository.count(scope_key, status="active")
        if active <= limit:
            return
        overflow = active - limit
        rows = await self.repository.candidates([scope_key], limit=overflow + 20)
        # Archive the least valuable: low importance, low usage, older first.
        rows.sort(key=lambda m: (m.importance, m.use_count, m.updated_at))
        for memory in rows[:overflow]:
            await self.repository.set_status(memory.id, "archived")
        self._log.info(
            "[Memory.Semantic] quota: archived %d memory(ies) in %s (limit=%d)",
            min(overflow, len(rows)),
            scope_key,
            limit,
        )

    # ----------------------------------------------------------------- read

    async def warm_indices(self) -> None:
        """Background index upkeep after a migration (never blocks chat).

        Both indices are derived data: the FTS keyword index needs legacy rows
        tokenized, the vector store needs legacy vectors packed into blobs.
        """
        await self.keyword_index.ensure_ready()
        ensure = getattr(self.vectors, "ensure_ready", None)
        if ensure is not None:
            await ensure()

    async def _candidates_for(self, query: str, scope_keys: list[str], limit: int) -> list[Memory]:
        """Candidate pool = importance-ranked rows + keyword-index matches.

        The repository's query is capped, so a perfect keyword match could sit
        below the cut; the FTS index searches the whole scope and its hits are
        fetched and merged in. Keyword *scoring* stays in the retriever, so the
        ranking formula and its tests are untouched.
        """
        candidates = await self.repository.candidates(scope_keys, limit=limit)
        if not query.strip() or not scope_keys:
            return candidates
        await self.keyword_index.ensure_ready()
        hits = await self.keyword_index.search(
            query,
            scope_keys=scope_keys,
            limit=max(20, self._config.retrieval.keyword_candidates * 2),
        )
        known = {memory.id for memory in candidates}
        missing = [memory_id for memory_id in hits if memory_id not in known]
        if missing:
            candidates.extend(await self.repository.by_ids(missing))
        return candidates

    async def retrieve_for_session(
        self,
        session_id: str,
        query: str,
        extra_scopes: list[str] | None = None,
        *,
        relationship_stage: str = "",
        topic_titles: list[str] | None = None,
        character_id: str = "",
        character_runtime: Any = None,
    ) -> list[Memory]:
        """Relevant memories for one chat turn (hybrid ranking + guard).

        R-17：``character_id`` 非空时，把 ``character:<id>`` 作为**基础 scope** 合并进来
        ——她做过什么属于"角色本人"，不是第三种受众；合并后逐条按归属过滤
        （见 :meth:`_character_scope_allows`）。
        """
        scope_keys = [session_id.replace("private:", "user:")]
        if extra_scopes:
            scope_keys.extend(extra_scopes)
        character_key = f"character:{character_id}" if character_id else ""
        if character_key:
            scope_keys.append(character_key)
        candidates = await self._candidates_for(
            query, scope_keys, limit=max(200, self._config.retrieval.keyword_candidates * 10)
        )
        requester = session_id.replace("private:", "user:").split(":", 1)[-1]
        is_group = session_id.startswith("group:")
        # 与 `retrieve_for_scope` 同一把尺子：本机记忆要过"当前唯一已验证主人"这一关，
        # 普通 QQ 记忆不受影响。两条召回路径共用，避免只堵一条。
        from app.memory.audience import (
            first_party_memory_allows,
            learning_binding_is_unique,
            owner_learning_binding,
        )

        # 读侧与写侧同一把尺子：库里这个号必须只认这一位、且双映射齐全。
        # 人为造出同号第二人物或写坏映射时，本机记忆当场不可读（fail-closed）。
        owner_binding = owner_learning_binding(character_runtime)
        if owner_binding and not await learning_binding_is_unique(self._db, owner_binding):
            owner_binding = {}
            self._bump_conflict("first_party_identity_duplicate")
        allowed: list[Memory] = []
        for memory in candidates:
            if not first_party_memory_allows(memory, binding=owner_binding):
                self._bump_conflict("first_party_owner_mismatch")
                continue
            if not memory.scope_key.startswith("character:"):
                allowed.append(memory)
                continue
            if memory.scope_key == character_key and await self._character_scope_allows(
                memory,
                person_id=requester,
                is_group=is_group,
                character_id=character_id,
                character_runtime=character_runtime,
            ):
                allowed.append(memory)
        candidates = allowed
        scored = await self.retriever.retrieve(
            query,
            candidates,
            relationship_stage=relationship_stage,
            topic_titles=topic_titles,
            # Audience proof is per-call; cached rankings may contain rows that
            # were filtered out for this actor or after a binding was revoked.
            use_cache=False,
        )
        if scored:
            await self.repository.mark_used([item.memory.id for item in scored])
        return [item.memory for item in scored]

    async def _character_scope_allows(
        self,
        memory: Memory,
        *,
        person_id: str,
        is_group: bool,
        character_id: str,
        character_runtime: Any = None,
    ) -> bool:
        """The single R17/R18 audience gate; missing proof/context denies."""
        from app.memory.audience import character_memory_allows

        allowed = await character_memory_allows(
            memory,
            runtime=character_runtime,
            database=self._db,
            character_id=character_id,
            qq_id=person_id,
            is_group=is_group,
        )
        if not allowed:
            self._bump_conflict("experience_audience_unresolved")
        return allowed

    async def retrieve_for_scope(
        self,
        scope: Any,
        query: str,
        *,
        read_only: bool = False,
        relationship_stage: str = "",
        topic_titles: list[str] | None = None,
        character_id: str = "",
        character_runtime: Any = None,
    ) -> list[Memory]:
        """One QQ audience policy; read-only peeks never build indices/embed/mark_used.

        R-17：``character_id`` 非空时把 ``character:<id>`` 并入候选，并按归属过滤。
        """
        from app.continuity.scope import ContinuityScope
        from app.memory.model import SOURCES

        if not isinstance(scope, ContinuityScope) or not scope.is_valid():
            return []
        key = f"user:{scope.user_id}" if scope.group_id is None else f"group:{scope.group_id}"
        character_key = f"character:{character_id}" if character_id else ""
        keys = [key] + ([character_key] if character_key else [])
        candidates = (
            await self.repository.candidates(keys, limit=200)
            if read_only
            else await self._candidates_for(query, keys, limit=200)
        )
        filtered: list[Memory] = []
        # 本机记忆的归属保护：只作用于带 `origin=first_party` 标记的行，普通 QQ
        # 记忆继续按原受众规则读取（`first_party_memory_allows` 对它们直接放行）。
        # 绑定每轮重算一次：换绑后旧号读不到自己的本机记忆，新号也不会继承。
        from app.memory.audience import (
            first_party_memory_allows,
            learning_binding_is_unique,
            owner_learning_binding,
        )

        owner_binding = owner_learning_binding(character_runtime)
        if owner_binding and not await learning_binding_is_unique(self._db, owner_binding):
            owner_binding = {}
            self._bump_conflict("first_party_identity_duplicate")
        for memory in candidates:
            if memory.scope_key not in keys:
                continue
            if memory.source not in SOURCES:
                continue
            if not first_party_memory_allows(memory, binding=owner_binding):
                self._bump_conflict("first_party_owner_mismatch")
                continue
            if memory.scope_key == character_key:
                if not await self._character_scope_allows(
                    memory,
                    person_id=str(scope.user_id),
                    is_group=scope.group_id is not None,
                    character_id=character_id,
                    character_runtime=character_runtime,
                ):
                    continue
                filtered.append(memory)
                continue
            if (not memory.user_id or str(memory.user_id) == scope.user_id) and (
                scope.group_id is None
                or not memory.group_id
                or str(memory.group_id) == scope.group_id
            ):
                filtered.append(memory)
        candidates = filtered
        scored = await self.retriever.retrieve(
            query,
            candidates,
            relationship_stage=relationship_stage,
            topic_titles=topic_titles,
            use_cache=False,
            allow_semantic=not read_only,
        )
        if scored and not read_only:
            await self.repository.mark_used([item.memory.id for item in scored])
        return [item.memory for item in scored]

    async def retrieve_scored(
        self,
        query: str,
        *,
        scope_keys: list[str],
        relationship_stage: str = "",
        topic_titles: list[str] | None = None,
    ) -> list[ScoredMemory]:
        candidates = await self._candidates_for(query, scope_keys, limit=200)
        return await self.retriever.retrieve(
            query,
            candidates,
            relationship_stage=relationship_stage,
            topic_titles=topic_titles,
            use_cache=False,
        )

    async def retrieve_with_trace(
        self,
        query: str,
        *,
        scope_keys: list[str],
        relationship_stage: str = "",
        topic_titles: list[str] | None = None,
    ) -> tuple[list[ScoredMemory], Any]:
        """Debugger entry point: full component scores (spec v0.5 §88)."""
        candidates = await self._candidates_for(query, scope_keys, limit=200)
        return await self.retriever.retrieve_with_trace(
            query,
            candidates,
            relationship_stage=relationship_stage,
            topic_titles=topic_titles,
        )

    # ------------------------------------------------------------ admin api

    async def list_memories(self, **filters: Any) -> list[Memory]:
        return await self.repository.search(**filters)

    async def timeline(self, scope_key: str = "", limit: int = 200) -> list[Memory]:
        return await self.repository.timeline(scope_key, limit)

    async def edit_memory(
        self,
        memory_id: int,
        content: str,
        category: str,
        importance: float,
        *,
        status: str | None = None,
        summary: str | None = None,
    ) -> bool:
        memory = await self.repository.get(memory_id)
        if memory is None:
            return False
        changes: dict[str, Any] = {
            "content": content,
            "category": category,
            "importance": importance,
        }
        if status:
            changes["status"] = status
        if summary is not None:
            changes["summary"] = summary
        updated = memory.model_copy(update=changes)
        await self.repository.update(updated)
        await self._ensure_embedding(updated)
        self.retriever.invalidate_cache()
        return True

    async def set_status(self, memory_id: int, status: str) -> bool:
        ok = await self.repository.set_status(memory_id, status)
        if ok:
            self.retriever.invalidate_cache()
        return ok

    async def force_supersede(
        self,
        memory_id: int,
        *,
        content: str,
        category: str = "",
        importance: float | None = None,
        confidence: float = 0.95,
        summary: str = "",
        source: str = "explicit",
    ) -> Memory | None:
        """Authoritative correction: the old fact is retired, the new one is truth.

        Used by the WebUI memory-correction tool. The replacement is written as
        a *plain fact about the user* — deliberately without any "corrected"
        marker — so retrieval (and therefore the character) treats it as
        something that was always true. The superseded row stays in the
        timeline for auditing and is never retrieved again.
        """
        previous = await self.repository.get(memory_id)
        if previous is None:
            return None
        clean = " ".join(str(content).split())
        if not clean:
            raise ValueError("修正后的记忆内容不能为空")
        # R-18b ①：修正行必须继承原行的受众授权与归属，否则"改了反而消失"——
        # 新的正文不再等于原经历确定性生成的内容，`audience_v1` 那份按正文校验的
        # 证明对它必然失效。所以这里**不搬** audience_v1，而是记下谱系
        # （`audience_inherited_from` + supersedes 链），由受众收口去验原行是否
        # 真的持有该受众的证明；任何跨角色/跨 scope 的链都会被拒。
        provenance = dict(previous.provenance or {})
        if (
            provenance.get("audience_v1") is not None
            or provenance.get("audience_inherited_from") is not None
        ):
            # 一次次修正会串成链：每一跳都指回**紧邻的上一行**，最终由受众收口
            # 走到真正持证的原行；中间任何一跳指错都会整条被拒。
            provenance.pop("audience_v1", None)
            provenance["audience_inherited_from"] = previous.id
            provenance["actors"] = [
                str(actor) for actor in (provenance.get("actors") or []) if str(actor)
            ]
        replacement = await self.repository.add(
            Memory(
                scope_key=previous.scope_key,
                user_id=previous.user_id,
                group_id=previous.group_id,
                character_id=previous.character_id,
                provenance=provenance,
                category=category or previous.category,
                content=clean,
                summary=" ".join(str(summary).split()),
                importance=(
                    previous.importance if importance is None else max(0.0, min(1.0, importance))
                ),
                confidence=max(0.0, min(0.99, confidence)),
                layer=previous.layer,
                source=source if source in SOURCES else "explicit",
                supersedes_id=previous.id,
                # 主体/谓词是"这条说的是谁、哪一类事"，修正不换人也不换类；
                # object/polarity 属于新陈述本身，不猜：留空 / unknown（并存）。
                subject_key=previous.subject_key,
                predicate=previous.predicate,
            )
        )
        await self.repository.set_status(previous.id, "superseded")
        await self.repository.add_relation(replacement.id, previous.id, "supersedes")
        await self._ensure_embedding(replacement)
        self.retriever.invalidate_cache()
        self._log.info(
            "[Memory] corrected #%d -> #%d (%s)", previous.id, replacement.id, clean[:40]
        )
        return replacement

    async def forget(self, memory_id: int, *, reason: str = "") -> bool:
        """Retire a memory from retrieval without deleting its history."""
        memory = await self.repository.get(memory_id)
        if memory is None:
            return False
        ok = await self.repository.set_status(memory_id, "archived")
        if ok:
            self.retriever.invalidate_cache()
            self._log.info("[Memory] archived #%d (%s)", memory_id, reason or "manual")
        return ok

    async def delete_memory(self, memory_id: int) -> bool:
        ok = await self.repository.delete(memory_id)
        if ok:
            await self.vectors.delete(memory_id)
            self.retriever.invalidate_cache()
        return ok

    async def count(self, scope_key: str = "") -> int:
        return await self.repository.count(scope_key)
