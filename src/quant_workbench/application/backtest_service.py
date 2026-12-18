"""回测服务：装配行情、公司行动、目标权重、基准与绩效。

当前使用“当前赛道归属”回溯整段历史，尚未接入历史归属版本，
结果只能用于机制验证。
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date

import pandas as pd

from ..data.repositories.sqlite_repo import SqliteRepository
from ..domain.backtest.calendar import Frequency, period_end_rebalance_dates
from ..domain.backtest.costs import CostModel, default_a_share_cost
from ..domain.backtest.engine import (
    DEFAULT_REBALANCE_BAND,
    ActionEvent,
    BacktestResult,
    run_backtest,
)
from ..domain.backtest.limits import limit_state
from ..domain.performance import summarize
from ..domain.portfolio.boards import apply_board_substitutes
from ..domain.portfolio.constraints import build_target_portfolio
from ..domain.strategy import StrategyConfig
from .research_service import SelectionResult, run_selection


@dataclass(frozen=True)
class StrategyBacktest:
    result: BacktestResult
    benchmark_nav: dict[date, float]
    benchmark_label: str
    metrics: dict[str, float | None]


@dataclass(frozen=True)
class _MarketData:
    dates: list[date]
    opens: dict[date, dict[str, float]]
    closes: dict[date, dict[str, float]]
    actions: list[ActionEvent]
    limit_states: dict[date, dict[str, int]]
    benchmark_nav: dict[date, float]
    benchmark_label: str
    rebalance_dates: set[date]


def run_strategy_backtest(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    start: date,
    end: date,
    *,
    initial_cash: float = 1_000_000.0,
    frequency: Frequency = "quarterly",
    cost: CostModel | None = None,
    benchmark_code: str | None = None,
) -> StrategyBacktest:
    memberships = repository.load_track_memberships(end)
    universe = sorted({membership.instrument_id for membership in memberships})
    substitutes = strategy.hybrid.board_substitutes
    market = prepare_market(
        repository,
        universe,
        start,
        end,
        frequency=frequency,
        benchmark_code=benchmark_code,
        initial_cash=initial_cash,
        funds={item.fund_code: item.market for item in substitutes},
    )
    selection_cache: dict[date, SelectionResult] = {}

    def target_provider(signal_date: date) -> dict[str, float]:
        selection = selection_cache.get(signal_date)
        if selection is None:
            selection = run_selection(repository, strategy, signal_date)
            selection_cache[signal_date] = selection
        portfolio = build_target_portfolio(
            strategy, selection.scores, selection.memberships
        )
        if not substitutes:
            return portfolio.weights
        return fundized_targets(
            portfolio.weights,
            substitutes,
            {
                code: membership.track_id
                for code, membership in selection.memberships.items()
            },
        )

    result = _execute(market, target_provider, initial_cash, cost)
    metrics = summarize(
        result.nav,
        [(trade.quantity * trade.price, trade.fee) for trade in result.trades],
        market.benchmark_nav,
    )
    return StrategyBacktest(
        result=result,
        benchmark_nav=market.benchmark_nav,
        benchmark_label=market.benchmark_label,
        metrics=metrics,
    )


OverlayProvider = Callable[
    [str, date, SelectionResult], tuple[set[str], dict[str, float]]
]


def run_variant_backtests(
    repository: SqliteRepository,
    selection_strategy: StrategyConfig,
    variants: Mapping[str, StrategyConfig],
    start: date,
    end: date,
    *,
    initial_cash: float = 1_000_000.0,
    frequency: Frequency = "quarterly",
    cost: CostModel | None = None,
    benchmark_code: str | None = None,
    overlay_provider: OverlayProvider | None = None,
) -> dict[str, StrategyBacktest]:
    """同一选股结果下并行评估多个组合参数。

    选股只依赖赛道、评分与财务，不依赖 top_n/指数；因此按信号日缓存选股结果，
    再为每个变体重新分配组合权重，避免重复查询数据库。
    """
    memberships = repository.load_track_memberships(end)
    universe = sorted({membership.instrument_id for membership in memberships})
    market = prepare_market(
        repository,
        universe,
        start,
        end,
        frequency=frequency,
        benchmark_code=benchmark_code,
        initial_cash=initial_cash,
    )
    selection_cache: dict[date, SelectionResult] = {}

    def provider_for(label: str, variant: StrategyConfig):
        def target_provider(signal_date: date) -> dict[str, float]:
            selection = selection_cache.get(signal_date)
            if selection is None:
                selection = run_selection(repository, selection_strategy, signal_date)
                selection_cache[signal_date] = selection
            excluded: set[str] = set()
            multipliers: dict[str, float] = {}
            if overlay_provider is not None:
                excluded, multipliers = overlay_provider(label, signal_date, selection)
            scores = {
                instrument_id: score
                for instrument_id, score in selection.scores.items()
                if instrument_id not in excluded
            }
            portfolio = build_target_portfolio(
                variant,
                scores,
                selection.memberships,
                weight_multipliers=multipliers,
            )
            return portfolio.weights

        return target_provider

    results: dict[str, StrategyBacktest] = {}
    for label, variant in variants.items():
        result = _execute(market, provider_for(label, variant), initial_cash, cost)
        metrics = summarize(
            result.nav,
            [(trade.quantity * trade.price, trade.fee) for trade in result.trades],
            market.benchmark_nav,
        )
        results[label] = StrategyBacktest(
            result=result,
            benchmark_nav=market.benchmark_nav,
            benchmark_label=market.benchmark_label,
            metrics=metrics,
        )
    return results


def fundized_targets(
    weights: Mapping[str, float],
    substitutes: Sequence[object],
    tracks: Mapping[str, str] | None = None,
) -> dict[str, float]:
    """回测目标权重：个股 + 替代基金合并成一张权重表。"""
    stocks, rows, _ = apply_board_substitutes(weights, substitutes, tracks)  # type: ignore[arg-type]
    targets = dict(stocks)
    targets.update({row["fund_code"]: row["weight"] for row in rows})
    return targets


def _execute(
    market: _MarketData,
    target_provider,
    initial_cash: float,
    cost: CostModel | None,
) -> BacktestResult:
    return run_backtest(
        market.dates,
        market.opens,
        market.closes,
        market.actions,
        target_provider,
        market.rebalance_dates,
        initial_cash=initial_cash,
        cost=cost or default_a_share_cost(),
        cost_buffer=0.01,
        limit_states=market.limit_states,
        rebalance_band=DEFAULT_REBALANCE_BAND,
    )


def prepare_market(
    repository: SqliteRepository,
    universe: Sequence[str],
    start: date,
    end: date,
    *,
    frequency: Frequency,
    benchmark_code: str | None,
    initial_cash: float,
    funds: Mapping[str, str] | None = None,
    fund_price_mode: str = "market",
) -> _MarketData:
    if not universe:
        raise ValueError("没有赛道归属，无法回测")
    prices = repository.load_prices_for(universe, start, end)
    if prices.empty:
        raise ValueError("区间内没有行情数据")

    opens: dict[date, dict[str, float]] = defaultdict(dict)
    closes: dict[date, dict[str, float]] = defaultdict(dict)
    limit_states: dict[date, dict[str, int]] = defaultdict(dict)
    for row in prices.to_dict("records"):
        day = date.fromisoformat(str(row["trade_date"])[:10])
        instrument_id = row["instrument_id"]
        close = row["close"]
        if close is not None and close > 0:
            closes[day][instrument_id] = float(close)

        traded = str(row["trade_status"]) == "1"
        if not traded:
            limit_states[day][instrument_id] = 2
            continue
        open_price = row["open"]
        if open_price is None or open_price <= 0:
            limit_states[day][instrument_id] = 2
            continue
        opens[day][instrument_id] = float(open_price)
        state = limit_state(
            instrument_id,
            bool(row["is_st"]),
            float(open_price),
            float(row["high"]),
            float(row["low"]),
            float(row["preclose"]) if row["preclose"] is not None else None,
        )
        if state:
            limit_states[day][instrument_id] = state

    dates = sorted(closes)
    if not dates:
        raise ValueError("区间内没有有效收盘价")

    fund_actions: list[ActionEvent] = []
    if funds:
        fund_actions = _merge_fund_series(
            repository, funds, dates, start, end, closes, opens, mode=fund_price_mode
        )

    universe_set = set(universe)
    actions: list[ActionEvent] = []
    for row in repository.load_actions_between(start, end).to_dict("records"):
        if row["instrument_id"] not in universe_set:
            continue
        actions.append(
            ActionEvent(
                ex_date=date.fromisoformat(str(row["ex_date"])[:10]),
                instrument_id=row["instrument_id"],
                cash_per_share=float(row["cash_per_share"]),
                share_ratio=float(row["share_ratio"]),
            )
        )
    actions.extend(fund_actions)

    benchmark_nav: dict[date, float] = {}
    benchmark_label = "策略股票池等权"
    if benchmark_code:
        index_nav = _index_benchmark_nav(
            repository, benchmark_code, dates, start, end, initial_cash
        )
        if len(index_nav) >= 2:
            benchmark_nav = index_nav
            benchmark_label = f"指数 {benchmark_code}"
    if not benchmark_nav:
        benchmark_nav = _equal_weight_benchmark(dates, closes, initial_cash)

    return _MarketData(
        dates=dates,
        opens=dict(opens),
        closes=dict(closes),
        actions=actions,
        limit_states=dict(limit_states),
        benchmark_nav=benchmark_nav,
        benchmark_label=benchmark_label,
        rebalance_dates=set(period_end_rebalance_dates(dates, frequency)),
    )


def _merge_fund_series(
    repository: SqliteRepository,
    funds: Mapping[str, str],
    dates: Sequence[date],
    start: date,
    end: date,
    closes: Mapping[date, dict[str, float]],
    opens: Mapping[date, dict[str, float]],
    mode: str = "market",
) -> list[ActionEvent]:
    """把替代基金的价格/净值并入行情；缺交易日按最近值前向填充。

    场内基金存在份额拆分，返回对应的公司行动事件交给引擎折算持仓。
    ``mode="nav"`` 时场内基金也只用累计净值，用于隔离折溢价变化。
    """
    actions: list[ActionEvent] = []
    for code, market in funds.items():
        series = _fund_levels(repository, code, market, start, end, mode=mode)
        if not series:
            continue
        actions.extend(_fund_split_actions(code, series))
        last: float | None = None
        for day in dates:
            value = series.get(day, last)
            if value is None:
                continue
            last = value
            closes[day][code] = value
            opens[day][code] = value
    return actions


SPLIT_MIN_RATIO = 1.5
SPLIT_TOLERANCE = 0.08


def _fund_split_actions(
    code: str, series: Mapping[date, float]
) -> list[ActionEvent]:
    """基金份额拆分没有公司行动表，按净值断崖识别并折算成送转事件。

    拆分日价格会跳到 1/k，用断崖倍数取整判定；交易日限制为 ±10%，
    正常的单日波动不会触发，只有拆分或份额折算会。
    """
    events: list[ActionEvent] = []
    ordered = sorted(series.items())
    for (_, prev_value), (day, value) in zip(ordered, ordered[1:]):
        ratio = prev_value / value
        if ratio < SPLIT_MIN_RATIO:
            continue
        shares = round(ratio)
        if shares < 2 or abs(ratio - shares) / shares > SPLIT_TOLERANCE:
            continue
        events.append(
            ActionEvent(ex_date=day, instrument_id=code, share_ratio=float(shares - 1))
        )
    return events


def _fund_levels(
    repository: SqliteRepository,
    code: str,
    market: str,
    start: date,
    end: date,
    mode: str = "market",
) -> dict[date, float]:
    """基金日频价格；场内 ETF 优先用场内价，缺价区间用累计净值按衔接点缩放补齐。

    ``mode="nav"`` 时忽略场内价，全程使用累计净值（缺失时退回单位净值），
    用于把折溢价变化从收益中剥离出来做口径复核。
    """
    nav_frame = repository.load_fund_nav(fund_code=code, start=start, end=end)
    navs = _frame_series(nav_frame, "accum_nav", "nav_date") or _frame_series(
        nav_frame, "unit_nav", "nav_date"
    )
    if market != "etf":
        return navs
    if mode == "nav":
        if navs:
            return navs
        return _frame_series(
            repository.load_fund_prices(fund_code=code, start=start, end=end),
            "close",
            "trade_date",
        )
    prices = _frame_series(
        repository.load_fund_prices(fund_code=code, start=start, end=end),
        "close",
        "trade_date",
    )
    if not prices:
        return navs
    if not navs:
        return prices
    first_price_day = min(prices)
    earlier = {day: value for day, value in navs.items() if day < first_price_day}
    if not earlier:
        return prices
    anchor = max(day for day in navs if day <= first_price_day)
    scale = prices[first_price_day] / navs[anchor]
    merged = {day: value * scale for day, value in earlier.items()}
    merged.update(prices)
    return merged


def _frame_series(
    frame: pd.DataFrame, value_column: str, date_column: str
) -> dict[date, float]:
    series: dict[date, float] = {}
    if frame is None or frame.empty:
        return series
    for row in frame.to_dict("records"):
        value = row.get(value_column)
        if value is None or not math.isfinite(float(value)) or float(value) <= 0:
            continue
        series[date.fromisoformat(str(row[date_column])[:10])] = float(value)
    return series


def _index_benchmark_nav(
    repository: SqliteRepository,
    code: str,
    dates: Sequence[date],
    start: date,
    end: date,
    initial: float,
) -> dict[date, float]:
    """外部指数基准：按策略交易日取最近一个可用收盘价，缺失日沿用前值。"""
    frame = repository.load_benchmark_daily(code, start, end)
    if frame.empty:
        return {}
    series = sorted(
        (date.fromisoformat(str(row["trade_date"])[:10]), float(row["close"]))
        for row in frame.to_dict("records")
    )
    nav: dict[date, float] = {}
    base: float | None = None
    pointer = 0
    last: float | None = None
    for day in dates:
        while pointer < len(series) and series[pointer][0] <= day:
            last = series[pointer][1]
            pointer += 1
        if last is None:
            continue
        if base is None:
            base = last
        nav[day] = initial * last / base
    return nav


def _equal_weight_benchmark(
    dates: Sequence[date], closes: dict[date, dict[str, float]], initial: float
) -> dict[date, float]:
    """股票池等权日再平衡基准，只使用两日都有价格的标的。"""
    nav: dict[date, float] = {}
    value = initial
    previous: dict[str, float] = {}
    for day in dates:
        prices = closes.get(day, {})
        returns = [
            prices[instrument_id] / previous[instrument_id] - 1.0
            for instrument_id in prices
            if instrument_id in previous and previous[instrument_id] > 0
        ]
        if returns:
            value *= 1.0 + statistics.mean(returns)
        nav[day] = value
        previous.update(prices)
    return nav
