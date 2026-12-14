"""Expression / 口癖 learner (Task 22): mine short phrases from group speech.

The admission rules (design ③④) are deterministic and reject *before* anything
is stored, with a reason code — the same discipline as the rest of the codebase
("never silent"). Only group-internal, lexical, short phrases from real people
pass; the result is stored with full provenance by :class:`ExpressionStore`.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from app.config.settings import ExpressionConfig
from app.expression.store import REJECT, ExpressionStore
from app.memory.patterns import _FORBIDDEN_PATTERNS

logger = logging.getLogger("CatooBot.Expression")

#: a candidate must contain at least one CJK or latin letter to count as lexical
_LEXICAL = re.compile(r"[\u4e00-\u9fffA-Za-z]")
#: candidates with these are dropped: digits, @, URLs (entity / noise)
_ENTITY = re.compile(r"[\d@]")
#: a small attack/discrimination list — never learn these
_SENSITIVE = re.compile(r"(傻逼|傻x|傻叉|妈的|草泥马|滚蛋|去死|废物|智障|弱智|贱人|婊子)")
#: 句级判断/立场标记：出现这些词说明候选是「观点句」而非「口癖」——学进来会让她
#: 表达一个不属于她人设的立场（人设冲突）。§18.2 判据：我觉得/应该/因为/所以，外加
#: 同类的 认为/觉得/感觉/应当/因此。命中 → 拒学并计 ``expressions_rejected_persona``。
_JUDGEMENT = re.compile(r"(觉得|感觉|认为|应该|应当|因为|所以|因此)")
#: split on anything that is not a CJK char / latin letter (punctuation, spaces)
_SPLIT = re.compile(r"[^\u4e00-\u9fffA-Za-z]+")

_MAX_WORD_LEN = 12

#: ``duplicate`` 原因串 —— **防御性、当前不可达**（实测：同一消息里同一短语出现三次
#: 只返回 ``[("笑死", "learned")]``，从不出现 ``duplicate``）。原因是 ``_candidates``
#: 在进循环前就已按消息去重（``segment not in out``），``seen_here`` 永远命中不到。
#:
#: 保留它只是为了将来 ``_candidates`` 若放开去重时不会静默地同消息学两条；
#: **不能**把它当作"重复抑制已验证"的依据——那一格的 PASS 依据是
#: ①候选按消息去重、②``expression_samples(pattern_id, message_id)`` 唯一索引。
DUPLICATE_REASON = "duplicate"


class ExpressionLearner:
    def __init__(
        self,
        store: ExpressionStore,
        config: ExpressionConfig,
        *,
        clock: Any = time.time,
        metrics: Any = None,
    ) -> None:
        self._store = store
        self._config = config
        self._clock = clock
        self._metrics = metrics
        #: 去重单位是**一条消息内**（见 ``learn_message``）。之前这里是实例级、
        #: 永不清空，于是同一句话在整个进程里只会被学一次，``sample_count`` 恒为 1，
        #: ``min_speakers`` / ``min_occurrences`` 永远够不到——阈值形同虚设。
        #: 跨消息的重复投递由 ``expression_samples`` 的 (pattern_id, message_id)
        #: 唯一索引保证幂等，不需要内存再挡一层。

    def _candidates(self, text: str) -> list[str]:
        """Split a message into 2..12-char lexical candidates (word kind)."""
        out: list[str] = []
        for segment in _SPLIT.split(text):
            segment = segment.strip()
            if not 2 <= len(segment) <= _MAX_WORD_LEN:
                continue
            if not _LEXICAL.search(segment):
                continue
            if segment not in out:
                out.append(segment)
        return out

    def _reject(self, text: str, *, sender_is_bot: bool) -> str | None:
        """Return the reason to drop the whole message, or None to proceed."""
        if sender_is_bot:
            return "sender_is_bot"
        if not _LEXICAL.search(text):
            return "no_lexical_content"
        return None

    def _reject_candidate(self, candidate: str) -> str | None:
        if not _LEXICAL.search(candidate):
            return "no_lexical_content"
        if _ENTITY.search(candidate):
            return "contains_entity"
        if _SENSITIVE.search(candidate):
            return "sensitive"
        if _FORBIDDEN_PATTERNS.search(candidate):
            return "forbidden"
        if _JUDGEMENT.search(candidate):
            return "persona"
        return None

    async def learn_message(
        self,
        *,
        group_id: str,
        user_id: str,
        message_id: str,
        text: str,
        sender_is_bot: bool = False,
    ) -> list[tuple[str, str]]:
        """Learn from one group message; returns [(pattern, reason|'learned')]."""
        if not self._config.enabled:
            return []
        scope_key = f"group:{group_id}"
        if self._config.groups and group_id not in self._config.groups:
            return []

        whole = self._reject(text, sender_is_bot=sender_is_bot)
        if whole is not None:
            return []

        results: list[tuple[str, str]] = []
        now = int(self._clock())
        # 只在**这一条消息内**去重：同句跨消息是新的样本（阈值靠它累积），
        # 同一 message_id 重投的幂等由数据库唯一索引负责。
        seen_here: set[str] = set()
        for candidate in self._candidates(text):
            reason = self._reject_candidate(candidate)
            if reason is not None:
                results.append((candidate, REJECT[reason]))
                if self._metrics is not None:
                    self._metrics.inc(f"expressions_rejected_{reason}")
                continue
            if candidate in seen_here:
                # 防御性死分支：见 DUPLICATE_REASON 的说明（_candidates 已去重）。
                results.append((candidate, DUPLICATE_REASON))
                continue
            seen_here.add(candidate)
            await self._store.learn(
                scope_key=scope_key,
                pattern=candidate,
                kind="word",
                user_id=user_id,
                message_id=message_id,
                text=text[:80],
                now=now,
            )
            if self._metrics is not None:
                self._metrics.inc("expressions_learned")
            results.append((candidate, "learned"))
        await self._store.evict(scope_key)
        return results
