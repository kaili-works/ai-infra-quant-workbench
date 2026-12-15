"""滚动 12 个月 EPS 派生计算（由累计口径 EPS 拼接）。"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import date


def ttm_eps_from_history(
    points: Iterable[tuple[str | date, float]],
) -> float | None:
    """由累计 EPS 历史计算 TTM EPS；缺少年报或上年同期时返回 None。"""
    values: dict[date, float] = {}
    for period, value in points:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(number):
            continue
        text = period.isoformat() if isinstance(period, date) else str(period)[:10]
        try:
            day = date.fromisoformat(text)
        except ValueError:
            continue
        values[day] = number
    if not values:
        return None
    latest = max(values)
    if latest.month == 12:
        return values[latest]
    annual = date(latest.year - 1, 12, 31)
    prior_same = date(latest.year - 1, latest.month, latest.day)
    if annual not in values or prior_same not in values:
        return None
    return values[annual] + values[latest] - values[prior_same]
