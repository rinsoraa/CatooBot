"""V35-04 D13 + 脱敏: the turn join key, and structure-only model-output logging.

Two properties, both measured on structure only — no chat body is read or written:

* **D13** — a trace record must carry the turn it belongs to. The evidence sink
  stamps ``captured_at`` at flush time and ``ai_usage`` only has a
  seconds-resolution ``ts``, so without ``turn_id`` a "one request, one trace"
  claim can only be counted, never reconciled per turn.
* **脱敏** — the two parse-failure paths (memory extraction, social observer)
  used to log the first 200 characters of the model's answer. ``redact()`` masks
  credentials only, so chat body could reach a log file. They now log length,
  fence presence and the first character's class.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

import app
from app.sandbox.conversation import ConversationRuntime, ConversationTurn
from app.sandbox.prompt_trace import audit_records, record_prompt_trace, render
from app.utils.logger import describe_text, redact

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"

#: QA's "fake isolation" lesson, promoted to every isolated-root tool: the
#: editable install of the dev tree must never be what these tests import.
assert Path(app.__file__).resolve().is_relative_to(ROOT), app.__file__


def _record(**kwargs):
    return record_prompt_trace(
        SimpleNamespace(character_id="char-1", user_id="user-1", group_id=""),
        {"U1": "上一条消息的正文 SENTINEL_BODY_9f3a", "S4": "角色固定块"},
        ["F1", "F2"],
        ["home"],
        messages=[SimpleNamespace(role="user", content="正文 SENTINEL_BODY_9f3a")],
        **kwargs,
    )


def _stub_runtime(log: logging.Logger):
    return SimpleNamespace(_log=log, bible=None, modes=None, config=SimpleNamespace())


# ------------------------------------------------------------------ D13


def test_trace_record_carries_turn_id():
    record = _record(turn_id="turn-abc-001", purpose="conversation_response")
    assert record["turn_id"] == "turn-abc-001"
    assert '"turn_id":"turn-abc-001"' in render(record)


def test_conversation_runtime_passes_the_turn_id_through():
    runtime = ConversationRuntime(_stub_runtime(logging.getLogger("v35-04")), clock=None)
    turn = ConversationTurn(turn_id="turn-xyz-42", message_text="正文不参与计量")
    request = SimpleNamespace(metadata={"purpose": "conversation_response"}, model="example/model")
    record = runtime._record_trace(turn, None, [], request, log=False)
    assert record["turn_id"] == "turn-xyz-42"
    assert record["purpose"] == "conversation_response"


def test_audit_requires_turn_id_only_when_asked():
    record = _record(turn_id="t1")
    assert audit_records([record])["ok"] is True
    assert audit_records([record], require_turn_id=True)["ok"] is True

    legacy = dict(record)
    legacy.pop("turn_id")
    # an older record without the key stays auditable …
    assert audit_records([legacy])["ok"] is True
    # … but cannot be counted as per-turn evidence.
    result = audit_records([legacy], require_turn_id=True)
    assert result["ok"] is False
    assert any(item["rule"] == "turn_id_missing" for item in result["failures"])


# --------------------------------------------------------- 脱敏 / 结构only


def test_trace_never_carries_body_text():
    record = _record(turn_id="t1")
    blob = json.dumps(record, ensure_ascii=False)
    assert "SENTINEL_BODY_9f3a" not in blob
    for section in record["sections"]:
        assert set(section) >= {"name", "len", "sha256"}
        assert "text" not in section


def test_describe_text_reports_structure_only():
    out = describe_text("这是我的私人聊天内容 SENTINEL_BODY_9f3a")
    assert "SENTINEL_BODY_9f3a" not in out
    assert "len=" in out and "fence=" in out and "head=other" in out

    assert describe_text("") == "len=0 fence=no head=empty"
    assert "head=object_open" in describe_text('{"a":1}')
    assert "head=array_open" in describe_text("[1]")
    assert "head=backtick" in describe_text("```json\n{}\n```")
    assert "fence=yes" in describe_text('前言\n```json\n{"a":1}\n```\n后记')


def test_redact_masks_credentials_but_not_sentences():
    """Why ``describe_text`` exists: ``redact`` is a credential filter only."""
    text = "token=abc123 我的私人正文 SENTINEL_BODY_9f3a"
    masked = redact(text)
    assert "abc123" not in masked
    assert "SENTINEL_BODY_9f3a" in masked


@pytest.mark.parametrize("relative", ["memory/extraction.py", "social/observer.py"])
def test_parse_failure_paths_no_longer_log_the_answer(relative: str):
    source = (APP_DIR / relative).read_text(encoding="utf-8")
    assert "前 200 字" not in source
    assert "describe_text(" in source
    assert "[:200])" not in source
