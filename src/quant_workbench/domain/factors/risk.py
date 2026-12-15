"""长期风险抗性因子的派生输入计算。

价格类因子统一使用最近 252 个交易日窗口，与全球映射的风险口径保持一致；
财务稳定性使用 ROE 同比变化，避免累计口径 ROE 的季节性被误读为波动。
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Sequence
from datetime import date

PRICE_WINDOW_TRADING_DAYS = 252
MIN_PRICE_OBSERVATIONS = 60
ANNUALIZATION_DAYS = 252
ROE_STABILITY_QUARTERS = 8
MIN_ROE_DELTAS = 4
# 约 252 个交易日对应的自然日回溯；包含节假日余量。
PRICE_HISTORY_LOOKBACK_DAYS = 420


def price_risk_inputs(closes: Sequence[float]) -> dict[str, float]:
    """从按时间升序的收盘价序列计算 252 日波动率与最大回撤（均为非负值）。"""
    clean = [
        float(value)
        for value in closes
        if value is not None and math.isfinite(float(value)) and float(value) > 0
    ]
    window = clean[-(PRICE_WINDOW_TRADING_DAYS + 1) :]
    result: dict[str, float] = {}

    returns = [
        window[index] / window[index - 1] - 1.0
        for index in range(1, len(window))
    ]
    if len(returns) >= MIN_PRICE_OBSERVATIONS:
        result["volatility_252d"] = (
            statistics.stdev(returns) * math.sqrt(ANNUALIZATION_DAYS)
        )

    if len(window) >= MIN_PRICE_OBSERVATIONS:
        peak = window[0]
        worst = 0.0
        for value in window:
            peak = max(peak, value)
            worst = min(worst, value / peak - 1.0)
        result["max_drawdown_252d"] = abs(worst)
    return result


def adjust_closes_for_actions(
    dates: Sequence[date],
    closes: Sequence[float],
    actions: Iterable[tuple[date, float, float]],
) -> list[float]:
    """用除权除息事件对收盘价做后向复权，消除分红送转造成的价格跳变。

    actions 为 (除权日, 每股现金分红, 每股送转比例)，只影响除权日之前的收盘价。
    与回测账本一致：分红与送转按每股口径处理；无前收盘价或因子非正时跳过该事件。
    """
    adjusted = [float(value) for value in closes]
    if not adjusted or len(adjusted) != len(dates):
        return adjusted
    grouped: dict[date, tuple[float, float]] = {}
    for ex_date, cash, ratio in actions:
        existing_cash, existing_ratio = grouped.get(ex_date, (0.0, 0.0))
        grouped[ex_date] = (
            existing_cash + float(cash),
            (1.0 + existing_ratio) * (1.0 + float(ratio)) - 1.0,
        )
    for ex_date in sorted(grouped):
        cash, ratio = grouped[ex_date]
        position = next(
            (index for index, day in enumerate(dates) if day >= ex_date),
            None,
        )
        if position is None or position == 0:
            continue
        previous = adjusted[position - 1]
        if not math.isfinite(previous) or previous <= 0:
            continue
        denominator = 1.0 + max(ratio, 0.0)
        ex_reference = previous - max(cash, 0.0)
        if ex_reference <= 0 or denominator <= 0:
            continue
        factor = ex_reference / (previous * denominator)
        if not math.isfinite(factor) or factor <= 0:
            continue
        for index in range(position):
            adjusted[index] *= factor
    return adjusted


def _quarter_key(value: str | date) -> tuple[int, int]:
    text = value.isoformat() if isinstance(value, date) else str(value)
    return int(text[:4]), (int(text[5:7]) - 1) // 3 + 1


def roe_stability_inputs(
    points: Iterable[tuple[str | date, float]],
) -> dict[str, float]:
    """计算近 8 个已公告季度 ROE 同比变化的标准差（百分点）。"""
    values: dict[tuple[int, int], float] = {}
    for period, value in points:
        number = float(value)
        if not math.isfinite(number):
            continue
        values[_quarter_key(period)] = number

    deltas: list[float] = []
    for (year, quarter), value in sorted(values.items()):
        previous = values.get((year - 1, quarter))
        if previous is None:
            continue
        deltas.append(value - previous)
    window = deltas[-ROE_STABILITY_QUARTERS:]
    if len(window) < MIN_ROE_DELTAS:
        return {}
    return {"roe_stability_8q": statistics.stdev(window)}


def attach_risk_inputs(
    payload: dict[str, float],
    closes: Sequence[float],
    roe_points: Iterable[tuple[str | date, float]],
) -> None:
    """把派生风险字段并入单只标的的因子输入；样本不足时保持缺失。"""
    payload.update(price_risk_inputs(closes))
    payload.update(roe_stability_inputs(roe_points))
