"""R-34：`parse_time_hint` 的时间词解析（天词不得吞钟点、认不出不落今天）。

四条判据（Chief 2026-11-08 定）：
  1. 后天 > 明天（"后天晚上八点" 的 due 必须晚于 "明天晚上八点"）
  2. 明天早上八点 == 08:00（钟点不被天词分支的默认 due 覆盖）
  3. 周日下午三点 == 15:00（钟点不被周词分支的默认 due 覆盖）
  4. 无法解析的时间词 == None（不猜、不落当天）

这些词此前在 `tests/**` 里 0 处出现，等于这条路径从未被测过。
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from app.sandbox.commitments import parse_time_hint

# 2023-11-15 06:13:20 Asia/Shanghai，周三（与 QA 复现用的同一基准）
NOW = 1_700_000_000.0
TZ = ZoneInfo("Asia/Shanghai")


def local(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=TZ)


def hm(ts: float) -> tuple[int, int]:
    return local(ts).hour, local(ts).minute


def test_day_after_is_later_than_tomorrow() -> None:
    tomorrow = parse_time_hint("明天晚上八点", now=NOW)
    day_after = parse_time_hint("后天晚上八点", now=NOW)
    assert tomorrow is not None and day_after is not None
    assert day_after.due_at > tomorrow.due_at
    # 且两个都不许落在"今天"
    assert local(day_after.due_at).day != local(NOW).day
    assert local(tomorrow.due_at).day != local(NOW).day


def test_tomorrow_morning_clock_is_kept() -> None:
    window = parse_time_hint("明天早上八点", now=NOW)
    assert window is not None
    assert hm(window.due_at) == (8, 0)
    assert local(window.due_at).day == local(NOW).day + 1


def test_weekday_afternoon_clock_is_kept() -> None:
    window = parse_time_hint("周日下午三点", now=NOW)
    assert window is not None
    assert hm(window.due_at) == (15, 0)
    # 周日（weekday 6），从周三（weekday 2）往后推 4 天
    assert local(window.due_at).weekday() == 6


def test_unreadable_time_word_is_refused() -> None:
    for text in ("下个月一起玩", "明年再见", "有空一定", "昨天说过的话", "后年"):
        assert parse_time_hint(text, now=NOW) is None, text


def test_day_after_ten_in_the_morning_is_not_today() -> None:
    """QA 复现的 bug：后天上午十点被静默落到今天 10:00。"""
    window = parse_time_hint("后天上午十点", now=NOW)
    assert window is not None
    assert hm(window.due_at) == (10, 0)
    assert local(window.due_at).day == local(NOW).day + 2


def test_the_day_after_the_day_after_is_three_days_out() -> None:
    window = parse_time_hint("大后天晚上八点", now=NOW)
    assert window is not None
    assert local(window.due_at).day == local(NOW).day + 3


def test_n_days_later_is_parsed() -> None:
    window = parse_time_hint("3天后晚上八点", now=NOW)
    assert window is not None
    assert local(window.due_at).day == local(NOW).day + 3
    assert hm(window.due_at) == (20, 0)


def test_clock_time_past_on_a_named_day_is_not_guessed() -> None:
    # "今天" 凌晨三点已经过了（NOW 是 06:13）：不能说清，就不落今天。
    assert parse_time_hint("今天凌晨三点", now=NOW) is None


def test_tonight_clock_keeps_the_evening_meaning() -> None:
    """Life 复验抓到的残留：单字"晚"带钟点，今晚八点被读成 08:00。"""
    tonight = parse_time_hint("今晚八点", now=NOW)
    assert tonight is not None
    assert hm(tonight.due_at) == (20, 0)


def test_tomorrow_night_clock_keeps_the_evening_meaning() -> None:
    window = parse_time_hint("明晚八点", now=NOW)
    assert window is not None
    assert hm(window.due_at) == (20, 0)
    assert local(window.due_at).day == local(NOW).day + 1


def test_this_morning_clock_is_kept_as_morning() -> None:
    window = parse_time_hint("今早八点", now=NOW)
    assert window is not None
    assert hm(window.due_at) == (8, 0)
    assert local(window.due_at).day == local(NOW).day
