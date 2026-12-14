"""R-36：相对月份 + 序数 weekday 不再被静默猜成最近的那个星期。

判据（Chief 2026-11-08 定）：
  1. `下个月的第三个星期二` == None
  2. `第三个星期二` == None
  3. `下个星期二` 保持（下周二，非 None）
  4. `下个月` == None
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from app.sandbox.commitments import parse_time_hint

NOW = 1_700_000_000.0  # 2023-11-15 06:13:20 Asia/Shanghai，周三
TZ = ZoneInfo("Asia/Shanghai")


def local(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=TZ)


def test_relative_month_plus_ordinal_is_refused() -> None:
    assert parse_time_hint("下个月的第三个星期二", now=NOW) is None


def test_ordinal_weekday_alone_is_refused() -> None:
    assert parse_time_hint("第三个星期二", now=NOW) is None


def test_next_weekday_still_parses() -> None:
    window = parse_time_hint("下个星期二", now=NOW)
    assert window is not None
    # 2023-11-15 是周三，下周二 = 2023-11-21（周二）
    assert local(window.due_at).weekday() == 1
    assert local(window.due_at).day == 21


def test_relative_month_alone_is_refused() -> None:
    assert parse_time_hint("下个月", now=NOW) is None


def test_last_month_is_refused_too() -> None:
    assert parse_time_hint("上个月一起玩", now=NOW) is None
