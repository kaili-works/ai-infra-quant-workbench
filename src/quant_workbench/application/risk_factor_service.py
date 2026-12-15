"""风险因子诊断（盈利稳定性、下行波动）。

这组诊断口径与默认评分的“长期风险抗性”维度（252 日波动率、252 日最大回撤、
ROE 同比波动）不同，只做独立诊断，不直接改写默认评分或组合权重。
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from .. import __version__
from ..data.repositories.sqlite_repo import SqliteRepository
from ..domain.backtest.calendar import Frequency, period_end_rebalance_dates
from ..domain.selection.membership import primary_memberships
from ..domain.strategy import StrategyConfig
from .run_service import RunOutcome, latest_snapshot_id

FACTOR_LABELS = {
    "earnings_stability": "盈利稳定性",
    "downside_volatility": "下行波动",
}
CAVEATS = [
    "风险因子诊断只做独立观察，不改写默认评分或组合权重；默认长期风险抗性使用另一组因子。",
    "盈利稳定性使用最近 8 个已公告报告期的营收/净利同比标准差；不足 8 期视为缺失。",
    "下行波动使用信号日前 120 个交易日的负收益均方根；样本不足 60 日视为缺失。",
    "IC 为横截面 Spearman 秩相关；分组收益为相邻调仓日收盘到收盘，未做可交易化处理。",
    "赛道归属仍使用当前名单回溯，存在前视/幸存者偏差。",
]


@dataclass
class RiskFactorStat:
    factor_id: str
    name: str
    coverage: float
    ic_mean: float | None
    ic_ir: float | None
    positive_ratio: float | None
    q1_return: float | None
    q5_return: float | None
    spread: float | None
    observations: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "factor_id": self.factor_id,
            "name": self.name,
            "coverage": self.coverage,
            "ic_mean": self.ic_mean,
            "ic_ir": self.ic_ir,
            "positive_ratio": self.positive_ratio,
            "q1_return": self.q1_return,
            "q5_return": self.q5_return,
            "spread": self.spread,
            "observations": self.observations,
        }


@dataclass
class RiskFactorResult:
    start: date
    end: date
    frequency: str
    signal_dates: list[date]
    factors: list[RiskFactorStat]
    ic_series: dict[str, dict[str, float]] = field(default_factory=dict)
    caveats: list[str] = field(default_factory=lambda: list(CAVEATS))

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "frequency": self.frequency,
            "signal_dates": [item.isoformat() for item in self.signal_dates],
            "factors": [item.to_dict() for item in self.factors],
            "ic_series": self.ic_series,
            "caveats": self.caveats,
        }


def run_risk_factor_diagnostics(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    start: date,
    end: date,
    *,
    frequency: Frequency = "quarterly",
) -> RiskFactorResult:
    memberships = {
        instrument_id: membership
        for instrument_id, membership in primary_memberships(
            repository.load_track_memberships(end)
        ).items()
        if membership.track_id in {track.track_id for track in strategy.tracks.items}
    }
    universe = sorted(memberships)
    if not universe:
        raise ValueError("没有赛道归属，无法做风险因子诊断")

    prices = repository.load_prices_for(universe, start - timedelta(days=260), end)
    if prices.empty:
        raise ValueError("区间内没有行情数据")
    pivot = prices.pivot(index="trade_date", columns="instrument_id", values="close").sort_index().ffill()
    all_days = [date.fromisoformat(str(value)[:10]) for value in pivot.index]
    signal_dates = [
        item for item in period_end_rebalance_dates(all_days, frequency) if start <= item <= end
    ]
    if len(signal_dates) < 3:
        raise ValueError("信号日不足，至少需要 3 个调仓日")

    fundamentals = _fundamental_panel(repository, universe)
    ic_values: dict[str, list[float]] = {key: [] for key in FACTOR_LABELS}
    ic_series: dict[str, dict[str, float]] = {key: {} for key in FACTOR_LABELS}
    coverage_values: dict[str, list[float]] = {key: [] for key in FACTOR_LABELS}
    group_returns: dict[str, dict[str, list[float]]] = {
        key: {"Q1": [], "Q5": []} for key in FACTOR_LABELS
    }

    for index in range(len(signal_dates) - 1):
        signal = signal_dates[index]
        next_day = signal_dates[index + 1]
        if signal.isoformat() not in pivot.index or next_day.isoformat() not in pivot.index:
            continue
        close_today = pivot.loc[signal.isoformat()]
        close_next = pivot.loc[next_day.isoformat()]
        forward = {
            instrument_id: float(close_next[instrument_id]) / float(close_today[instrument_id]) - 1.0
            for instrument_id in universe
            if instrument_id in close_today.index
            and instrument_id in close_next.index
            and pd.notna(close_today[instrument_id])
            and pd.notna(close_next[instrument_id])
            and float(close_today[instrument_id]) > 0
        }
        if not forward:
            continue
        values = _factor_values(
            pivot, fundamentals, universe, signal, forward.keys()
        )
        returns = pd.Series(forward)
        for factor_id, raw in values.items():
            if not raw:
                continue
            frame = pd.DataFrame(
                {
                    "raw": pd.Series(raw),
                    "forward": returns,
                }
            ).dropna()
            if len(frame) < 8:
                continue
            # 秩相关：先 rank 再做 Pearson，避免 pandas 的 spearman 隐式依赖 scipy。
            ic = frame["raw"].rank().corr(frame["forward"].rank())
            if pd.notna(ic):
                ic_values[factor_id].append(float(ic))
                ic_series[factor_id][signal.isoformat()] = float(ic)
            coverage_values[factor_id].append(len(frame) / max(len(universe), 1))
            ordered = frame.sort_values("raw")
            q1 = ordered.head(max(1, len(ordered) // 5))["forward"].mean()
            q5 = ordered.tail(max(1, len(ordered) // 5))["forward"].mean()
            group_returns[factor_id]["Q1"].append(float(q1))
            group_returns[factor_id]["Q5"].append(float(q5))

    results: list[RiskFactorStat] = []
    for factor_id, label in FACTOR_LABELS.items():
        values = ic_values[factor_id]
        ic_mean = statistics.mean(values) if values else None
        ic_std = statistics.stdev(values) if len(values) > 1 else None
        ic_ir = ic_mean / ic_std if ic_mean is not None and ic_std and ic_std > 0 else None
        positive = sum(1 for value in values if value > 0) / len(values) if values else None
        q1 = statistics.mean(group_returns[factor_id]["Q1"]) if group_returns[factor_id]["Q1"] else None
        q5 = statistics.mean(group_returns[factor_id]["Q5"]) if group_returns[factor_id]["Q5"] else None
        results.append(
            RiskFactorStat(
                factor_id=factor_id,
                name=label,
                coverage=statistics.mean(coverage_values[factor_id])
                if coverage_values[factor_id]
                else 0.0,
                ic_mean=ic_mean,
                ic_ir=ic_ir,
                positive_ratio=positive,
                q1_return=q1,
                q5_return=q5,
                spread=None if q1 is None or q5 is None else q5 - q1,
                observations=len(values),
            )
        )
    return RiskFactorResult(
        start=start,
        end=end,
        frequency=frequency,
        signal_dates=signal_dates,
        factors=results,
        ic_series=ic_series,
    )


def run_risk_factor_and_archive(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    start: date,
    end: date,
    *,
    frequency: Frequency = "quarterly",
    out_root: str | Path = "output/risk_factors",
    snapshot_dir: str | Path = "data/snapshots",
) -> RunOutcome:
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(f"{strategy.model_dump_json()}{start}{end}{frequency}".encode()).hexdigest()[:8]
    run_id = f"rfac_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(f"风险因子诊断 {run_id}\n区间 {start} ~ {end}\n", encoding="utf-8")
    repository.save_research_run(
        run_id=run_id,
        run_type="risk_factors",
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
        result = run_risk_factor_diagnostics(
            repository, strategy, start, end, frequency=frequency
        )
        from .quality_report import render_risk_factor_report

        (out_dir / "risk_factors.json").write_text(
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (out_dir / "report.md").write_text(
            render_risk_factor_report(run_id, result), encoding="utf-8"
        )
        summary = {
            "factors": len(result.factors),
            "signal_dates": len(result.signal_dates),
            "ic": {item.factor_id: item.ic_mean for item in result.factors},
        }
        repository.update_research_run(
            run_id,
            status="completed",
            summary_json=json.dumps(summary, ensure_ascii=False),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        return RunOutcome(
            run_id=run_id,
            run_type="risk_factors",
            status="completed",
            out_dir=out_dir,
            summary=summary,
        )
    except Exception as exc:  # noqa: BLE001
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
            run_type="risk_factors",
            status="failed",
            out_dir=out_dir,
            error=message,
        )


def _fundamental_panel(
    repository: SqliteRepository, universe: list[str]
) -> pd.DataFrame:
    frame = repository.load_fundamentals()
    if frame.empty:
        return frame
    frame = frame[frame["instrument_id"].isin(universe)].copy()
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
    frame["available_datetime"] = pd.to_datetime(frame["available_datetime"], errors="coerce")
    frame["value"] = pd.to_numeric(frame["value"], errors="coerce")
    return frame[frame["available_datetime"].notna() & frame["value"].notna()].copy()


def _factor_values(
    pivot: pd.DataFrame,
    fundamentals: pd.DataFrame,
    universe: list[str],
    signal: date,
    forward_ids,
) -> dict[str, dict[str, float]]:
    cut = pd.Timestamp(signal) + pd.Timedelta(hours=23, minutes=59)
    eligible = fundamentals[fundamentals["available_datetime"] <= cut]
    stability: dict[str, float] = {}
    if not eligible.empty:
        for instrument_id, group in eligible.groupby("instrument_id"):
            if instrument_id not in forward_ids:
                continue
            parts = []
            for metric in ("revenue_yoy", "net_profit_yoy"):
                series = (
                    group[group["metric"] == metric]
                    .sort_values("report_period")
                    .tail(8)["value"]
                    .astype(float)
                )
                if len(series) < 8:
                    continue
                parts.append(float(series.std()))
            if len(parts) == 2:
                stability[str(instrument_id)] = -(parts[0] + parts[1])
    downside: dict[str, float] = {}
    history = pivot.loc[: signal.isoformat()].tail(120)
    if len(history) >= 60:
        returns = history.pct_change(fill_method=None).dropna(how="all")
        for instrument_id in universe:
            if instrument_id not in forward_ids or instrument_id not in returns.columns:
                continue
            series = returns[instrument_id].dropna()
            if len(series) < 60:
                continue
            downside[str(instrument_id)] = math.sqrt(
                float((series.clip(upper=0.0) ** 2).mean())
            ) * math.sqrt(252)
    return {
        "earnings_stability": stability,
        "downside_volatility": downside,
    }


__all__ = [
    "CAVEATS",
    "FACTOR_LABELS",
    "RiskFactorResult",
    "RiskFactorStat",
    "run_risk_factor_and_archive",
    "run_risk_factor_diagnostics",
]
