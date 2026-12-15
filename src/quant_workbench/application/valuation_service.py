"""估值风险诊断：PE/PB 历史分位与组合暴露。

只做诊断与提示，不改写默认评分、目标权重或生成交易指令。
PE 使用滚动 12 个月 EPS（由累计口径拼接），PB 使用最新每股净资产；
历史分位基于同一标的在季度末的估值序列，样本不足时留空。
"""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Sequence

import pandas as pd

from .. import __version__
from ..data.repositories.sqlite_repo import SqliteRepository
from .run_service import RunOutcome, latest_snapshot_id

WATCH_PERCENTILE = 0.80
EXTREME_PERCENTILE = 0.90
MIN_OBSERVATIONS = 8
CAVEATS = [
    "估值风险只做诊断，不改写默认评分、目标权重或生成交易指令。",
    "PE 使用滚动 12 个月 EPS：年报 EPS，或上年年报 + 本期累计 - 上年同期累计；EPS<=0 时 PE 留空。",
    "PB 使用最新已公告的每股净资产；BPS<=0 时 PB 留空。",
    "历史分位基于该标的在季度末的估值序列（不含当前时点），至少需要 8 个有效历史季度；不足时留空，不强行填充。",
    "财务数据按公告日可用；不同公司披露节奏不同，季度末估值可能使用稍早的报告期。",
    "组合暴露只覆盖选中组合，未建模指数成分、行业估值中枢与场内折溢价。",
]


@dataclass
class ValuationPoint:
    instrument_id: str
    name: str
    track_id: str
    weight: float
    pe_ttm: float | None = None
    pe_percentile: float | None = None
    pe_observations: int = 0
    pb: float | None = None
    pb_percentile: float | None = None
    pb_observations: int = 0
    flag: str = "insufficient"

    @property
    def max_percentile(self) -> float | None:
        values = [
            value
            for value in (self.pe_percentile, self.pb_percentile)
            if value is not None
        ]
        return max(values) if values else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "name": self.name,
            "track_id": self.track_id,
            "weight": round(self.weight, 6),
            "pe_ttm": None if self.pe_ttm is None else round(self.pe_ttm, 3),
            "pe_percentile": (
                None if self.pe_percentile is None else round(self.pe_percentile, 6)
            ),
            "pe_observations": self.pe_observations,
            "pb": None if self.pb is None else round(self.pb, 3),
            "pb_percentile": (
                None if self.pb_percentile is None else round(self.pb_percentile, 6)
            ),
            "pb_observations": self.pb_observations,
            "flag": self.flag,
        }


@dataclass
class ValuationRiskResult:
    as_of: date
    selection_run_id: str
    watch_percentile: float = WATCH_PERCENTILE
    extreme_percentile: float = EXTREME_PERCENTILE
    min_observations: int = MIN_OBSERVATIONS
    total_weight: float = 0.0
    covered_weight: float = 0.0
    pe_weighted_percentile: float | None = None
    pb_weighted_percentile: float | None = None
    high_valuation_weight: float | None = None
    extreme_valuation_weight: float | None = None
    rows: list[ValuationPoint] = field(default_factory=list)
    alerts: list[dict[str, str]] = field(default_factory=list)
    caveats: list[str] = field(default_factory=lambda: list(CAVEATS))

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "selection_run_id": self.selection_run_id,
            "thresholds": {
                "watch": self.watch_percentile,
                "extreme": self.extreme_percentile,
                "min_observations": self.min_observations,
            },
            "portfolio": {
                "total_weight": round(self.total_weight, 6),
                "covered_weight": round(self.covered_weight, 6),
                "coverage": (
                    None
                    if self.total_weight <= 0
                    else round(self.covered_weight / self.total_weight, 6)
                ),
                "pe_weighted_percentile": (
                    None
                    if self.pe_weighted_percentile is None
                    else round(self.pe_weighted_percentile, 6)
                ),
                "pb_weighted_percentile": (
                    None
                    if self.pb_weighted_percentile is None
                    else round(self.pb_weighted_percentile, 6)
                ),
                "high_valuation_weight": (
                    None
                    if self.high_valuation_weight is None
                    else round(self.high_valuation_weight, 6)
                ),
                "extreme_valuation_weight": (
                    None
                    if self.extreme_valuation_weight is None
                    else round(self.extreme_valuation_weight, 6)
                ),
            },
            "rows": [item.to_dict() for item in self.rows],
            "alerts": self.alerts,
            "caveats": self.caveats,
        }


def compute_valuation_risk(
    repository: SqliteRepository,
    *,
    selection_run_id: str | None = None,
    as_of: date | None = None,
    watch_percentile: float = WATCH_PERCENTILE,
    extreme_percentile: float = EXTREME_PERCENTILE,
    min_observations: int = MIN_OBSERVATIONS,
) -> ValuationRiskResult:
    if not 0.0 < watch_percentile < 1.0:
        raise ValueError("高估观察阈值必须在 (0, 1) 之间")
    if not 0.0 < extreme_percentile < 1.0:
        raise ValueError("极端估值阈值必须在 (0, 1) 之间")
    if extreme_percentile <= watch_percentile:
        raise ValueError("极端估值阈值必须高于高估观察阈值")
    if min_observations < 4:
        raise ValueError("历史分位至少需要 4 个季度观测")

    record, weights, names, tracks = _load_selection_portfolio(
        repository, selection_run_id
    )
    as_of = as_of or date.fromisoformat(str(record["start_date"])[:10])
    instruments = sorted(weights)
    if not instruments:
        raise ValueError("选股运行没有持仓权重")

    prices = _price_pivot(repository, instruments, as_of)
    fundamentals = _fundamental_frame(repository, instruments)
    quarter_days = _quarter_days(fundamentals, as_of)

    rows: list[ValuationPoint] = []
    for instrument_id in instruments:
        history_pe: list[float] = []
        history_pb: list[float] = []
        for day in quarter_days:
            if day >= as_of:
                continue
            pe, pb = _valuation_on(instrument_id, day, prices, fundamentals)
            if pe is not None:
                history_pe.append(pe)
            if pb is not None:
                history_pb.append(pb)
        current_pe, current_pb = _valuation_on(
            instrument_id, as_of, prices, fundamentals
        )
        pe_percentile, pe_count = _percentile(
            history_pe, current_pe, min_observations
        )
        pb_percentile, pb_count = _percentile(
            history_pb, current_pb, min_observations
        )
        flag = _flag(pe_percentile, pb_percentile, watch_percentile, extreme_percentile)
        rows.append(
            ValuationPoint(
                instrument_id=instrument_id,
                name=names.get(instrument_id, ""),
                track_id=tracks.get(instrument_id, ""),
                weight=float(weights[instrument_id]),
                pe_ttm=current_pe,
                pe_percentile=pe_percentile,
                pe_observations=pe_count,
                pb=current_pb,
                pb_percentile=pb_percentile,
                pb_observations=pb_count,
                flag=flag,
            )
        )

    result = ValuationRiskResult(
        as_of=as_of,
        selection_run_id=str(record["run_id"]),
        watch_percentile=watch_percentile,
        extreme_percentile=extreme_percentile,
        min_observations=min_observations,
        rows=rows,
    )
    _aggregate_portfolio(result)
    return result


def run_valuation_risk_and_archive(
    repository: SqliteRepository,
    *,
    selection_run_id: str | None = None,
    as_of: date | None = None,
    watch_percentile: float = WATCH_PERCENTILE,
    extreme_percentile: float = EXTREME_PERCENTILE,
    min_observations: int = MIN_OBSERVATIONS,
    out_root: str | Path = "output/valuation",
    snapshot_dir: str | Path = "data/snapshots",
) -> RunOutcome:
    record, weights, _, _ = _load_selection_portfolio(repository, selection_run_id)
    as_of = as_of or date.fromisoformat(str(record["start_date"])[:10])
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(
        f"{record['run_id']}{as_of}{watch_percentile}{extreme_percentile}".encode()
    ).hexdigest()[:8]
    run_id = f"val_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(
        f"估值风险诊断 {run_id}\n选股运行：{record['run_id']}\n"
        f"数据时点：{as_of}\n阈值：观察 {watch_percentile:.0%}，"
        f"极端 {extreme_percentile:.0%}\n",
        encoding="utf-8",
    )
    repository.save_research_run(
        run_id=run_id,
        run_type="valuation_risk",
        status="running",
        strategy_id=str(record.get("strategy_id") or ""),
        strategy_version=str(record.get("strategy_version") or ""),
        start_date=as_of.isoformat(),
        end_date=as_of.isoformat(),
        config_json=str(record.get("config_json") or "{}"),
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=latest_snapshot_id(snapshot_dir),
        code_version=__version__,
        log_path=str(log_path),
        started_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    try:
        result = compute_valuation_risk(
            repository,
            selection_run_id=str(record["run_id"]),
            as_of=as_of,
            watch_percentile=watch_percentile,
            extreme_percentile=extreme_percentile,
            min_observations=min_observations,
        )
        from .quality_report import render_valuation_report

        (out_dir / "valuation.json").write_text(
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        _write_holdings(out_dir / "holdings.csv", result)
        (out_dir / "report.md").write_text(
            render_valuation_report(run_id, result), encoding="utf-8"
        )
        summary = {
            "holdings": len(result.rows),
            "covered_weight": result.covered_weight,
            "pe_weighted_percentile": result.pe_weighted_percentile,
            "pb_weighted_percentile": result.pb_weighted_percentile,
            "high_valuation_weight": result.high_valuation_weight,
            "extreme_valuation_weight": result.extreme_valuation_weight,
        }
        repository.update_research_run(
            run_id,
            status="completed",
            summary_json=json.dumps(summary, ensure_ascii=False),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(
                f"[OK] 持仓 {len(result.rows)}，已覆盖权重 "
                f"{result.covered_weight:.2%}\n"
            )
        return RunOutcome(
            run_id=run_id,
            run_type="valuation_risk",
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
            run_type="valuation_risk",
            status="failed",
            out_dir=out_dir,
            error=message,
        )


def _load_selection_portfolio(
    repository: SqliteRepository, selection_run_id: str | None
) -> tuple[dict[str, Any], dict[str, float], dict[str, str], dict[str, str]]:
    run_id = selection_run_id
    if not run_id:
        runs = repository.load_research_runs(
            limit=1, run_type="selection", status="completed"
        )
        if runs.empty:
            raise ValueError("没有已完成选股运行，无法评估组合估值暴露")
        run_id = str(runs.iloc[0]["run_id"])
    record = repository.load_research_run(run_id)
    if record is None:
        raise ValueError(f"选股运行不存在：{run_id}")
    if record["run_type"] != "selection":
        raise ValueError(f"不是选股运行：{run_id}")
    if record["status"] != "completed":
        raise ValueError(f"选股运行未完成：{run_id}")
    path = Path(record["output_dir"]) / "candidates.csv"
    if not path.is_file():
        raise ValueError(f"选股运行缺少 candidates.csv：{run_id}")

    weights: dict[str, float] = {}
    names: dict[str, str] = {}
    tracks: dict[str, str] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            instrument_id = str(row.get("instrument_id") or "").strip()
            if not instrument_id:
                continue
            try:
                weight = float(row.get("weight") or 0.0)
            except ValueError:
                continue
            if weight <= 0:
                continue
            weights[instrument_id] = weight
            names[instrument_id] = str(row.get("name") or "")
            tracks[instrument_id] = str(row.get("track_id") or "")
    return record, weights, names, tracks


def _price_pivot(
    repository: SqliteRepository, instrument_ids: Sequence[str], as_of: date
) -> pd.DataFrame:
    frame = repository.load_prices_for(
        instrument_ids, date(2020, 1, 1), as_of
    )
    if frame.empty:
        return pd.DataFrame()
    pivot = frame.pivot(index="trade_date", columns="instrument_id", values="close")
    return pivot.sort_index().ffill()


def _fundamental_frame(
    repository: SqliteRepository, instrument_ids: Sequence[str]
) -> pd.DataFrame:
    frame = repository.load_fundamentals()
    if frame.empty:
        return frame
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
        frame["report_period"].notna()
        & frame["available_datetime"].notna()
        & frame["value"].notna()
    ]
    return frame.sort_values(["instrument_id", "metric", "report_period"])


def _quarter_days(fundamentals: pd.DataFrame, as_of: date) -> list[date]:
    if fundamentals.empty:
        return []
    first = fundamentals["report_period"].min()
    if pd.isna(first):
        return []
    periods = pd.period_range(start=first, end=pd.Timestamp(as_of), freq="Q")
    days: list[date] = []
    for period in periods:
        day = min(period.end_time.date(), as_of)
        if not days or day != days[-1]:
            days.append(day)
    return days


def _valuation_on(
    instrument_id: str,
    day: date,
    prices: pd.DataFrame,
    fundamentals: pd.DataFrame,
) -> tuple[float | None, float | None]:
    close = _close_on(prices, day, instrument_id)
    if close is None:
        return None, None
    cutoff = pd.Timestamp(day) + pd.Timedelta(hours=23, minutes=59)
    eligible = fundamentals[
        (fundamentals["instrument_id"] == instrument_id)
        & (fundamentals["available_datetime"] <= cutoff)
        & (fundamentals["report_period"] <= pd.Timestamp(day))
    ]
    if eligible.empty:
        return None, None
    eps = (
        eligible[eligible["metric"] == "eps"]
        .drop_duplicates("report_period", keep="last")
        .set_index("report_period")["value"]
    )
    bps = (
        eligible[eligible["metric"] == "bps"]
        .drop_duplicates("report_period", keep="last")
        .set_index("report_period")["value"]
    )
    pe = None
    ttm = ttm_eps(eps)
    if ttm is not None and ttm > 0 and close > 0:
        pe = close / ttm
    pb = None
    if not bps.empty:
        latest_bps = float(bps.iloc[-1])
        if latest_bps > 0 and close > 0:
            pb = close / latest_bps
    return pe, pb


def ttm_eps(eps: pd.Series) -> float | None:
    """由累计 EPS 计算滚动 12 个月 EPS；缺少上年同期时返回 None。"""
    if eps.empty:
        return None
    latest = eps.index[-1]
    if pd.isna(latest):
        return None
    latest_date = latest.date()
    if latest_date.month == 12:
        return float(eps.iloc[-1])
    year = latest_date.year
    annual = pd.Timestamp(date(year - 1, 12, 31))
    prior_same = pd.Timestamp(date(year - 1, latest_date.month, latest_date.day))
    if annual not in eps.index or prior_same not in eps.index:
        return None
    return float(eps.loc[annual]) + float(eps.iloc[-1]) - float(eps.loc[prior_same])


def _close_on(
    prices: pd.DataFrame, day: date, instrument_id: str
) -> float | None:
    if prices.empty or instrument_id not in prices.columns:
        return None
    window = prices.loc[: day.isoformat()]
    if window.empty:
        return None
    value = window[instrument_id].iloc[-1]
    if pd.isna(value) or float(value) <= 0:
        return None
    return float(value)


def _percentile(
    history: list[float], current: float | None, min_observations: int
) -> tuple[float | None, int]:
    if current is None or len(history) < min_observations:
        return None, len(history)
    return sum(value <= current for value in history) / len(history), len(history)


def _flag(
    pe_percentile: float | None,
    pb_percentile: float | None,
    watch: float,
    extreme: float,
) -> str:
    values = [value for value in (pe_percentile, pb_percentile) if value is not None]
    if not values:
        return "insufficient"
    highest = max(values)
    if highest >= extreme:
        return "extreme"
    if highest >= watch:
        return "watch"
    return "normal"


def _aggregate_portfolio(result: ValuationRiskResult) -> None:
    result.total_weight = sum(item.weight for item in result.rows)
    covered = [item for item in result.rows if item.max_percentile is not None]
    result.covered_weight = sum(item.weight for item in covered)
    if result.covered_weight <= 0:
        result.alerts = [
            {
                "level": "info",
                "message": "持仓缺少足够的季度估值历史，暂无法计算组合估值暴露。",
            }
        ]
        return

    pe_pairs = [
        (item.weight, item.pe_percentile)
        for item in result.rows
        if item.pe_percentile is not None
    ]
    pb_pairs = [
        (item.weight, item.pb_percentile)
        for item in result.rows
        if item.pb_percentile is not None
    ]
    result.pe_weighted_percentile = _weighted(pe_pairs)
    result.pb_weighted_percentile = _weighted(pb_pairs)
    result.high_valuation_weight = (
        sum(
            item.weight
            for item in covered
            if (item.max_percentile or 0.0) >= result.watch_percentile
        )
        / result.covered_weight
    )
    result.extreme_valuation_weight = (
        sum(
            item.weight
            for item in covered
            if (item.max_percentile or 0.0) >= result.extreme_percentile
        )
        / result.covered_weight
    )

    alerts: list[dict[str, str]] = []
    if (
        result.pe_weighted_percentile is not None
        and result.pe_weighted_percentile >= result.watch_percentile
    ):
        alerts.append(
            {
                "level": "warn",
                "message": (
                    f"组合 PE 加权历史分位 {result.pe_weighted_percentile:.0%}，"
                    "处于历史偏高区间。"
                ),
            }
        )
    if (
        result.pb_weighted_percentile is not None
        and result.pb_weighted_percentile >= result.watch_percentile
    ):
        alerts.append(
            {
                "level": "warn",
                "message": (
                    f"组合 PB 加权历史分位 {result.pb_weighted_percentile:.0%}，"
                    "处于历史偏高区间。"
                ),
            }
        )
    if result.extreme_valuation_weight >= 0.20:
        alerts.append(
            {
                "level": "warn",
                "message": (
                    f"极端估值持仓占已覆盖权重 {result.extreme_valuation_weight:.0%}，"
                    "建议复核目标权重与安全边际。"
                ),
            }
        )
    if result.total_weight > 0 and result.covered_weight / result.total_weight < 0.60:
        alerts.append(
            {
                "level": "info",
                "message": (
                    f"估值分位覆盖权重 {result.covered_weight / result.total_weight:.0%}，"
                    "覆盖不足时组合暴露的代表性有限。"
                ),
            }
        )
    if not alerts:
        alerts.append(
            {"level": "info", "message": "组合估值分位未触发高估观察阈值。"}
        )
    result.alerts = alerts


def _weighted(pairs: list[tuple[float, float]]) -> float | None:
    total = sum(weight for weight, _ in pairs)
    if total <= 0:
        return None
    return sum(weight * value for weight, value in pairs) / total


def _write_holdings(path: Path, result: ValuationRiskResult) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "instrument_id",
                "name",
                "track_id",
                "weight",
                "pe_ttm",
                "pe_percentile",
                "pe_observations",
                "pb",
                "pb_percentile",
                "pb_observations",
                "flag",
            ]
        )
        for item in result.rows:
            writer.writerow(
                [
                    item.instrument_id,
                    item.name,
                    item.track_id,
                    f"{item.weight:.6f}",
                    "" if item.pe_ttm is None else f"{item.pe_ttm:.3f}",
                    "" if item.pe_percentile is None else f"{item.pe_percentile:.6f}",
                    item.pe_observations,
                    "" if item.pb is None else f"{item.pb:.3f}",
                    "" if item.pb_percentile is None else f"{item.pb_percentile:.6f}",
                    item.pb_observations,
                    item.flag,
                ]
            )


__all__ = [
    "CAVEATS",
    "EXTREME_PERCENTILE",
    "MIN_OBSERVATIONS",
    "ValuationPoint",
    "ValuationRiskResult",
    "WATCH_PERCENTILE",
    "compute_valuation_risk",
    "run_valuation_risk_and_archive",
    "ttm_eps",
]
