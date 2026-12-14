"""R-24③：清整段会话必须同时让回放失效（"删了还在"是缺陷，不是缓存问题）。

只碰内存里的回放缓冲与一个临时库，不读真实数据。断言全部"查不到"，不断言"看起来没了"。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.social.monitor import GroupConversationMonitor
from app.web.services.admin import AdminService


class FakeConversations:
    def __init__(self) -> None:
        self.cleared: list[str] = []

    async def clear_context(self, session_id: str) -> None:
        self.cleared.append(session_id)


def make_admin() -> tuple[AdminService, GroupConversationMonitor, FakeConversations]:
    monitor = GroupConversationMonitor(max_messages=30)
    conversations = FakeConversations()
    bot = SimpleNamespace(
        ai=SimpleNamespace(conversations=conversations),
        social=SimpleNamespace(monitor=monitor),
    )
    return AdminService(bot), monitor, conversations  # type: ignore[arg-type]


def seed(monitor: GroupConversationMonitor, group_id: str, ids: list[str]) -> None:
    for index, message_id in enumerate(ids):
        monitor.record(
            group_id,
            message_id=message_id,
            user_id="7001",
            nickname="杏仁罐头",
            content=f"第{index}条原话",
            timestamp=1000.0 + index,
        )


async def test_clearing_a_group_session_empties_the_replay_buffer() -> None:
    admin, monitor, conversations = make_admin()
    seed(monitor, "851667169", ["1001", "1002", "1003"])
    assert len(monitor.recent("851667169")) == 3
    assert [m.message_id for m in monitor.unobserved("851667169")] == ["1001", "1002", "1003"]

    result = await admin.clear_session("group:851667169")

    assert conversations.cleared == ["group:851667169"]
    assert result["group_id"] == "851667169"
    assert result["message_ids"] == 3
    assert result["invalidated"] == 3
    assert result["replay_pending"] is False
    assert monitor.recent("851667169") == []
    assert monitor.unobserved("851667169") == []
    assert monitor.snapshot("851667169")["replay_pending"] is False


async def test_a_cleared_message_cannot_come_back_by_redelivery() -> None:
    admin, monitor, _ = make_admin()
    seed(monitor, "851667169", ["1001"])
    await admin.clear_session("group:851667169")

    # 外站重发同一条 id：墓碑必须挡住，回放不能"复活"
    seed(monitor, "851667169", ["1001"])
    assert monitor.recent("851667169") == []


async def test_every_other_group_keeps_its_messages() -> None:
    admin, monitor, _ = make_admin()
    seed(monitor, "851667169", ["1001", "1002"])
    seed(monitor, "91001", ["2001"])

    await admin.clear_session("group:851667169")

    assert monitor.recent("851667169") == []
    assert [m.message_id for m in monitor.recent("91001")] == ["2001"]


async def test_a_private_session_says_so_instead_of_pretending() -> None:
    admin, monitor, conversations = make_admin()
    result = await admin.clear_session("private:91002")
    assert conversations.cleared == ["private:91002"]
    assert result["invalidated"] == 0
    assert result["skipped_reason"] == "no_replay_surface_for_this_session"


async def test_a_missing_monitor_is_reported_not_silently_passed() -> None:
    conversations = FakeConversations()
    bot = SimpleNamespace(ai=SimpleNamespace(conversations=conversations), social=None)
    admin = AdminService(bot)  # type: ignore[arg-type]
    result = await admin.clear_session("group:851667169")
    assert result["skipped_reason"] == "monitor_unavailable"


@pytest.mark.parametrize(
    ("session_id", "reason"),
    [
        ("group:", "malformed_group_session"),
        ("groups:1", "no_replay_surface_for_this_session"),
        ("851667169", "no_replay_surface_for_this_session"),
        ("private:", "no_replay_surface_for_this_session"),
    ],
)
async def test_a_session_that_is_not_a_group_is_not_guessed_as_one(
    session_id: str, reason: str
) -> None:
    admin, monitor, _ = make_admin()
    seed(monitor, "851667169", ["1001"])
    result = await admin.clear_session(session_id)
    assert result["invalidated"] == 0
    assert result["skipped_reason"] == reason
    assert [m.message_id for m in monitor.recent("851667169")] == ["1001"]
