"""风险叠加 what-if 回测：极端估值与下行波动门槛。

复用同一份选股结果与回测引擎，只在目标组合层做剔除或权重调制；
不改默认配置，也不把试验结果写回策略。所有阈值都按信号日之前的数据计算。
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from .. import __version__
from ..data.repositories.sqlite_repo import SqliteRepository
from ..domain.backtest.calendar import Frequency
from ..domain.performance import summarize
from ..domain.portfolio.constraints import build_target_portfolio
from ..domain.selection.membership import primary_memberships
from ..domain.strategy import StrategyConfig
from .backtest_service import StrategyBacktest, run_variant_backtests
from .research_service import SelectionResult
from .run_service import RunOutcome, latest_snapshot_id
from .valuation_service import MIN_OBSERVATIONS, ttm_eps

EXTREME_PERCENTILE = 0.90
DOWNSIDE_QUANTILE = 0.80
CAVEATS = [
    "what-if 只改变目标组合的剔除与权重调制，不改默认配置、不生成交易指令。",
    "估值分位用信号日之前已公告财务与当日收盘价计算，历史分位不含当前时点；至少 8 个有效历史季度，不足时不剔除。",
    "下行波动用信号日前 120 个交易日负收益均方根；横截面最高分位为门槛，样本不足 60 日时不剔除。",
    "回测仍使用当前赛道归属回溯历史，存在前视与幸存者偏差；结果只作机制验证。",
    "单一路径的回测差异不构成统计显著性；需要样本外和滚动起点复核后再决定是否接入。",
]


@dataclass(frozen=True)
class OverlayVariant:
    label: str
    note: str
    exclude_extreme_valuation: bool = False
    halve_extreme_valuation: bool = False
    downside_gate: bool = False


VARIANTS: tuple[OverlayVariant, ...] = (
    OverlayVariant("基线", "默认选股与组合约束"),
    OverlayVariant(
        "极端估值剔除",
        "PE 或 PB 历史分位达到阈值时不进入组合",
        exclude_extreme_valuation=True,
    ),
    OverlayVariant(
        "极端估值减半",
        "极端估值个股权重乘 0.5，赛道内重新归一",
        halve_extreme_valuation=True,
    ),
    OverlayVariant(
        "下行波动门槛",
        "下行波动横截面最高分位不进入组合",
        downside_gate=True,
    ),
    OverlayVariant(
        "估值+波动叠加",
        "同时剔除极端估值与高下行波动",
        exclude_extreme_valuation=True,
        downside_gate=True,
    ),
)


@dataclass
class OverlayRow:
    label: str
    note: str
    total_return: float | None
    annualized_return: float | None
    sharpe: float | None
    max_drawdown: float | None
    information_ratio: float | None
    annualized_turnover: float | None
    cost_ratio: float | None
    affected_events: int = 0
    average_affected: float = 0.0
    delta_annualized: float | None = None
    delta_max_drawdown: float | None = None
    delta_turnover: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "note": self.note,
            "total_return": self.total_return,
            "annualized_return": self.annualized_return,
            "sharpe": self.sharpe,
            "max_drawdown": self.max_drawdown,
            "information_ratio": self.information_ratio,
            "annualized_turnover": self.annualized_turnover,
            "cost_ratio": self.cost_ratio,
            "affected_events": self.affected_events,
            "average_affected": self.average_affected,
            "delta_annualized": self.delta_annualized,
            "delta_max_drawdown": self.delta_max_drawdown,
            "delta_turnover": self.delta_turnover,
        }


@dataclass
class OverlayResult:
    start: date
    end: date
    frequency: str
    extreme_percentile: float = EXTREME_PERCENTILE
    downside_quantile: float = DOWNSIDE_QUANTILE
    rebalances: int = 0
    rows: list[OverlayRow] = field(default_factory=list)
    takeaway: str = ""
    rolling_rows: list[dict[str, Any]] = field(default_factory=list)
    split_rows: list[dict[str, Any]] = field(default_factory=list)
    verdict: str = ""
    caveats: list[str] = field(default_factory=lambda: list(CAVEATS))

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "frequency": self.frequency,
            "thresholds": {
                "extreme": self.extreme_percentile,
                "downside_quantile": self.downside_quantile,
            },
            "rebalances": self.rebalances,
            "rows": [item.to_dict() for item in self.rows],
            "takeaway": self.takeaway,
            "rolling_rows": self.rolling_rows,
            "split_rows": self.split_rows,
            "verdict": self.verdict,
            "caveats": self.caveats,
        }


@dataclass(frozen=True)
class _OverlayFlag:
    valuation_percentile: float | None
    downside_percentile: float | None


def run_overlay_whatif(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    start: date,
    end: date,
    *,
    frequency: Frequency = "quarterly",
    benchmark_code: str | None = "sh.000300",
    extreme_percentile: float = EXTREME_PERCENTILE,
    downside_quantile: float = DOWNSIDE_QUANTILE,
    min_observations: int = MIN_OBSERVATIONS,
    variant_labels: tuple[str, ...] | None = None,
    include_slices: bool = False,
) -> OverlayResult:
    if not 0.0 < extreme_percentile < 1.0:
        raise ValueError("极端估值阈值必须在 (0, 1) 之间")
    if not 0.0 < downside_quantile < 1.0:
        raise ValueError("下行波动门槛必须在 (0, 1) 之间")

    by_label = {item.label: item for item in VARIANTS}
    if variant_labels:
        unknown = set(variant_labels) - set(by_label)
        if unknown:
            raise ValueError(f"未知试验变体：{', '.join(sorted(unknown))}")
        labels = list(dict.fromkeys(variant_labels))
    else:
        labels = [item.label for item in VARIANTS]
    if "基线" not in labels:
        labels.insert(0, "基线")
    selected = [by_label[label] for label in labels]

    overlay = _OverlayData(
        repository,
        strategy,
        start,
        end,
        min_observations=min_observations,
    )
    variants = {item.label: strategy for item in selected}
    affected_counts: dict[str, int] = defaultdict(int)
    rebalance_days: dict[str, set[date]] = defaultdict(set)
    baseline_holdings: dict[date, set[str]] = {}

    def provider(
        label: str, signal_date: date, selection: SelectionResult
    ) -> tuple[set[str], dict[str, float]]:
        variant = by_label[label]
        flags = overlay.flags(signal_date, list(selection.scores))
        holdings = baseline_holdings.get(signal_date)
        if holdings is None:
            holdings = set(
                build_target_portfolio(
                    strategy, selection.scores, selection.memberships
                ).weights
            )
            baseline_holdings[signal_date] = holdings
        excluded: set[str] = set()
        multipliers: dict[str, float] = {}
        affected: set[str] = set()
        for instrument_id in selection.scores:
            flag = flags.get(instrument_id)
            if flag is None:
                continue
            valuation = flag.valuation_percentile
            downside = flag.downside_percentile
            in_baseline = instrument_id in holdings
            if (
                variant.exclude_extreme_valuation
                and valuation is not None
                and valuation >= extreme_percentile
            ):
                excluded.add(instrument_id)
                if in_baseline:
                    affected.add(instrument_id)
                continue
            if (
                variant.halve_extreme_valuation
                and valuation is not None
                and valuation >= extreme_percentile
            ):
                multipliers[instrument_id] = 0.5
                if in_baseline:
                    affected.add(instrument_id)
            if (
                variant.downside_gate
                and downside is not None
                and downside >= downside_quantile
            ):
                excluded.add(instrument_id)
                if in_baseline:
                    affected.add(instrument_id)
        affected_counts[label] += len(affected)
        rebalance_days[label].add(signal_date)
        return excluded, multipliers

    reports = run_variant_backtests(
        repository,
        strategy,
        variants,
        start,
        end,
        frequency=frequency,
        benchmark_code=benchmark_code,
        overlay_provider=provider,
    )
    baseline = reports["基线"].metrics
    baseline_annual = _metric(baseline, "annualized_return")
    baseline_drawdown = _metric(baseline, "max_drawdown")
    baseline_turnover = _metric(baseline, "annualized_turnover")
    rebalances = len(rebalance_days.get("基线", set()))

    rows: list[OverlayRow] = []
    for variant in selected:
        report = reports[variant.label]
        metrics = report.metrics
        annual = _metric(metrics, "annualized_return")
        drawdown = _metric(metrics, "max_drawdown")
        turnover = _metric(metrics, "annualized_turnover")
        affected = affected_counts.get(variant.label, 0)
        rows.append(
            OverlayRow(
                label=variant.label,
                note=variant.note,
                total_return=_metric(metrics, "total_return"),
                annualized_return=annual,
                sharpe=_metric(metrics, "sharpe"),
                max_drawdown=drawdown,
                information_ratio=_metric(metrics, "information_ratio"),
                annualized_turnover=turnover,
                cost_ratio=_metric(metrics, "cost_ratio"),
                affected_events=affected,
                average_affected=affected / rebalances if rebalances else 0.0,
                delta_annualized=_delta(annual, baseline_annual),
                delta_max_drawdown=_delta(drawdown, baseline_drawdown),
                delta_turnover=_delta(turnover, baseline_turnover),
            )
        )

    result = OverlayResult(
        start=start,
        end=end,
        frequency=frequency,
        extreme_percentile=extreme_percentile,
        downside_quantile=downside_quantile,
        rebalances=rebalances,
        rows=rows,
    )
    result.takeaway = _takeaway(rows, suggest_validation=not include_slices)
    if include_slices and "下行波动门槛" in reports:
        result.rolling_rows = _rolling_rows(
            reports["基线"], reports["下行波动门槛"], start, end
        )
        result.split_rows = _split_rows(
            reports["基线"], reports["下行波动门槛"], start, end
        )
        result.verdict = _slice_verdict(result.rolling_rows, result.split_rows)
        result.caveats.append(
            "滚动起点是同一份回测净值的子区间，不是从该年重新建仓；"
            "样本外分段也不重新选参。"
        )
    return result


def run_overlay_whatif_and_archive(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    start: date,
    end: date,
    *,
    frequency: Frequency = "quarterly",
    benchmark_code: str | None = "sh.000300",
    extreme_percentile: float = EXTREME_PERCENTILE,
    downside_quantile: float = DOWNSIDE_QUANTILE,
    min_observations: int = MIN_OBSERVATIONS,
    variant_labels: tuple[str, ...] | None = None,
    include_slices: bool = False,
    run_type: str = "overlay_whatif",
    out_root: str | Path = "output/overlay",
    strategy_source: str = "",
    snapshot_dir: str | Path = "data/snapshots",
) -> RunOutcome:
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(
        (
            f"{strategy.model_dump_json()}{start}{end}{frequency}"
            f"{extreme_percentile}{downside_quantile}{run_type}{variant_labels}"
        ).encode()
    ).hexdigest()[:8]
    prefix = "ovd" if run_type == "overlay_validation" else "ovl"
    run_id = f"{prefix}_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    title = "下行波动门槛验证" if run_type == "overlay_validation" else "风险叠加 what-if"
    log_path.write_text(
        f"{title} {run_id}\n方案：{strategy.name}（{strategy.version}）\n"
        f"区间：{start} ~ {end}　频率：{frequency}\n"
        f"阈值：极端估值 {extreme_percentile:.0%}，"
        f"下行波动 {downside_quantile:.0%}\n",
        encoding="utf-8",
    )
    repository.save_research_run(
        run_id=run_id,
        run_type=run_type,
        status="running",
        strategy_id=strategy.strategy_id,
        strategy_version=strategy.version,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        config_json=strategy.model_dump_json(indent=2),
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=latest_snapshot_id(snapshot_dir),
        code_version=__version__,
        log_path=str(log_path),
        started_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    try:
        result = run_overlay_whatif(
            repository,
            strategy,
            start,
            end,
            frequency=frequency,
            benchmark_code=benchmark_code,
            extreme_percentile=extreme_percentile,
            downside_quantile=downside_quantile,
            min_observations=min_observations,
            variant_labels=variant_labels,
            include_slices=include_slices,
        )
        from .quality_report import render_overlay_report

        (out_dir / "whatif.json").write_text(
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        _write_variants(out_dir / "variants.csv", result)
        (out_dir / "report.md").write_text(
            render_overlay_report(run_id, strategy, result), encoding="utf-8"
        )
        summary = {
            "variants": len(result.rows),
            "rebalances": result.rebalances,
            "baseline_annualized": result.rows[0].annualized_return,
            "baseline_max_drawdown": result.rows[0].max_drawdown,
            "takeaway": result.takeaway,
            "rolling_windows": len(result.rolling_rows),
            "split_windows": len(result.split_rows),
            "verdict": result.verdict,
        }
        repository.update_research_run(
            run_id,
            status="completed",
            summary_json=json.dumps(summary, ensure_ascii=False),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[OK] 变体 {len(result.rows)}，调仓 {result.rebalances} 次\n")
        return RunOutcome(
            run_id=run_id,
            run_type=run_type,
            status="completed",
            out_dir=out_dir,
            summary=summary,
        )
    except Exception as exc:  # noqa: BLE001 - 失败必须落库并保留日志
        message = str(exc) or exc.__class__.__name__
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[FAIL] {message}\n")
        repository.update_research_run(
            run_id,
            status="failed",
            error_message=message,
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        return RunOutcome(
            run_id=run_id,
            run_type=run_type,
            status="failed",
            out_dir=out_dir,
            error=message,
        )


class _OverlayData:
    def __init__(
        self,
        repository: SqliteRepository,
        strategy: StrategyConfig,
        start: date,
        end: date,
        *,
        min_observations: int,
    ) -> None:
        self.min_observations = min_observations
        memberships = primary_memberships(repository.load_track_memberships(end))
        track_ids = {track.track_id for track in strategy.tracks.items}
        self.universe = sorted(
            instrument_id
            for instrument_id, membership in memberships.items()
            if membership.track_id in track_ids
        )
        self.prices = _price_pivot(repository, self.universe, start, end)
        self.fundamentals = _metric_maps(repository, self.universe)
        self.quarter_days = _quarter_days(self.fundamentals, end)
        self.quarter_values: dict[str, list[tuple[date, float | None, float | None]]] = {
            instrument_id: [] for instrument_id in self.universe
        }
        for day in self.quarter_days:
            for instrument_id in self.universe:
                pe, pb = _valuation_fast(
                    instrument_id, day, self.fundamentals, self.prices
                )
                self.quarter_values[instrument_id].append((day, pe, pb))
        self.returns = (
            self.prices.pct_change(fill_method=None)
            if not self.prices.empty
            else pd.DataFrame()
        )
        self._flags_cache: dict[date, dict[str, _OverlayFlag]] = {}

    def flags(self, day: date, instruments: list[str]) -> dict[str, _OverlayFlag]:
        cached = self._flags_cache.get(day)
        if cached is not None:
            return cached
        valuation = self._valuation_percentiles(day, instruments)
        downside_raw = self._downside_values(day, instruments)
        downside_rank = _rank_percentiles(downside_raw)
        result: dict[str, _OverlayFlag] = {}
        for instrument_id in instruments:
            pe_percentile, pb_percentile = valuation.get(
                instrument_id, (None, None)
            )
            values = [
                value
                for value in (pe_percentile, pb_percentile)
                if value is not None
            ]
            result[instrument_id] = _OverlayFlag(
                valuation_percentile=max(values) if values else None,
                downside_percentile=downside_rank.get(instrument_id),
            )
        self._flags_cache[day] = result
        return result

    def _valuation_percentiles(
        self, day: date, instruments: list[str]
    ) -> dict[str, tuple[float | None, float | None]]:
        result: dict[str, tuple[float | None, float | None]] = {}
        for instrument_id in instruments:
            current_pe, current_pb = _valuation_fast(
                instrument_id, day, self.fundamentals, self.prices
            )
            history = [
                item
                for item in self.quarter_values.get(instrument_id, [])
                if item[0] < day
            ]
            pe_history = [item[1] for item in history if item[1] is not None]
            pb_history = [item[2] for item in history if item[2] is not None]
            result[instrument_id] = (
                _percentile(pe_history, current_pe, self.min_observations),
                _percentile(pb_history, current_pb, self.min_observations),
            )
        return result

    def _downside_values(self, day: date, instruments: list[str]) -> dict[str, float]:
        if self.returns.empty:
            return {}
        position = self.returns.index.searchsorted(day.isoformat(), side="right") - 1
        if position < 0:
            return {}
        window = self.returns.iloc[max(0, position - 119) : position + 1]
        result: dict[str, float] = {}
        for instrument_id in instruments:
            if instrument_id not in window.columns:
                continue
            series = window[instrument_id].dropna()
            if len(series) < 60:
                continue
            result[instrument_id] = math.sqrt(
                float((series.clip(upper=0.0) ** 2).mean())
            ) * math.sqrt(252)
        return result


def _price_pivot(
    repository: SqliteRepository, instrument_ids: list[str], start: date, end: date
) -> pd.DataFrame:
    frame = repository.load_prices_for(
        instrument_ids, start - timedelta(days=400), end
    )
    if frame.empty:
        return pd.DataFrame()
    pivot = frame.pivot(index="trade_date", columns="instrument_id", values="close")
    return pivot.sort_index().ffill()


def _metric_maps(
    repository: SqliteRepository, instrument_ids: list[str]
) -> dict[str, dict[str, list[tuple[pd.Timestamp, pd.Timestamp, float]]]]:
    empty = {
        instrument_id: {"eps": [], "bps": []}
        for instrument_id in instrument_ids
    }
    frame = repository.load_fundamentals()
    if frame.empty:
        return empty
    frame = frame[frame["instrument_id"].isin(instrument_ids)].copy()
    disclosure = repository.load_disclosure()
    if disclosure.empty:
        frame["available_datetime"] = pd.NaT
    else:
        frame = frame.merge(
            disclosure[["instrument_id", "report_period", "available_datetime"]],
            on=["instrument_id", "report_period"],
            how="left",
        )
    frame["report_period"] = pd.to_datetime(frame["report_period"], errors="coerce")
    frame["available_datetime"] = pd.to_datetime(
        frame["available_datetime"], errors="coerce"
    )
    frame["value"] = pd.to_numeric(frame["value"], errors="coerce")
    frame = frame[
        frame["metric"].isin(["eps", "bps"])
        & frame["report_period"].notna()
        & frame["available_datetime"].notna()
        & frame["value"].notna()
    ]
    for row in frame.to_dict("records"):
        instrument_id = str(row["instrument_id"])
        metric = str(row["metric"])
        if instrument_id not in empty:
            continue
        empty[instrument_id][metric].append(
            (
                pd.Timestamp(row["report_period"]),
                pd.Timestamp(row["available_datetime"]),
                float(row["value"]),
            )
        )
    for buckets in empty.values():
        for metric in buckets:
            buckets[metric].sort(key=lambda item: item[0])
    return empty


def _quarter_days(
    fundamentals: dict[str, dict[str, list[tuple[pd.Timestamp, pd.Timestamp, float]]]],
    end: date,
) -> list[date]:
    periods = [
        item[0]
        for buckets in fundamentals.values()
        for metric in ("eps", "bps")
        for item in buckets[metric]
    ]
    if not periods:
        return []
    first = min(periods)
    quarters = pd.period_range(start=first, end=pd.Timestamp(end), freq="Q")
    days: list[date] = []
    for period in quarters:
        day = min(period.end_time.date(), end)
        if not days or day != days[-1]:
            days.append(day)
    return days


def _valuation_fast(
    instrument_id: str,
    day: date,
    fundamentals: dict[str, dict[str, list[tuple[pd.Timestamp, pd.Timestamp, float]]]],
    prices: pd.DataFrame,
) -> tuple[float | None, float | None]:
    close = _close_at(prices, day, instrument_id)
    if close is None:
        return None, None
    buckets = fundamentals.get(instrument_id)
    if buckets is None:
        return None, None
    day_stamp = pd.Timestamp(day)
    cutoff = day_stamp + pd.Timedelta(hours=23, minutes=59)
    eps_values: dict[pd.Timestamp, float] = {}
    latest_bps: tuple[pd.Timestamp, float] | None = None
    for period, available, value in buckets["eps"]:
        if period <= day_stamp and available <= cutoff:
            eps_values[period] = value
    for period, available, value in buckets["bps"]:
        if period <= day_stamp and available <= cutoff:
            if latest_bps is None or period > latest_bps[0]:
                latest_bps = (period, value)
    pe = None
    if eps_values:
        ttm = ttm_eps(pd.Series(eps_values))
        if ttm is not None and ttm > 0 and close > 0:
            pe = close / ttm
    pb = None
    if latest_bps is not None:
        value = latest_bps[1]
        if value > 0 and close > 0:
            pb = close / value
    return pe, pb


def _close_at(prices: pd.DataFrame, day: date, instrument_id: str) -> float | None:
    if prices.empty or instrument_id not in prices.columns:
        return None
    position = prices.index.searchsorted(day.isoformat(), side="right") - 1
    if position < 0:
        return None
    value = prices.iloc[position][instrument_id]
    if pd.isna(value) or float(value) <= 0:
        return None
    return float(value)


def _percentile(
    history: list[float], current: float | None, min_observations: int
) -> float | None:
    if current is None or len(history) < min_observations:
        return None
    return sum(value <= current for value in history) / len(history)


def _rank_percentiles(values: dict[str, float]) -> dict[str, float]:
    ordered = sorted(values.items(), key=lambda pair: (pair[1], pair[0]))
    count = len(ordered)
    if count == 0:
        return {}
    if count == 1:
        return {ordered[0][0]: 0.5}
    return {
        instrument_id: index / (count - 1)
        for index, (instrument_id, _) in enumerate(ordered)
    }


def _metric(metrics: dict[str, Any], key: str) -> float | None:
    value = metrics.get(key)
    return None if value is None else float(value)


def _delta(value: float | None, baseline: float | None) -> float | None:
    if value is None or baseline is None:
        return None
    return value - baseline


def _takeaway(
    rows: list[OverlayRow], *, suggest_validation: bool = True
) -> str:
    if not rows:
        return ""
    baseline = rows[0]
    candidates = rows[1:]
    improved = [
        row
        for row in candidates
        if row.annualized_return is not None
        and baseline.annualized_return is not None
        and row.max_drawdown is not None
        and baseline.max_drawdown is not None
        and row.annualized_return >= baseline.annualized_return
        and row.max_drawdown >= baseline.max_drawdown
    ]
    if improved:
        labels = "、".join(row.label for row in improved)
        tail = (
            "仍需样本外与滚动起点复核后再决定是否接入。"
            if suggest_validation
            else "仍需结合验证结果决定是否接入。"
        )
        return f"在单一历史路径上，{labels} 同时改善年化与最大回撤；{tail}"
    tradeoffs = [
        row
        for row in candidates
        if row.delta_annualized is not None and row.delta_annualized > 0
    ]
    if tradeoffs:
        best = max(tradeoffs, key=lambda row: row.delta_annualized or 0.0)
        tail = (
            "建议先做样本外与滚动起点复核，不直接接入。"
            if suggest_validation
            else "全期未达到同时改善。"
        )
        return (
            f"{best.label} 年化 {_pct(best.delta_annualized)}、"
            f"最大回撤 {_pct(best.delta_max_drawdown)}、"
            f"换手 {_num(best.delta_turnover)}；"
            f"这是收益与回撤的权衡，{tail}"
        )
    return (
        "当前试验没有出现同时改善年化与最大回撤的变体；"
        "不建议直接接入默认策略，先保留诊断结果。"
    )


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:+.2%}"


def _num(value: float | None) -> str:
    return "—" if value is None else f"{value:+.2f}"


def _rolling_rows(
    baseline: StrategyBacktest,
    gate: StrategyBacktest,
    start: date,
    end: date,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for year in (2021, 2022, 2023, 2024):
        slice_start = max(start, date(year, 1, 1))
        if slice_start > end:
            continue
        bounds = _slice_bounds(baseline, slice_start, end)
        if bounds is None:
            continue
        actual_start, actual_end = bounds
        baseline_metrics = _slice_metrics(baseline, actual_start, actual_end)
        gate_metrics = _slice_metrics(gate, actual_start, actual_end)
        if not baseline_metrics or not gate_metrics:
            continue
        rows.append(
            _slice_row(
                f"{year} 起",
                "滚动起点",
                actual_start,
                actual_end,
                baseline_metrics,
                gate_metrics,
            )
        )
    return rows


def _split_rows(
    baseline: StrategyBacktest,
    gate: StrategyBacktest,
    start: date,
    end: date,
) -> list[dict[str, Any]]:
    from .validation_service import default_splits

    rows: list[dict[str, Any]] = []
    for spec in default_splits(start, end):
        bounds = _slice_bounds(baseline, spec.start, spec.end)
        if bounds is None:
            continue
        actual_start, actual_end = bounds
        baseline_metrics = _slice_metrics(baseline, actual_start, actual_end)
        gate_metrics = _slice_metrics(gate, actual_start, actual_end)
        if not baseline_metrics or not gate_metrics:
            continue
        rows.append(
            _slice_row(
                spec.name,
                spec.role,
                actual_start,
                actual_end,
                baseline_metrics,
                gate_metrics,
            )
        )
    return rows


def _slice_bounds(
    report: StrategyBacktest, start: date, end: date
) -> tuple[date, date] | None:
    days = sorted(day for day in report.result.nav if start <= day <= end)
    if len(days) < 20:
        return None
    return days[0], days[-1]


def _slice_metrics(
    report: StrategyBacktest, start: date, end: date
) -> dict[str, float | None]:
    days = sorted(day for day in report.result.nav if start <= day <= end)
    if len(days) < 20:
        return {}
    nav = {day: report.result.nav[day] for day in days}
    benchmark = {
        day: report.benchmark_nav[day]
        for day in days
        if day in report.benchmark_nav
    }
    trades = [
        (trade.quantity * trade.price, trade.fee)
        for trade in report.result.trades
        if start <= trade.trade_date <= end
    ]
    return summarize(nav, trades, benchmark)


def _slice_row(
    label: str,
    role: str,
    start: date,
    end: date,
    baseline: dict[str, float | None],
    gate: dict[str, float | None],
) -> dict[str, Any]:
    baseline_annual = _metric(baseline, "annualized_return")
    gate_annual = _metric(gate, "annualized_return")
    baseline_drawdown = _metric(baseline, "max_drawdown")
    gate_drawdown = _metric(gate, "max_drawdown")
    baseline_excess = _metric(baseline, "excess_annualized")
    gate_excess = _metric(gate, "excess_annualized")
    baseline_ir = _metric(baseline, "information_ratio")
    gate_ir = _metric(gate, "information_ratio")
    return {
        "label": label,
        "role": role,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "baseline_annualized": baseline_annual,
        "gate_annualized": gate_annual,
        "delta_annualized": _delta(gate_annual, baseline_annual),
        "baseline_max_drawdown": baseline_drawdown,
        "gate_max_drawdown": gate_drawdown,
        "delta_max_drawdown": _delta(gate_drawdown, baseline_drawdown),
        "baseline_excess": baseline_excess,
        "gate_excess": gate_excess,
        "delta_excess": _delta(gate_excess, baseline_excess),
        "baseline_ir": baseline_ir,
        "gate_ir": gate_ir,
        "delta_ir": _delta(gate_ir, baseline_ir),
    }


def _slice_verdict(
    rolling: list[dict[str, Any]], splits: list[dict[str, Any]]
) -> str:
    rows = rolling + splits
    if not rows:
        return "样本不足，无法形成滚动起点与样本外结论。"
    total = len(rows)
    annual_better = sum(
        1 for row in rows if (row.get("delta_annualized") or 0.0) > 0
    )
    both_better = sum(
        1
        for row in rows
        if (row.get("delta_annualized") or 0.0) > 0
        and (row.get("delta_max_drawdown") or 0.0) >= 0
    )
    drawdown_worse = sum(
        1 for row in rows if (row.get("delta_max_drawdown") or 0.0) < 0
    )
    if both_better >= math.ceil(total * 0.5) and annual_better >= math.ceil(
        total * 0.7
    ):
        return (
            f"{total} 个窗口中年化改善 {annual_better} 个，"
            f"年化与回撤同时不差 {both_better} 个；"
            "方向较稳定，可进入参数与成本敏感性复核，暂不直接接入。"
        )
    if annual_better >= math.ceil(total * 0.7):
        return (
            f"{total} 个窗口中年化改善 {annual_better} 个，"
            f"但回撤变差 {drawdown_worse} 个；"
            "属于收益/回撤权衡，不能证明稳定优势，不接入默认策略。"
        )
    return (
        f"{total} 个窗口中年化改善仅 {annual_better} 个，"
        f"回撤变差 {drawdown_worse} 个；"
        "多数窗口未改善，不建议接入默认策略。"
    )


def _write_variants(path: Path, result: OverlayResult) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "label",
                "note",
                "total_return",
                "annualized_return",
                "sharpe",
                "max_drawdown",
                "information_ratio",
                "annualized_turnover",
                "cost_ratio",
                "affected_events",
                "average_affected",
                "delta_annualized",
                "delta_max_drawdown",
                "delta_turnover",
            ]
        )
        for row in result.rows:
            writer.writerow(
                [
                    row.label,
                    row.note,
                    _fmt(row.total_return),
                    _fmt(row.annualized_return),
                    _fmt(row.sharpe),
                    _fmt(row.max_drawdown),
                    _fmt(row.information_ratio),
                    _fmt(row.annualized_turnover),
                    _fmt(row.cost_ratio),
                    row.affected_events,
                    f"{row.average_affected:.4f}",
                    _fmt(row.delta_annualized),
                    _fmt(row.delta_max_drawdown),
                    _fmt(row.delta_turnover),
                ]
            )


def _fmt(value: float | None) -> str:
    return "" if value is None else f"{value:.6f}"


__all__ = [
    "CAVEATS",
    "DOWNSIDE_QUANTILE",
    "EXTREME_PERCENTILE",
    "OverlayResult",
    "OverlayRow",
    "VARIANTS",
    "run_overlay_whatif",
    "run_overlay_whatif_and_archive",
]
