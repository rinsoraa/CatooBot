"""R-29：对话层 transport id 幂等。

判据：同一条消息（同 `message_id`）在同一会话投两次 → 回合 1 个、回复 1 次、
历史 1 份；不同 id 正常；无 id 的消息不被误并；seen 集合有界且计数单调；
去重留痕可审计但不含正文。
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

from app.behavior.models import ResponsePlan
from app.config.settings import ConversationConfig
from app.conversation.models import DeliveryResult
from app.conversation.runtime import ConversationTurnRuntime
from app.conversation.transport_dedupe import TransportDedupe


def build_runtime():
    state = {"replies": 0, "finished": [], "generations": []}

    async def decide(*_args, **_kwargs):
        return SimpleNamespace(respond=True, should_ask=False, intent="chat")

    async def respond(turn, decision, generation):
        state["generations"].append(generation)
        return ResponsePlan(chunks=[f"回复#{len(state['generations'])}"])

    async def deliver(plan, turn, is_current):
        return DeliveryResult("ok")

    async def post(turn, decision, reply):
        state["replies"] += 1

    async def finish(turn):
        state["finished"].append(turn)
        return True

    config = ConversationConfig(debounce={"direct_message_ms": 5})
    runtime = ConversationTurnRuntime(
        config,
        SimpleNamespace(decide=decide),
        respond_callback=respond,
        deliver_callback=deliver,
        post_reply_callback=post,
        turn_finished_callback=finish,
    )
    return runtime, state


async def send(
    runtime, *, message_id: str, text: str = "同一句话", session: str = "private:1"
) -> None:
    await runtime.submit(
        {
            "session_id": session,
            "user_id": "1",
            "text": text,
            "message_id": message_id,
            "mentioned": True,  # 直接进立即 flush，避免 debounce 抖动
        }
    )


async def test_the_same_transport_id_is_accepted_once() -> None:
    runtime, state = build_runtime()
    await send(runtime, message_id="111")
    await send(runtime, message_id="111")
    await runtime.wait_idle()

    assert len(state["finished"]) == 1
    assert len(state["generations"]) == 1
    assert state["replies"] == 0  # 生成端只有一个回合，回复路径不会被第二次调用
    turn = state["finished"][0]
    assert [m.message_id for m in turn.messages] == ["111"]
    counters = runtime.dedupe_snapshot()
    assert counters["accepted"] == 1
    assert counters["duplicates"] == 1
    assert counters["evicted"] == 0


async def test_different_ids_still_produce_separate_turns() -> None:
    runtime, state = build_runtime()
    await send(runtime, message_id="111")
    await send(runtime, message_id="222")
    await runtime.wait_idle()

    assert len(state["finished"]) == 2
    assert len(state["generations"]) == 2
    assert runtime.dedupe_snapshot()["duplicates"] == 0


async def test_the_same_id_in_another_session_is_not_a_duplicate() -> None:
    runtime, state = build_runtime()
    await send(runtime, message_id="111", session="private:1")
    await send(runtime, message_id="111", session="private:2")
    await runtime.wait_idle()

    assert len(state["finished"]) == 2
    assert runtime.dedupe_snapshot()["duplicates"] == 0


async def test_messages_without_an_id_are_never_merged() -> None:
    runtime, state = build_runtime()
    await send(runtime, message_id="")
    await send(runtime, message_id="")
    await runtime.wait_idle()

    assert len(state["finished"]) == 2
    counters = runtime.dedupe_snapshot()
    assert counters["skipped_without_id"] == 2
    assert counters["accepted"] == 0
    assert counters["duplicates"] == 0


def test_the_seen_set_is_bounded_and_the_counts_are_monotonic() -> None:
    dedupe = TransportDedupe(max_keys=2)
    assert dedupe.is_duplicate("s", "1") is False
    assert dedupe.is_duplicate("s", "2") is False
    assert dedupe.is_duplicate("s", "3") is False  # 第 3 个把最早的挤出
    snapshot = dedupe.snapshot()
    assert snapshot["tracked"] == 2
    assert snapshot["accepted"] == 3  # 单调总量，不被界截顶
    assert snapshot["evicted"] == 1
    # 已被挤出的 id 再来一次会被当成新的（有界集合的固有代价，读数里看得见）
    assert dedupe.is_duplicate("s", "1") is False
    assert dedupe.snapshot()["accepted"] == 4
    # 重加 "s:1" 又挤掉了 "s:2"，所以现在只有 "s:3"/"s:1" 在集合里
    assert dedupe.is_duplicate("s", "2") is False
    assert dedupe.snapshot()["accepted"] == 5
    # 仍在集合里的 id 重复多少次就计多少次
    for _ in range(3):
        assert dedupe.is_duplicate("s", "1") is True
    assert dedupe.snapshot()["duplicates"] == 3


def test_the_trace_is_auditable_without_the_message_text(caplog) -> None:
    dedupe = TransportDedupe(max_keys=4)
    dedupe.is_duplicate("private:1", "111")
    with caplog.at_level(logging.INFO, logger="CatooBot.Conversation"):
        dedupe.is_duplicate("private:1", "111")

    messages = [record.getMessage() for record in caplog.records]
    assert any("duplicate transport id dropped" in text for text in messages)
    joined = "\n".join(messages)
    assert "private:1" in joined and "111" in joined  # 可审计的定位信息
    assert "同一句话" not in joined  # 不留正文


async def test_a_dropped_duplicate_leaves_no_open_turn() -> None:
    runtime, state = build_runtime()
    await send(runtime, message_id="111")
    await runtime.wait_idle()
    await send(runtime, message_id="111")

    snapshot = runtime.session_snapshot()
    buffered = [item["buffered_messages"] for item in snapshot]
    assert buffered == [] or all(value == 0 for value in buffered)  # 重复投递没有把消息塞回缓冲
    assert len(state["finished"]) == 1
