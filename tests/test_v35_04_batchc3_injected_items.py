"""batch C.3：`injected_items` —— 这一轮到底注入了哪些条目（只 id 与 kind）。

问题背景：关系/检索、承诺/检索、经历/检索、DUAL_FACE 四格全卡在同一句
"store 层通了，但 prompt 面没追踪"——我们没有任何东西能回答"这次回答时，她脑子里
具体被塞进了哪几条记忆"。

本批在**真正拼装提示词的地方**登记条目 id，要求：

* 取的就是已渲染进提示词的那些（``format_memories_with_ids`` / 已切片的 sandbox 块）；
* 只记 ``kind`` 与 ``id``（关系用 ``person_id``），**不记正文**；
* 超量记前 N + 总数（``MAX_INJECTED_ITEMS_PREVIEW``）；
* 抽取行不涉及注入，不带这个字段。
"""

from __future__ import annotations

import json

from app.character.context import CharacterContextBuilder
from app.character.persona import Persona
from app.character.relationship import Relationship
from app.character.state import CharacterState
from app.memory.model import Memory
from app.sandbox.prompt_trace import MAX_INJECTED_ITEMS_PREVIEW, summarize_injected

PERSONA = Persona.from_config(
    {
        "identity": {"name": "小星", "occupation": "学生", "background": "在海边城市长大。"},
        "personality": {"traits": ["好奇心强"], "likes": ["猫"]},
        "behavior_rules": {"rules": ["不聊政治"]},
    }
)


def build(trace: dict, **overrides):
    kwargs = {
        "persona": PERSONA,
        "state": CharacterState(mood="happy", activity="画画"),
        "relationship": Relationship(user_id="42", stage="close", interaction_count=12),
        "memories": [],
        "history": [],
        "user_text": "你好",
        "context_trace": trace,
    }
    kwargs.update(overrides)
    return CharacterContextBuilder().build(**kwargs)


def test_memory_ids_are_the_rendered_ones() -> None:
    """记忆 id 来自渲染函数本身，不是另算一份。"""
    trace: dict = {}
    memories = [
        Memory(id=7, scope_key="user:42", content="喜欢猫", category="preference"),
        Memory(id=8, scope_key="user:42", content="在准备毕设", category="project"),
    ]
    build(trace, memories=memories)
    injected = trace["injected_items"]
    assert {"kind": "memory", "id": 7} in injected["items"]
    assert {"kind": "memory", "id": 8} in injected["items"]
    assert injected["counts_by_kind"]["memory"] == 2
    assert injected["total"] == 3, injected  # 2 条记忆 + 1 条关系


def test_relationship_item_is_recorded() -> None:
    trace: dict = {}
    build(trace, relationship=Relationship(user_id="42", stage="close"))
    kinds = [item["kind"] for item in trace["injected_items"]["items"]]
    assert "relationship" in kinds
    rel = next(item for item in trace["injected_items"]["items"] if item["kind"] == "relationship")
    assert rel["person_id"] == "42"


def test_no_prompt_text_leaks_into_items() -> None:
    """脱敏方向不能退：只 id 与 kind，正文一个字都不许进 trace。"""
    trace: dict = {}
    build(
        trace,
        memories=[Memory(id=9, scope_key="user:42", content="用户家的猫叫小喵", category="fact")],
    )
    dumped = json.dumps(trace["injected_items"], ensure_ascii=False)
    assert "用户家的猫叫小喵" not in dumped
    allowed = {"kind", "id", "person_id"}
    for item in trace["injected_items"]["items"]:
        assert set(item) <= allowed, item


def test_sandbox_blocks_record_their_rendered_ids() -> None:
    """沙盒块（记忆/关系/承诺）按**已渲染的切片**登记。"""
    trace: dict = {}
    sandbox_context = {
        "memories": [
            {"memory_id": 101, "text": "和某人一起打了游戏"},
            {"memory_id": 102, "text": "做完了买甜食"},
        ],
        "relationships": [
            {"person_id": "p1", "name": "小喵", "relation_type": "friend"},
            {"person_id": "p2", "name": "小橘", "relation_type": "friend"},
            {"person_id": "p3", "name": "第三个人", "relation_type": "friend"},
        ],
        "commitments": [
            {"commitment_id": "c1", "description": "带她去买甜食"},
            {"commitment_id": "c2", "description": "陪她打游戏"},
            {"commitment_id": "c3", "description": "第三条不该出现"},
        ],
        "retrieval": {"reason": "ok", "query": "甜食"},
    }
    build(trace, sandbox_context=sandbox_context)
    items = trace["injected_items"]["items"]
    assert {"kind": "memory", "id": 101} in items
    assert {"kind": "memory", "id": 102} in items
    # 关系/承诺在上限内只渲染前 2 条 → 只登记这 2 条（不登记没进提示词的）。
    # 关系还有 1 条来自本条对话者的关系行本身（relationship=42），所以总数是 3。
    sandbox_relationships = [
        item
        for item in items
        if item["kind"] == "relationship" and item.get("person_id") in {"p1", "p2", "p3"}
    ]
    assert [item["person_id"] for item in sandbox_relationships] == ["p1", "p2"]
    assert {"kind": "relationship", "person_id": "42"} in items
    assert sum(1 for item in items if item["kind"] == "commitment") == 2
    assert {"kind": "commitment", "id": "c3"} not in items


def test_expression_ids_come_from_the_assembler() -> None:
    """口癖 id 由装配处传入（来自 expression_context 的 used），不是重新查一遍。"""
    trace: dict = {}
    build(
        trace,
        expressions="这个群的人习惯这样说：\n  · 好耶",
        expression_ids=[5, 6],
    )
    items = trace["injected_items"]["items"]
    assert {"kind": "expression", "id": 5} in items
    assert {"kind": "expression", "id": 6} in items


def test_large_sets_report_preview_plus_total() -> None:
    """超量记前 N + 总数，别把日志写成几 MB。"""
    items = [{"kind": "memory", "id": index} for index in range(1, 51)]
    summary = summarize_injected(items)
    assert summary["total"] == 50
    assert len(summary["items"]) == MAX_INJECTED_ITEMS_PREVIEW
    assert summary["truncated"] is True
    assert summary["counts_by_kind"] == {"memory": 50}


def test_record_carries_injected_items() -> None:
    """它必须真的进 prompt_trace 记录，否则等于没记。"""
    from app.sandbox.prompt_trace import record_from_detail

    detail = {
        "sections": {"system": "系统提示"},
        "character_id": "char-1",
        "user_id": "42",
        "injected_items": [
            {"kind": "memory", "id": 7},
            {"kind": "relationship", "person_id": "42"},
        ],
    }
    record = record_from_detail(detail, turn_id="turn-1")
    assert record["injected_items"]["total"] == 2
    assert {"kind": "memory", "id": 7} in record["injected_items"]["items"]
    assert record["injected_items"]["counts_by_kind"] == {"memory": 1, "relationship": 1}


def test_record_without_injected_items_does_not_invent_one() -> None:
    """抽取行不涉及注入：没有这个键就不写，不拿空列表冒充"注入了 0 条"。"""
    from app.sandbox.prompt_trace import record_from_detail

    record = record_from_detail(
        {"sections": {"system": "x"}, "character_id": "char-1", "user_id": "42"},
        turn_id="turn-2",
        purpose="extraction",
    )
    assert "injected_items" not in record
