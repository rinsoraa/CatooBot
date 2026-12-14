"""R-18e（freeze-05 前置）：R-21c 两半一起断言、R-20 元数据守卫、R-25 观察游标。

红例先行：frozen4 上 R-21c 红（trace 归属）、R-25 红（"10"<"9" 丢消息），
R-20 守卫在 frozen4 已绿（记录层只印 name/len/sha，不印正文）。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

TRACE_RE = re.compile(r"\[PromptTrace\][^\n]*?(\{.*\})\s*$")
BODY_MARK = "ZQ7BODYLEAK51"


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D401
        message = record.getMessage()
        if "prompt_trace" in message:
            self.lines.append(message)

    def last(self) -> dict[str, Any]:
        for line in reversed(self.lines):
            match = TRACE_RE.search(line)
            if match:
                return json.loads(match.group(1))
        return {}

    def blob(self) -> str:
        return "\n".join(self.lines)


def _logger() -> tuple[logging.Logger, _Capture]:
    logger = logging.getLogger("r18e.tests")
    logger.handlers.clear()
    logger.setLevel(logging.INFO)
    logger.propagate = False
    cap = _Capture()
    logger.addHandler(cap)
    return logger, cap


def _emit(request: Any, logger: logging.Logger) -> None:
    from app.ai.engine import AIEngine

    AIEngine._maybe_trace(type("Duck", (), {"log": logger})(), request)  # noqa: SLF001


async def test_r21c_observer_has_both_audience_and_trace_attribution() -> None:
    """两类断言必须在**同一条**用例里：只测一半就等于没修。"""
    from app.ai.models import AIResponse
    from app.config.settings import SocialConfig
    from app.social.observer import GroupObserver

    captured: list[Any] = []

    class _Engine:
        enabled = True
        config = type("C", (), {"default_temperature": 0.2})()

        async def chat(self, request: Any) -> Any:
            captured.append(request)
            return AIResponse(content='{"participate": false, "reason": "not_relevant"}')

    logger, cap = _logger()
    observer = GroupObserver(config=SocialConfig(), engine=_Engine(), logger=logger)
    await observer._model_decision(  # noqa: SLF001 - 被测产品调用
        group_id="851667169",
        batch=[],
        recent_context=[],
        character_block="角色",
        topic="今天",
    )
    _emit(captured[0], logger)
    body = cap.last()
    # ① 受众：观察的是这个群
    assert body["audience_scope"] == "group:851667169"
    assert "audience_scope_violation" not in body
    # ② 归属：后台批次要有白名单原因 + 替代关联键
    assert "trace_id_violation" not in body
    assert body["trace_id_absent_reason"] == "scheduler_without_turn"
    assert body["job_id"]


async def test_r20_detail_body_never_reaches_the_log() -> None:
    """守卫：detail 里塞正文、并让它走落日志那条路，日志面仍不得出现正文。"""
    from app.ai.models import AIRequest, ChatMessage

    logger, cap = _logger()
    request = AIRequest(
        messages=[ChatMessage.user(BODY_MARK)],
        metadata={
            "purpose": "character_turn",
            "trace_id": "rt_guard",
            "user_id": "777",
            "prompt_trace_detail": {
                "sections": {"system": f"系统提示 {BODY_MARK}", "user": BODY_MARK},
                "extras": {"leaky": f"正文 {BODY_MARK}"},
                "character_id": "character_probe",
                "prompt_path": "character",
            },
        },
    )
    _emit(request, logger)
    blob = cap.blob()
    assert cap.last(), "记录必须仍然产出"
    assert BODY_MARK not in blob
    assert '"content"' not in blob and '"text"' not in blob


def test_r25_observed_cursor_compares_ids_numerically() -> None:
    from app.social.monitor import GroupConversationMonitor

    monitor = GroupConversationMonitor(max_messages=30)
    monitor.record("851667169", "9", "70001", "A", "第一条", timestamp=1.0)
    monitor.mark_observed("851667169")
    monitor.record("851667169", "10", "70001", "A", "第二条", timestamp=2.0)
    assert [m.message_id for m in monitor.unobserved("851667169")] == ["10"]
    monitor.mark_observed("851667169")
    assert monitor.unobserved("851667169") == []


def test_r25_watermark_takes_the_batch_maximum() -> None:
    from app.social.monitor import GroupConversationMonitor

    monitor = GroupConversationMonitor(max_messages=30)
    # 乱序到达：最大值在中间
    monitor.record("851667169", "5", "70001", "A", "a", timestamp=1.0)
    monitor.record("851667169", "10", "70001", "A", "b", timestamp=2.0)
    monitor.record("851667169", "3", "70001", "A", "c", timestamp=3.0)
    monitor.mark_observed("851667169")
    assert monitor.unobserved("851667169") == []
    # 水位已经到 10：9 是"迟到"的那条，应该被计进 skipped 而不是假装观察过
    monitor.record("851667169", "9", "70001", "A", "late", timestamp=4.0)
    assert monitor.behind_watermark_count("851667169") == 1
    assert monitor.snapshot("851667169")["behind_watermark"] == 1
    # bot 自己的消息既不推进水位也不计跳过
    monitor.record_bot("851667169", "1", "bot", timestamp=5.0)
    assert monitor.behind_watermark_count("851667169") == 1
    # behind 消息对回放可见（人发过就要看得见），但对观察面不可见
    assert "9" in [m.message_id for m in monitor.recent("851667169")]
    assert "9" not in [m.message_id for m in monitor.unobserved("851667169")]
    # 同一条重投 5 次：按 id 去重只算一次，缓冲里也不会出现同 id 副本
    for _ in range(5):
        monitor.record("851667169", "9", "70001", "A", "late", timestamp=6.0)
    assert monitor.behind_watermark_count("851667169") == 1
    assert [m.message_id for m in monitor.recent("851667169")].count("9") == 1
    # 第二条丢法：缓冲挤掉未观察的消息要单独计数
    small = GroupConversationMonitor(max_messages=2)
    small.record("851667169", "100", "70001", "A", "a", timestamp=1.0)
    small.record("851667169", "101", "70001", "A", "b", timestamp=2.0)
    small.record("851667169", "102", "70001", "A", "c", timestamp=3.0)
    assert small.evicted_unobserved_count("851667169") == 1
    assert small.snapshot("851667169")["evicted_unobserved"] == 1


def test_r25_non_numeric_ids_keep_string_order() -> None:
    from app.social.monitor import GroupConversationMonitor

    monitor = GroupConversationMonitor(max_messages=30)
    monitor.record("851667169", "msg-a", "70001", "A", "a", timestamp=1.0)
    monitor.mark_observed("851667169")
    monitor.record("851667169", "msg-b", "70001", "A", "b", timestamp=2.0)
    assert [m.message_id for m in monitor.unobserved("851667169")] == ["msg-b"]
    assert monitor.behind_watermark_count("851667169") == 0


def test_r25_observed_id_redelivery_is_not_a_loss() -> None:
    from app.social.monitor import GroupConversationMonitor

    monitor = GroupConversationMonitor(max_messages=30)
    for index, mid in enumerate(("5", "10", "3")):
        monitor.record("851667169", mid, "70001", "A", mid, timestamp=float(index))
    monitor.mark_observed("851667169")
    assert monitor.unobserved("851667169") == []
    # 3 已经观察过：重投不算"丢失"，也不进观察批次
    monitor.record("851667169", "3", "70001", "A", "3", timestamp=9.0)
    assert monitor.behind_watermark_count("851667169") == 0
    assert monitor.unobserved("851667169") == []


def test_r25_unobserved_redelivery_does_not_grow_the_buffer() -> None:
    from app.social.monitor import GroupConversationMonitor

    monitor = GroupConversationMonitor(max_messages=30)
    monitor.record("851667169", "10", "70001", "A", "a", timestamp=1.0)
    monitor.record("851667169", "15", "70001", "A", "b", timestamp=2.0)
    monitor.record("851667169", "15", "70001", "A", "b", timestamp=3.0)
    monitor.record("851667169", "15", "70001", "A", "b", timestamp=4.0)
    assert [m.message_id for m in monitor.recent("851667169")].count("15") == 1
    assert [m.message_id for m in monitor.unobserved("851667169")] == ["10", "15"]


def test_r25_behind_total_is_monotonic_past_the_bounded_set() -> None:
    from app.social.monitor import GroupConversationMonitor

    monitor = GroupConversationMonitor(max_messages=30)
    monitor.record("851667169", "1000", "70001", "A", "head", timestamp=0.0)
    monitor.mark_observed("851667169")
    for index in range(100):
        monitor.record("851667169", str(index), "70001", "A", "behind", timestamp=float(index))
    assert monitor.behind_watermark_count("851667169") == 100
    assert monitor.behind_watermark_distinct("851667169") <= 60


def test_r25_observed_set_capacity_keeps_ninety_ids() -> None:
    """QA F11：已观察集合容量要 ≥ 缓冲×4，否则老 id 掉出后重投会被误计成丢失。"""
    from app.social.monitor import GroupConversationMonitor

    monitor = GroupConversationMonitor(max_messages=30)
    for batch in range(9):
        for offset in range(10):
            monitor.record(
                "851667169", str(batch * 10 + offset + 1), "70001", "A", "x", timestamp=1.0
            )
        monitor.mark_observed("851667169")
    assert monitor.unobserved("851667169") == []
    for message_id in range(1, 91):
        monitor.record("851667169", str(message_id), "70001", "A", "x", timestamp=2.0)
    assert monitor.behind_watermark_count("851667169") == 0
    snapshot = monitor.snapshot("851667169")
    assert "behind_watermark" in snapshot
    assert "behind_watermark_distinct" in snapshot
