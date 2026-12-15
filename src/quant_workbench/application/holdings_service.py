"""持仓复盘（M4-4E）。

真实持仓只由用户追加的事件构成；策略模拟组合只从已保存的选股产物读取。
两者只在“差异视图”中对比，不合并收益，也不改写目标权重。
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from io import BytesIO
from pathlib import Path
from typing import Any

import pandas as pd

from .. import __version__
from ..data.repositories.sqlite_repo import SqliteRepository
from ..domain.holdings import HoldingError, HoldingEvent, build_positions
from ..domain.selection.membership import primary_memberships
from ..domain.strategy import TIER_LABELS
from .run_service import RunOutcome, latest_snapshot_id

TOL = 1e-9
EVENT_TYPE_ALIASES = {
    "init": "init",
    "initial": "init",
    "初始": "init",
    "建仓": "init",
    "buy": "buy",
    "买入": "buy",
    "加仓": "buy",
    "sell": "sell",
    "卖出": "sell",
    "减仓": "sell",
}
COLUMN_ALIASES = {
    "instrument_id": "instrument_id",
    "证券代码": "instrument_id",
    "代码": "instrument_id",
    "event_type": "event_type",
    "类型": "event_type",
    "操作": "event_type",
    "event_date": "event_date",
    "日期": "event_date",
    "交易日期": "event_date",
    "quantity": "quantity",
    "数量": "quantity",
    "股数": "quantity",
    "price": "price",
    "价格": "price",
    "成交价": "price",
    "fee": "fee",
    "费用": "fee",
    "手续费": "fee",
    "note": "note",
    "备注": "note",
}
REQUIRED_COLUMNS = ("instrument_id", "event_type", "event_date", "quantity", "price")
CAVEATS = [
    "真实持仓由录入的追加事件重放，成交价与费用按录入值，不含未记录的分红、送转与税费。",
    "市值使用数据时点及之前最近一个交易日收盘价；停牌或缺少行情的标的按未定价处理。",
    "赛道暴露按主归属聚合，未匹配赛道的标的归入“未分类”。",
    "与模型的差异只做对照，不把真实持仓并入策略回测，也不自动生成交易指令。",
    "持仓复盘仅用于个人记录与风险检查，不构成投资建议。",
]


@dataclass
class Alert:
    level: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"level": self.level, "message": self.message}


@dataclass
class HoldingImportResult:
    events: list[HoldingEvent] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    appended: int = 0
    batch_id: str = ""
    rows: int = 0


@dataclass
class PositionView:
    instrument_id: str
    name: str
    track_id: str
    tier: str
    board: str
    quantity: float
    average_cost: float
    cost_basis: float
    price: float | None
    price_date: str
    market_value: float | None
    unrealized_pnl: float | None
    unrealized_return: float | None
    weight: float | None
    realized_pnl: float
    first_event_date: str
    last_event_date: str
    events: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "name": self.name,
            "track_id": self.track_id,
            "tier": self.tier,
            "board": self.board,
            "quantity": round(self.quantity, 4),
            "average_cost": round(self.average_cost, 4),
            "cost_basis": round(self.cost_basis, 2),
            "price": None if self.price is None else round(self.price, 4),
            "price_date": self.price_date,
            "market_value": None if self.market_value is None else round(self.market_value, 2),
            "unrealized_pnl": (
                None if self.unrealized_pnl is None else round(self.unrealized_pnl, 2)
            ),
            "unrealized_return": (
                None if self.unrealized_return is None else round(self.unrealized_return, 6)
            ),
            "weight": None if self.weight is None else round(self.weight, 6),
            "realized_pnl": round(self.realized_pnl, 2),
            "first_event_date": self.first_event_date,
            "last_event_date": self.last_event_date,
            "events": self.events,
        }


@dataclass
class ModelDiffRow:
    instrument_id: str
    name: str
    model_weight: float
    holding_weight: float
    delta: float
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "name": self.name,
            "model_weight": round(self.model_weight, 6),
            "holding_weight": round(self.holding_weight, 6),
            "delta": round(self.delta, 6),
            "status": self.status,
        }


@dataclass
class ModelDiff:
    selection_run_id: str
    rows: list[ModelDiffRow] = field(default_factory=list)
    overlap_weight: float = 0.0
    tracking_diff: float = 0.0
    model_cash: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "selection_run_id": self.selection_run_id,
            "overlap_weight": round(self.overlap_weight, 6),
            "tracking_diff": round(self.tracking_diff, 6),
            "model_cash": round(self.model_cash, 6),
            "rows": [row.to_dict() for row in self.rows],
        }


@dataclass
class HoldingsReport:
    as_of: date
    positions: list[PositionView] = field(default_factory=list)
    closed_positions: list[str] = field(default_factory=list)
    total_cost: float = 0.0
    market_value: float = 0.0
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0
    track_exposure: dict[str, float] = field(default_factory=dict)
    board_exposure: dict[str, float] = field(default_factory=dict)
    alerts: list[Alert] = field(default_factory=list)
    missing_prices: list[str] = field(default_factory=list)
    price_date: str = ""
    diff: ModelDiff | None = None
    caveats: list[str] = field(default_factory=lambda: list(CAVEATS))

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "positions": [item.to_dict() for item in self.positions],
            "closed_positions": self.closed_positions,
            "total_cost": round(self.total_cost, 2),
            "market_value": round(self.market_value, 2),
            "realized_pnl": round(self.realized_pnl, 2),
            "unrealized_pnl": round(self.unrealized_pnl, 2),
            "track_exposure": {key: round(value, 6) for key, value in self.track_exposure.items()},
            "board_exposure": {key: round(value, 6) for key, value in self.board_exposure.items()},
            "alerts": [item.to_dict() for item in self.alerts],
            "missing_prices": self.missing_prices,
            "price_date": self.price_date,
            "model_diff": None if self.diff is None else self.diff.to_dict(),
            "caveats": self.caveats,
        }


def normalize_instrument_id(raw: Any) -> str:
    text = str(raw or "").strip().upper()
    digits = re.sub(r"\D", "", text)
    if len(digits) != 6:
        raise ValueError(f"证券代码格式非法：{raw!r}")
    suffix = ""
    if "." in text:
        parts = [part for part in text.split(".") if part]
        suffix = next((part for part in parts if part in {"SH", "SZ", "BJ"}), "")
    elif text.startswith(("SH", "SZ", "BJ")):
        suffix = text[:2]
    if not suffix:
        if digits.startswith(("6", "9")):
            suffix = "SH"
        elif digits.startswith(("4", "8")):
            suffix = "BJ"
        else:
            suffix = "SZ"
    return f"{digits}.{suffix}"


def add_holding_event(
    repository: SqliteRepository,
    *,
    instrument_id: str,
    event_type: str,
    event_date: date,
    quantity: float,
    price: float,
    fee: float = 0.0,
    note: str = "",
    allow_unknown: bool = False,
) -> HoldingEvent:
    normalized_type = EVENT_TYPE_ALIASES.get(str(event_type).strip().lower())
    if normalized_type is None:
        raise HoldingError(f"未知事件类型：{event_type}")
    event = HoldingEvent(
        event_id=_new_event_id(),
        instrument_id=normalize_instrument_id(instrument_id),
        event_type=normalized_type,  # type: ignore[arg-type]
        event_date=event_date,
        quantity=float(quantity),
        price=float(price),
        fee=float(fee or 0.0),
        note=note,
        source="manual",
    )
    existing = repository.load_holding_events()
    if not allow_unknown:
        _require_known(repository, [event.instrument_id])
    build_positions([*existing, event])
    repository.append_holding_events([event])
    return event


def parse_holding_file(
    source: str | Path | bytes,
    *,
    filename: str | None = None,
) -> HoldingImportResult:
    payload = source if isinstance(source, (bytes, bytearray)) else Path(source).read_bytes()
    batch_id = hashlib.sha256(payload).hexdigest()[:10]
    frame = _read_frame(payload, filename or getattr(source, "name", ""))
    result = HoldingImportResult(batch_id=batch_id, rows=len(frame))
    if frame.empty:
        result.errors.append("文件没有数据行")
        return result

    frame = frame.rename(
        columns={
            str(column).strip(): COLUMN_ALIASES.get(
                str(column).strip().lower(), str(column).strip().lower()
            )
            for column in frame.columns
        }
    )
    missing = [name for name in REQUIRED_COLUMNS if name not in frame.columns]
    if missing:
        result.errors.append("缺少列：" + "、".join(missing))
        return result

    for offset, row in frame.iterrows():
        line = int(offset) + 2 if isinstance(offset, int) else len(result.events) + 2
        if all(_blank(row.get(name)) for name in REQUIRED_COLUMNS):
            continue
        try:
            event_type = EVENT_TYPE_ALIASES.get(
                str(row.get("event_type", "")).strip().lower()
            )
            if event_type is None:
                raise ValueError(f"未知事件类型：{row.get('event_type')}")
            result.events.append(
                HoldingEvent(
                    event_id=f"imp_{batch_id}_{line:04d}",
                    instrument_id=normalize_instrument_id(row.get("instrument_id")),
                    event_type=event_type,  # type: ignore[arg-type]
                    event_date=_parse_date(row.get("event_date")),
                    quantity=_positive(row.get("quantity"), "数量"),
                    price=_number(row.get("price"), "价格"),
                    fee=_number(row.get("fee"), "费用") if not _blank(row.get("fee")) else 0.0,
                    note=str(row.get("note") or "").strip(),
                    batch_id=batch_id,
                    source="import",
                )
            )
        except Exception as exc:  # noqa: BLE001 - 汇总所有行错误，便于一次改完
            result.errors.append(f"第 {line} 行：{exc}")
    return result


def import_holdings(
    repository: SqliteRepository,
    source: str | Path | bytes,
    *,
    filename: str | None = None,
    apply: bool = False,
    allow_unknown: bool = False,
) -> HoldingImportResult:
    result = parse_holding_file(source, filename=filename)
    if result.errors:
        return result

    existing = repository.load_holding_events()
    existing_ids = {event.event_id for event in existing}
    fresh: list[HoldingEvent] = []
    for event in result.events:
        if event.event_id in existing_ids:
            result.skipped.append(event.event_id)
            continue
        fresh.append(event)
    result.events = fresh
    if not fresh:
        return result

    try:
        if not allow_unknown:
            _require_known(repository, [event.instrument_id for event in fresh])
        build_positions([*existing, *fresh])
    except ValueError as exc:  # 含 HoldingError
        result.errors.append(str(exc))
        return result

    if apply:
        result.appended = repository.append_holding_events(fresh)
    return result


def build_holdings_report(
    repository: SqliteRepository,
    *,
    as_of: date | None = None,
    selection_run_id: str | None = None,
    single_limit: float = 0.25,
    track_limit: float = 0.50,
    stale_days: int = 10,
) -> HoldingsReport:
    as_of = as_of or date.today()
    events = repository.load_holding_events()
    if not events:
        return HoldingsReport(as_of=as_of, alerts=[Alert("info", "还没有持仓事件，先录入初始持仓或买入记录。")])

    summary = build_positions(events)
    open_positions = summary.open_positions()
    names, _ = _instrument_lookup(repository)
    prices = repository.load_latest_prices(as_of)
    price_map = {
        str(row["instrument_id"]): (float(row["close"]), str(row["trade_date"])[:10])
        for row in prices.to_dict("records")
        if row["close"] is not None and not pd.isna(row["close"])
    }
    memberships = primary_memberships(repository.load_track_memberships(as_of))

    report = HoldingsReport(as_of=as_of)
    priced: list[PositionView] = []
    for instrument_id, position in sorted(open_positions.items()):
        price, price_date = price_map.get(instrument_id, (None, ""))
        market_value = price * position.quantity if price is not None else None
        if market_value is None:
            report.missing_prices.append(instrument_id)
        else:
            report.market_value += market_value
        report.total_cost += position.cost_basis
        membership = memberships.get(instrument_id)
        priced.append(
            PositionView(
                instrument_id=instrument_id,
                name=names.get(instrument_id, instrument_id),
                track_id=membership.track_id if membership else "未分类",
                tier=TIER_LABELS[membership.tier] if membership else "未分类",
                board=_board(instrument_id),
                quantity=position.quantity,
                average_cost=position.average_cost,
                cost_basis=position.cost_basis,
                price=price,
                price_date=price_date,
                market_value=market_value,
                unrealized_pnl=None if market_value is None else market_value - position.cost_basis,
                unrealized_return=(
                    None
                    if market_value is None or position.cost_basis <= TOL
                    else (market_value - position.cost_basis) / position.cost_basis
                ),
                weight=None,
                realized_pnl=position.realized_pnl,
                first_event_date=(
                    position.first_event_date.isoformat() if position.first_event_date else ""
                ),
                last_event_date=(
                    position.last_event_date.isoformat() if position.last_event_date else ""
                ),
                events=position.events,
            )
        )

    for row in priced:
        if row.market_value is not None and report.market_value > TOL:
            row.weight = row.market_value / report.market_value
    report.positions = sorted(
        priced, key=lambda item: (item.market_value is None, -(item.market_value or 0.0))
    )
    report.unrealized_pnl = sum(
        item.unrealized_pnl for item in priced if item.unrealized_pnl is not None
    )
    report.realized_pnl = summary.realized_pnl
    report.closed_positions = sorted(
        instrument_id
        for instrument_id, position in summary.positions.items()
        if position.quantity <= TOL
    )
    report.price_date = max((value[1] for value in price_map.values()), default="")

    weights = {item.instrument_id: (item.weight or 0.0) for item in priced}
    report.track_exposure = _aggregate(
        [(item.track_id, item.market_value or 0.0) for item in priced]
    )
    report.board_exposure = _aggregate(
        [(item.board, item.market_value or 0.0) for item in priced]
    )
    report.diff = compare_with_model(repository, weights, selection_run_id)
    report.alerts = _alerts(report, as_of, single_limit, track_limit, stale_days)
    return report


def compare_with_model(
    repository: SqliteRepository,
    holding_weights: dict[str, float],
    selection_run_id: str | None = None,
) -> ModelDiff | None:
    record = _resolve_selection(repository, selection_run_id)
    if record is None:
        return None
    path = Path(record["output_dir"]) / "candidates.csv"
    if not path.is_file():
        return None
    frame = pd.read_csv(path, encoding="utf-8-sig")
    if frame.empty or "instrument_id" not in frame.columns:
        return None
    model = {
        str(row["instrument_id"]): float(row.get("weight") or 0.0)
        for row in frame.to_dict("records")
        if float(row.get("weight") or 0.0) > 0
    }
    names, _ = _instrument_lookup(repository)
    instruments = sorted(set(model) | set(holding_weights))
    rows: list[ModelDiffRow] = []
    overlap = 0.0
    distance = 0.0
    for instrument_id in instruments:
        model_weight = model.get(instrument_id, 0.0)
        holding_weight = holding_weights.get(instrument_id, 0.0)
        if model_weight > 0 and holding_weight > 0:
            status = "一致"
            overlap += model_weight
        elif model_weight > 0:
            status = "仅模型"
        else:
            status = "仅持仓"
        delta = holding_weight - model_weight
        distance += abs(delta)
        rows.append(
            ModelDiffRow(
                instrument_id=instrument_id,
                name=names.get(instrument_id, instrument_id),
                model_weight=model_weight,
                holding_weight=holding_weight,
                delta=delta,
                status=status,
            )
        )
    rows.sort(key=lambda item: (-abs(item.delta), item.instrument_id))
    return ModelDiff(
        selection_run_id=record["run_id"],
        rows=rows,
        overlap_weight=overlap,
        tracking_diff=distance / 2.0,
        model_cash=max(0.0, 1.0 - sum(model.values())),
    )


def run_holdings_review_and_archive(
    repository: SqliteRepository,
    *,
    as_of: date | None = None,
    out_root: str | Path = "output/holdings",
    selection_run_id: str | None = None,
    single_limit: float = 0.25,
    track_limit: float = 0.50,
    snapshot_dir: str | Path = "data/snapshots",
) -> RunOutcome:
    as_of = as_of or date.today()
    selection = _resolve_selection(repository, selection_run_id)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(
        f"{as_of}{selection_run_id or ''}{single_limit}{track_limit}".encode()
    ).hexdigest()[:8]
    run_id = f"hld_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(
        f"持仓复盘 {run_id}\n数据时点 {as_of}\n模型对照 {selection['run_id'] if selection else '无'}\n",
        encoding="utf-8",
    )
    repository.save_research_run(
        run_id=run_id,
        run_type="holdings_review",
        status="running",
        strategy_id=(selection or {}).get("strategy_id") or "holdings",
        strategy_version=(selection or {}).get("strategy_version") or "",
        start_date=as_of.isoformat(),
        end_date=as_of.isoformat(),
        config_json=(selection or {}).get("config_json") or "{}",
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=latest_snapshot_id(snapshot_dir),
        code_version=__version__,
        log_path=str(log_path),
        started_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )

    try:
        report = build_holdings_report(
            repository,
            as_of=as_of,
            selection_run_id=selection["run_id"] if selection else None,
            single_limit=single_limit,
            track_limit=track_limit,
        )
        from .quality_report import render_holdings_report

        _write_positions(out_dir / "positions.csv", report)
        _write_exposures(out_dir / "exposures.csv", report)
        _write_model_diff(out_dir / "model_diff.csv", report)
        payload = {
            "run_id": run_id,
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        payload.update(report.to_dict())
        (out_dir / "review.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (out_dir / "report.md").write_text(
            render_holdings_report(run_id, report), encoding="utf-8"
        )
        summary = {
            "positions": len(report.positions),
            "closed_positions": len(report.closed_positions),
            "market_value": round(report.market_value, 2),
            "total_cost": round(report.total_cost, 2),
            "unrealized_pnl": round(report.unrealized_pnl, 2),
            "realized_pnl": round(report.realized_pnl, 2),
            "alerts": len(report.alerts),
            "missing_prices": len(report.missing_prices),
            "selection_run_id": report.diff.selection_run_id if report.diff else None,
            "overlap_weight": report.diff.overlap_weight if report.diff else None,
            "tracking_diff": report.diff.tracking_diff if report.diff else None,
        }
        repository.update_research_run(
            run_id,
            status="completed",
            summary_json=json.dumps(summary, ensure_ascii=False),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(
                f"[OK] 持仓 {len(report.positions)}，市值 {report.market_value:,.0f}，"
                f"告警 {len(report.alerts)}\n"
            )
        return RunOutcome(
            run_id=run_id,
            run_type="holdings_review",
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
            run_type="holdings_review",
            status="failed",
            out_dir=out_dir,
            error=message,
        )


def _alerts(
    report: HoldingsReport,
    as_of: date,
    single_limit: float,
    track_limit: float,
    stale_days: int,
) -> list[Alert]:
    alerts: list[Alert] = []
    if not report.positions:
        return alerts
    if report.missing_prices:
        alerts.append(
            Alert("risk", f"{len(report.missing_prices)} 只持仓缺少行情，市值与权重未计入："
                  + "、".join(report.missing_prices[:5]))
        )
    if report.price_date:
        try:
            lag = (as_of - date.fromisoformat(report.price_date)).days
        except ValueError:
            lag = 0
        if lag > stale_days:
            alerts.append(
                Alert("warn", f"最新行情日期 {report.price_date}，距数据时点 {lag} 天，估值可能过期。")
            )
    for item in report.positions:
        if item.weight is not None and item.weight > single_limit:
            alerts.append(
                Alert(
                    "warn",
                    f"{item.name}（{item.instrument_id}）权重 {item.weight:.1%}，"
                    f"超过单票参考上限 {single_limit:.0%}。",
                )
            )
    for track, weight in sorted(report.track_exposure.items(), key=lambda pair: -pair[1]):
        if weight > track_limit:
            alerts.append(
                Alert(
                    "warn",
                    f"赛道 {track} 暴露 {weight:.1%}，超过参考上限 {track_limit:.0%}。",
                )
            )
    unclassified = report.track_exposure.get("未分类", 0.0)
    if unclassified > TOL:
        alerts.append(
            Alert("info", f"未匹配赛道的持仓占 {unclassified:.1%}，建议补齐赛道归属后再看暴露。")
        )
    if report.diff is not None and report.diff.tracking_diff > 0.30:
        alerts.append(
            Alert(
                "warn",
                f"与模型目标权重的单边偏离 {report.diff.tracking_diff:.1%}，"
                "请确认是否为主动偏离。",
            )
        )
    return alerts


def _resolve_selection(
    repository: SqliteRepository, selection_run_id: str | None
) -> dict[str, Any] | None:
    if selection_run_id:
        record = repository.load_research_run(selection_run_id)
        if record is None or record["run_type"] != "selection":
            raise ValueError(f"选股运行不存在：{selection_run_id}")
        if record["status"] != "completed":
            raise ValueError(f"选股运行未完成：{selection_run_id}")
        return record
    runs = repository.load_research_runs(limit=1, run_type="selection", status="completed")
    if runs.empty:
        return None
    return repository.load_research_run(runs.iloc[0]["run_id"])


def _instrument_lookup(repository: SqliteRepository) -> tuple[dict[str, str], dict[str, str]]:
    frame = repository.load_instruments()
    if frame.empty:
        return {}, {}
    return (
        dict(zip(frame["instrument_id"], frame["name"], strict=True)),
        dict(zip(frame["instrument_id"], frame["exchange"], strict=True)),
    )


def _require_known(repository: SqliteRepository, instrument_ids: list[str]) -> None:
    frame = repository.load_instruments()
    known = set(frame["instrument_id"]) if not frame.empty else set()
    unknown = sorted(set(instrument_ids) - known)
    if unknown:
        raise HoldingError("数据库中没有这些标的：" + "、".join(unknown))


def _aggregate(pairs: list[tuple[str, float]]) -> dict[str, float]:
    total = sum(value for _, value in pairs)
    if total <= TOL:
        return {}
    result: dict[str, float] = {}
    for key, value in pairs:
        result[key] = result.get(key, 0.0) + value / total
    return dict(sorted(result.items(), key=lambda pair: -pair[1]))


def _board(instrument_id: str) -> str:
    digits, _, exchange = instrument_id.partition(".")
    exchange = exchange.upper()
    if exchange == "SH":
        return "科创板" if digits.startswith("688") else "沪市主板"
    if exchange == "SZ":
        return "创业板" if digits.startswith(("300", "301")) else "深市主板"
    if exchange == "BJ":
        return "北交所"
    return "其他"


def _read_frame(payload: bytes, filename: str) -> pd.DataFrame:
    suffix = Path(str(filename)).suffix.lower()
    buffer = BytesIO(payload)
    if suffix in {".xlsx", ".xlsm"}:
        return pd.read_excel(buffer, engine="openpyxl", dtype=object)
    try:
        return pd.read_csv(buffer, encoding="utf-8-sig", dtype=str)
    except UnicodeDecodeError:
        buffer.seek(0)
        return pd.read_csv(buffer, encoding="gbk", dtype=str)


def _write_positions(path: Path, report: HoldingsReport) -> None:
    header = [
        "instrument_id",
        "name",
        "quantity",
        "average_cost",
        "last_price",
        "market_value",
        "weight",
        "track_id",
        "tier",
        "board",
        "unrealized_pnl",
        "unrealized_return",
        "realized_pnl",
        "first_event_date",
        "last_event_date",
        "events",
    ]
    rows = [
        [
            item.instrument_id,
            item.name,
            f"{item.quantity:.4f}",
            f"{item.average_cost:.4f}",
            "" if item.price is None else f"{item.price:.4f}",
            "" if item.market_value is None else f"{item.market_value:.2f}",
            "" if item.weight is None else f"{item.weight:.6f}",
            item.track_id,
            item.tier,
            item.board,
            "" if item.unrealized_pnl is None else f"{item.unrealized_pnl:.2f}",
            "" if item.unrealized_return is None else f"{item.unrealized_return:.6f}",
            f"{item.realized_pnl:.2f}",
            item.first_event_date,
            item.last_event_date,
            str(item.events),
        ]
        for item in report.positions
    ]
    _write_csv(path, header, rows)


def _write_exposures(path: Path, report: HoldingsReport) -> None:
    rows = [["track", key, f"{value:.6f}"] for key, value in report.track_exposure.items()]
    rows.extend(["board", key, f"{value:.6f}"] for key, value in report.board_exposure.items())
    _write_csv(path, ["type", "key", "weight"], rows)


def _write_model_diff(path: Path, report: HoldingsReport) -> None:
    header = ["instrument_id", "name", "model_weight", "holding_weight", "delta", "status"]
    if report.diff is None:
        _write_csv(path, header, [])
        return
    _write_csv(
        path,
        header,
        [
            [
                row.instrument_id,
                row.name,
                f"{row.model_weight:.6f}",
                f"{row.holding_weight:.6f}",
                f"{row.delta:+.6f}",
                row.status,
            ]
            for row in report.diff.rows
        ],
    )


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _new_event_id() -> str:
    return f"he_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"


def _blank(value: Any) -> bool:
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _parse_date(value: Any) -> date:
    parsed = pd.to_datetime(value, errors="coerce")
    if parsed is None or pd.isna(parsed):
        raise ValueError(f"日期格式非法：{value!r}")
    return parsed.date()


def _number(value: Any, label: str) -> float:
    parsed = pd.to_numeric(value, errors="coerce")
    if pd.isna(parsed):
        raise ValueError(f"{label}不是数字：{value!r}")
    return float(parsed)


def _positive(value: Any, label: str) -> float:
    number = _number(value, label)
    if number <= 0:
        raise ValueError(f"{label}必须大于 0")
    return number


__all__ = [
    "Alert",
    "CAVEATS",
    "HoldingImportResult",
    "HoldingsReport",
    "ModelDiff",
    "PositionView",
    "add_holding_event",
    "build_holdings_report",
    "compare_with_model",
    "import_holdings",
    "normalize_instrument_id",
    "parse_holding_file",
    "run_holdings_review_and_archive",
]
