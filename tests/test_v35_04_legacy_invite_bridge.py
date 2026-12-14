"""V35-04 邀请管线接旧路径（最终态）：`_sandbox_external` 的 is_core 用解析后的集合。

红例（frozen16）：is_core 用 config.core_friend_ids（原始空列表）→ core friend
被当 acquaintance 只 OBSERVE 不建约。
绿例（work）：is_core 用 bot.is_core_friend（解析 core_friend_identities）→ core_friend。
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

from plugins.chat.plugin import CharacterPlugin


async def test_sandbox_external_uses_resolved_core_friend() -> None:
    """is_core 必须走 bot.is_core_friend（解析 core_friend_identities），不能走原始
    config.core_friend_ids（可能空）——否则 core friend 被当 acquaintance 不建约。"""

    class _SB:
        enabled = True

        def __init__(self) -> None:
            self.submitted: list = []

        async def submit_external(self, ev):  # type: ignore[no-untyped-def]
            self.submitted.append(ev)
            return True

        async def wakeup(self):  # type: ignore[no-untyped-def]
            return []

    class _Sender:
        display_name = "示例朋友"

    class _Ev:
        user_id = "91002"
        group_id = None
        is_group = False
        message_id = 7
        time = 1700000000
        sender = _Sender()

    sb = _SB()
    # config.sandbox.core_friend_ids 是原始空列表（bug 场景）；解析后的集合在
    # bot.core_friend_ids（含 core_friend_identities 的「示例朋友」）。
    bot = SimpleNamespace(
        sandbox=sb,
        config=SimpleNamespace(sandbox=SimpleNamespace(core_friend_ids=[], social_space_map={})),
        log=logging.getLogger("test_invite_bridge"),
        core_friend_ids={"91002"},
    )
    bot.is_core_friend = lambda uid: str(uid) in bot.core_friend_ids  # type: ignore[attr-defined]

    plugin = SimpleNamespace(bot=bot)
    await CharacterPlugin._sandbox_external(
        plugin, _Ev(), "今晚一起玩游戏", mentioned=False, reply_to_bot=False
    )
    assert len(sb.submitted) == 1
    # 修复后：用 is_core_friend → core_friend（修复前用 core_friend_ids=[] → known）
    assert sb.submitted[0].actor_relationship == "core_friend"
