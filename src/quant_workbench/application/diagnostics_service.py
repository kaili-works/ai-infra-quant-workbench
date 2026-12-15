"""因子诊断（M4-4A）：IC/IR、分组收益、单调性、消融与覆盖率。

只使用信号日及以前已公告的财务与当日收盘价；前向收益统一取相邻调仓日收盘到收盘。
赛道归属仍使用当前名单回溯，报告中必须标注前视与幸存者偏差。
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
from ..domain.factors.compute import compute_panel
from ..domain.factors.preprocess import percentile_scores
from ..domain.factors.registry import default_registry
from ..domain.factors.risk import (
    PRICE_HISTORY_LOOKBACK_DAYS,
    adjust_closes_for_actions,
    price_risk_inputs,
    roe_stability_inputs,
)
from ..domain.factors.ttm import ttm_eps_from_history
from ..domain.selection.membership import primary_memberships
from ..domain.selection.scoring import score_cross_section
from ..domain.strategy import StrategyConfig
from .run_service import RunOutcome, latest_snapshot_id

TOL = 1e-12
_GROUPS = ("Q1", "Q2", "Q3", "Q4", "Q5")


@dataclass(frozen=True)
class ICStat:
    mean: float | None
    std: float | None
    ir: float | None
    t_stat: float | None
    positive_ratio: float | None
    dates: int
    observations: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mean": self.mean,
            "std": self.std,
            "ir": self.ir,
            "t_stat": self.t_stat,
            "positive_ratio": self.positive_ratio,
            "dates": self.dates,
            "observations": self.observations,
        }


@dataclass
class DiagnosticsResult:
    start: date
    end: date
    frequency: str
    signal_dates: list[date]
    factors: dict[str, dict[str, Any]]
    composite: dict[str, Any]
    ablation: list[dict[str, Any]]
    ic_series: dict[str, dict[str, float]] = field(default_factory=dict)
    composite_series: dict[str, float] = field(default_factory=dict)
    caveats: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "frequency": self.frequency,
            "signal_dates": [item.isoformat() for item in self.signal_dates],
            "factors": self.factors,
            "composite": self.composite,
            "ablation": self.ablation,
            "ic_series": self.ic_series,
            "composite_series": self.composite_series,
            "caveats": self.caveats,
        }


def run_factor_diagnostics(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    start: date,
    end: date,
    *,
    frequency: Frequency = "monthly",
    min_obs: int = 8,
) -> DiagnosticsResult:
    memberships = {
        instrument_id: membership
        for instrument_id, membership in primary_memberships(
            repository.load_track_memberships(end)
        ).items()
        if membership.track_id in {track.track_id for track in strategy.tracks.items}
    }
    universe = sorted(memberships)
    if not universe:
        raise ValueError("没有赛道归属，无法做因子诊断")

    price_start = start - timedelta(days=PRICE_HISTORY_LOOKBACK_DAYS)
    prices = repository.load_prices_for(universe, price_start, end)
    if prices.empty:
        raise ValueError("区间内没有行情数据")
    pivot = prices.pivot(index="trade_date", columns="instrument_id", values="close").sort_index()
    pivot = pivot.ffill()
    pivot_dates = [date.fromisoformat(str(value)[:10]) for value in pivot.index]
    actions_by_id: dict[str, list[tuple[date, float, float]]] = {}
    actions = repository.load_actions_between(price_start, end)
    if not actions.empty:
        for row in actions[
            ["instrument_id", "ex_date", "cash_per_share", "share_ratio"]
        ].to_dict("records"):
            instrument_id = str(row["instrument_id"])
            if instrument_id not in universe:
                continue
            actions_by_id.setdefault(instrument_id, []).append(
                (
                    date.fromisoformat(str(row["ex_date"])[:10]),
                    float(row["cash_per_share"] or 0.0),
                    float(row["share_ratio"] or 0.0),
                )
            )
    adjusted_data = {}
    for column in pivot.columns:
        values = pivot[column].tolist()
        if str(column) in actions_by_id:
            values = adjust_closes_for_actions(
                pivot_dates, values, actions_by_id[str(column)]
            )
        adjusted_data[column] = values
    adjusted_pivot = pd.DataFrame(adjusted_data, index=pivot.index).sort_index()
    all_days = [
        day
        for day in pivot_dates
        if start.isoformat() <= day.isoformat() <= end.isoformat()
    ]
    signal_dates = period_end_rebalance_dates(all_days, frequency)
    signal_dates = [item for item in signal_dates if item in all_days]
    if len(signal_dates) < 3:
        raise ValueError("信号日不足，至少需要 3 个调仓日")

    st_by_day: dict[date, set[str]] = {}
    for row in prices[["trade_date", "instrument_id", "is_st"]].to_dict("records"):
        if int(row["is_st"]):
            st_by_day.setdefault(date.fromisoformat(str(row["trade_date"])[:10]), set()).add(
                row["instrument_id"]
            )

    available = _available_fundamentals(repository)
    registry = default_registry()
    factor_ids = list(registry)

    ic_values: dict[str, list[float]] = {factor_id: [] for factor_id in factor_ids}
    ic_obs: dict[str, list[int]] = {factor_id: [] for factor_id in factor_ids}
    ic_series: dict[str, dict[str, float]] = {factor_id: {} for factor_id in factor_ids}
    composite_series: dict[str, float] = {}
    composite_ic: list[float] = []
    ablation_ic: dict[str, list[float]] = {factor_id: [] for factor_id in factor_ids}
    coverage_values: dict[str, list[float]] = {factor_id: [] for factor_id in factor_ids}
    group_returns: dict[str, dict[str, list[float]]] = {
        factor_id: {group: [] for group in _GROUPS} for factor_id in factor_ids
    }
    group_counts: dict[str, dict[str, list[int]]] = {
        factor_id: {group: [] for group in _GROUPS} for factor_id in factor_ids
    }
    group_tracks: dict[str, dict[str, list[dict[str, float]]]] = {
        factor_id: {group: [] for group in _GROUPS} for factor_id in factor_ids
    }
    group_members: dict[str, dict[str, set[str]]] = {
        factor_id: {group: set() for group in _GROUPS} for factor_id in factor_ids
    }
    group_turnover: dict[str, dict[str, list[float]]] = {
        factor_id: {group: [] for group in _GROUPS} for factor_id in factor_ids
    }
    composite_groups: dict[str, list[float]] = {group: [] for group in _GROUPS}
    composite_counts: dict[str, list[int]] = {group: [] for group in _GROUPS}
    composite_tracks: dict[str, list[dict[str, float]]] = {group: [] for group in _GROUPS}
    composite_members: dict[str, set[str]] = {group: set() for group in _GROUPS}
    composite_turnover: dict[str, list[float]] = {group: [] for group in _GROUPS}

    processed_dates: list[date] = []
    for index in range(len(signal_dates) - 1):
        day = signal_dates[index]
        next_day = signal_dates[index + 1]
        base = _close_row(pivot, day)
        adjusted_base = _close_row(adjusted_pivot, day)
        forward = _close_row(adjusted_pivot, next_day)
        if base is None or adjusted_base is None or forward is None:
            continue
        returns = {
            instrument_id: forward[instrument_id] / price - 1.0
            for instrument_id, price in adjusted_base.items()
            if instrument_id in forward and price > 0 and forward[instrument_id] > 0
        }
        if not returns:
            continue

        inputs = _inputs_at(
            available, universe, base, st_by_day.get(day, set()), day, adjusted_pivot
        )
        if not inputs:
            continue
        panel = compute_panel(registry, inputs)
        eligible = set(inputs)

        for factor_id, values in panel.items():
            pairs = [
                (values[instrument_id], returns[instrument_id])
                for instrument_id in eligible
                if instrument_id in values
                and values[instrument_id] is not None
                and math.isfinite(values[instrument_id])
                and instrument_id in returns
            ]
            coverage_values[factor_id].append(
                len(pairs) / len(eligible) if eligible else 0.0
            )
            if len(pairs) < min_obs:
                continue
            correlation = _spearman(
                [pair[0] for pair in pairs], [pair[1] for pair in pairs]
            )
            if correlation is not None:
                ic_values[factor_id].append(correlation)
                ic_obs[factor_id].append(len(pairs))
                ic_series[factor_id][day.isoformat()] = correlation

            scores = percentile_scores(
                {instrument_id: value for instrument_id, value in values.items()},
                registry[factor_id].direction,
            )
            _accumulate_groups(
                scores,
                returns,
                memberships,
                group_returns[factor_id],
                group_counts[factor_id],
                group_tracks[factor_id],
                group_members[factor_id],
                group_turnover[factor_id],
            )

        require_risk = (
            float(strategy.scoring.dimensions.get("risk_resilience", 0.0)) > 0.0
        )
        required_dimensions = ("risk_resilience",) if require_risk else ()
        score_result = score_cross_section(
            registry,
            inputs,
            strategy.scoring.dimensions,
            required_dimensions=required_dimensions,
        )
        composite_pairs = [
            (score, returns[instrument_id])
            for instrument_id, score in score_result.composite.items()
            if instrument_id in returns
        ]
        if len(composite_pairs) >= min_obs:
            correlation = _spearman(
                [pair[0] for pair in composite_pairs], [pair[1] for pair in composite_pairs]
            )
            if correlation is not None:
                composite_ic.append(correlation)
                composite_series[day.isoformat()] = correlation
                _accumulate_groups(
                    score_result.composite,
                    returns,
                    memberships,
                    composite_groups,
                    composite_counts,
                    composite_tracks,
                    composite_members,
                    composite_turnover,
                )

        for factor_id in factor_ids:
            definitions = {
                key: value for key, value in registry.items() if key != factor_id
            }
            ablated = score_cross_section(
                definitions,
                inputs,
                strategy.scoring.dimensions,
                required_dimensions=required_dimensions,
            )
            pairs = [
                (score, returns[instrument_id])
                for instrument_id, score in ablated.composite.items()
                if instrument_id in returns
            ]
            if len(pairs) >= min_obs:
                correlation = _spearman(
                    [pair[0] for pair in pairs], [pair[1] for pair in pairs]
                )
                if correlation is not None:
                    ablation_ic[factor_id].append(correlation)

        processed_dates.append(day)

    if not processed_dates:
        raise ValueError("没有可用的横截面样本")

    factors: dict[str, dict[str, Any]] = {}
    for factor_id, definition in registry.items():
        stat = _ic_stat(ic_values[factor_id], ic_obs[factor_id])
        groups = _group_summary(
            group_returns[factor_id],
            group_counts[factor_id],
            group_tracks[factor_id],
            group_turnover[factor_id],
        )
        coverage = (
            statistics.mean(coverage_values[factor_id])
            if coverage_values[factor_id]
            else 0.0
        )
        factors[factor_id] = {
            "factor_id": factor_id,
            "name": definition.name,
            "dimension": definition.dimension.value,
            "ic": stat.to_dict(),
            "coverage": coverage,
            "quintiles": groups,
            "ic_early": _mean(_split(ic_values[factor_id], early=True)),
            "ic_recent": _mean(_split(ic_values[factor_id], early=False)),
            "flags": _flags(stat, groups, coverage, ic_values[factor_id]),
        }

    composite_stat = _ic_stat(composite_ic, [])
    composite = {
        "ic": composite_stat.to_dict(),
        "quintiles": _group_summary(
            composite_groups, composite_counts, composite_tracks, composite_turnover
        ),
        "ic_early": _mean(_split(composite_ic, early=True)),
        "ic_recent": _mean(_split(composite_ic, early=False)),
    }
    composite["flags"] = _flags(composite_stat, composite["quintiles"], 1.0, composite_ic)

    baseline = composite_stat.mean or 0.0
    ablation: list[dict[str, Any]] = []
    for factor_id, definition in registry.items():
        stat = _ic_stat(ablation_ic[factor_id], [])
        note = (
            "移除后可用维度权重不足 60%，无法形成综合分"
            if not ablation_ic[factor_id]
            else ""
        )
        ablation.append(
            {
                "factor_id": factor_id,
                "name": definition.name,
                "ic_mean_without": stat.mean,
                "delta": None if stat.mean is None else stat.mean - baseline,
                "note": note,
            }
        )
    ablation.sort(key=lambda item: (item["delta"] is None, item["delta"] or 0.0))

    caveats = [
        "因子值只使用信号日及以前已公告的财务与当日收盘价，前向收益为相邻调仓日收盘到收盘。",
        "前向收益未剔除停牌、涨跌停与交易成本，IC 只用于因子有效性观察。",
        "赛道归属使用当前名单回溯历史，存在前视与幸存者偏差。",
        "样本期较短或横截面样本不足时，IC/IR 不稳定；缺失因子值不填充 0。",
    ]
    return DiagnosticsResult(
        start=start,
        end=end,
        frequency=frequency,
        signal_dates=processed_dates,
        factors=factors,
        composite=composite,
        ablation=ablation,
        ic_series=ic_series,
        composite_series=composite_series,
        caveats=caveats,
    )


def run_diagnostics_and_archive(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    start: date,
    end: date,
    out_root: str | Path = "output/diagnostics",
    *,
    frequency: Frequency = "monthly",
    snapshot_dir: str | Path = "data/snapshots",
    strategy_source: str = "",
) -> RunOutcome:
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(
        f"{strategy.model_dump_json()}{start}{end}{frequency}".encode()
    ).hexdigest()[:8]
    run_id = f"diag_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(
        f"因子诊断 {run_id}\n区间 {start} ~ {end}，频率 {frequency}\n"
        f"配置来源 {strategy_source or '内存'}\n",
        encoding="utf-8",
    )
    snapshot_id = latest_snapshot_id(snapshot_dir)
    repository.save_research_run(
        run_id=run_id,
        run_type="diagnostics",
        status="running",
        strategy_id=strategy.strategy_id,
        strategy_version=strategy.version,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        config_json=strategy.model_dump_json(indent=2),
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=snapshot_id,
        code_version=__version__,
        log_path=str(log_path),
        started_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    try:
        result = run_factor_diagnostics(
            repository, strategy, start, end, frequency=frequency
        )
        (out_dir / "diagnostics.json").write_text(
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        from .quality_report import render_diagnostics_report

        (out_dir / "report.md").write_text(
            render_diagnostics_report(strategy, run_id, result), encoding="utf-8"
        )
        summary = {
            "signal_dates": len(result.signal_dates),
            "composite_ic": (result.composite["ic"] or {}).get("mean"),
            "composite_ir": (result.composite["ic"] or {}).get("ir"),
            "factors": len(result.factors),
        }
        repository.update_research_run(
            run_id,
            status="completed",
            summary_json=json.dumps(summary, ensure_ascii=False),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        return RunOutcome(
            run_id=run_id,
            run_type="diagnostics",
            status="completed",
            out_dir=out_dir,
            summary=summary,
        )
    except Exception as exc:  # noqa: BLE001 - 运行失败必须落库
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
            run_type="diagnostics",
            status="failed",
            out_dir=out_dir,
            error=message,
        )


def _available_fundamentals(repository: SqliteRepository) -> pd.DataFrame:
    fundamentals = repository.load_fundamentals()
    if fundamentals.empty:
        return pd.DataFrame(
            columns=["instrument_id", "report_period", "metric", "value", "available_datetime"]
        )
    disclosure = repository.load_disclosure()
    if disclosure.empty:
        return pd.DataFrame(
            columns=["instrument_id", "report_period", "metric", "value", "available_datetime"]
        )
    merged = fundamentals.merge(
        disclosure[["instrument_id", "report_period", "available_datetime"]],
        on=["instrument_id", "report_period"],
        how="inner",
    )
    merged = merged[merged["available_datetime"].notna()]
    return merged[["instrument_id", "report_period", "metric", "value", "available_datetime"]]


def _inputs_at(
    available: pd.DataFrame,
    universe: list[str],
    base: dict[str, float],
    st_today: set[str],
    day: date,
    price_pivot: pd.DataFrame | None = None,
) -> dict[str, dict[str, float]]:
    stamp = f"{day.isoformat()}T23:59:59"
    subset = available[available["available_datetime"] <= stamp]
    if subset.empty:
        return {}
    subset = subset[subset["instrument_id"].isin(universe)]
    if subset.empty:
        return {}
    latest = subset.groupby("instrument_id")["report_period"].max()
    latest_rows = subset[subset["report_period"] == subset["instrument_id"].map(latest)]
    inputs: dict[str, dict[str, float]] = {}
    for row in latest_rows.to_dict("records"):
        instrument_id = row["instrument_id"]
        if instrument_id in st_today or instrument_id not in base:
            continue
        try:
            value = float(row["value"])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        inputs.setdefault(instrument_id, {})[row["metric"]] = value
    if not inputs:
        return {}

    roe_history: dict[str, list[tuple[str, float]]] = {}
    eps_history: dict[str, list[tuple[str, float]]] = {}
    history_rows = subset[
        subset["metric"].isin(["roe", "eps"])
        & (subset["instrument_id"].isin(inputs))
    ][["instrument_id", "report_period", "metric", "value"]]
    for row in history_rows.to_dict("records"):
        try:
            bucket = roe_history if row["metric"] == "roe" else eps_history
            bucket.setdefault(str(row["instrument_id"]), []).append(
                (str(row["report_period"]), float(row["value"]))
            )
        except (TypeError, ValueError):
            continue

    price_window = None
    if price_pivot is not None and day.isoformat() in price_pivot.index:
        price_window = price_pivot.loc[: day.isoformat()].tail(253)

    for instrument_id in list(inputs):
        inputs[instrument_id]["close"] = float(base[instrument_id])
        ttm = ttm_eps_from_history(eps_history.get(instrument_id, []))
        if ttm is not None:
            inputs[instrument_id]["eps_ttm"] = ttm
        elif inputs[instrument_id].get("eps") is not None:
            inputs[instrument_id]["eps_ttm"] = inputs[instrument_id]["eps"]
        if price_window is not None and instrument_id in price_window.columns:
            closes = [
                float(value)
                for value in price_window[instrument_id].dropna().tolist()
            ]
            inputs[instrument_id].update(price_risk_inputs(closes))
        points = roe_history.get(instrument_id)
        if points:
            inputs[instrument_id].update(roe_stability_inputs(points))
    return inputs


def _close_row(pivot: pd.DataFrame, day: date) -> dict[str, float] | None:
    key = day.isoformat()
    if key not in pivot.index:
        return None
    row = pivot.loc[key].dropna()
    return {instrument_id: float(value) for instrument_id, value in row.items() if value > 0}


def _spearman(x: list[float], y: list[float]) -> float | None:
    if len(x) != len(y) or len(x) < 3:
        return None
    rx = _rank(x)
    ry = _rank(y)
    mean_x = statistics.mean(rx)
    mean_y = statistics.mean(ry)
    cov = sum((a - mean_x) * (b - mean_y) for a, b in zip(rx, ry, strict=True))
    var_x = sum((a - mean_x) ** 2 for a in rx)
    var_y = sum((b - mean_y) ** 2 for b in ry)
    if var_x <= TOL or var_y <= TOL:
        return None
    return cov / math.sqrt(var_x * var_y)


def _rank(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda index: values[index])
    ranks = [0.0] * len(values)
    index = 0
    while index < len(order):
        end = index
        while end + 1 < len(order) and values[order[end + 1]] == values[order[index]]:
            end += 1
        average = (index + end) / 2.0 + 1.0
        for position in range(index, end + 1):
            ranks[order[position]] = average
        index = end + 1
    return ranks


def _accumulate_groups(
    scores: dict[str, float],
    returns: dict[str, float],
    memberships: dict[str, Any],
    group_returns: dict[str, list[float]],
    group_counts: dict[str, list[int]],
    group_tracks: dict[str, list[dict[str, float]]],
    group_members: dict[str, set[str]],
    group_turnover: dict[str, list[float]],
) -> None:
    valid = [
        instrument_id
        for instrument_id, score in scores.items()
        if instrument_id in returns and score is not None
    ]
    if len(valid) < len(_GROUPS):
        return
    ordered = sorted(valid, key=lambda instrument_id: (scores[instrument_id], instrument_id))
    count = len(ordered)
    assignments: dict[str, list[str]] = {group: [] for group in _GROUPS}
    for position, instrument_id in enumerate(ordered):
        group_index = min(len(_GROUPS) - 1, position * len(_GROUPS) // count)
        assignments[_GROUPS[group_index]].append(instrument_id)
    previous = group_members
    for group, members in assignments.items():
        if not members:
            continue
        group_returns[group].append(statistics.mean(returns[item] for item in members))
        group_counts[group].append(len(members))
        track_counts: dict[str, int] = {}
        for instrument_id in members:
            membership = memberships.get(instrument_id)
            if membership is not None:
                track_counts[membership.track_id] = track_counts.get(membership.track_id, 0) + 1
        group_tracks[group].append(
            {
                track: count_track / len(members)
                for track, count_track in track_counts.items()
            }
        )
        before = previous[group]
        if before:
            overlap = len(before & set(members))
            group_turnover[group].append(1.0 - overlap / max(len(before), 1))
        previous[group] = set(members)


def _group_summary(
    returns: dict[str, list[float]],
    counts: dict[str, list[int]],
    tracks: dict[str, list[dict[str, float]]],
    turnover: dict[str, list[float]],
) -> dict[str, Any]:
    group_returns = {
        group: _mean(values) for group, values in returns.items() if values
    }
    group_counts = {
        group: (statistics.mean(values) if values else None) for group, values in counts.items()
    }
    group_tracks: dict[str, dict[str, float]] = {}
    for group, history in tracks.items():
        totals: dict[str, float] = {}
        for snapshot in history:
            for track, share in snapshot.items():
                totals[track] = totals.get(track, 0.0) + share
        if totals and history:
            group_tracks[group] = {
                track: total / len(history) for track, total in sorted(totals.items())
            }
    group_turnover = {
        group: _mean(values) for group, values in turnover.items() if values
    }
    available = [value for group, value in group_returns.items() if value is not None]
    q5_q1 = None
    if group_returns.get("Q5") is not None and group_returns.get("Q1") is not None:
        q5_q1 = group_returns["Q5"] - group_returns["Q1"]
    monotonicity = None
    if len(available) == len(_GROUPS):
        monotonicity = _spearman(
            list(range(1, len(_GROUPS) + 1)),
            [group_returns[group] for group in _GROUPS],  # type: ignore[list-item]
        )
    return {
        "returns": group_returns,
        "counts": group_counts,
        "tracks": group_tracks,
        "turnover": group_turnover,
        "q5_q1": q5_q1,
        "monotonicity": monotonicity,
    }


def _ic_stat(values: list[float], observations: list[int]) -> ICStat:
    if not values:
        return ICStat(None, None, None, None, None, 0, None)
    mean = statistics.mean(values)
    std = statistics.stdev(values) if len(values) > 1 else None
    ir = mean / std if std and std > TOL else None
    t_stat = ir * math.sqrt(len(values)) if ir is not None else None
    positive = sum(1 for value in values if value > 0) / len(values)
    average_obs = statistics.mean(observations) if observations else None
    return ICStat(mean, std, ir, t_stat, positive, len(values), average_obs)


def _split(values: list[float], *, early: bool) -> list[float]:
    if len(values) < 4:
        return []
    cut = max(1, int(len(values) * 0.7))
    return values[:cut] if early else values[cut:]


def _mean(values: list[float]) -> float | None:
    return statistics.mean(values) if values else None


def _flags(
    stat: ICStat, groups: dict[str, Any], coverage: float, values: list[float]
) -> list[str]:
    flags: list[str] = []
    if coverage < 0.6:
        flags.append("覆盖率低于 60%")
    if stat.ir is not None and stat.ir < 0.2:
        flags.append("IR 偏低（<0.2）")
    if groups.get("monotonicity") is not None and groups["monotonicity"] <= 0:
        flags.append("分组单调性破坏")
    if groups.get("q5_q1") is not None and groups["q5_q1"] <= 0:
        flags.append("多空收益为负")
    early = _mean(_split(values, early=True))
    recent = _mean(_split(values, early=False))
    if early is not None and recent is not None and recent - early < -0.1:
        flags.append("IC 近期衰减")
    return flags


__all__ = [
    "DiagnosticsResult",
    "ICStat",
    "run_diagnostics_and_archive",
    "run_factor_diagnostics",
]
