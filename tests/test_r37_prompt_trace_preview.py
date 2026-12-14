"""R-37：`render()` 的 injected_items preview 读对键——relationship 用 person_id 兜底。

判据（Chief 定 + QA 补）：
  1. relationship 条目 → `relationship:91002`（不再是 `relationship:`）
  2. memory 条目仍 `memory:3`（`id or person_id` 兜底不能误伤数字 id）
  3. 登记侧键名不动（只改字符串化，不改登记 person_id）
"""

from __future__ import annotations

import json

from app.sandbox.prompt_trace import render


def _record(items: list[dict]) -> dict:
    return {
        "turn_id": "t1",
        "injected_items": {
            "total": len(items),
            "items": items,
            "counts_by_kind": {"relationship": 1, "memory": 1},
            "truncated": False,
        },
    }


def test_relationship_preview_uses_person_id_fallback() -> None:
    text = render(
        _record([{"kind": "relationship", "person_id": "91002"}]),
    )
    payload = json.loads(text)
    assert "relationship:91002" in payload["injected_items"]["items"]


def test_memory_preview_keeps_numeric_id() -> None:
    text = render(_record([{"kind": "memory", "id": 3}]))
    payload = json.loads(text)
    assert "memory:3" in payload["injected_items"]["items"]


def test_mixed_items_each_stringified() -> None:
    text = render(
        _record(
            [
                {"kind": "relationship", "person_id": "91002"},
                {"kind": "memory", "id": 7},
            ]
        )
    )
    payload = json.loads(text)
    assert payload["injected_items"]["items"] == ["relationship:91002", "memory:7"]


def test_render_does_not_mutate_registered_items() -> None:
    items = [{"kind": "relationship", "person_id": "91002"}]
    record = _record(items)
    render(record)
    # 登记侧键名不动：person_id 还在，没有被塞进 id
    assert items == [{"kind": "relationship", "person_id": "91002"}]
