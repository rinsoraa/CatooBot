"""R-24（回放主动失效）：删掉的消息必须从回放缓冲里当场消失。

五条红例照设计稿 §4：删后 recent 不见、snapshot 搜不到正文、同 id 重投不复活、
删掉未观察的消息后 unobserved 不再返回、失效失败时回放 409 而不是展示旧文本。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

GROUP = "851667169"
MARK = "ZQ7REPLAY61"


def _monitor():
    from app.social.monitor import GroupConversationMonitor

    return GroupConversationMonitor(max_messages=30)


def test_r24_1_deleted_message_leaves_the_ring_buffer() -> None:
    monitor = _monitor()
    for index, mid in enumerate(("11", "12", "13")):
        monitor.record(GROUP, mid, "70001", "A", f"{MARK}-{mid}", timestamp=float(index))
    assert monitor.invalidate(GROUP, ["12"], reason="user_delete") == 1
    assert [m.message_id for m in monitor.recent(GROUP)] == ["11", "13"]


def test_r24_2_snapshot_no_longer_carries_the_text() -> None:
    monitor = _monitor()
    monitor.record(GROUP, "21", "70001", "A", f"{MARK} 原话", timestamp=1.0)
    monitor.record(GROUP, "22", "70001", "A", "别的句子", timestamp=2.0)
    monitor.invalidate(GROUP, ["21"], reason="user_delete")
    blob = json.dumps(monitor.snapshot(GROUP), ensure_ascii=False)
    assert MARK not in blob


def test_r24_3_redelivery_cannot_resurrect_a_deleted_message() -> None:
    monitor = _monitor()
    monitor.record(GROUP, "31", "70001", "A", f"{MARK} 原话", timestamp=1.0)
    monitor.invalidate(GROUP, ["31"], reason="user_delete")
    # 外站重投同一个 transport id
    monitor.record(GROUP, "31", "70001", "A", f"{MARK} 原话", timestamp=2.0)
    assert monitor.recent(GROUP) == []


def test_r24_4_deleted_unobserved_message_is_never_offered() -> None:
    monitor = _monitor()
    monitor.record(GROUP, "41", "70001", "A", f"{MARK} 待观察", timestamp=1.0)
    monitor.record(GROUP, "42", "70001", "A", "另一条", timestamp=2.0)
    assert [m.message_id for m in monitor.unobserved(GROUP)] == ["41", "42"]
    monitor.invalidate(GROUP, ["41"], reason="user_delete")
    assert [m.message_id for m in monitor.unobserved(GROUP)] == ["42"]


async def test_r24_5_failed_invalidation_makes_replay_refuse() -> None:
    from app.web.routes.social import SocialRoutes

    monitor = _monitor()
    monitor.record(GROUP, "51", "70001", "A", f"{MARK} 原话", timestamp=1.0)

    class _Broken(dict):
        def get(self, key, default=None):  # noqa: D102 - 注入一次失效
            raise RuntimeError("invalidate boom")

    monitor._buffers = _Broken(monitor._buffers)  # noqa: SLF001 - 故障注入
    assert monitor.invalidate(GROUP, ["51"], reason="user_delete") == -1
    assert monitor.replay_pending(GROUP) is True

    class _Req:
        async def post(self):
            return {"group": GROUP}

    stub = SimpleNamespace(_bot=SimpleNamespace(social=SimpleNamespace(monitor=monitor)))
    response = await SocialRoutes._social_replay(stub, _Req())  # noqa: SLF001 - 被测入口
    assert response.status == 409
    assert MARK not in response.text
