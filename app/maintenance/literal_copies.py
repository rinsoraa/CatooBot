"""R-24：字面副本的清理规则（单一实现）。

为什么单独一个模块
------------------
"删掉一条消息"要清的不止两处：continuity 状态 JSON 里的 `current_interest`/`last_response_context`、
`open_loops` / `shared_experiences` / `micro_events` 的摘要、口癖学习的 `expression_samples`，
凡是把原话切片原样存下来的地方都要一起清。规则写在一处，别处只调用——
散着写必然出现"清单里列了但漏清一处"的半截状态（R-24 两次被打回来都是这个形态）。

匹配口径（Life 判据 C：不许撞车过删；判据 D：删 assistant 行才清 last_response_context）
--------------------------------------------------------------------------
**不用 `startswith`**，用**按字段各自切片长度的等值比对**，并且与写入点逐一镜像：

    current_interest        写入侧是 turn 文本的「首行」[:30]，不是 text[:30]
    last_response_context   写入侧是她回复 [:200]；**只有删 assistant 行才清**
    open_loops              用户消息 [:80]
    shared_experiences      用户消息 [:120]
    micro_events            [:120]（QQ 回合不可达，沙盒可达；清理规则照留）

短消息是长消息前缀时，两者切片内容不同，不会误删长消息那条副本。
只有两条消息切片**完全相同**才会多清一条——所以回执按字段给计数，多清在 N 里看得见。

计数口径
--------
清理函数一律返回 ``{字段: 条数}``；调用方把总数与分字段一起放进回执，审计只落 id 与计数。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from typing import Any

#: 字段 → 切片长度。改这里等于改口径，测试会跟着变。
SLICE_LENGTHS: dict[str, int] = {
    "current_interest": 30,
    "last_response_context": 200,
    "open_loops": 80,
    "shared_experiences": 120,
    "micro_events": 120,
    "time_hint": 120,
}

#: 真表里需要按切片清理的 (表名, 列名, 计入哪个字段)。
TABLE_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("open_loops", "summary", "open_loops"),
    ("shared_experiences", "summary", "shared_experiences"),
    ("micro_events", "summary", "micro_events"),
)

#: 状态 JSON 里可能带原话前缀的顶层字段。
STATE_FIELDS = ("current_interest", "last_response_context", "recent_events")

#: `context_entries[].field` → 用哪个切片比。写入侧来源不同，不能混算。
ENTRY_FIELD_SLICES: dict[str, str] = {
    "current_interest": "current_interest",
    "last_response_context": "last_response_context",
    "open_loop": "open_loops",
    "shared_experience": "shared_experiences",
    "recent_event": "micro_events",
}

#: 一行消息只可能派生其中一半：user 行派生"用户原话"那一半，assistant 行派生她的回复那一半。
#: 判据 D：删 user 行不许动 last_response_context，删 assistant 行不许动 current_interest。
USER_DERIVED_FIELDS: tuple[str, ...] = (
    "current_interest",
    "open_loops",
    "shared_experiences",
    "micro_events",
)
ASSISTANT_DERIVED_FIELDS: tuple[str, ...] = ("last_response_context",)


def allowed_fields(role: str) -> tuple[str, ...]:
    """Which derived fields this row could plausibly have produced."""
    if str(role) == "user":
        return USER_DERIVED_FIELDS
    if str(role) == "assistant":
        return ASSISTANT_DERIVED_FIELDS
    return ()


#: 事件总线 payload["content"] 的切片长度（`runtime.py:2525` 是 `event.content[:80]`）。
EVENT_CONTENT_LENGTH = 80


def event_content_slice(text: str) -> str:
    """R-28：进事件总线内存的那段原话（未 strip，和写入侧一致）。"""
    return str(text or "")[:EVENT_CONTENT_LENGTH]


def empty_counts() -> dict[str, int]:
    return {
        field: 0
        for field in (*SLICE_LENGTHS, "recent_events", "expression_samples", "open_loop_entry")
    }


def slices_for(text: str) -> dict[str, str]:
    """The exact strings a deleted message may have left behind, per field."""
    raw = str(text or "")
    stripped = raw.strip()
    if not raw:
        return {field: "" for field in SLICE_LENGTHS}
    first_line = stripped.split("\n")[0]
    return {
        "current_interest": first_line[: SLICE_LENGTHS["current_interest"]],
        "last_response_context": stripped[: SLICE_LENGTHS["last_response_context"]],
        "open_loops": stripped[: SLICE_LENGTHS["open_loops"]],
        "shared_experiences": stripped[: SLICE_LENGTHS["shared_experiences"]],
        "micro_events": stripped[: SLICE_LENGTHS["micro_events"]],
        "time_hint": stripped[: SLICE_LENGTHS["time_hint"]],
    }


def _matches(value: Any, slices: dict[str, str], *, allow: Iterable[str] | None = None) -> bool:
    text = str(value or "")
    if not text:
        return False
    fields = SLICE_LENGTHS if allow is None else tuple(allow)
    return any(text == slices.get(field) for field in fields if slices.get(field))


def _provenance_matches(entry: dict[str, Any], turn_id: str, message_ids: set[str]) -> bool:
    prov = entry.get("provenance")
    if not isinstance(prov, dict):
        return False
    if turn_id and str(prov.get("turn_id") or "") == turn_id:
        return True
    if message_ids:
        stored = prov.get("message_ids")
        if isinstance(stored, str):
            stored = [item for item in stored.split(",") if item]
        if isinstance(stored, (list, tuple)):
            return any(str(item) in message_ids for item in stored)
    return False


def _bump(counts: dict[str, int], field: str, amount: int = 1) -> None:
    counts[field] = counts.get(field, 0) + amount


def purge_state_json(
    state: dict[str, Any],
    *,
    slices: dict[str, str],
    turn_id: str = "",
    message_ids: Iterable[str] = (),
    role: str = "",
) -> dict[str, int]:
    """Remove literal copies from one continuity-state dict; returns per-field counts.

    Mutates ``state`` in place so the caller writes it back inside the same
    transaction as the message deletion.
    """
    ids = {str(item) for item in message_ids if str(item)}
    counts = empty_counts()
    allowed = allowed_fields(role)

    # 顶层两格也按角色收紧：current_interest 来自用户原话，last_response_context 来自她的回复
    if (
        "current_interest" in allowed
        and slices.get("current_interest")
        and state.get("current_interest") == slices["current_interest"]
    ):
        state["current_interest"] = ""
        _bump(counts, "current_interest")
    if (
        "last_response_context" in allowed
        and slices.get("last_response_context")
        and state.get("last_response_context") == slices["last_response_context"]
    ):
        state["last_response_context"] = ""
        _bump(counts, "last_response_context")

    entries = state.get("context_entries")
    if isinstance(entries, list):
        kept = []
        for entry in entries:
            if not isinstance(entry, dict):
                kept.append(entry)
                continue
            field = str(entry.get("field") or "")
            slice_field = ENTRY_FIELD_SLICES.get(field, "")
            # 这道门是 D1/D3 的修法：provenance 命中也要先过"这条消息能不能派生这个字段"
            if slice_field not in allowed:
                kept.append(entry)
                continue
            prov_hit = _provenance_matches(entry, turn_id, ids)
            value_hit = _matches(entry.get("value"), slices, allow=(slice_field,))
            if prov_hit or value_hit:
                _bump(counts, field if field in counts else slice_field)
                continue
            kept.append(entry)
        state["context_entries"] = kept[-128:]

    events = state.get("recent_events")
    if isinstance(events, list) and "micro_events" in allowed:
        kept_events = [
            item for item in events if not _matches(item, slices, allow=("micro_events",))
        ]
        _bump(counts, "recent_events", len(events) - len(kept_events))
        state["recent_events"] = kept_events

    loops = state.get("open_loops")
    if isinstance(loops, list) and "open_loops" in allowed:
        kept_loops = []
        for loop in loops:
            if isinstance(loop, dict):
                prov = loop.get("provenance")
                if isinstance(prov, dict) and turn_id and str(prov.get("turn_id") or "") == turn_id:
                    _bump(counts, "open_loops")
                    continue
                if _matches(loop.get("summary"), slices, allow=("open_loops",)):
                    _bump(counts, "open_loops")
                    continue
            kept_loops.append(loop)
        state["open_loops"] = kept_loops

    return {field: value for field, value in counts.items() if value}


def purge_tables(
    conn: Any,
    *,
    slices: dict[str, str],
    message_ids: Iterable[str] = (),
) -> dict[str, int]:
    """Delete the same literal copies from the real tables (call inside the tx)."""
    counts: dict[str, int] = {}
    for table, column, field in TABLE_TARGETS:
        wanted = slices.get(field) or ""
        if not wanted:
            continue
        cursor = conn.execute(f"DELETE FROM {table} WHERE {column} = ?", (wanted,))
        removed = int(cursor.rowcount or 0)
        if removed:
            counts[field] = counts.get(field, 0) + removed
    for message_id in {str(item) for item in message_ids if str(item)}:
        cursor = conn.execute("DELETE FROM expression_samples WHERE message_id = ?", (message_id,))
        removed = int(cursor.rowcount or 0)
        if removed:
            counts["expression_samples"] = counts.get("expression_samples", 0) + removed
    return counts


def purge_commitments(conn: Any, *, slices: dict[str, str]) -> dict[str, int]:
    """Blank ``sandbox_commitments.time_hint`` when it is the deleted message's wording.

    承诺本身留着（状态不能凭空消失），只把"这句原话"从它的字面字段里拿掉；
    `description` 是中性一行（`describe()` 不含原话），不动。
    """
    wanted = slices.get("time_hint") or ""
    if not wanted:
        return {}
    cursor = conn.execute(
        "UPDATE sandbox_commitments SET time_hint = '' WHERE time_hint = ?", (wanted,)
    )
    removed = int(cursor.rowcount or 0)
    return {"time_hint": removed} if removed else {}


def purge_continuity_row(
    conn: Any,
    *,
    slices: dict[str, str],
    turn_id: str,
    message_ids: Sequence[str],
    role: str = "",
) -> dict[str, int]:
    """Rewrite ``settings['character_continuity']`` so the copies are gone from the JSON."""
    row = conn.execute("SELECT value FROM settings WHERE key = 'character_continuity'").fetchone()
    if row is None or not row[0]:
        return {}
    try:
        state = json.loads(row[0])
    except (TypeError, ValueError):
        return {}
    if not isinstance(state, dict):
        return {}
    counts = purge_state_json(
        state, slices=slices, turn_id=turn_id, message_ids=message_ids, role=role
    )
    if counts:
        conn.execute(
            "UPDATE settings SET value = ? WHERE key = 'character_continuity'",
            (json.dumps(state, ensure_ascii=False),),
        )
    return counts


def merge_counts(*groups: dict[str, int]) -> dict[str, int]:
    merged: dict[str, int] = {}
    for group in groups:
        for field, value in (group or {}).items():
            merged[field] = merged.get(field, 0) + int(value)
    return merged
