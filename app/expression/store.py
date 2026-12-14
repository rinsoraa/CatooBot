"""Expression / 口癖 store (Task 22): SQLite persistence for learned phrases.

Separate from Memory: these are short, group-scoped *ways of talking* she picked
up from how a group chats, not facts about people or the world. Every row keeps
provenance (the raw, redacted source messages) so the operator can see where a
phrase came from and disable or delete it.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from app.config.settings import ExpressionConfig

logger = logging.getLogger("CatooBot.Expression")

#: rejection reasons (deterministic, for the counters and the WebUI)
REJECT = {
    "sender_is_bot": "她自己或别的机器人",
    "quoted_only": "只是 @/引用里的被引文本",
    "no_lexical_content": "纯表情/符号/数字/链接",
    "too_long": "太长（只学短表达）",
    "contains_entity": "含人名/群名/URL/账号/数字",
    "sensitive": "命中敏感/攻击词表",
    "forbidden": "命中记忆侧禁忌判定",
    "persona": "人设冲突（观点/立场句，不学）",
    "below_threshold": "孤立梗（同一人且次数不足）",
}


#: P1（batch C）：候选层时间衰减。半衰期 14 天——一个口癖两周没人用，权重减半；
#: 这不是别的对象的衰减（character/state、continuity、social/attention 都不算），
#: 只用于「哪些口癖还值得进提示词」的排序。数值可由 ``decay_weight`` 复算。
CANDIDATE_HALF_LIFE_DAYS = 14.0


def decay_weight(
    *,
    use_count: int,
    last_seen_at: int | None,
    now: int,
    half_life_days: float = CANDIDATE_HALF_LIFE_DAYS,
) -> float:
    """``(1 + use_count) × 0.5 ** (age / half_life)`` — 候选层权重，可复算。

    用 ``1 +`` 而不是裸 ``use_count``：从没被用过的候选不该因为权重 0 永远排不进来，
    但它仍然随时间衰减。
    """
    age = 0.0 if not last_seen_at else max(0.0, float(int(now) - int(last_seen_at)))
    half_life_seconds = max(1.0, float(half_life_days)) * 86400.0
    return round((1.0 + float(use_count)) * (0.5 ** (age / half_life_seconds)), 6)


@dataclass
class ExpressionPattern:
    id: int
    scope_key: str
    pattern: str
    kind: str
    sample_count: int
    speaker_count: int
    status: str
    use_count: int
    last_used_at: int | None
    #: P1：候选层衰减用的观察时间（老库可能没有该列，回落 last_used_at）
    last_seen_at: int | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> ExpressionPattern:
        return cls(
            id=int(row["id"]),
            scope_key=str(row["scope_key"]),
            pattern=str(row["pattern"]),
            kind=str(row["kind"]),
            sample_count=int(row["sample_count"]),
            speaker_count=int(row["speaker_count"]),
            status=str(row["status"]),
            use_count=int(row["use_count"]),
            last_used_at=row["last_used_at"],
            last_seen_at=row.get("last_seen_at"),
        )

    def decayed_weight(
        self, now: int, *, half_life_days: float = CANDIDATE_HALF_LIFE_DAYS
    ) -> float:
        return decay_weight(
            use_count=self.use_count,
            last_seen_at=self.last_seen_at or self.last_used_at,
            now=now,
            half_life_days=half_life_days,
        )

    @property
    def threshold_met(self) -> bool:
        """Enough evidence to actually use this phrase (design ④)."""
        return meets_threshold(
            self, min_speakers=DEFAULT_MIN_SPEAKERS, min_occurrences=DEFAULT_MIN_OCCURRENCES
        )


#: ``threshold_met`` 的默认口径，与 :class:`ExpressionConfig` 的默认值一致；
#: 真实判定一律走 ``meets_threshold(pattern, cfg)``，不要在别处再写一遍比较。
DEFAULT_MIN_SPEAKERS = 2
DEFAULT_MIN_OCCURRENCES = 3


def meets_threshold(pattern: ExpressionPattern, *, min_speakers: int, min_occurrences: int) -> bool:
    """**唯一**的门槛谓词：``speaker_count >= min_speakers or sample_count >= min_occurrences``。

    R-12：注入侧与淘汰侧必须用同一个谓词。之前 ``active_patterns()`` 有门槛、
    ``evict()`` 没有，于是淘汰会拿全池排序，把**唯一能进注入**的候选归档，
    留下一条永远进不了注入的——"淘汰池"和"注入池"不是同一个集合。
    """
    return int(pattern.speaker_count) >= int(min_speakers) or int(pattern.sample_count) >= int(
        min_occurrences
    )


def candidate_order_key(
    pattern: ExpressionPattern,
    now: int,
    *,
    half_life_days: float = CANDIDATE_HALF_LIFE_DAYS,
) -> tuple[float, int, int, int, int]:
    """候选层的**唯一**价值键：注入顺序与淘汰顺序共用这一个函数。

    返回升序元组（越小越不值得留）：

    1. ``decayed_weight`` 降序——衰减后最值钱的在前。新学的行 ``use=0`` 权重接近 1.0，
       天然受保护；陈旧的零使用行权重趋近 0，先被淘汰。
    2. ``sample_count`` 降序、``speaker_count`` 降序——权重并列时用信息量破平手，
       避免"最受用的口癖因为它排在哪一行而被丢掉"（两个不同人各说一次，比同一个人
       说三次更可信，所以 ``speaker_count`` 也在键里）。
    3. ``last_seen_at`` 降序——仍并列则最近被看见的优先。
    4. ``id`` 升序——**兜底确定性**，让结果与物理行序、插入顺序、换库无关。

    没有第 4 项时，Python 的稳定排序会继承 SQLite 返回的物理行序，同一份数据换个
    插入顺序就会归档不同的候选（QA 复现：thin 先插入时被归档的竟是 20 样本/8 说话人
    的 rich）。这条不变量必须由键本身保证，不能靠数据库碰巧怎么排。

    **不用"能否注入"分层**：低于门槛的行大多是刚学的新行（``use=0``，权重约 1.0），
    把它们默认排到末尾、一过 cap 就先淘汰，会让"同一句话被多次听到"永远发生不了，
    等于从淘汰这一头拆掉阈值可达性。cap 负责兜底增长，分层不需要也不该有。
    """
    seen = pattern.last_seen_at or pattern.last_used_at
    return (
        -pattern.decayed_weight(now, half_life_days=half_life_days),
        -int(pattern.sample_count),
        -int(pattern.speaker_count),
        -(int(seen) if seen else 0),
        int(pattern.id),
    )


class ExpressionStore:
    def __init__(
        self,
        database: Any,
        config: ExpressionConfig,
        *,
        clock: Any = time.time,
        metrics: Any = None,
    ) -> None:
        self._db = database
        self._config = config
        self._clock = clock
        self._metrics = metrics

    # ------------------------------------------------------------- learning

    async def learn(
        self,
        *,
        scope_key: str,
        pattern: str,
        kind: str,
        user_id: str,
        message_id: str,
        text: str,
        now: int,
    ) -> bool:
        """Record one observation of a pattern; returns True when it is new.

        ``speaker_count`` counts distinct users via the samples table (a repeat
        from the same user/message is idempotent through the unique index).
        """
        existing = await self._db.fetchone(
            "SELECT id FROM expression_patterns WHERE scope_key = ? AND pattern = ?",
            (scope_key, pattern),
        )
        if existing is None:
            pattern_id = await self._insert_pattern(
                scope_key, pattern, kind, user_id, message_id, text, now
            )
            return True
        pattern_id = int(existing["id"])
        await self._record_sample(pattern_id, user_id, message_id, text, now)
        await self._refresh_counts(pattern_id, now)
        return False

    async def _insert_pattern(
        self,
        scope_key: str,
        pattern: str,
        kind: str,
        user_id: str,
        message_id: str,
        text: str,
        now: int,
    ) -> int:
        await self._db.execute(
            "INSERT INTO expression_patterns (scope_key, pattern, kind, sample_count,"
            " speaker_count, first_seen_at, last_seen_at, status, created_at, updated_at)"
            " VALUES (?, ?, ?, 0, 0, ?, ?, 'active', ?, ?)",
            (scope_key, pattern, kind, now, now, now, now),
        )
        row = await self._db.fetchone(
            "SELECT id FROM expression_patterns WHERE scope_key = ? AND pattern = ?",
            (scope_key, pattern),
        )
        pattern_id = int(row["id"]) if row else 0
        await self._record_sample(pattern_id, user_id, message_id, text, now)
        await self._refresh_counts(pattern_id, now)
        return pattern_id

    async def _record_sample(
        self, pattern_id: int, user_id: str, message_id: str, text: str, now: int
    ) -> None:
        await self._db.execute(
            "INSERT OR IGNORE INTO expression_samples"
            " (pattern_id, message_id, user_id, text, seen_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (pattern_id, message_id, user_id, text[:80], now),
        )

    async def _refresh_counts(self, pattern_id: int, now: int) -> None:
        row = await self._db.fetchone(
            "SELECT COUNT(*) AS n, COUNT(DISTINCT user_id) AS speakers"
            " FROM expression_samples WHERE pattern_id = ?",
            (pattern_id,),
        )
        if row is None:
            return
        await self._db.execute(
            "UPDATE expression_patterns SET sample_count = ?, speaker_count = ?,"
            " last_seen_at = ?, updated_at = ? WHERE id = ?",
            (int(row["n"]), int(row["speakers"]), now, now, pattern_id),
        )

    # ------------------------------------------------------------ injection

    async def _active_rows(self, scope_key: str) -> list[ExpressionPattern]:
        """**唯一**的候选行查询：只按 status 取，不再内嵌门槛比较。

        门槛不在 SQL 里再写一遍（以前 SQL 与 ``threshold_met`` 两处表达同一件事，
        改一边忘一边就会出 R-12 那种"两边池不同"的缺陷）；一律交给 Python 的
        :func:`meets_threshold`。
        """
        rows = await self._db.fetchall(
            "SELECT * FROM expression_patterns WHERE scope_key = ? AND status = 'active'",
            (scope_key,),
        )
        return [ExpressionPattern.from_row(r) for r in rows]

    async def candidate_pool(self, scope_key: str) -> list[ExpressionPattern]:
        """**注入池**：``status='active'`` 且过门槛——即真能进提示词的那些。

        淘汰侧（``evict``）不按这个池剪枝（那样会把刚学的新行先淘汰掉），
        它取 ``_active_rows`` 全池、用同一个价值键排序，见 ``candidate_order_key``。
        两边共用的那一份是**价值键**与**门槛谓词**，不是池的成员资格。
        """
        cfg = self._config
        rows = await self._active_rows(scope_key)
        return [
            pattern
            for pattern in rows
            if meets_threshold(
                pattern,
                min_speakers=cfg.min_speakers,
                min_occurrences=cfg.min_occurrences,
            )
        ]

    async def active_patterns(
        self, scope_key: str, *, now: int | None = None
    ) -> list[ExpressionPattern]:
        """Active, threshold-met patterns for this group (for the prompt).

        P1：排序改为**候选层时间衰减**——先取满足门槛的候选，再按
        ``candidate_order_key``（衰减权重 → 样本数 → 说话人数 → 最近时间 → id）排。
        与 ``evict()`` 共用同一个价值键，所以"谁被注入"和"谁被淘汰"不会各用一套价值。
        只在内存里重排，不引入新的持久化字段。
        """
        patterns = await self.candidate_pool(scope_key)
        stamp = int(now) if now is not None else int(self._clock())
        return sorted(patterns, key=lambda item: candidate_order_key(item, stamp))

    async def decay_trace(self, scope_key: str, *, now: int | None = None) -> list[dict[str, Any]]:
        """候选层衰减的**数值轨迹**（证据用）：每条的年龄、半衰期与权重。

        生命周期：同一个 ``now`` 下复算结果必须完全一致（纯函数），这样证据件可以
        被任何人事后重算，而不是“跑过一次看起来对”。
        """
        stamp = int(now) if now is not None else int(self._clock())
        patterns = await self.active_patterns(scope_key, now=stamp)
        trace: list[dict[str, Any]] = []
        for rank, pattern in enumerate(patterns, 1):
            seen = pattern.last_seen_at or pattern.last_used_at
            trace.append(
                {
                    "rank": rank,
                    "id": pattern.id,
                    "pattern": pattern.pattern,
                    "use_count": pattern.use_count,
                    "sample_count": pattern.sample_count,
                    "speaker_count": pattern.speaker_count,
                    "last_seen_at": seen,
                    "age_days": round(max(0.0, (stamp - int(seen)) / 86400.0), 3) if seen else None,
                    "half_life_days": CANDIDATE_HALF_LIFE_DAYS,
                    "weight": pattern.decayed_weight(stamp),
                }
            )
        return trace

    async def list_patterns(self, scope_key: str = "") -> list[dict[str, Any]]:
        if scope_key:
            rows = await self._db.fetchall(
                "SELECT * FROM expression_patterns WHERE scope_key = ? ORDER BY id DESC",
                (scope_key,),
            )
        else:
            rows = await self._db.fetchall("SELECT * FROM expression_patterns ORDER BY id DESC")
        return [dict(r) for r in rows]

    async def samples(self, pattern_id: int) -> list[dict[str, Any]]:
        rows = await self._db.fetchall(
            "SELECT * FROM expression_samples WHERE pattern_id = ? ORDER BY seen_at DESC",
            (pattern_id,),
        )
        return [dict(r) for r in rows]

    # ------------------------------------------------------- disable/delete

    async def set_status(self, pattern_id: int, status: str) -> None:
        await self._db.execute(
            "UPDATE expression_patterns SET status = ?, updated_at = ? WHERE id = ?",
            (status, int(self._clock()), pattern_id),
        )

    async def delete(self, pattern_id: int) -> None:
        await self._db.execute("DELETE FROM expression_samples WHERE pattern_id = ?", (pattern_id,))
        await self._db.execute("DELETE FROM expression_vectors WHERE pattern_id = ?", (pattern_id,))
        await self._db.execute("DELETE FROM expression_patterns WHERE id = ?", (pattern_id,))

    async def mark_used(self, pattern_id: int, now: int) -> None:
        await self._db.execute(
            "UPDATE expression_patterns SET use_count = use_count + 1, last_used_at = ?,"
            " updated_at = ? WHERE id = ?",
            (now, now, pattern_id),
        )

    async def evict(self, scope_key: str) -> int:
        """Archive the lowest-value patterns when a group exceeds its cap.

        价值口径与注入排序**同源**（``candidate_order_key`` → ``decayed_weight``）：
        淘汰按"衰减后最不值"的走。

        历史：①旧实现按升序取尾部（= 最高分）归档，规则与 docstring 相反；
        ②改按衰减降序后仍剩下**并列**问题——权重相同时顺序取决于物理行序，实测 cap 卡在
        并列边界时,thin 先插入就会把 20 样本/8 说话人的 rich 归档。现在键里带
        ``sample_count``/``speaker_count``/``last_seen_at`` 与 ``id ASC`` 兜底，
        所以并列也有确定且**与插入顺序无关**的答案（用例见 batch C.2 测试）。
        ③R-12 的口径：**单一池（所有 active）+ 价值键**。以前的问题不是"两个池成员不同"，
        而是价值键缺了能表达信息量的次级键，导致"唯一可注入的候选反而被归档"。
        现在靠 ``sample_count``/``speaker_count`` 表达信息量解决；不按"能否注入"分层，
        因为那会让刚学的新行（``use=0``、低于门槛）总有最低优先级，阈值永远长不上去。
        """
        cap = self._config.max_patterns_per_group
        stamp = int(self._clock())
        patterns = await self._active_rows(scope_key)
        # 与注入同一个价值键：价值高的在前，超出 cap 的尾部才是应被归档的低价值候选。
        patterns.sort(key=lambda item: candidate_order_key(item, stamp))
        overflow = patterns[cap:] if len(patterns) > cap else []
        for pattern in overflow:
            await self.set_status(pattern.id, "archived")
        if overflow and self._metrics is not None:
            self._metrics.inc("expressions_evicted", len(overflow))
        return len(overflow)
