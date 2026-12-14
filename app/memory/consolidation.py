"""Memory consolidation: background upkeep that keeps memory useful.

Runs on its own schedule — never per message (spec v0.5 §35) — and never blocks
chat. Everything it does is reversible bookkeeping:

* duplicates  → keep the strongest row, archive the rest (spec v0.5 §30/§31)
* conflicts   → not touched here; they are resolved at write time (v0.5 §33)
* retention   → old *episodic* memories are archived, not deleted (v0.5 §74)
* compression → a cluster of related episodes becomes one semantic memory,
                the episodes are archived and linked (v0.5 §37/§38). The summary is
                rule-based by default; with ``memory.consolidation.
                compression_use_llm`` the model writes it as structured JSON
                (entities kept in the sentence, time/causality as fields) and
                any trouble falls back to the rules with a WARNING
* quota       → over-quota scopes shed their least valuable rows (v0.5 §72)

Health checks (spec v0.5 §75) report counts; failures are logged and swallowed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.ai.errors import AIError
from app.ai.models import AIRequest, ChatMessage
from app.memory.model import Memory
from app.memory.retrieval import bigrams
from app.memory.vector_store import cosine_similarity

if TYPE_CHECKING:
    from app.config.settings import MemoryConfig
    from app.memory.manager import MemoryManager

_SCHEDULE_INTERVALS = {"hourly": 3600.0, "daily": 86400.0, "manual": 0.0}

#: one model call per cluster — bounded so a slow provider cannot stall upkeep
_LLM_TIMEOUT = 30.0

_FENCE = re.compile(r"```(?:json)?\s*(?P<body>.*?)```", re.DOTALL)

COMPRESSION_PROMPT = """你在把角色的一段记忆压缩成一条长期记忆。只输出 JSON，不要解释：
{{"summary": "一句话", "time": "时间线索或空", "causality": "因果或空"}}

要求：
- summary 用第三人称，把"发生过什么"说清楚，关键人物/物品/地点都要出现在这句话里；
- 原文有时间线索（先后、某天）就填进 time；有因果就说清"因为…所以…"放进 causality；
- 不要添加原文没有的信息，不要写成清单。

记忆（按时间先后，共 {count} 条）：
{episodes}

只输出 JSON。"""


@dataclass
class ConsolidationReport:
    scanned: int = 0
    duplicates_merged: int = 0
    archived: int = 0
    compressed_clusters: int = 0
    compressed_sources: int = 0
    llm_compressions: int = 0
    conflicts: int = 0
    quota_archived: int = 0
    errors: int = 0
    duration_ms: float = 0.0
    scopes: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"merged={self.duplicates_merged} compressed={self.compressed_clusters}"
            f"({self.compressed_sources} sources, {self.llm_compressions} by model)"
            f" archived={self.archived}"
            f" conflicts={self.conflicts} quota={self.quota_archived}"
            f" scanned={self.scanned}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "duplicates_merged": self.duplicates_merged,
            "archived": self.archived,
            "compressed_clusters": self.compressed_clusters,
            "compressed_sources": self.compressed_sources,
            "llm_compressions": self.llm_compressions,
            "conflicts": self.conflicts,
            "quota_archived": self.quota_archived,
            "errors": self.errors,
            "duration_ms": round(self.duration_ms, 1),
            "scopes": self.scopes,
            "summary": self.summary(),
        }


def parse_compression(content: str) -> dict[str, Any] | None:
    """Tolerant JSON object from the model reply; ``None`` = no usable summary."""
    text = (content or "").strip()
    candidates = [match.group("body").strip() for match in _FENCE.finditer(text)]
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            payload = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and str(payload.get("summary", "")).strip():
            return payload
    return None


def compose_summary(payload: dict[str, Any]) -> str:
    """``summary`` plus time/causality when the model gave them and they add news."""
    summary = str(payload.get("summary", "") or "").strip()
    if not summary:
        return ""
    extra = []
    for key in ("time", "causality"):
        value = str(payload.get(key, "") or "").strip()
        if value and value not in summary:
            extra.append(value)
    if not extra:
        return summary
    return f"{summary}（{'；'.join(extra)}）"


class MemoryConsolidator:
    def __init__(
        self,
        config: MemoryConfig,
        manager: MemoryManager,
        logger: logging.Logger | None = None,
        clock: Any = time.time,
        engine: Any = None,
    ) -> None:
        self._config = config
        self._manager = manager
        self._log = logger or logging.getLogger("CatooBot.Memory.Consolidation")
        self._clock = clock
        self._engine = engine  # optional: LLM compression (config-gated)
        self.last_report: ConsolidationReport | None = None

    # ------------------------------------------------------------------ api

    async def run(self, scope_key: str = "", *, aggressive: bool = False) -> ConsolidationReport:
        """One consolidation pass. Never raises (spec v0.5 §75)."""
        started = self._clock()
        report = ConsolidationReport()
        try:
            scopes = [scope_key] if scope_key else await self._manager.repository.all_scopes()
            report.scopes = scopes
            for scope in scopes:
                try:
                    await self._consolidate_scope(scope, report, aggressive=aggressive)
                except Exception:  # noqa: BLE001 - one scope must not stop the run
                    report.errors += 1
                    self._log.exception("[Memory.Consolidation] scope %s failed", scope)
        except Exception:  # noqa: BLE001
            report.errors += 1
            self._log.exception("[Memory.Consolidation] run failed")
        report.duration_ms = (self._clock() - started) * 1000
        self.last_report = report
        self._log.info("[Memory.Consolidation] %s (%.0fms)", report.summary(), report.duration_ms)
        return report

    # --------------------------------------------------------- per scope

    async def _consolidate_scope(
        self, scope_key: str, report: ConsolidationReport, *, aggressive: bool
    ) -> None:
        if scope_key.startswith("character:"):
            # R-18b：角色 scope 的受众证明是**逐条**的（独自经历 / 与某人的私聊）。
            # 去重与压缩会新建一条没有证明的摘要，或把"和 A 一起"并进"独自"，
            # 所以这里整段不碰：角色经历由沙盒记忆库自己的 dedupe/supersede 管。
            self._log.info(
                "[Memory.Consolidation] skip character scope %s (per-row audience proof)",
                scope_key,
            )
            return
        cfg = self._config.consolidation
        limit = cfg.max_scan if aggressive else cfg.max_scan
        active = await self._manager.repository.candidates([scope_key], limit=limit)
        # 本机受保护记忆（origin=first_party）不进整合：合并/压缩会新建不继承归属的
        # 摘要并归档原行，那条摘要就成了"可被普通受众召回"的副本（审计 G9145）。
        from app.memory.audience import FIRST_PARTY_ORIGIN

        def _protected(memory) -> bool:
            provenance = getattr(memory, "provenance", None) or {}
            return (
                isinstance(provenance, dict)
                and str(provenance.get("origin") or "") == FIRST_PARTY_ORIGIN
            )

        active = [m for m in active if not _protected(m)]
        report.scanned += len(active)
        if not active:
            return

        vectors = await self._load_vectors([m.id for m in active])
        kept = await self._merge_duplicates(active, vectors, report)
        kept = await self._apply_retention(kept, report)
        await self._compress_clusters(kept, vectors, report, scope_key)

    async def _load_vectors(self, memory_ids: list[int]) -> dict[int, list[float]]:
        store = self._manager.vectors
        vectors: dict[int, list[float]] = {}
        for memory_id in memory_ids:
            record = await store.get(memory_id)
            if record is not None and record.vector:
                vectors[memory_id] = record.vector
        return vectors

    async def _merge_duplicates(
        self,
        memories: list[Memory],
        vectors: dict[int, list[float]],
        report: ConsolidationReport,
    ) -> list[Memory]:
        """Collapse near-identical rows, keeping the strongest (spec v0.5 §30/§31)."""
        threshold = self._config.consolidation.duplicate_threshold
        ordered = sorted(memories, key=lambda m: (m.confidence, m.importance), reverse=True)
        superseded: set[int] = set()
        for index, primary in enumerate(ordered):
            if primary.id in superseded:
                continue
            for other in ordered[index + 1 :]:
                if other.id in superseded:
                    continue
                score = self._pair_similarity(primary, other, vectors)
                if score < threshold:
                    continue
                # Same information twice: archive the weaker row, keep history.
                await self._manager.repository.set_status(other.id, "archived")
                await self._manager.repository.add_relation(primary.id, other.id, "related_to")
                superseded.add(other.id)
                report.duplicates_merged += 1
                report.archived += 1
        return [memory for memory in ordered if memory.id not in superseded]

    @staticmethod
    def _pair_similarity(left: Memory, right: Memory, vectors: dict[int, list[float]]) -> float:
        left_vector, right_vector = vectors.get(left.id), vectors.get(right.id)
        if left_vector and right_vector:
            return cosine_similarity(left_vector, right_vector)
        tokens_left, tokens_right = bigrams(left.content), bigrams(right.content)
        if not tokens_left or not tokens_right:
            return 0.0
        return len(tokens_left & tokens_right) / max(1, min(len(tokens_left), len(tokens_right)))

    async def _apply_retention(
        self, memories: list[Memory], report: ConsolidationReport
    ) -> list[Memory]:
        """Archive episodic memories past the retention window (spec v0.5 §74)."""
        days = self._config.retention.episodic_days
        cutoff = int(self._clock()) - days * 86400
        surviving: list[Memory] = []
        for memory in memories:
            stamp = memory.event_at or memory.created_at
            if (
                memory.layer == "episodic"
                and stamp
                and stamp < cutoff
                and memory.status == "active"
            ):
                await self._manager.repository.set_status(memory.id, "archived")
                report.archived += 1
                continue
            is_expired = (
                memory.valid_until is not None
                and memory.valid_until < int(self._clock())
                and memory.status == "active"
            )
            if is_expired:
                await self._manager.repository.set_status(memory.id, "expired")
                report.archived += 1
                continue
            surviving.append(memory)
        return surviving

    async def _compress_clusters(
        self,
        memories: list[Memory],
        vectors: dict[int, list[float]],
        report: ConsolidationReport,
        scope_key: str,
    ) -> None:
        """Turn a cluster of related episodes into one semantic memory (v0.5 §37)."""
        cfg = self._config.consolidation
        episodes = [m for m in memories if m.layer == "episodic"]
        if len(episodes) < cfg.compression_min_cluster:
            return

        clusters = self._cluster(episodes, vectors)
        for cluster in clusters:
            if len(cluster) < cfg.compression_min_cluster:
                continue
            summary, by_model = await self._summarize_cluster(cluster)
            if not summary:
                continue
            primary = max(cluster, key=lambda m: m.importance)
            compressed = await self._manager.repository.add(
                Memory(
                    scope_key=scope_key,
                    user_id=primary.user_id,
                    group_id=primary.group_id,
                    category="project" if primary.category in ("project", "event") else "fact",
                    content=summary,
                    summary=summary,
                    importance=min(0.95, max(m.importance for m in cluster) + 0.05),
                    confidence=0.75,
                    layer="semantic",
                    source="system",
                )
            )
            for memory in cluster:
                await self._manager.repository.set_status(memory.id, "archived")
                await self._manager.repository.add_relation(
                    compressed.id, memory.id, "compressed_from"
                )
            report.compressed_clusters += 1
            report.compressed_sources += len(cluster)
            if by_model:
                report.llm_compressions += 1
            report.archived += len(cluster)
            await self._manager._ensure_embedding(compressed)  # noqa: SLF001
            self._log.info(
                "[Memory.Consolidation] compressed %d episodes -> #%d (%s)",
                len(cluster),
                compressed.id,
                "model" if by_model else "rules",
            )

    def _cluster(
        self, episodes: list[Memory], vectors: dict[int, list[float]]
    ) -> list[list[Memory]]:
        """Single-link clustering by similarity — enough for v0.5 (spec v0.5 §29)."""
        threshold = self._config.consolidation.conflict_threshold
        clusters: list[list[Memory]] = []
        for episode in episodes:
            placed = False
            for cluster in clusters:
                if any(
                    self._pair_similarity(episode, member, vectors) >= threshold
                    for member in cluster
                ):
                    cluster.append(episode)
                    placed = True
                    break
            if not placed:
                clusters.append([episode])
        return clusters

    async def _summarize_cluster(self, cluster: list[Memory]) -> tuple[str, bool]:
        """(summary, written_by_model) — LLM when enabled, rules otherwise."""
        rule_summary = self._summarize(cluster)
        if not self._config.consolidation.compression_use_llm or self._engine is None:
            return rule_summary, False
        summary = await self._summarize_llm(cluster)
        if summary:
            return summary, True
        return rule_summary, False

    async def _summarize_llm(self, cluster: list[Memory]) -> str:
        """Structured compression via the model; "" means "keep the rules"."""
        ordered = sorted(cluster, key=lambda m: m.event_at or m.created_at)
        episodes = "\n".join(
            f"- {self._stamp(memory)} {memory.display_text}".strip() for memory in ordered
        )
        request = AIRequest(
            messages=[
                ChatMessage.user(COMPRESSION_PROMPT.format(episodes=episodes, count=len(ordered)))
            ],
            temperature=0.1,
            metadata={"purpose": "consolidation"},
            # 压缩输出是小 JSON，但推理要花 completion 预算（2026-10-05 复盘）
            max_tokens=900,
        )
        try:
            response = await asyncio.wait_for(self._engine.chat(request), timeout=_LLM_TIMEOUT)
        except AIError as exc:
            self._log.warning(
                "[Memory.Consolidation] model compression failed (%s) — keeping rules", exc
            )
            return ""
        except Exception as exc:  # noqa: BLE001 - timeout / provider bug
            self._log.warning(
                "[Memory.Consolidation] model compression unavailable (%s) — keeping rules", exc
            )
            return ""
        payload = parse_compression(response.content)
        if payload is None:
            self._log.warning(
                "[Memory.Consolidation] model compression returned no usable JSON — keeping rules"
            )
            return ""
        return compose_summary(payload)

    def _stamp(self, memory: Memory) -> str:
        moment = memory.event_at or memory.created_at
        return f"[{time.strftime('%Y-%m-%d', time.localtime(moment))}]" if moment else "[无日期]"

    @staticmethod
    def _summarize(cluster: list[Memory]) -> str:
        """Rule-based summary (LLM compression is opt-in, spec v0.5 §37)."""
        ordered = sorted(cluster, key=lambda m: m.event_at or m.created_at)
        pieces: list[str] = []
        for memory in ordered:
            text = memory.display_text.rstrip("。！.")
            if text and text not in pieces:
                pieces.append(text)
        if not pieces:
            return ""
        if len(pieces) == 1:
            return pieces[0] + "。"
        joined = "；".join(pieces[:4])
        return f"用户在这段时间里陆续聊到：{joined}。"

    # -------------------------------------------------------------- health

    async def health(self) -> dict[str, Any]:
        """Read-only memory health report for the WebUI (spec v0.5 §55/§75)."""
        repository = self._manager.repository
        status_counts = await repository.status_counts()
        total = sum(status_counts.values())
        active = status_counts.get("active", 0)
        stats = await self._manager.vectors.stats()
        rows = await repository.candidates(
            await repository.all_scopes(), limit=self._config.consolidation.max_scan
        )
        avg_importance = round(sum(m.importance for m in rows) / len(rows), 3) if rows else 0.0
        avg_confidence = round(sum(m.confidence for m in rows) / len(rows), 3) if rows else 0.0
        return {
            "total": total,
            "active": active,
            "archived": status_counts.get("archived", 0),
            "superseded": status_counts.get("superseded", 0),
            "expired": status_counts.get("expired", 0),
            "episodic": await repository.count(status="active", layer="episodic"),
            "semantic": await repository.count(status="active", layer="semantic"),
            "embedding_coverage": stats.get("coverage", 0.0),
            "embedded": stats.get("embedded", 0),
            "average_importance": avg_importance,
            "average_confidence": avg_confidence,
            "retrieval": self._manager.retriever.snapshot(),
            "outbox": await self._manager.outbox_stats(),
            "last_consolidation": (self.last_report.to_dict() if self.last_report else None),
        }


class ConsolidationScheduler:
    """Background runner: daily/hourly/manual, one task, error-isolated (v0.5 §34)."""

    def __init__(
        self,
        consolidator: MemoryConsolidator,
        schedule: str = "daily",
        logger: logging.Logger | None = None,
        clock: Any = time.time,
    ) -> None:
        self._consolidator = consolidator
        self._schedule = schedule if schedule in _SCHEDULE_INTERVALS else "daily"
        self._interval = _SCHEDULE_INTERVALS[self._schedule]
        self._log = logger or logging.getLogger("CatooBot.Memory.Consolidation")
        self._clock = clock
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self.runs = 0
        self.last_run_at: float | None = None
        # When the shared BehaviourScheduler drives this job (v0.8 §34) there is
        # no task of our own, but the feature is still very much running.
        self.external_driver = False

    @property
    def enabled(self) -> bool:
        return self._interval > 0

    @property
    def interval_seconds(self) -> float:
        return self._interval

    def apply_schedule(self, schedule: str) -> None:
        """Swap the run cadence (config hot reload) without a restart.

        ``schedule`` was captured at construction; the WebUI edit otherwise had
        no effect on this object until the process restarted.
        """
        self._schedule = schedule if schedule in _SCHEDULE_INTERVALS else "daily"
        self._interval = _SCHEDULE_INTERVALS[self._schedule]
        self._log.info("[Memory.Consolidation] schedule applied: %s", self._schedule)

    @property
    def running(self) -> bool:
        if self.external_driver:
            return self.enabled
        return self._task is not None and not self._task.done()

    def next_run_in(self) -> float | None:
        if not self.enabled or self.last_run_at is None:
            return 0.0 if self.enabled else None
        return max(0.0, self._interval - (self._clock() - self.last_run_at))

    async def start(self) -> None:
        if not self.enabled or self._task is not None:
            return
        self._stopping.clear()
        self._task = asyncio.create_task(self._run(), name="memory-consolidation")
        self._log.info(
            "[Memory.Consolidation] scheduler started (schedule=%s, every %.0fs)",
            self._schedule,
            self._interval,
        )

    async def stop(self) -> None:
        self._stopping.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    async def _run(self) -> None:
        """Wait one interval, run, repeat — the first pass is never a cold start spike."""
        while not self._stopping.is_set():
            await self.wait_interval()
            if self._stopping.is_set():
                return
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                self._log.exception("[Memory.Consolidation] scheduled run failed")

    async def tick(self) -> ConsolidationReport:
        """Force one pass (used by tests and the WebUI button)."""
        report = await self._consolidator.run()
        self.runs += 1
        self.last_run_at = self._clock()
        return report

    async def wait_interval(self) -> None:
        try:
            await asyncio.wait_for(self._stopping.wait(), timeout=self._interval)
        except TimeoutError:
            return
