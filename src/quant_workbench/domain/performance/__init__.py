"""绩效指标（FR-PERF-001）。

所有指标显式使用 252 个交易日年化；样本不足时返回 None，不填零。
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from datetime import date

TRADING_DAYS = 252
DEFAULT_RISK_FREE_RATE = 0.02


def nav_series(nav: Mapping[date, float]) -> list[tuple[date, float]]:
    return sorted(nav.items())


def daily_returns(nav: Mapping[date, float]) -> dict[date, float]:
    series = nav_series(nav)
    result: dict[date, float] = {}
    for index in range(1, len(series)):
        previous = series[index - 1][1]
        if previous <= 0:
            continue
        result[series[index][0]] = series[index][1] / previous - 1.0
    return result


def total_return(nav: Mapping[date, float]) -> float | None:
    series = nav_series(nav)
    if len(series) < 2 or series[0][1] <= 0:
        return None
    return series[-1][1] / series[0][1] - 1.0


def annualized_return(nav: Mapping[date, float]) -> float | None:
    series = nav_series(nav)
    if len(series) < 2 or series[0][1] <= 0:
        return None
    days = (series[-1][0] - series[0][0]).days
    if days <= 0:
        return None
    return (series[-1][1] / series[0][1]) ** (365.0 / days) - 1.0


def annualized_volatility(returns: Sequence[float]) -> float | None:
    if len(returns) < 2:
        return None
    return statistics.stdev(returns) * math.sqrt(TRADING_DAYS)


def sharpe_ratio(returns: Sequence[float], risk_free: float = 0.0) -> float | None:
    if len(returns) < 2:
        return None
    volatility = annualized_volatility(returns)
    if not volatility or volatility <= 0:
        return None
    annual_return = statistics.mean(returns) * TRADING_DAYS
    return (annual_return - risk_free) / volatility


def max_drawdown(nav: Mapping[date, float]) -> float | None:
    series = nav_series(nav)
    if not series:
        return None
    peak = series[0][1]
    worst = 0.0
    for _, value in series:
        peak = max(peak, value)
        if peak > 0:
            worst = min(worst, value / peak - 1.0)
    return worst


def calmar_ratio(nav: Mapping[date, float]) -> float | None:
    annual = annualized_return(nav)
    drawdown = max_drawdown(nav)
    if annual is None or drawdown is None or drawdown >= 0:
        return None
    return annual / abs(drawdown)


def annualized_turnover(
    trades: Sequence[tuple[float, float]], nav: Mapping[date, float]
) -> float | None:
    """trades 为 (成交金额, 费用)；单边换手 = 0.5×总成交额 / 平均权益 × 365/天数。"""
    series = nav_series(nav)
    if len(series) < 2:
        return None
    days = (series[-1][0] - series[0][0]).days
    if days <= 0:
        return None
    average_equity = statistics.mean(value for _, value in series)
    if average_equity <= 0:
        return None
    notional = sum(abs(value) for value, _ in trades)
    return 0.5 * notional / average_equity * 365.0 / days


def cost_ratio(trades: Sequence[tuple[float, float]], nav: Mapping[date, float]) -> float | None:
    series = nav_series(nav)
    if not series:
        return None
    average_equity = statistics.mean(value for _, value in series)
    if average_equity <= 0:
        return None
    return sum(fee for _, fee in trades) / average_equity


def benchmark_comparison(
    strategy_nav: Mapping[date, float], benchmark_nav: Mapping[date, float]
) -> dict[str, float | None]:
    strategy_returns = daily_returns(strategy_nav)
    benchmark_returns = daily_returns(benchmark_nav)
    common = sorted(set(strategy_returns) & set(benchmark_returns))
    if len(common) < 2:
        return {
            "excess_annualized": None,
            "excess_annualized_geometric": None,
            "tracking_error": None,
            "information_ratio": None,
        }

    diffs = [strategy_returns[day] - benchmark_returns[day] for day in common]
    tracking_error = statistics.stdev(diffs) * math.sqrt(TRADING_DAYS)
    strategy_annual = statistics.mean(strategy_returns[day] for day in common) * TRADING_DAYS
    benchmark_annual = statistics.mean(benchmark_returns[day] for day in common) * TRADING_DAYS
    information_ratio = (
        (strategy_annual - benchmark_annual) / tracking_error if tracking_error > 0 else None
    )
    common_set = set(common)
    strategy_geo = annualized_return(
        {day: value for day, value in strategy_nav.items() if day in common_set}
    )
    benchmark_geo = annualized_return(
        {day: value for day, value in benchmark_nav.items() if day in common_set}
    )
    excess_geometric = (
        strategy_geo - benchmark_geo
        if strategy_geo is not None and benchmark_geo is not None
        else None
    )
    return {
        "excess_annualized": strategy_annual - benchmark_annual,
        "excess_annualized_geometric": excess_geometric,
        "tracking_error": tracking_error,
        "information_ratio": information_ratio,
    }


def summarize(
    nav: Mapping[date, float],
    trades: Sequence[tuple[float, float]],
    benchmark_nav: Mapping[date, float] | None = None,
    *,
    risk_free: float = DEFAULT_RISK_FREE_RATE,
) -> dict[str, float | None]:
    returns = list(daily_returns(nav).values())
    summary: dict[str, float | None] = {
        "total_return": total_return(nav),
        "annualized_return": annualized_return(nav),
        "annualized_volatility": annualized_volatility(returns),
        "sharpe": sharpe_ratio(returns, risk_free),
        "max_drawdown": max_drawdown(nav),
        "calmar": calmar_ratio(nav),
        "annualized_turnover": annualized_turnover(trades, nav),
        "cost_ratio": cost_ratio(trades, nav),
        "trade_count": float(len(trades)),
    }
    if benchmark_nav:
        summary.update(benchmark_comparison(nav, benchmark_nav))
    return summary
