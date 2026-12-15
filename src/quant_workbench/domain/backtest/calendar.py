"""交易日历辅助。"""

from __future__ import annotations

from datetime import date
from typing import Literal

Frequency = Literal["monthly", "quarterly"]


def _period_key(day: date, frequency: Frequency) -> tuple[int, int]:
    if frequency == "monthly":
        return day.year, day.month
    return day.year, (day.month - 1) // 3 + 1


def period_end_rebalance_dates(dates: list[date], frequency: Frequency = "quarterly") -> list[date]:
    """返回每个周期最后一个交易日，作为调仓信号日。"""
    if not dates:
        return []
    result: list[date] = []
    current_key = _period_key(dates[0], frequency)
    for day in dates[1:]:
        key = _period_key(day, frequency)
        if key != current_key:
            result.append(previous)
            current_key = key
        previous = day
    result.append(dates[-1])
    return result
