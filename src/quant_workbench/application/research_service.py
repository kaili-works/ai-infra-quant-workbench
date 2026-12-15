"""选股服务：按信号日组装时点数据并评分（M2）。

只做编排与过滤，不实现因子算法；赛道匹配在组合层以门控与权重调制生效。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta

from ..data.repositories.sqlite_repo import SqliteRepository
from ..domain.factors.registry import default_registry
from ..domain.factors.risk import (
    PRICE_HISTORY_LOOKBACK_DAYS,
    adjust_closes_for_actions,
    attach_risk_inputs,
)
from ..domain.factors.ttm import ttm_eps_from_history
from ..domain.portfolio.boards import instrument_board
from ..domain.selection.membership import TrackMembership, primary_memberships
from ..domain.selection.scoring import score_cross_section
from ..domain.strategy import StrategyConfig


@dataclass(frozen=True)
class SelectionResult:
    as_of: date
    report_periods: dict[str, date]
    scores: dict[str, float]
    dimension_scores: dict[str, dict[str, float]]
    coverage: dict[str, float]
    memberships: dict[str, TrackMembership]
    exclusions: dict[str, str]


def run_selection(
    repository: SqliteRepository, strategy: StrategyConfig, as_of: date
) -> SelectionResult:
    instruments = {item.instrument_id: item for item in repository.load_instrument_models()}
    configured_tracks = {track.track_id for track in strategy.tracks.items}

    memberships = {
        instrument_id: membership
        for instrument_id, membership in primary_memberships(
            repository.load_track_memberships(as_of)
        ).items()
        if membership.track_id in configured_tracks
    }

    prices = repository.load_latest_prices(as_of)
    price_map: dict[str, Mapping] = (
        {row["instrument_id"]: row for row in prices.to_dict("records")}
        if not prices.empty
        else {}
    )

    fundamentals = repository.load_available_fundamentals(as_of)
    metric_inputs: dict[str, dict[str, float]] = defaultdict(dict)
    report_periods: dict[str, date] = {}
    roe_history: dict[str, list[tuple[str, float]]] = defaultdict(list)
    eps_history: dict[str, list[tuple[str, float]]] = defaultdict(list)
    if not fundamentals.empty:
        latest = fundamentals.groupby("instrument_id")["report_period"].max()
        latest_rows = fundamentals[
            fundamentals["report_period"] == fundamentals["instrument_id"].map(latest)
        ]
        for row in latest_rows.to_dict("records"):
            instrument_id = row["instrument_id"]
            metric_inputs[instrument_id][row["metric"]] = float(row["value"])
            report_periods.setdefault(
                instrument_id, date.fromisoformat(str(row["report_period"])[:10])
            )
        history_rows = fundamentals[fundamentals["metric"].isin(["roe", "eps"])]
        for row in history_rows[
            ["instrument_id", "report_period", "metric", "value"]
        ].to_dict("records"):
            bucket = roe_history if row["metric"] == "roe" else eps_history
            bucket[str(row["instrument_id"])].append(
                (str(row["report_period"]), float(row["value"]))
            )

    exclusions: dict[str, str] = {}
    inputs: dict[str, dict[str, float]] = {}

    for instrument_id, instrument in instruments.items():
        if instrument.list_date and instrument.list_date > as_of:
            exclusions[instrument_id] = "not_listed"
            continue
        if instrument.delist_date and instrument.delist_date < as_of:
            exclusions[instrument_id] = "delisted"
            continue
        price = price_map.get(instrument_id)
        if price is None:
            exclusions[instrument_id] = "no_price"
            continue
        if bool(price["is_st"]):
            exclusions[instrument_id] = "st"
            continue
        if instrument_id not in memberships:
            exclusions[instrument_id] = "no_track"
            continue
        if _board_excluded(strategy, instrument_id, memberships[instrument_id].track_id):
            exclusions[instrument_id] = "board_not_buyable"
            continue
        if instrument_id not in metric_inputs:
            exclusions[instrument_id] = "no_fundamental"
            continue
        payload = dict(metric_inputs[instrument_id])
        payload["close"] = float(price["close"])
        inputs[instrument_id] = payload

    if inputs:
        risk_start = as_of - timedelta(days=PRICE_HISTORY_LOOKBACK_DAYS)
        price_history = repository.load_prices_for(list(inputs), risk_start, as_of)
        closes_by_id: dict[str, list[float]] = defaultdict(list)
        dates_by_id: dict[str, list[date]] = defaultdict(list)
        if not price_history.empty:
            ordered = price_history.sort_values(["instrument_id", "trade_date"])
            for row in ordered[["instrument_id", "trade_date", "close"]].to_dict("records"):
                instrument_id = str(row["instrument_id"])
                closes_by_id[instrument_id].append(float(row["close"]))
                dates_by_id[instrument_id].append(
                    date.fromisoformat(str(row["trade_date"])[:10])
                )
        actions_by_id: dict[str, list[tuple[date, float, float]]] = defaultdict(list)
        actions = repository.load_actions_between(risk_start, as_of)
        if not actions.empty:
            for row in actions[
                ["instrument_id", "ex_date", "cash_per_share", "share_ratio"]
            ].to_dict("records"):
                instrument_id = str(row["instrument_id"])
                if instrument_id not in inputs:
                    continue
                actions_by_id[instrument_id].append(
                    (
                        date.fromisoformat(str(row["ex_date"])[:10]),
                        float(row["cash_per_share"] or 0.0),
                        float(row["share_ratio"] or 0.0),
                    )
                )
        for instrument_id, payload in inputs.items():
            ttm = ttm_eps_from_history(eps_history.get(instrument_id, []))
            if ttm is not None:
                payload["eps_ttm"] = ttm
            elif payload.get("eps") is not None:
                payload["eps_ttm"] = payload["eps"]
            adjusted = adjust_closes_for_actions(
                dates_by_id.get(instrument_id, []),
                closes_by_id.get(instrument_id, []),
                actions_by_id.get(instrument_id, []),
            )
            attach_risk_inputs(
                payload,
                adjusted,
                roe_history.get(instrument_id, []),
            )

    require_risk = (
        float(strategy.scoring.dimensions.get("risk_resilience", 0.0)) > 0.0
    )
    required_dimensions = ("risk_resilience",) if require_risk else ()
    result = score_cross_section(
        default_registry(),
        inputs,
        strategy.scoring.dimensions,
        required_dimensions=required_dimensions,
    )
    for instrument_id in inputs:
        if instrument_id not in result.composite:
            dimensions = result.dimension_scores.get(instrument_id, {})
            if require_risk and "risk_resilience" not in dimensions:
                exclusions[instrument_id] = "missing_risk_data"
            else:
                exclusions[instrument_id] = "insufficient_coverage"

    scored_memberships = {
        instrument_id: memberships[instrument_id]
        for instrument_id in result.composite
        if instrument_id in memberships
    }

    return SelectionResult(
        as_of=as_of,
        report_periods={
            key: value for key, value in report_periods.items() if key in result.composite
        },
        scores=dict(result.composite),
        dimension_scores=dict(result.dimension_scores),
        coverage=dict(result.coverage),
        memberships=scored_memberships,
        exclusions=exclusions,
    )


def _board_excluded(
    strategy: StrategyConfig, instrument_id: str, track_id: str
) -> bool:
    """赛道声明了买不了的板块时，直接把该板块个股排除出选股池。"""
    excluded = strategy.hybrid.board_excludes.get(track_id)
    if not excluded:
        return False
    return instrument_board(instrument_id) in excluded
