"""横截面预处理：去极值、缺失去向处理与连续评分（FR-STOCK-003/008）。"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping

from .registry import FactorDirection

TOL = 1e-12


def _finite(value: float | None) -> bool:
    return value is not None and math.isfinite(value)


def winsorize_mad(
    values: Mapping[str, float | None], k: float = 3.0
) -> dict[str, float | None]:
    """中位数绝对偏差去极值；样本不足或 MAD 为零时原样返回。"""
    clean = [value for value in values.values() if _finite(value)]
    if len(clean) < 3:
        return dict(values)

    median = statistics.median(clean)
    mad = statistics.median(abs(value - median) for value in clean)
    if mad <= TOL:
        return dict(values)

    scale = 1.4826 * mad
    lower = median - k * scale
    upper = median + k * scale
    return {
        instrument: (None if not _finite(value) else min(max(value, lower), upper))
        for instrument, value in values.items()
    }


def percentile_scores(
    values: Mapping[str, float | None], direction: FactorDirection
) -> dict[str, float]:
    """按分位数转成 0—1 的连续得分；方向为负时取 1-score。"""
    clean = sorted(
        (value, instrument) for instrument, value in values.items() if _finite(value)
    )
    count = len(clean)
    if count == 0:
        return {}
    if count == 1:
        return {clean[0][1]: 0.5}

    scores: dict[str, float] = {}
    index = 0
    while index < count:
        end = index
        while end + 1 < count and clean[end + 1][0] == clean[index][0]:
            end += 1
        average_rank = (index + end) / 2.0
        score = average_rank / (count - 1)
        for position in range(index, end + 1):
            scores[clean[position][1]] = score
        index = end + 1

    if direction is FactorDirection.NEGATIVE:
        return {instrument: 1.0 - score for instrument, score in scores.items()}
    return scores


def coverage(values: Mapping[str, float | None]) -> float:
    if not values:
        return 0.0
    return sum(1 for value in values.values() if _finite(value)) / len(values)
