"""OI-01（V35-04）：prompt_trace 的**日志面**。

为什么要有这一条：M2 双面扫描在 ``prompt_trace`` 上是 ``238/0``——证据面 238 次、日志面 0 次。
排查结果不是“没落日志”，而是**两面匹配键拼写不一致**：日志行写的是类名 ``[PromptTrace]``，
而扫描器（与证据面）用的键是 ``prompt_trace``。这属于“声明 vs 观察”的另一种翻版：
只要两面的键对不上，落多少行日志都等于没落。

本文件守三件事：

1. 日志行带键 ``prompt_trace``（M2 的正则 ``prompt_trace|prompt_sections|三段|system prompt``
   能命中），且带 ``trace_id``（= D13 的 ``turn_id``，同一个值）与**段集合 sha**；
2. ``segments_sha256`` 是**可复算**的投影：由各段 ``name:sha256`` 有序拼接再取 sha，
   任一段变化它必变——它不能是另一个独立真值；
3. 日志行**不含正文**：只有长度、哈希、id、计数（脱敏要求，V35-04）。
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from app.sandbox.prompt_trace import record_prompt_trace, render

#: 与 M2 双面扫描器里的 ``prompt_trace`` 模式逐字一致（见 tools/v35_04_m2_dual_face_scan.py）
M2_LOG_PATTERN = r"prompt_trace|prompt_sections|三段|system prompt"

SCOPE = type("Scope", (), {"character_id": "char-1", "user_id": "2001", "group_id": ""})()


def _record(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "sections": {"S4": "名字：杏仁罐头", "U1": "她在客厅"},
        "items": ["identity:0", "world:0"],
        "modes": ["home"],
        "messages": [type("M", (), {"role": "user", "content": "在吗"})()],
        "purpose": "sandbox",
        "turn_id": "turn-logface-1",
    }
    kwargs.update(overrides)
    return record_prompt_trace(SCOPE, **kwargs)


def _recompute_segments_sha(record: dict[str, Any]) -> str:
    """独立复算：只吃 record 里的 sections（name + sha256），不看任何内部变量。"""
    import hashlib

    pairs = "\n".join(f"{s['name']}:{s['sha256']}" for s in record["sections"])
    return hashlib.sha256(pairs.encode("utf-8")).hexdigest() if record["sections"] else ""


class TestSegmentsHashIsRecomputable:
    def test_matches_independent_recomputation(self) -> None:
        record = _record()
        assert record["segments_sha256"] == _recompute_segments_sha(record)
        assert len(record["segments_sha256"]) == 64

    def test_changes_when_any_segment_changes(self) -> None:
        base = _record()
        changed = _record(sections={"S4": "名字：杏仁罐头", "U1": "她在厨房"})
        assert base["segments_sha256"] != changed["segments_sha256"]

    def test_empty_section_set_is_empty_not_a_hash(self) -> None:
        """“没有段”与“段的哈希恰好等于空串哈希”必须区分得开。"""
        record = _record(sections={})
        assert record["segments_sha256"] == ""
        assert record["sections"] == []


class TestLogLineIsMatchable:
    def test_render_carries_the_shared_token_and_ids(self) -> None:
        record = _record()
        payload = json.loads(render(record))
        assert payload["event"] == "prompt_trace"
        assert payload["trace_id"] == "turn-logface-1"
        assert payload["segments_sha256"] == record["segments_sha256"]
        # M2 用的是同一套正则，必须命中
        assert re.search(M2_LOG_PATTERN, render(record)) is not None

    def test_log_line_has_no_body_text(self) -> None:
        """脱敏：日志里不得出现任何段正文（这里用可搜的标记串验证）。"""
        marker = "不许出现在日志里的正文标记"
        record = _record(sections={"S4": marker})
        line = render(record)
        assert marker not in line
        assert json.loads(line)["segments_sha256"] == record["segments_sha256"]


class TestRealTurnEmitsTheLine:
    """走真实组装点：一次对话轮次 → 一行 ``[PromptTrace] prompt_trace …``。"""

    async def test_turn_logs_one_matchable_trace_line(self, tmp_path, caplog) -> None:
        import app.sandbox.prompt_trace as prompt_trace
        from tests.test_sandbox_conversation import make_engine, make_sandbox, proposal, turn
        from tests.test_sandbox_memory_foundation import Clock, make_db

        seen: list[dict[str, Any]] = []
        original = prompt_trace.record_prompt_trace

        def spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
            record = original(*args, **kwargs)
            seen.append(record)
            return record

        prompt_trace.record_prompt_trace = spy  # type: ignore[assignment]
        db = await make_db(Path(tmp_path))
        engine, _provider = make_engine([proposal(text="在的。")])
        runtime = await make_sandbox(db=db, clock=Clock(), engine=engine)
        try:
            with caplog.at_level(logging.INFO):
                await turn(runtime, message="在吗", actor_id="2001")
        finally:
            await runtime.shutdown()
            await db.close()
            prompt_trace.record_prompt_trace = original  # type: ignore[assignment]

        lines = [r.getMessage() for r in caplog.records if "[PromptTrace]" in r.getMessage()]
        assert lines, "真实轮次必须落一行 prompt trace 日志"
        matched = [line for line in lines if re.search(M2_LOG_PATTERN, line)]
        assert matched, f"日志行无法被 M2 的键命中：{lines[0][:200]}"

        line = matched[0]
        assert "trace_id=" in line
        assert "segments_sha256=" in line
        assert seen, "这一轮必须产生 trace 记录"
        record = seen[-1]
        assert record["segments_sha256"] in line, "日志里的段集合 sha 必须与记录一致"
        assert record["turn_id"] in line, "trace_id 必须就是这一轮的 turn_id"
