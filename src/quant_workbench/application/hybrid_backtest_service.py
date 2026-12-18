"""个股—基金混合组合回测（M5-5D 后续）。

股票袖套与海外基金袖套按季度重新生成目标，T+1 开盘成交；股票与基金用
各自的成本模型（基金卖出免印花税），现金按目标权重之外的部分保留。
基准暂用沪深300，混合基准的基金侧留到汇率与跨市场对齐后接入。
"""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from .. import __version__
from ..data.repositories.sqlite_repo import SqliteRepository
from ..domain.backtest.calendar import Frequency
from ..domain.backtest.costs import CostModel, default_a_share_cost
from ..domain.backtest.engine import DEFAULT_REBALANCE_BAND, BacktestResult, run_backtest
from ..domain.performance import summarize
from ..domain.portfolio.execution import (
    ExecutionPlan,
    apply_capital_constraints,
    apply_etf_first,
)
from ..domain.strategy import TOL, StrategyConfig
from .backtest_service import prepare_market
from .execution_service import EXECUTION_MODES
from .fund_nav_service import is_exchange_fund
from .fx_service import MARKET_PAIRS, load_fx_series, to_cny_returns
from .hybrid_service import build_hybrid_portfolio, load_hybrid_notional
from .run_service import RunOutcome, latest_snapshot_id

DEFAULT_OUT_ROOT = "output/backtests_hybrid"
DEFAULT_BENCHMARK = "sh.000300"
OVERSEAS_BENCH_CODES = ("us.NDX", "us.INX", "us.NBI", "hk.HSI", "hk.HSTECH")

EXECUTION_MODE_NOTES: dict[str, str] = {
    "etf_first": (
        "执行版权重按 ETF 优先模式整手化：整条赛道先聚合成赛道 ETF，"
        "只对无 ETF 映射的赛道保留个股；理想权重列不做任何整手约束。"
    ),
    "downgrade": (
        "执行版权重在每个调仓日按本金整手化：不足 1 手的个股按赛道改配 ETF，"
        "没有映射的转现金；理想权重列不做任何整手约束。"
    ),
}


def execution_mode_note(mode: str | None) -> str:
    """执行线口径说明：随执行版 mode 变化，页面与报告共用。"""
    return EXECUTION_MODE_NOTES.get(
        str(mode or "downgrade"), EXECUTION_MODE_NOTES["downgrade"]
    )


CAVEATS = [
    "股票与基金共用 T+1 开盘成交与 100 股/份整手；股票卖出印花税按历史区间，基金卖出免印花税，申购赎回费未建模。",
    "基准暂用沪深300，基金袖套的指数基准留到汇率与跨市场交易日对齐后接入。",
    "海外基金袖套使用场内跨境 ETF，存在溢价与额度限制，回测未计冲击成本。",
    "目标权重在每个调仓日重新生成，现金按配置权重保留，不做主动择时。",
    "场内跨境 ETF 的行情自 2023-12 起才可用，此前基金袖套无法建仓，"
    "资金留在现金，2021—2023 年的收益会被显著稀释，读长区间年化时需注意。",
]


@dataclass(frozen=True)
class HybridBacktest:
    result: BacktestResult
    benchmark_nav: dict[date, float]
    benchmark_label: str
    metrics: dict[str, float | None]
    reconcile_diff: float = 0.0


def hybrid_fund_universe(repository: SqliteRepository) -> dict[str, str]:
    """混合组合可能用到的基金：场内走 fund_price、场外走 fund_nav。"""
    funds = repository.load_funds()
    mapping: dict[str, str] = {}
    for row in funds.to_dict("records"):
        code = str(row["fund_code"])
        name = str(row.get("name") or "")
        fund_type = str(row.get("fund_type") or "")
        mapping[code] = "etf" if is_exchange_fund(code, name, fund_type) else "otc"
    return mapping


def run_hybrid_backtest(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    start: date,
    end: date,
    *,
    initial_cash: float = 1_000_000.0,
    frequency: Frequency = "quarterly",
    benchmark_code: str | None = DEFAULT_BENCHMARK,
    stock_cost: CostModel | None = None,
    fund_cost: CostModel | None = None,
    fund_price_mode: str = "market",
    execution_notional: float | None = None,
    execution_mode: str = "downgrade",
    etf_map: Mapping[str, str] | None = None,
    _cache: dict[date, dict[str, float]] | None = None,
    _plans: dict[date, ExecutionPlan] | None = None,
) -> HybridBacktest:
    """混合组合回测；给定 `execution_notional` 时按执行本金整手化目标权重。"""
    market, universe, track_map, asset_types = _prepare_market(
        repository,
        start,
        end,
        initial_cash=initial_cash,
        frequency=frequency,
        benchmark_code=benchmark_code,
        fund_price_mode=fund_price_mode,
    )
    provider = _target_provider(
        repository,
        strategy,
        _cache if _cache is not None else {},
        market=market,
        universe=universe,
        track_map=track_map,
        execution_notional=execution_notional,
        execution_mode=execution_mode,
        etf_map=etf_map,
        plans=_plans,
    )
    executed = _run_engine(
        market,
        provider,
        initial_cash=initial_cash,
        stock_cost=stock_cost,
        fund_cost=fund_cost,
        asset_types=asset_types,
        extra_fund_codes=(etf_map or {}).values(),
    )
    benchmark_nav, benchmark_label = _benchmark(
        repository, strategy, market, start, end, initial_cash, benchmark_code
    )
    metrics = _metrics(executed, benchmark_nav)
    return HybridBacktest(
        result=executed,
        benchmark_nav=benchmark_nav,
        benchmark_label=benchmark_label,
        metrics=metrics,
        reconcile_diff=_reconcile(executed, market.closes),
    )


def compare_execution_impact(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    start: date,
    end: date,
    *,
    execution_notional: float,
    etf_map: Mapping[str, str],
    execution_mode: str = "downgrade",
    initial_cash: float = 1_000_000.0,
    theoretical_cash: float | None = None,
    frequency: Frequency = "quarterly",
    benchmark_code: str | None = DEFAULT_BENCHMARK,
    fund_price_mode: str = "market",
) -> ExecutionImpact:
    """同一策略跑两遍：理想目标权重 vs 按执行本金整手化后的权重。

    `theoretical_cash` 是理想组合的资金规模（默认 100 万，避免理想侧也被整手卡住），
    执行侧固定用 `execution_notional` 作为初始资金。
    """
    if execution_notional <= 0:
        raise ValueError("执行本金必须大于 0")
    if execution_mode not in EXECUTION_MODES:
        raise ValueError(f"未知执行模式：{execution_mode}")
    theory_cash = theoretical_cash or initial_cash
    market, universe, track_map, asset_types = _prepare_market(
        repository,
        start,
        end,
        initial_cash=theory_cash,
        frequency=frequency,
        benchmark_code=benchmark_code,
        fund_price_mode=fund_price_mode,
    )
    cache: dict[date, dict[str, float]] = {}
    plans: dict[date, ExecutionPlan] = {}
    theoretical = _run_engine(
        market,
        _target_provider(repository, strategy, cache),
        initial_cash=theory_cash,
        stock_cost=None,
        fund_cost=None,
        asset_types=asset_types,
        extra_fund_codes=(),
    )
    executed = _run_engine(
        market,
        _target_provider(
            repository,
            strategy,
            cache,
            market=market,
            universe=universe,
            track_map=track_map,
            execution_notional=execution_notional,
            execution_mode=execution_mode,
            etf_map=etf_map,
            plans=plans,
        ),
        initial_cash=execution_notional,
        stock_cost=None,
        fund_cost=None,
        asset_types=asset_types,
        extra_fund_codes=etf_map.values(),
    )
    theory_benchmark, benchmark_label = _benchmark(
        repository, strategy, market, start, end, theory_cash, benchmark_code
    )
    real_benchmark, _ = _benchmark(
        repository, strategy, market, start, end, execution_notional, benchmark_code
    )
    theoretical_metrics = _metrics(theoretical, theory_benchmark)
    executed_metrics = _metrics(executed, real_benchmark)
    theory = HybridBacktest(
        result=theoretical,
        benchmark_nav=theory_benchmark,
        benchmark_label=benchmark_label,
        metrics=theoretical_metrics,
        reconcile_diff=_reconcile(theoretical, market.closes),
    )
    real = HybridBacktest(
        result=executed,
        benchmark_nav=real_benchmark,
        benchmark_label=benchmark_label,
        metrics=executed_metrics,
        reconcile_diff=_reconcile(executed, market.closes),
    )
    rows = _comparison_rows(theory, real)
    return ExecutionImpact(
        theoretical=theory,
        executed=real,
        rows=rows,
        plans=plans,
        notional=execution_notional,
        mode=execution_mode,
    )


@dataclass(frozen=True)
class ExecutionImpact:
    """理想组合与执行组合的对照结果。"""

    theoretical: HybridBacktest
    executed: HybridBacktest
    rows: list[dict[str, Any]]
    plans: dict[date, ExecutionPlan]
    notional: float
    mode: str = "downgrade"

    def to_dict(self) -> dict[str, Any]:
        return {
            "notional": self.notional,
            "mode": self.mode,
            "rows": self.rows,
            "plans": [
                {"signal_date": day.isoformat(), **plan.to_dict()}
                for day, plan in sorted(self.plans.items())
            ],
        }


COMPARISON_METRICS: tuple[tuple[str, str, bool], ...] = (
    ("annualized_return", "年化收益", True),
    ("annualized_volatility", "年化波动", True),
    ("sharpe", "夏普", False),
    ("max_drawdown", "最大回撤", True),
    ("calmar", "卡玛", False),
    ("annualized_turnover", "年化单边换手", False),
    ("cost_ratio", "成本占比", True),
    ("excess_annualized", "超额年化", True),
    ("information_ratio", "信息比率", False),
    ("average_cash_ratio", "平均现金占比", True),
)


def _prepare_market(
    repository: SqliteRepository,
    start: date,
    end: date,
    *,
    initial_cash: float,
    frequency: Frequency,
    benchmark_code: str | None,
    fund_price_mode: str,
):
    memberships = repository.load_track_memberships()
    universe = sorted({item.instrument_id for item in memberships})
    track_map = {item.instrument_id: item.track_id for item in memberships}
    funds = hybrid_fund_universe(repository)
    market = prepare_market(
        repository,
        universe,
        start,
        end,
        frequency=frequency,
        benchmark_code=benchmark_code,
        initial_cash=initial_cash,
        funds=funds,
        fund_price_mode=fund_price_mode,
    )
    asset_types = {code: "stock" for code in universe}
    asset_types.update({code: "fund" for code in funds})
    return market, frozenset(universe), track_map, asset_types


def _target_provider(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    cache: dict[date, dict[str, float]],
    *,
    market=None,
    universe: frozenset[str] = frozenset(),
    track_map: Mapping[str, str] | None = None,
    execution_notional: float | None = None,
    execution_mode: str = "downgrade",
    etf_map: Mapping[str, str] | None = None,
    plans: dict[date, ExecutionPlan] | None = None,
):
    def provider(signal_date: date) -> dict[str, float]:
        targets = cache.get(signal_date)
        if targets is None:
            portfolio = build_hybrid_portfolio(repository, strategy, as_of=signal_date)
            weights: dict[str, float] = {}
            weights.update(portfolio.stock_weights)
            weights.update(portfolio.a_fund_weights)
            weights.update(portfolio.overseas_fund_weights)
            targets = {code: weight for code, weight in weights.items() if weight > TOL}
            cache[signal_date] = targets
        if not execution_notional or market is None:
            return targets
        prices = _closes_on(market.closes, market.dates, signal_date)
        if execution_mode == "etf_first":
            # 执行线跟随执行版的 ETF 优先模式；参数与 execution_service 一致。
            plan = apply_etf_first(
                targets,
                prices=prices,
                stock_codes=universe,
                tracks=track_map or {},
                etf_map=etf_map or {},
                notional=execution_notional,
            )
        else:
            plan = apply_capital_constraints(
                targets,
                prices=prices,
                stock_codes=universe,
                tracks=track_map or {},
                etf_map=etf_map or {},
                notional=execution_notional,
            )
        if plans is not None:
            plans[signal_date] = plan
        return plan.weights

    return provider


def _closes_on(
    closes: Mapping[date, Mapping[str, float]],
    dates: Sequence[date],
    day: date,
) -> Mapping[str, float]:
    picked: date | None = None
    for candidate in dates:
        if candidate > day:
            break
        picked = candidate
    if picked is None:
        return {}
    return closes.get(picked, {})


def _run_engine(
    market,
    provider,
    *,
    initial_cash: float,
    stock_cost: CostModel | None,
    fund_cost: CostModel | None,
    asset_types: Mapping[str, str],
    extra_fund_codes,
) -> BacktestResult:
    types = dict(asset_types)
    for code in extra_fund_codes:
        types.setdefault(code, "fund")
    return run_backtest(
        market.dates,
        market.opens,
        market.closes,
        market.actions,
        provider,
        market.rebalance_dates,
        initial_cash=initial_cash,
        cost=stock_cost or default_a_share_cost(),
        cost_buffer=0.01,
        limit_states=market.limit_states,
        rebalance_band=DEFAULT_REBALANCE_BAND,
        asset_types=types,
        asset_costs={
            "fund": fund_cost or CostModel(stamp_duty_rate=0.0, min_commission=0.0)
        },
    )


def _benchmark(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    market,
    start: date,
    end: date,
    initial_cash: float,
    benchmark_code: str | None,
):
    benchmark_nav, benchmark_label = policy_benchmark_nav(
        repository,
        strategy,
        market.dates,
        start,
        end,
        initial_cash,
        stock_benchmark=benchmark_code or DEFAULT_BENCHMARK,
    )
    if not benchmark_nav:
        return market.benchmark_nav, market.benchmark_label
    return benchmark_nav, benchmark_label


def _metrics(result: BacktestResult, benchmark_nav: Mapping[date, float]):
    metrics = summarize(
        result.nav,
        [(trade.quantity * trade.price, trade.fee) for trade in result.trades],
        benchmark_nav,
    )
    metrics["average_cash_ratio"] = _average_cash_ratio(result)
    return metrics


def _average_cash_ratio(result: BacktestResult) -> float:
    ratios = [
        cash / nav
        for day, cash in result.cash_series.items()
        if (nav := result.nav.get(day)) and nav > 0
    ]
    return sum(ratios) / len(ratios) if ratios else 0.0


def _comparison_rows(theory: HybridBacktest, real: HybridBacktest) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for key, label, is_pct in COMPARISON_METRICS:
        before = theory.metrics.get(key)
        after = real.metrics.get(key)
        diff = (
            None
            if before is None or after is None
            else float(after) - float(before)
        )
        rows.append(
            {
                "metric": key,
                "label": label,
                "theoretical": None if before is None else float(before),
                "executed": None if after is None else float(after),
                "diff": diff,
                "is_pct": is_pct,
            }
        )
    return rows


def policy_benchmark_nav(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    dates: Sequence[date],
    start: date,
    end: date,
    initial_cash: float,
    stock_benchmark: str = DEFAULT_BENCHMARK,
) -> tuple[dict[date, float], str]:
    """政策基准：股票袖套用 A 股指数，海外袖套用基金池覆盖的海外指数等权。"""
    hybrid = strategy.hybrid
    stock_returns = _index_returns(repository, stock_benchmark, dates, start, end)
    overseas: list[dict[date, float]] = []
    used: list[str] = []
    for code in OVERSEAS_BENCH_CODES:
        returns = _index_returns(repository, code, dates, start, end)
        if not returns:
            continue
        pair = MARKET_PAIRS.get(code.split(".")[0])
        if pair:
            fx = load_fx_series(repository, pair, start, end)
            if fx:
                returns = to_cny_returns(returns, fx)
        overseas.append(returns)
        used.append(code)
    if not stock_returns or not overseas:
        return {}, ""
    nav: dict[date, float] = {}
    value = initial_cash
    for day in dates:
        fund_return = sum(
            series.get(day, 0.0) for series in overseas
        ) / float(len(overseas))
        daily = (
            hybrid.stock_sleeve * stock_returns.get(day, 0.0)
            + hybrid.overseas_fund_sleeve * fund_return
        )
        value *= 1.0 + daily
        nav[day] = value
    label = (
        f"混合基准：{stock_benchmark} × {hybrid.stock_sleeve:.0%} + "
        f"{'、'.join(used)} 等权 × {hybrid.overseas_fund_sleeve:.0%}"
    )
    return nav, label


def _index_returns(
    repository: SqliteRepository,
    code: str,
    dates: Sequence[date],
    start: date,
    end: date,
) -> dict[date, float]:
    frame = repository.load_benchmark_daily(code, start, end)
    if frame.empty:
        return {}
    series = {
        date.fromisoformat(str(row["trade_date"])[:10]): float(row["close"])
        for row in frame.to_dict("records")
    }
    returns: dict[date, float] = {}
    last: float | None = None
    for day in dates:
        close = series.get(day)
        if close is None:
            continue
        if last is not None and last > 0:
            returns[day] = close / last - 1.0
        last = close
    return returns


def run_hybrid_backtest_and_archive(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    start: date,
    end: date,
    *,
    initial_cash: float = 1_000_000.0,
    frequency: Frequency = "quarterly",
    benchmark_code: str | None = DEFAULT_BENCHMARK,
    out_root: str | Path = DEFAULT_OUT_ROOT,
    strategy_source: str = "",
    fund_price_mode: str = "market",
    execution_notional: float | None = None,
    execution_mode: str = "downgrade",
    etf_map: Mapping[str, str] | None = None,
) -> RunOutcome:
    if end <= start:
        raise ValueError("结束日期必须晚于开始日期")
    if execution_mode not in EXECUTION_MODES:
        raise ValueError(f"未知执行模式：{execution_mode}")
    config_json = strategy.model_dump_json(indent=2)
    digest = hashlib.sha256(
        f"hybrid{config_json}{start}{end}{frequency}{fund_price_mode}"
        f"{execution_notional}{execution_mode}{sorted((etf_map or {}).items())}".encode()
    ).hexdigest()[:8]
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    run_id = f"hb_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(f"混合组合回测 {run_id}\n", encoding="utf-8")
    snapshot_id = latest_snapshot_id()

    repository.save_research_run(
        run_id=run_id,
        run_type="hybrid_backtest",
        status="running",
        strategy_id=strategy.strategy_id,
        strategy_version=strategy.version,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        config_json=config_json,
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=snapshot_id,
        code_version=__version__,
        log_path=str(log_path),
        started_at=_stamp(),
    )

    try:
        impact: ExecutionImpact | None = None
        if execution_notional:
            impact = compare_execution_impact(
                repository,
                strategy,
                start,
                end,
                execution_notional=execution_notional,
                etf_map=etf_map or {},
                execution_mode=execution_mode,
                initial_cash=initial_cash,
                frequency=frequency,
                benchmark_code=benchmark_code,
                fund_price_mode=fund_price_mode,
            )
            report = impact.executed
        else:
            report = run_hybrid_backtest(
                repository,
                strategy,
                start,
                end,
                initial_cash=initial_cash,
                frequency=frequency,
                benchmark_code=benchmark_code,
                fund_price_mode=fund_price_mode,
            )
        result = report.result
        nav = sorted(result.nav.items())
        benchmark = sorted(report.benchmark_nav.items())
        _write_csv(out_dir / "nav.csv", ["date", "nav"], [
            [day.isoformat(), f"{value:.2f}"] for day, value in nav
        ])
        _write_csv(out_dir / "benchmark.csv", ["date", "nav"], [
            [day.isoformat(), f"{value:.2f}"] for day, value in benchmark
        ])
        _write_csv(
            out_dir / "trades.csv",
            ["date", "instrument_id", "side", "quantity", "price", "fee"],
            [
                [
                    trade.trade_date.isoformat(),
                    trade.instrument_id,
                    trade.side.value,
                    f"{trade.quantity:.0f}",
                    f"{trade.price:.4f}",
                    f"{trade.fee:.2f}",
                ]
                for trade in result.trades
            ],
        )
        _write_csv(
            out_dir / "cash.csv",
            ["date", "cash"],
            [
                [day.isoformat(), f"{value:.2f}"]
                for day, value in sorted(result.cash_series.items())
            ],
        )
        _write_positions(out_dir / "positions.csv", result)
        metrics = dict(report.metrics)
        metrics.update(
            {
                "initial_cash": float(
                    impact.notional if impact is not None else initial_cash
                ),
                "final_nav": float(nav[-1][1]),
                "final_cash": float(result.final_cash),
                "benchmark_label": report.benchmark_label,
                "benchmark_code": benchmark_code or "",
                "frequency": frequency,
                "reconcile_diff": float(report.reconcile_diff),
                "fund_price_mode": fund_price_mode,
                "execution_notional": None if impact is None else float(impact.notional),
                "execution_mode": execution_mode,
            }
        )
        if impact is not None:
            metrics.update(
                {
                    "theory_annualized_return": impact.theoretical.metrics.get(
                        "annualized_return"
                    ),
                    "theory_max_drawdown": impact.theoretical.metrics.get("max_drawdown"),
                    "annualized_gap": _metric_diff(
                        impact.theoretical, impact.executed, "annualized_return"
                    ),
                    "max_drawdown_gap": _metric_diff(
                        impact.theoretical, impact.executed, "max_drawdown"
                    ),
                }
            )
            theory_nav = sorted(impact.theoretical.result.nav.items())
            _write_csv(
                out_dir / "theory_nav.csv",
                ["date", "nav"],
                [[day.isoformat(), f"{value:.2f}"] for day, value in theory_nav],
            )
            (out_dir / "theory_metrics.json").write_text(
                json.dumps(dict(impact.theoretical.metrics), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            (out_dir / "comparison.json").write_text(
                json.dumps(impact.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            _write_csv(
                out_dir / "comparison.csv",
                ["metric", "label", "theoretical", "executed", "diff"],
                [
                    [
                        row["metric"],
                        row["label"],
                        "" if row["theoretical"] is None else f"{row['theoretical']:.6f}",
                        "" if row["executed"] is None else f"{row['executed']:.6f}",
                        "" if row["diff"] is None else f"{row['diff']:.6f}",
                    ]
                    for row in impact.rows
                ],
            )
        (out_dir / "metrics.json").write_text(
            json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (out_dir / "config.json").write_text(config_json, encoding="utf-8")
        (out_dir / "report.md").write_text(
            _render_report(strategy, run_id, start, end, metrics, result, impact),
            encoding="utf-8",
        )
        repository.update_research_run(
            run_id,
            status="completed",
            summary_json=json.dumps(metrics, ensure_ascii=False),
            finished_at=_stamp(),
        )
        return RunOutcome(
            run_id=run_id,
            run_type="hybrid_backtest",
            status="completed",
            out_dir=out_dir,
            summary=metrics,
        )
    except Exception as exc:  # noqa: BLE001 - 失败要落库并保留日志
        message = str(exc) or exc.__class__.__name__
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[FAIL] {message}\n")
        repository.update_research_run(
            run_id,
            status="failed",
            summary_json="{}",
            error_message=message,
            finished_at=_stamp(),
        )
        return RunOutcome(
            run_id=run_id,
            run_type="hybrid_backtest",
            status="failed",
            out_dir=out_dir,
            error=message,
        )


PLAN_CAVEATS = [
    "目标权重来自指定混合组合方案，区间内只按该固定目标再平衡，不做任何选股。",
    "股票与基金共用 T+1 开盘成交与 100 股/份整手；股票卖出印花税按历史区间，基金卖出免印花税，申购赎回费未建模。",
    "方案现金权重保留为现金；基金在缺行情的期间无法建仓，资金以现金体现，长区间年化会被稀释。",
    "海外基金袖套使用场内跨境 ETF，存在溢价与额度限制，回测未计冲击成本。",
]


def load_plan_targets(path: Path) -> tuple[dict[str, float], float]:
    """读取混合组合方案，合成固定目标权重；现金单列返回。"""
    if not path.is_file():
        raise ValueError(f"混合组合结果文件不存在：{path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    sleeve_keys = ("stock_weights", "a_fund_weights", "overseas_fund_weights")
    missing = [key for key in sleeve_keys if not isinstance(payload.get(key), dict)]
    weights: dict[str, float] = {}
    for key in sleeve_keys:
        for code, weight in (payload.get(key) or {}).items():
            value = float(weight or 0.0)
            if value > TOL:
                weights[str(code)] = weights.get(str(code), 0.0) + value
    if not weights:
        if len(missing) == len(sleeve_keys):
            raise ValueError(
                f"混合组合缺少目标权重字段：{', '.join(missing)}（{path}）"
            )
        raise ValueError("混合组合没有股票或基金目标权重")
    if payload.get("cash_weight") is None:
        return weights, max(0.0, 1.0 - sum(weights.values()))
    cash = float(payload.get("cash_weight") or 0.0)
    total = sum(weights.values()) + cash
    if abs(total - 1.0) > 0.05:
        raise ValueError(
            f"混合组合目标权重合计异常：股票与基金 {sum(weights.values()):.4f} + "
            f"现金 {cash:.4f} = {total:.4f}（{path}）"
        )
    return weights, cash


def run_hybrid_plan_backtest_and_archive(
    repository: SqliteRepository,
    hybrid_run_id: str,
    start: date,
    *,
    end: date | None = None,
    initial_cash: float | None = None,
    frequency: Frequency = "quarterly",
    benchmark_code: str | None = DEFAULT_BENCHMARK,
    out_root: str | Path = DEFAULT_OUT_ROOT,
    fund_price_mode: str = "market",
) -> RunOutcome:
    """按指定混合组合方案的固定目标权重做定期再平衡回测（不重新选股）。"""
    record = repository.load_research_run(hybrid_run_id)
    if record is None or record.get("run_type") != "hybrid_portfolio":
        raise ValueError(f"混合组合不存在：{hybrid_run_id}")
    if record.get("status") != "completed":
        raise ValueError(f"混合组合未完成：{hybrid_run_id}")
    if initial_cash is None:
        initial_cash, notional_source = load_hybrid_notional(repository, hybrid_run_id)
    else:
        notional_source = "manual"
    if initial_cash <= 0:
        raise ValueError("初始资金必须大于 0")
    target_weights, cash_target = load_plan_targets(
        Path(str(record["output_dir"])) / "hybrid_portfolio.json"
    )
    if end is None:
        trade_dates = repository.load_trade_dates()
        if trade_dates.empty:
            raise ValueError("本地没有行情数据，无法回测")
        end = date.fromisoformat(str(trade_dates["trade_date"].max())[:10])
    if end <= start:
        raise ValueError("结束日期必须晚于开始日期")

    config = {
        "target_run_id": hybrid_run_id,
        "initial_cash": float(initial_cash),
        "initial_cash_source": notional_source,
        "frequency": frequency,
        "benchmark_code": benchmark_code or "",
        "fund_price_mode": fund_price_mode,
        "cash_target": cash_target,
        "target_weights": target_weights,
    }
    config_json = json.dumps(config, ensure_ascii=False, indent=2)
    digest = hashlib.sha256(
        f"plan{hybrid_run_id}{start}{end}{initial_cash}{frequency}"
        f"{benchmark_code or ''}{fund_price_mode}".encode()
    ).hexdigest()[:8]
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    run_id = f"hbp_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(
        f"方案回测 {run_id}\n目标方案 {hybrid_run_id}\n"
        f"区间 {start} ~ {end}\n初始资金 {initial_cash:,.0f}"
        f"（{_cash_source_text(notional_source)}）\n",
        encoding="utf-8",
    )
    snapshot_id = latest_snapshot_id()

    repository.save_research_run(
        run_id=run_id,
        run_type="hybrid_backtest",
        status="running",
        strategy_id="hybrid_plan",
        strategy_version=__version__,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        config_json=config_json,
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=snapshot_id,
        code_version=__version__,
        log_path=str(log_path),
        started_at=_stamp(),
    )

    try:
        funds = hybrid_fund_universe(repository)
        stocks = [code for code in target_weights if code not in funds]
        if not stocks:
            raise ValueError("目标方案没有股票持仓，无法回测")
        market = prepare_market(
            repository,
            stocks,
            start,
            end,
            frequency=frequency,
            benchmark_code=benchmark_code,
            initial_cash=initial_cash,
            funds=funds,
            fund_price_mode=fund_price_mode,
        )
        asset_types = {
            code: ("fund" if code in funds else "stock") for code in target_weights
        }

        def provider(_signal_date: date) -> dict[str, float]:
            return target_weights

        result = _run_engine(
            market,
            provider,
            initial_cash=initial_cash,
            stock_cost=None,
            fund_cost=None,
            asset_types=asset_types,
            extra_fund_codes=(),
        )
        benchmark = sorted(market.benchmark_nav.items())
        metrics = _metrics(result, market.benchmark_nav)
        nav = sorted(result.nav.items())
        metrics.update(
            {
                "initial_cash": float(initial_cash),
                "final_nav": float(nav[-1][1]),
                "final_cash": float(result.final_cash),
                "benchmark_label": market.benchmark_label,
                "benchmark_code": benchmark_code or "",
                "frequency": frequency,
                "reconcile_diff": float(_reconcile(result, market.closes)),
                "fund_price_mode": fund_price_mode,
                "target_run_id": hybrid_run_id,
                "cash_target": cash_target,
                "initial_cash_source": notional_source or "",
            }
        )
        _write_csv(
            out_dir / "nav.csv",
            ["date", "nav"],
            [[day.isoformat(), f"{value:.2f}"] for day, value in nav],
        )
        _write_csv(
            out_dir / "benchmark.csv",
            ["date", "nav"],
            [[day.isoformat(), f"{value:.2f}"] for day, value in benchmark],
        )
        _write_csv(
            out_dir / "cash.csv",
            ["date", "cash"],
            [
                [day.isoformat(), f"{value:.2f}"]
                for day, value in sorted(result.cash_series.items())
            ],
        )
        _write_csv(
            out_dir / "trades.csv",
            ["date", "instrument_id", "side", "quantity", "price", "fee"],
            [
                [
                    trade.trade_date.isoformat(),
                    trade.instrument_id,
                    trade.side.value,
                    f"{trade.quantity:.0f}",
                    f"{trade.price:.4f}",
                    f"{trade.fee:.2f}",
                ]
                for trade in result.trades
            ],
        )
        _write_positions(out_dir / "positions.csv", result)
        (out_dir / "metrics.json").write_text(
            json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (out_dir / "config.json").write_text(config_json, encoding="utf-8")
        (out_dir / "report.md").write_text(
            _render_plan_report(
                run_id,
                hybrid_run_id,
                start,
                end,
                metrics,
                target_weights,
                cash_target,
            ),
            encoding="utf-8",
        )
        repository.update_research_run(
            run_id,
            status="completed",
            summary_json=json.dumps(metrics, ensure_ascii=False),
            finished_at=_stamp(),
        )
        return RunOutcome(
            run_id=run_id,
            run_type="hybrid_backtest",
            status="completed",
            out_dir=out_dir,
            summary=metrics,
        )
    except Exception as exc:  # noqa: BLE001 - 失败要落库并保留日志
        message = str(exc) or exc.__class__.__name__
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[FAIL] {message}\n")
        repository.update_research_run(
            run_id,
            status="failed",
            summary_json="{}",
            error_message=message,
            finished_at=_stamp(),
        )
        return RunOutcome(
            run_id=run_id,
            run_type="hybrid_backtest",
            status="failed",
            out_dir=out_dir,
            error=message,
        )


def _cash_source_text(source: Any) -> str:
    if not source:
        return "方案未记录本金，按 10 万计"
    if source == "manual":
        return "手动指定"
    return f"来自 {source}"


def _render_plan_report(
    run_id: str,
    target_run_id: str,
    start: date,
    end: date,
    metrics: Mapping[str, float | None],
    target_weights: Mapping[str, float],
    cash_target: float,
) -> str:
    lines = [
        f"# 方案回测 {run_id}",
        "",
        f"- 目标方案：`{target_run_id}`（固定目标权重，区间内只再平衡、不重新选股）",
        f"- 区间：{start.isoformat()} ~ {end.isoformat()}；"
        f"调仓频率：{metrics.get('frequency')}",
        f"- 初始资金：{float(metrics.get('initial_cash') or 0):,.0f} 元"
        f"（{_cash_source_text(metrics.get('initial_cash_source'))}）；"
        f"期末净值：{float(metrics.get('final_nav') or 0):,.0f} 元",
        "",
        "## 关键指标",
        "",
        f"- 年化收益：{_metric_text(metrics.get('annualized_return'), True, True)}；"
        f"年化波动：{_metric_text(metrics.get('annualized_volatility'), True)}；"
        f"夏普：{_metric_text(metrics.get('sharpe'), False)}",
        f"- 最大回撤：{_metric_text(metrics.get('max_drawdown'), True)}；"
        f"相对基准年化：{_metric_text(metrics.get('excess_annualized'), True, True)}；"
        f"信息比率：{_metric_text(metrics.get('information_ratio'), False)}",
        f"- 平均现金占比：{_metric_text(metrics.get('average_cash_ratio'), True)}；"
        f"期末现金：{float(metrics.get('final_cash') or 0):,.0f} 元",
        "",
        "## 目标权重",
        "",
        "| 代码 | 目标权重 |",
        "| --- | --- |",
    ]
    for code, weight in sorted(target_weights.items(), key=lambda item: -item[1]):
        lines.append(f"| {code} | {weight:.2%} |")
    lines.append(f"| 现金 | {cash_target:.2%} |")
    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in PLAN_CAVEATS)
    lines.extend(
        [
            f"- 数据对账差异 {float(metrics.get('reconcile_diff') or 0):.2f} 元"
            "（目标权重在成交日的整手与开盘价偏差）。",
            "",
        ]
    )
    return "\n".join(lines)


def _metric_diff(theory: HybridBacktest, real: HybridBacktest, key: str) -> float | None:
    before = theory.metrics.get(key)
    after = real.metrics.get(key)
    if before is None or after is None:
        return None
    return float(after) - float(before)


def _metric_text(value: float | None, is_pct: bool, sign: bool = False) -> str:
    if value is None:
        return "—"
    if is_pct:
        return f"{value:+.2%}" if sign else f"{value:.2%}"
    return f"{value:+.2f}" if sign else f"{value:.2f}"


def _render_report(
    strategy: StrategyConfig,
    run_id: str,
    start: date,
    end: date,
    metrics: dict[str, Any],
    result: BacktestResult,
    impact: ExecutionImpact | None = None,
) -> str:
    def pct(key: str) -> str:
        value = metrics.get(key)
        return "—" if value is None else f"{value:.2%}"

    def num(key: str) -> str:
        value = metrics.get(key)
        return "—" if value is None else f"{value:.2f}"

    price_mode = str(metrics.get("fund_price_mode") or "market")
    price_label = (
        "累计净值（不含折溢价）"
        if price_mode == "nav"
        else "场内价（含折溢价变化）"
    )
    price_caveat = (
        "场内 ETF 全程使用累计净值，折溢价变化不计入收益，用于隔离溢价影响。"
        if price_mode == "nav"
        else "场内 ETF 用场内收盘价；2024 年前缺价区间用累计净值按衔接点缩放，"
        "跨口径切换会把溢价扩张计入收益，需与 nav 口径对照阅读。"
    )

    lines = [
        f"# 混合组合回测报告（{run_id}）",
        "",
        f"- 方案：{strategy.name}（{strategy.strategy_id} v{strategy.version}）",
        f"- 区间：{start.isoformat()} ~ {end.isoformat()}",
        f"- 年化：{pct('annualized_return')}　波动：{pct('annualized_volatility')}"
        f"　夏普：{num('sharpe')}",
        f"- 最大回撤：{pct('max_drawdown')}　单边换手：{num('annualized_turnover')}"
        f"　成本：{pct('cost_ratio')}",
        f"- 超额年化：{pct('excess_annualized')}　信息比率：{num('information_ratio')}",
        f"- 成交 {len(result.trades)} 笔，期末现金 {result.final_cash:,.2f}",
        f"- 逐日对账最大偏差：{metrics.get('reconcile_diff', 0.0):,.4f} 元"
        "（现金 + 持仓市值 = 净值）",
        f"- 基金价格口径：{price_label}",
        "",
    ]
    if impact is not None:
        lines.extend(
            [
                f"## 执行版对照（本金 {impact.notional:,.0f} 元）",
                "",
                "| 指标 | 理想权重 | 执行权重 | 差异 |",
                "|---|---:|---:|---:|",
            ]
        )
        for row in impact.rows:
            lines.append(
                f"| {row['label']} | {_metric_text(row['theoretical'], row['is_pct'])} | "
                f"{_metric_text(row['executed'], row['is_pct'])} | "
                f"{_metric_text(row['diff'], row['is_pct'], sign=True)} |"
            )
        lines.append("")
        lines.append(f"- {execution_mode_note(impact.mode)}")
        if impact.plans:
            last_day, last_plan = sorted(impact.plans.items())[-1]
            lines.append(
                f"- 最近调仓日 {last_day.isoformat()}：改配 ETF {len(last_plan.moved)} 只个股，"
                f"转现金 {sum(last_plan.dropped.values()):.2%}，"
                f"期末现金占比 {last_plan.cash:.2%}。"
            )
        lines.append("")
    lines.extend(["## 口径与局限", ""])
    lines.extend(f"- {item}" for item in CAVEATS)
    lines.append(f"- {price_caveat}")
    return "\n".join(lines) + "\n"


def _write_csv(path: Path, header: Sequence[str], rows: Sequence[Sequence[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _write_positions(path: Path, result: BacktestResult) -> None:
    rows = [
        [day.isoformat(), instrument_id, f"{quantity:.0f}"]
        for day, positions in sorted(result.positions_series.items())
        for instrument_id, quantity in sorted(positions.items())
        if quantity > 0
    ]
    _write_csv(path, ["date", "instrument_id", "quantity"], rows)


def _reconcile(
    result: BacktestResult, closes: Mapping[date, Mapping[str, float]]
) -> float:
    """逐日核对：现金 + 持仓市值 与净值应完全一致，返回最大偏差。"""
    worst = 0.0
    for day, positions in result.positions_series.items():
        prices = closes.get(day, {})
        held = {code: qty for code, qty in positions.items() if qty > 0}
        if any(code not in prices for code in held):
            # 缺当日价格时引擎会用最近收盘，这里直接跳过该日，避免误报偏差。
            continue
        total = result.cash_series.get(day, 0.0)
        total += sum(quantity * prices[code] for code, quantity in held.items())
        nav = result.nav.get(day)
        if nav is None:
            continue
        worst = max(worst, abs(total - nav))
    return worst


def _stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
