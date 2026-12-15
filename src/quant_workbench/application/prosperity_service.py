"""赛道景气度看板（M4-4H）。

自动指标按赛道聚合财务、估值、动量与成交额，只做描述性展示；
产品价格、订单、产能和库存等不可稳定获取的信息由人工录入，保留日期与来源。
看板不改写赛道权重，也不生成交易指令。
"""

from __future__ import annotations

import csv
import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any

import pandas as pd

from .. import __version__
from ..data.repositories.sqlite_repo import SqliteRepository
from ..domain.prosperity import PROSPERITY_ITEMS, ProsperityNote
from ..domain.selection.membership import primary_memberships
from ..domain.strategy import TIER_LABELS, StrategyConfig
from .prosperity_compare import COMPARE_FIELDS, ProsperityComparison, compare_prosperity_boards
from .run_service import RunOutcome, latest_snapshot_id

TRADING_WINDOW = 250
MOMENTUM_WINDOWS = (20, 60)
VALUATION_QUARTERS = 16
MIN_MEMBERS = 3
CAVEATS = [
    "自动指标只做描述性展示，不直接改写赛道权重，也不生成交易指令。",
    "财务指标取数据时点前已公告的最新报告期，按赛道内中位数聚合；研发费用率当前数据源不可得。",
    "估值分位使用最近 16 个季度末的盈利收益率（EPS / 收盘价）中位数，历史分位不含当前截断点；EPS 为累计口径，只作观察。",
    "动量与成交额占比基于最近 250 个交易日的日线；成交额占比为赛道成员成交额之和占全市场成交额的比例。",
    "拥挤度 = 0.5 × 成交额占比历史分位 + 0.5 × 60 日动量横截面分位，高值表示交易拥挤，不代表风险即将释放。",
    "人工观察由用户录入，保留数据日期与来源，不参与自动评分或调仓。",
    "看板只在手动运行时更新；未运行期间不生成新结论，数据时点以页面与报告为准。",
]


@dataclass
class TrackMetric:
    track_id: str
    name: str
    tier: str
    members: int
    priced_members: int
    report_period: str
    revenue_yoy: float | None
    net_profit_yoy: float | None
    gross_margin: float | None
    gross_margin_delta: float | None
    roe: float | None
    earnings_yield: float | None
    valuation_percentile: float | None
    momentum_20d: float | None
    momentum_60d: float | None
    turnover_share: float | None
    turnover_share_percentile: float | None
    crowding: float | None
    notes: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload = {
            key: getattr(self, key)
            for key in (
                "track_id",
                "name",
                "tier",
                "members",
                "priced_members",
                "report_period",
                "revenue_yoy",
                "net_profit_yoy",
                "gross_margin",
                "gross_margin_delta",
                "roe",
                "earnings_yield",
                "valuation_percentile",
                "momentum_20d",
                "momentum_60d",
                "turnover_share",
                "turnover_share_percentile",
                "crowding",
            )
        }
        payload["notes"] = self.notes
        return payload


@dataclass
class ProsperityBoard:
    as_of: date
    price_date: str = ""
    tracks: list[TrackMetric] = field(default_factory=list)
    notes_count: int = 0
    caveats: list[str] = field(default_factory=lambda: list(CAVEATS))

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "price_date": self.price_date,
            "tracks": [item.to_dict() for item in self.tracks],
            "notes_count": self.notes_count,
            "caveats": self.caveats,
        }


def add_prosperity_note(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    *,
    track_id: str,
    item: str,
    as_of: date,
    value: float | None = None,
    unit: str = "",
    source: str = "manual",
    note: str = "",
) -> ProsperityNote:
    known = {track.track_id for track in strategy.tracks.items}
    if track_id not in known:
        raise ValueError(f"未知赛道：{track_id}")
    if item not in PROSPERITY_ITEMS:
        raise ValueError(f"未知观察项：{item}")
    model = ProsperityNote(
        note_id=f"pn_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}",
        track_id=track_id,
        item=item,
        value=value,
        unit=unit,
        as_of=as_of,
        source=source or "manual",
        note=note,
    )
    repository.append_prosperity_notes([model])
    return model


def compute_prosperity(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    as_of: date | None = None,
) -> ProsperityBoard:
    as_of = as_of or date.today()
    memberships = primary_memberships(repository.load_track_memberships(as_of))
    members_by_track: dict[str, list[str]] = {}
    for track in strategy.tracks.items:
        members_by_track[track.track_id] = sorted(
            instrument_id
            for instrument_id, membership in memberships.items()
            if membership.track_id == track.track_id
        )
    all_members = sorted({item for ids in members_by_track.values() for item in ids})
    board = ProsperityBoard(as_of=as_of)
    if not all_members:
        return board

    fund = _fundamental_panel(repository, all_members)
    notes_frame = repository.load_prosperity_notes(as_of)
    board.notes_count = len(notes_frame)
    notes_by_track = _notes_by_track(notes_frame)

    recent_start = as_of - timedelta(days=420)
    recent = repository.load_prices(start=recent_start.isoformat(), end=as_of.isoformat())
    recent = _valid_prices(recent)
    if not recent.empty:
        dates = sorted(recent["trade_date"].unique())[-TRADING_WINDOW:]
        recent = recent[recent["trade_date"].isin(dates)]
        board.price_date = str(dates[-1])
    amount = _panel(recent, "amount")
    close_all = _panel(recent, "close")

    long_start = as_of - timedelta(days=365 * 5)
    member_prices = _valid_prices(
        repository.load_prices_for(all_members, long_start, as_of)
    )
    member_close = _panel(member_prices, "close")
    quarter_dates = _quarter_dates(as_of, VALUATION_QUARTERS)

    latest_by_metric = _latest_metrics(fund, as_of)
    gross_previous = _previous_gross_margin(fund, as_of)
    report_periods = _latest_report_periods(fund, as_of)

    metrics: list[TrackMetric] = []
    for track in strategy.tracks.items:
        ids = members_by_track[track.track_id]
        valuations = _valuation_series(fund, member_close, ids, quarter_dates)
        current_yield = valuations[-1] if valuations else None
        history_valuations = valuations[:-1]
        percentile = None
        if current_yield is not None and len(history_valuations) >= 4:
            percentile = sum(
                value <= current_yield for value in history_valuations
            ) / len(history_valuations)
        turnover_share, turnover_percentile = _turnover(
            amount, ids
        )
        revenue_yoy = _median_metric(latest_by_metric, "revenue_yoy", ids)
        gross_margin = _median_metric(latest_by_metric, "gross_margin", ids)
        previous_margin = _median_metric(gross_previous, "gross_margin", ids)
        metrics.append(
            TrackMetric(
                track_id=track.track_id,
                name=track.name,
                tier=TIER_LABELS[track.tier],
                members=len(ids),
                priced_members=len([item for item in ids if item in close_all.columns]),
                report_period=max(
                    (report_periods.get(item, "") for item in ids), default=""
                ),
                revenue_yoy=revenue_yoy,
                net_profit_yoy=_median_metric(latest_by_metric, "net_profit_yoy", ids),
                gross_margin=gross_margin,
                gross_margin_delta=(
                    None
                    if gross_margin is None or previous_margin is None
                    else gross_margin - previous_margin
                ),
                roe=_median_metric(latest_by_metric, "roe", ids),
                earnings_yield=current_yield,
                valuation_percentile=percentile,
                momentum_20d=_median_return(close_all, ids, MOMENTUM_WINDOWS[0]),
                momentum_60d=_median_return(close_all, ids, MOMENTUM_WINDOWS[1]),
                turnover_share=turnover_share,
                turnover_share_percentile=turnover_percentile,
                crowding=None,
                notes=notes_by_track.get(track.track_id, []),
            )
        )

    _apply_crowding(metrics)
    board.tracks = metrics
    return board


def run_prosperity_and_archive(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    as_of: date | None = None,
    *,
    out_root: str | Path = "output/prosperity",
    strategy_source: str = "",
    snapshot_dir: str | Path = "data/snapshots",
    report_type: str = "snapshot",
    baseline_run_id: str | None = None,
) -> RunOutcome:
    as_of = as_of or date.today()
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(
        f"{strategy.model_dump_json()}{as_of}{report_type}{baseline_run_id or ''}".encode()
    ).hexdigest()[:8]
    run_id = f"pros_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(
        f"景气度看板 {run_id}\n方案：{strategy.name}（{strategy.version}）\n"
        f"数据时点：{as_of}\n配置来源：{strategy_source or '内存'}\n",
        encoding="utf-8",
    )
    repository.save_research_run(
        run_id=run_id,
        run_type="prosperity",
        status="running",
        strategy_id=strategy.strategy_id,
        strategy_version=strategy.version,
        start_date=as_of.isoformat(),
        end_date=as_of.isoformat(),
        config_json=strategy.model_dump_json(indent=2),
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=latest_snapshot_id(snapshot_dir),
        code_version=__version__,
        log_path=str(log_path),
        started_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )

    try:
        board = compute_prosperity(repository, strategy, as_of)
        from .quality_report import (
            render_prosperity_comparison_report,
            render_prosperity_report,
        )

        (out_dir / "prosperity.json").write_text(
            json.dumps(board.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        _write_tracks(out_dir / "tracks.csv", board)
        _write_notes(out_dir / "notes.csv", repository.load_prosperity_notes(as_of))
        summary: dict[str, Any] = {
            "tracks": len(board.tracks),
            "notes": board.notes_count,
            "price_date": board.price_date,
            "data_date": board.as_of.isoformat(),
            "report_type": report_type,
        }
        if report_type == "quarterly":
            baseline = _baseline_board(repository, as_of, baseline_run_id, run_id)
            comparison = compare_prosperity_boards(
                board.to_dict(),
                baseline["payload"],
                current_run_id=run_id,
                baseline_run_id=baseline["run_id"],
            )
            (out_dir / "comparison.json").write_text(
                json.dumps(comparison.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            _write_comparison(out_dir / "comparison.csv", comparison)
            report_text = render_prosperity_comparison_report(run_id, comparison)
            summary["baseline_run_id"] = baseline["run_id"]
            summary["signals"] = comparison.counts()
        else:
            report_text = render_prosperity_report(run_id, board)
        (out_dir / "report.md").write_text(report_text, encoding="utf-8")
        repository.update_research_run(
            run_id,
            status="completed",
            summary_json=json.dumps(summary, ensure_ascii=False),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[OK] 赛道 {len(board.tracks)}，人工观察 {board.notes_count}\n")
        return RunOutcome(
            run_id=run_id,
            run_type="prosperity",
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
            run_type="prosperity",
            status="failed",
            out_dir=out_dir,
            error=message,
        )


def _fundamental_panel(
    repository: SqliteRepository, members: list[str]
) -> pd.DataFrame:
    frame = repository.load_fundamentals()
    if frame.empty:
        return frame
    frame = frame[frame["instrument_id"].isin(members)].copy()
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
    return frame[
        frame["available_datetime"].notna() & frame["value"].notna()
    ].copy()


def _latest_metrics(
    fund: pd.DataFrame, as_of: date
) -> dict[str, dict[str, float]]:
    cut = pd.Timestamp(as_of) + pd.Timedelta(hours=23, minutes=59)
    eligible = fund[fund["available_datetime"] <= cut]
    result: dict[str, dict[str, float]] = {}
    if eligible.empty:
        return result
    latest = eligible.sort_values(
        ["instrument_id", "metric", "report_period"]
    ).drop_duplicates(["instrument_id", "metric"], keep="last")
    for metric, group in latest.groupby("metric"):
        result[str(metric)] = {
            str(row["instrument_id"]): float(row["value"])
            for row in group.to_dict("records")
        }
    return result


def _previous_gross_margin(
    fund: pd.DataFrame, as_of: date
) -> dict[str, dict[str, float]]:
    cut = pd.Timestamp(as_of) + pd.Timedelta(hours=23, minutes=59)
    margin = fund[
        (fund["metric"] == "gross_margin") & (fund["available_datetime"] <= cut)
    ].sort_values(["instrument_id", "report_period"])
    if margin.empty:
        return {}
    margin = margin.copy()
    margin["previous"] = margin.groupby("instrument_id")["value"].shift(1)
    last = margin.drop_duplicates("instrument_id", keep="last")
    return {
        "gross_margin": {
            str(row["instrument_id"]): float(row["previous"])
            for row in last.to_dict("records")
            if pd.notna(row["previous"])
        }
    }


def _latest_report_periods(fund: pd.DataFrame, as_of: date) -> dict[str, str]:
    cut = pd.Timestamp(as_of) + pd.Timedelta(hours=23, minutes=59)
    eligible = fund[fund["available_datetime"] <= cut]
    if eligible.empty:
        return {}
    latest = eligible.groupby("instrument_id")["report_period"].max()
    return {
        str(instrument_id): value.date().isoformat()
        for instrument_id, value in latest.items()
        if pd.notna(value)
    }


def _median_metric(
    mapping: dict[str, dict[str, float]], metric: str, ids: list[str]
) -> float | None:
    values = [mapping.get(metric, {}).get(item) for item in ids]
    numbers = [value for value in values if value is not None]
    if len(numbers) < MIN_MEMBERS:
        return None
    return float(median(numbers))


def _valid_prices(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return frame
    result = frame.copy()
    result["close"] = pd.to_numeric(result["close"], errors="coerce")
    if "amount" in result.columns:
        result["amount"] = pd.to_numeric(result["amount"], errors="coerce")
    return result[result["close"] > 0]


def _panel(frame: pd.DataFrame, column: str) -> pd.DataFrame:
    if frame.empty or column not in frame.columns:
        return pd.DataFrame()
    return frame.pivot_table(
        index="trade_date", columns="instrument_id", values=column, aggfunc="last"
    ).sort_index()


def _median_return(panel: pd.DataFrame, ids: list[str], window: int) -> float | None:
    if panel.empty or len(panel) <= window:
        return None
    last = panel.iloc[-1]
    previous = panel.iloc[-1 - window]
    values = []
    for instrument_id in ids:
        if instrument_id not in last.index or instrument_id not in previous.index:
            continue
        end = last[instrument_id]
        start = previous[instrument_id]
        if pd.isna(end) or pd.isna(start) or start <= 0:
            continue
        values.append(float(end) / float(start) - 1.0)
    return float(median(values)) if len(values) >= MIN_MEMBERS else None


def _turnover(
    amount: pd.DataFrame, ids: list[str]
) -> tuple[float | None, float | None]:
    if amount.empty:
        return None, None
    present = [item for item in ids if item in amount.columns]
    if not present:
        return None, None
    total = amount.sum(axis=1)
    track = amount[present].sum(axis=1)
    shares = (track / total.replace(0, pd.NA)).dropna().astype(float)
    if len(shares) < 20:
        return None, None
    latest = float(shares.tail(20).mean())
    rolling = shares.rolling(20, min_periods=10).mean().dropna()
    percentile = None
    if len(rolling) >= 10:
        percentile = float((rolling <= latest).mean())
    return latest, percentile


def _valuation_series(
    fund: pd.DataFrame,
    member_close: pd.DataFrame,
    ids: list[str],
    quarter_dates: list[date],
) -> list[float]:
    series: list[float] = []
    for day in quarter_dates:
        cut = pd.Timestamp(day) + pd.Timedelta(hours=23, minutes=59)
        eligible = fund[
            (fund["available_datetime"] <= cut)
            & (fund["report_period"] <= pd.Timestamp(day))
        ]
        if eligible.empty:
            continue
        eps = eligible[eligible["metric"] == "eps"].sort_values(
            ["instrument_id", "report_period"]
        ).drop_duplicates("instrument_id", keep="last")
        if eps.empty:
            continue
        closes = _close_on(member_close, day)
        values = []
        for instrument_id, value in zip(eps["instrument_id"], eps["value"], strict=True):
            if instrument_id not in ids or float(value) <= 0:
                continue
            close = closes.get(str(instrument_id))
            if close and close > 0:
                values.append(float(value) / close)
        if len(values) >= MIN_MEMBERS:
            series.append(float(median(values)))
    return series


def _close_on(panel: pd.DataFrame, day: date) -> dict[str, float]:
    if panel.empty:
        return {}
    window = panel.loc[: day.isoformat()]
    if window.empty:
        return {}
    row = window.ffill().iloc[-1]
    return {
        str(instrument_id): float(value)
        for instrument_id, value in row.items()
        if pd.notna(value) and float(value) > 0
    }


def _quarter_dates(as_of: date, count: int) -> list[date]:
    periods = pd.period_range(end=pd.Timestamp(as_of), periods=count, freq="Q")
    return [min(period.end_time.date(), as_of) for period in periods]


def _apply_crowding(tracks: list[TrackMetric]) -> None:
    momentum = [
        (item.track_id, item.momentum_60d)
        for item in tracks
        if item.momentum_60d is not None
    ]
    momentum.sort(key=lambda pair: pair[1])
    rank = {
        track_id: (index / (len(momentum) - 1) if len(momentum) > 1 else 0.5)
        for index, (track_id, _) in enumerate(momentum)
    }
    for item in tracks:
        parts = []
        if item.turnover_share_percentile is not None:
            parts.append(item.turnover_share_percentile)
        if item.track_id in rank:
            parts.append(rank[item.track_id])
        if parts:
            item.crowding = sum(parts) / len(parts)


def _notes_by_track(frame: pd.DataFrame) -> dict[str, list[dict[str, Any]]]:
    if frame.empty:
        return {}
    result: dict[str, list[dict[str, Any]]] = {}
    for row in frame.to_dict("records"):
        track_id = str(row["track_id"])
        bucket = result.setdefault(track_id, [])
        if len(bucket) >= 3:
            continue
        bucket.append(
            {
                "item": str(row["item"]),
                "value": None if pd.isna(row["value"]) else float(row["value"]),
                "unit": str(row["unit"] or ""),
                "as_of": str(row["as_of"]),
                "source": str(row["source"] or ""),
                "note": str(row["note"] or ""),
            }
        )
    return result


def _write_tracks(path: Path, board: ProsperityBoard) -> None:
    header = [
        "track_id",
        "name",
        "tier",
        "members",
        "priced_members",
        "report_period",
        "revenue_yoy",
        "net_profit_yoy",
        "gross_margin",
        "gross_margin_delta",
        "roe",
        "earnings_yield",
        "valuation_percentile",
        "momentum_20d",
        "momentum_60d",
        "turnover_share",
        "turnover_share_percentile",
        "crowding",
    ]
    rows = []
    for item in board.tracks:
        rows.append(
            [
                "" if value is None else f"{value:.6f}" if isinstance(value, float) else str(value)
                for value in (
                    item.track_id,
                    item.name,
                    item.tier,
                    item.members,
                    item.priced_members,
                    item.report_period,
                    item.revenue_yoy,
                    item.net_profit_yoy,
                    item.gross_margin,
                    item.gross_margin_delta,
                    item.roe,
                    item.earnings_yield,
                    item.valuation_percentile,
                    item.momentum_20d,
                    item.momentum_60d,
                    item.turnover_share,
                    item.turnover_share_percentile,
                    item.crowding,
                )
            ]
        )
    _write_csv(path, header, rows)


def _write_notes(path: Path, frame: pd.DataFrame) -> None:
    header = ["note_id", "track_id", "item", "value", "unit", "as_of", "source", "note"]
    rows = []
    if not frame.empty:
        for row in frame.to_dict("records"):
            rows.append(
                [
                    str(row["note_id"]),
                    str(row["track_id"]),
                    str(row["item"]),
                    "" if pd.isna(row["value"]) else f"{float(row['value']):.6f}",
                    str(row["unit"] or ""),
                    str(row["as_of"]),
                    str(row["source"] or ""),
                    str(row["note"] or ""),
                ]
            )
    _write_csv(path, header, rows)


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _baseline_board(
    repository: SqliteRepository,
    as_of: date,
    baseline_run_id: str | None,
    current_run_id: str,
) -> dict[str, Any]:
    """取上期看板：显式指定优先，否则取日期早于当前时点的最近一次归档。"""
    if baseline_run_id:
        record = repository.load_research_run(baseline_run_id)
        if record is None:
            raise ValueError(f"上期看板不存在：{baseline_run_id}")
        run_id = baseline_run_id
    else:
        runs = repository.load_research_runs(
            limit=50, run_type="prosperity", status="completed"
        )
        picked = None
        for row in runs.to_dict("records"):
            run_id = str(row["run_id"])
            if run_id == current_run_id:
                continue
            if str(row.get("start_date") or "")[:10] >= as_of.isoformat():
                continue
            picked = run_id
            break
        if picked is None:
            raise ValueError("没有更早的看板可对比，请先生成一期快照或指定上期运行")
        run_id = picked
        record = repository.load_research_run(run_id)
        if record is None:
            raise ValueError(f"上期看板记录缺失：{run_id}")
    path = Path(str(record["output_dir"])) / "prosperity.json"
    if not path.is_file():
        raise ValueError(f"上期看板文件缺失：{path}")
    return {
        "run_id": run_id,
        "payload": json.loads(path.read_text(encoding="utf-8")),
    }


def _write_comparison(path: Path, comparison: ProsperityComparison) -> None:
    header = [
        "track_id",
        "name",
        "tier",
        "signal",
        "rank_before",
        "rank_after",
        "rank_shift",
    ]
    for key, _label, _unit in COMPARE_FIELDS:
        header.extend([key, f"{key}_before", f"{key}_delta"])
    rows: list[list[str]] = []
    for item in comparison.changes:
        row = [
            item.track_id,
            item.name,
            item.tier,
            item.signal,
            "" if item.rank_before is None else str(item.rank_before),
            "" if item.rank_after is None else str(item.rank_after),
            "" if item.rank_shift is None else f"{item.rank_shift:+d}",
        ]
        for key, _label, _unit in COMPARE_FIELDS:
            for value in (item.after.get(key), item.before.get(key), item.deltas.get(key)):
                row.append("" if value is None else f"{value:.6f}")
        rows.append(row)
    _write_csv(path, header, rows)


__all__ = [
    "CAVEATS",
    "ProsperityBoard",
    "TrackMetric",
    "add_prosperity_note",
    "compute_prosperity",
    "run_prosperity_and_archive",
]
