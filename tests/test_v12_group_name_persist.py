"""V12 群名落库：Core 例外（router._record）的正例与负例。

背景（可复核）：NapCat 的 OneBot 适配器在群消息事件上带扩展字段
``group_name``（``napcat.mjs`` handleGroupMessage: ``e.group_name = n.peerName``）；
OneBot 11 标准没有该字段。改动前 ``upsert_group`` 的唯一调用点硬编码传
``None``，所以 ``groups.name`` 永远是 null。

本次约束（示例朋友 2026-11-24 批的例外）：
* 只在协议真的提供时才采用群名；
* 取不到、类型不对、空串、纯空白 → 仍然传 ``None``，由
  ``Database.upsert_group`` 的 ``COALESCE(excluded.name, groups.name)`` 保住旧值，
  行为与改造前完全一致；
* 私聊事件不碰 groups。

这两个用例是这条改动唯一的回归保护（改动前 ``upsert_group`` 零覆盖）。
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

from app.core.router import CoreRouter
from app.message.event import GroupMessageEvent, PrivateMessageEvent

GROUP_ID = 91001
USER_ID = 91002


class _FakeDB:
    """只记录调用，不连数据库。"""

    def __init__(self) -> None:
        self.users: list[tuple] = []
        self.groups: list[tuple] = []

    async def upsert_user(self, *args: object) -> None:
        self.users.append(args)

    async def upsert_group(self, *args: object) -> None:
        self.groups.append(args)


def _router() -> tuple[CoreRouter, _FakeDB]:
    db = _FakeDB()
    bot = SimpleNamespace(
        log=logging.getLogger("test.v12.group_name"),
        database=db,
        config=SimpleNamespace(bot=SimpleNamespace(debug=False)),
    )
    return CoreRouter(bot), db


def _group_event(raw: dict[str, object]) -> GroupMessageEvent:
    return GroupMessageEvent(
        post_type="message",
        group_id=GROUP_ID,
        user_id=USER_ID,
        raw_event=raw,
    )


# ---------------------------------------------------------------- 正例


def test_group_name_from_raw_event_is_persisted() -> None:
    """协议带了 group_name → 原样（去空白）落库，不再是 None。"""
    router, db = _router()
    asyncio.run(router._record(_group_event({"group_name": "  罐头商铺  "})))

    assert len(db.groups) == 1
    group_id, name, stamp = db.groups[0]
    assert group_id == GROUP_ID
    assert name == "罐头商铺", f"群名应被采用，实际 {name!r}"
    assert isinstance(stamp, int) and stamp > 0


def test_group_name_static_helper_returns_trimmed_name() -> None:
    """静态取值助手本身：去首尾空白，不做别的加工（不可信文本）。"""
    assert CoreRouter._group_name(_group_event({"group_name": " 罐头商铺 "})) == "罐头商铺"


# ---------------------------------------------------------------- 负例


def test_missing_or_unusable_group_name_passes_none() -> None:
    """缺键 / 空串 / 纯空白 / 非字符串 → 仍然传 None，保持改造前行为。"""
    cases: list[dict[str, object]] = [
        {},
        {"group_name": ""},
        {"group_name": "   "},
        {"group_name": 123},
        {"group_name": None},
        {"peerName": "罐头商铺"},  # 名字放错键不猜
    ]
    for raw in cases:
        router, db = _router()
        asyncio.run(router._record(_group_event(raw)))
        assert len(db.groups) == 1, raw
        group_id, name, _stamp = db.groups[0]
        assert group_id == GROUP_ID
        assert name is None, f"raw={raw!r} 时不应写入群名，实际 {name!r}"


def test_non_dict_raw_event_passes_none() -> None:
    """raw_event 不是 dict（别的协议实现／测试替身）→ None，不抛异常。"""

    class _Stub:
        is_group = True
        group_id = GROUP_ID
        user_id = USER_ID
        sender = SimpleNamespace(display_name="示例朋友")
        raw_event = "not-a-dict"

    router, db = _router()
    asyncio.run(router._record(_Stub()))  # type: ignore[arg-type]

    assert len(db.groups) == 1
    assert db.groups[0][1] is None


def test_private_message_never_touches_groups() -> None:
    """私聊事件只写 users，不写 groups。"""
    router, db = _router()
    event = PrivateMessageEvent(
        post_type="message",
        user_id=USER_ID,
        raw_event={"group_name": "不该被用到"},
    )
    asyncio.run(router._record(event))

    assert db.groups == []
    assert len(db.users) == 1
