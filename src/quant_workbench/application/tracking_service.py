"""定期追踪与调仓专项（M4-4G）。

只读取已保存的选股结果，对比上期与本期目标权重，输出保留/新增/退出、
不交易带影响、模拟订单与成本估算；不自动下单，也不重新计算选股。
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from .. import __version__
from ..data.repositories.sqlite_repo import SqliteRepository
from ..domain.holdings import build_positions
from .run_service import RunOutcome, latest_snapshot_id

CAVEATS = [
    "调仓专项只输出目标权重与模拟订单，不连接券商、不自动下单。",
    "不交易带内的已有标的保留上期目标权重；未建模税费、最低佣金、涨跌停、停牌与冲击成本。",
    "模拟订单按给定名义本金与最新收盘价估算，并按 100 股整手取整，仅作规模参考；换算后不足 1 手（100 股）的调仓量无法下单，数量与金额标注“不足1手”并计入“整手约束转现金”；“1手占比”为 1 手金额占名义本金的比例，占比越高越难按目标权重精细配置。",
    "目标权重直接来自已保存的混合组合结果（股票袖套 + 海外基金袖套），本报告不重新计算评分；数据与快照以运行记录为准。",
    "混合组合本期目标只取股票袖套与海外基金袖套，不含现金；调仓表用“类型”列区分股票与基金并优先列出基金；场内 ETF 按 100 份整手估算，场外基金没有场内行情时用最近单位净值估算，实际申赎按确认日净值，数量与金额仅作规模参考。",
    "报告在数据未更新时会显著标记数据缺口，不把旧数据当作新结论。",
]

TARGET_RUN_TYPES = ("selection", "hybrid_portfolio", "execution_portfolio")
# 定期追踪默认只从混合组合取目标；选股与执行版作为旧目标仍可显式引用
DEFAULT_TARGET_RUN_TYPES = ("hybrid_portfolio",)

# 1 手（100 股/份）对应金额超过名义本金 2% 时，整手取整带来的偏离已不可忽略
LOT_GRANULARITY_LIMIT = 0.02

# 调仓表排序：能下单的在前，买不到的在后，无需调仓的垫底
EXECUTABILITY_ORDER = {
    "可下单": 0,
    "整手占比高": 1,
    "缺行情": 2,
    "降级为ETF": 3,
    "不足1手": 4,
    "无需调仓": 5,
}


@dataclass
class TrackingRow:
    instrument_id: str
    name: str
    track_id: str
    baseline_weight: float
    current_weight: float
    target_weight: float
    delta: float
    action: str
    reason: str
    price: float | None
    quantity: int | None
    amount: float | None
    asset_type: str = "股票"
    executability: str = "可下单"
    lot_ratio: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "name": self.name,
            "track_id": self.track_id,
            "asset_type": self.asset_type,
            "executability": self.executability,
            "lot_ratio": None if self.lot_ratio is None else round(self.lot_ratio, 6),
            "baseline_weight": round(self.baseline_weight, 6),
            "current_weight": round(self.current_weight, 6),
            "target_weight": round(self.target_weight, 6),
            "delta": round(self.delta, 6),
            "action": self.action,
            "reason": self.reason,
            "price": None if self.price is None else round(self.price, 4),
            "quantity": self.quantity,
            "amount": None if self.amount is None else round(self.amount, 2),
        }


@dataclass
class TrackingAlert:
    level: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"level": self.level, "message": self.message}


@dataclass
class TrackingReport:
    as_of: date
    report_type: str
    baseline_run_id: str
    current_run_id: str
    baseline_date: str
    current_date: str
    band: float
    notional: float
    cost_rate: float
    profile_id: str | None = None
    baseline_source: str = "上期目标"
    rows: list[TrackingRow] = field(default_factory=list)
    turnover_strict: float = 0.0
    turnover_banded: float = 0.0
    cost_estimate: float = 0.0
    cash_banded: float = 0.0
    lot_cash_amount: float = 0.0
    lot_cash_ratio: float = 0.0
    price_date: str = ""
    fundamental_period: str = ""
    alerts: list[TrackingAlert] = field(default_factory=list)
    caveats: list[str] = field(default_factory=lambda: list(CAVEATS))

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "report_type": self.report_type,
            "baseline_run_id": self.baseline_run_id,
            "current_run_id": self.current_run_id,
            "baseline_date": self.baseline_date,
            "current_date": self.current_date,
            "band": self.band,
            "notional": self.notional,
            "cost_rate": self.cost_rate,
            "profile_id": self.profile_id,
            "baseline_source": self.baseline_source,
            "turnover_strict": round(self.turnover_strict, 6),
            "turnover_banded": round(self.turnover_banded, 6),
            "cost_estimate": round(self.cost_estimate, 2),
            "cash_banded": round(self.cash_banded, 6),
            "lot_cash_amount": round(self.lot_cash_amount, 2),
            "lot_cash_ratio": round(self.lot_cash_ratio, 6),
            "price_date": self.price_date,
            "fundamental_period": self.fundamental_period,
            "alerts": [item.to_dict() for item in self.alerts],
            "rows": [item.to_dict() for item in self.rows],
            "caveats": self.caveats,
        }


def build_tracking_report(
    repository: SqliteRepository,
    *,
    as_of: date | None = None,
    baseline_run_id: str | None = None,
    current_run_id: str | None = None,
    band: float = 0.02,
    notional: float = 1_000_000.0,
    cost_rate: float = 0.0015,
    report_type: str = "rebalance",
    profile_id: str | None = None,
    downgrade_etf: Mapping[str, str] | None = None,
) -> TrackingReport:
    if band < 0:
        raise ValueError("不交易带不能为负")
    if notional <= 0:
        raise ValueError("名义本金必须大于 0")
    as_of = as_of or date.today()
    baseline_source = "上期目标"
    if profile_id:
        current = _resolve_current(repository, current_run_id)
        profile = repository.load_tracking_profile(profile_id)
        if profile is None:
            raise ValueError(f"跟踪档案不存在：{profile_id}")
        baseline_weights, baseline_source, baseline_notes, baseline_date = _profile_weights(
            repository, profile, as_of
        )
        baseline_meta = _instrument_meta(repository, baseline_weights)
        baseline = {
            "run_id": f"profile:{profile_id}",
            "start_date": (
                baseline_date.isoformat()
                if baseline_date
                else str(profile.get("start_date") or "")[:10]
            ),
            "strategy_id": current.get("strategy_id"),
            "strategy_version": current.get("strategy_version"),
            "data_snapshot_id": current.get("data_snapshot_id"),
        }
    else:
        baseline, current = _resolve_runs(repository, baseline_run_id, current_run_id)
        if baseline["run_id"] == current["run_id"]:
            raise ValueError("上期与本期不能是同一运行")
        baseline_weights, baseline_meta = _load_candidates(repository, baseline)
        baseline_notes, baseline_date = [], None

    current_weights, current_meta = _load_candidates(repository, current)
    if not current_weights:
        raise ValueError("本期目标没有目标权重")

    prices = repository.load_latest_prices(as_of)
    price_map = {
        str(row["instrument_id"]): float(row["close"])
        for row in prices.to_dict("records")
        if row["close"] is not None and not pd.isna(row["close"])
    }
    price_date = str(prices["trade_date"].max()) if not prices.empty else ""
    missing = (set(baseline_weights) | set(current_weights)) - set(price_map)
    fund_prices, fund_price_date = _latest_fund_prices(repository, as_of, missing)
    price_map.update(fund_prices)
    if fund_price_date > price_date:
        price_date = fund_price_date
    coverage = repository.fundamental_coverage()
    fundamental_period = (
        str(coverage["report_period"].max()) if not coverage.empty else ""
    )

    rows: list[TrackingRow] = []
    banded: dict[str, float] = {}
    for instrument_id in sorted(set(baseline_weights) | set(current_weights)):
        before = baseline_weights.get(instrument_id, 0.0)
        after = current_weights.get(instrument_id, 0.0)
        if before <= 0 and after <= 0:
            continue
        if before <= 0:
            target, action = after, "建仓"
            reason = "首次建仓（基线为空）" if not baseline_weights else "上期无目标"
        elif after <= 0:
            target, action, reason = 0.0, "清仓", "本期无目标"
        else:
            delta = after - before
            if abs(delta) < band:
                target, action = before, "保留"
                reason = f"|Δw|={abs(delta):.2%} < 不交易带 {band:.2%}"
            elif delta > 0:
                target, action, reason = after, "加仓", f"Δw={delta:+.2%}"
            else:
                target, action, reason = after, "减仓", f"Δw={delta:+.2%}"
        banded[instrument_id] = target
        price = price_map.get(instrument_id)
        quantity = _quantity(target - before, price, notional)
        rows.append(
            TrackingRow(
                instrument_id=instrument_id,
                name=current_meta.get(instrument_id)
                or baseline_meta.get(instrument_id)
                or instrument_id,
                track_id=current_meta.get("track:" + instrument_id, "")
                or baseline_meta.get("track:" + instrument_id, ""),
                baseline_weight=before,
                current_weight=after,
                target_weight=target,
                delta=after - before,
                action=action,
                reason=reason,
                price=price,
                quantity=quantity,
                amount=None if quantity is None or price is None else quantity * price,
                asset_type=(
                    current_meta.get("asset:" + instrument_id)
                    or baseline_meta.get("asset:" + instrument_id)
                    or "股票"
                ),
                executability=_executability(
                    price=price,
                    quantity=quantity,
                    target_delta=target - before,
                    notional=notional,
                ),
                lot_ratio=None if price is None else 100.0 * price / notional,
            )
        )

    downgrade_notes: list[str] = []
    if downgrade_etf:
        downgrade_notes = _apply_etf_downgrade(
            repository,
            rows,
            banded,
            as_of=as_of,
            notional=notional,
            baseline_weights=baseline_weights,
            etf_map=downgrade_etf,
        )

    report = TrackingReport(
        as_of=as_of,
        report_type=report_type,
        baseline_run_id=baseline["run_id"],
        current_run_id=current["run_id"],
        baseline_date=baseline.get("start_date") or "",
        current_date=current.get("start_date") or "",
        band=band,
        notional=notional,
        cost_rate=cost_rate,
        profile_id=profile_id,
        baseline_source=baseline_source,
        price_date=price_date,
        fundamental_period=fundamental_period,
        rows=rows,
    )
    report.turnover_strict = _turnover(baseline_weights, current_weights)
    report.turnover_banded = _turnover(baseline_weights, banded)
    report.cost_estimate = report.turnover_banded * 2.0 * cost_rate * notional
    report.cash_banded = 1.0 - sum(banded.values())
    report.lot_cash_amount = sum(
        abs(item.target_weight - item.baseline_weight) * notional
        for item in rows
        if item.executability == "不足1手"
    )
    report.lot_cash_ratio = report.lot_cash_amount / notional
    if baseline_notes:
        report.caveats = [*report.caveats, *baseline_notes]
    if downgrade_notes:
        report.caveats = [
            *report.caveats,
            "已启用本金不足降级：不足 1 手的个股目标权重改配同赛道 ETF，"
            "ETF 与个股存在跟踪误差、折溢价与成分差异，降级后组合不再等价于原选股目标。",
        ]
    report.alerts = _alerts(report, baseline, current)
    report.alerts.extend(TrackingAlert("info", note) for note in downgrade_notes)
    rows.sort(
        key=lambda item: (
            EXECUTABILITY_ORDER.get(item.executability, len(EXECUTABILITY_ORDER)),
            0 if item.asset_type == "基金" else 1,
            -abs(item.target_weight - item.baseline_weight),
            item.instrument_id,
        )
    )
    return report


def run_tracking_and_archive(
    repository: SqliteRepository,
    *,
    as_of: date | None = None,
    baseline_run_id: str | None = None,
    current_run_id: str | None = None,
    band: float = 0.02,
    notional: float = 1_000_000.0,
    cost_rate: float = 0.0015,
    report_type: str = "rebalance",
    profile_id: str | None = None,
    apply_virtual: bool = False,
    downgrade_etf: Mapping[str, str] | None = None,
    out_root: str | Path = "output/tracking",
    snapshot_dir: str | Path = "data/snapshots",
) -> RunOutcome:
    as_of = as_of or date.today()
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(
        f"{as_of}{baseline_run_id}{current_run_id}{band}{notional}"
        f"{cost_rate}{report_type}{profile_id}{bool(downgrade_etf)}".encode()
    ).hexdigest()[:8]
    run_id = f"trk_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(f"定期追踪 {run_id}\n数据时点 {as_of}\n", encoding="utf-8")

    try:
        report = build_tracking_report(
            repository,
            as_of=as_of,
            baseline_run_id=baseline_run_id,
            current_run_id=current_run_id,
            band=band,
            notional=notional,
            cost_rate=cost_rate,
            report_type=report_type,
            profile_id=profile_id,
            downgrade_etf=downgrade_etf,
        )
    except ValueError as exc:
        log_path.write_text(f"[FAIL] {exc}\n", encoding="utf-8")
        raise

    current = repository.load_research_run(report.current_run_id) or {}
    repository.save_research_run(
        run_id=run_id,
        run_type="tracking",
        status="running",
        strategy_id=current.get("strategy_id") or "tracking",
        strategy_version=current.get("strategy_version") or "",
        start_date=report.current_date or as_of.isoformat(),
        end_date=report.current_date or as_of.isoformat(),
        config_json=current.get("config_json") or "{}",
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=latest_snapshot_id(snapshot_dir),
        code_version=__version__,
        log_path=str(log_path),
        started_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    try:
        from .quality_report import render_tracking_report

        (out_dir / "tracking.json").write_text(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        _write_rows(out_dir / "rebalance.csv", report)
        (out_dir / "report.md").write_text(
            render_tracking_report(run_id, report), encoding="utf-8"
        )
        virtual_applied = False
        if apply_virtual and profile_id:
            virtual_applied = apply_virtual_target(repository, profile_id, report)
        summary = {
            "report_type": report.report_type,
            "profile_id": profile_id,
            "baseline_source": report.baseline_source,
            "baseline_run_id": report.baseline_run_id,
            "current_run_id": report.current_run_id,
            "virtual_applied": virtual_applied,
            "rows": len(report.rows),
            "turnover_strict": report.turnover_strict,
            "turnover_banded": report.turnover_banded,
            "cost_estimate": report.cost_estimate,
            "alerts": len(report.alerts),
            "price_date": report.price_date,
            "fundamental_period": report.fundamental_period,
        }
        repository.update_research_run(
            run_id,
            status="completed",
            summary_json=json.dumps(summary, ensure_ascii=False),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(
                f"[OK] 调仓 {len(report.rows)} 条，单边换手 {report.turnover_banded:.2%}\n"
            )
        return RunOutcome(
            run_id=run_id,
            run_type="tracking",
            status="completed",
            out_dir=out_dir,
            summary=summary,
        )
    except Exception as exc:  # noqa: BLE001 - 失败必须落库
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
            run_type="tracking",
            status="failed",
            out_dir=out_dir,
            error=message,
        )


def apply_virtual_target(
    repository: SqliteRepository, profile_id: str, report: TrackingReport
) -> bool:
    profile = repository.load_tracking_profile(profile_id)
    if profile is None:
        raise ValueError(f"跟踪档案不存在：{profile_id}")
    mode = str(profile.get("mode") or "hybrid")
    if mode == "actual" or (mode == "hybrid" and _actual_weights(repository, report.as_of)):
        return False
    weights = {
        row.instrument_id: row.target_weight
        for row in report.rows
        if row.target_weight > 0
    }
    apply_virtual_weights(repository, profile_id, weights, report.current_run_id)
    return True


def apply_virtual_weights(
    repository: SqliteRepository,
    profile_id: str,
    weights: dict[str, float],
    run_id: str | None = None,
) -> None:
    repository.save_tracking_positions(profile_id, weights)
    if run_id:
        repository.mark_tracking_profile_run(profile_id, run_id)


def _resolve_current(
    repository: SqliteRepository, current_run_id: str | None
) -> dict[str, Any]:
    if current_run_id:
        current = repository.load_research_run(current_run_id)
        if current is None or current["run_type"] not in TARGET_RUN_TYPES:
            raise ValueError(f"本期目标不存在：{current_run_id}")
        if current["status"] != "completed":
            raise ValueError(f"本期目标未完成：{current_run_id}")
        return current
    runs = repository.load_research_runs(limit=50, status="completed")
    prefers = runs[runs["run_type"].isin(DEFAULT_TARGET_RUN_TYPES)]
    runs = prefers if not prefers.empty else runs[runs["run_type"].isin(TARGET_RUN_TYPES)]
    if runs.empty:
        raise ValueError("没有已完成的混合组合，请先到混合组合页生成混合组合")
    return repository.load_research_run(runs.iloc[0]["run_id"])


def _profile_weights(
    repository: SqliteRepository,
    profile: dict[str, Any],
    as_of: date,
) -> tuple[dict[str, float], str, list[str], date | None]:
    mode = str(profile.get("mode") or "hybrid")
    if mode in {"actual", "hybrid"}:
        actual = _actual_weights(repository, as_of)
        if actual:
            return actual, "真实持仓", [], None
    if mode in {"virtual", "hybrid"}:
        virtual = repository.load_tracking_positions(str(profile["profile_id"]))
        if virtual:
            return _drift_virtual_weights(repository, profile, virtual, as_of)
    if mode == "actual":
        return {}, "空仓（真实持仓未录入）", [], None
    return {}, "空仓（首次建仓）", [], None


def _virtual_baseline_date(
    repository: SqliteRepository, profile: dict[str, Any]
) -> date | None:
    """虚拟持仓的基准日取最近一次写入目标权重的运行日期。"""
    run_id = profile.get("last_run_id")
    if not run_id:
        return None
    record = repository.load_research_run(str(run_id))
    if not record:
        return None
    try:
        return date.fromisoformat(str(record.get("start_date") or "")[:10])
    except ValueError:
        return None


def _price_map_at(
    repository: SqliteRepository, day: date, codes: set[str]
) -> dict[str, float]:
    prices: dict[str, float] = {}
    frame = repository.load_latest_prices(day)
    if not frame.empty:
        prices = {
            str(row["instrument_id"]): float(row["close"])
            for row in frame.to_dict("records")
            if row["close"] is not None and not pd.isna(row["close"])
        }
    missing = set(codes) - set(prices)
    if missing:
        fund_prices, _ = _latest_fund_prices(repository, day, missing)
        prices.update(fund_prices)
    return prices


def _drift_virtual_weights(
    repository: SqliteRepository,
    profile: dict[str, Any],
    weights: dict[str, float],
    as_of: date,
) -> tuple[dict[str, float], str, list[str], date | None]:
    """按基准日与数据时点的行情把虚拟持仓权重漂移一遍。

    现金按权重差额保持不变；缺任一期末行情的标的按原权重保留并给出提示。
    """
    base_date = _virtual_baseline_date(repository, profile)
    if base_date is None or base_date >= as_of:
        return weights, "虚拟持仓", [], None
    codes = set(weights)
    start_prices = _price_map_at(repository, base_date, codes)
    end_prices = _price_map_at(repository, as_of, codes)
    cash = max(0.0, 1.0 - sum(weights.values()))
    values: dict[str, float] = {}
    missing: list[str] = []
    for code, weight in weights.items():
        start = start_prices.get(code)
        end = end_prices.get(code)
        if start and end and start > 0:
            values[code] = weight * end / start
        else:
            values[code] = weight
            missing.append(code)
    total = cash + sum(values.values())
    if total <= 0:
        return weights, "虚拟持仓", [], None
    notes = [f"虚拟持仓已按 {base_date} 至 {as_of} 的行情漂移，现金部分保持不变。"]
    if missing:
        notes.append(
            "以下标的缺少基期或当期行情，按原权重保留：" + "、".join(sorted(missing))
        )
    return (
        {code: value / total for code, value in values.items()},
        "虚拟持仓",
        notes,
        base_date,
    )


def _actual_weights(
    repository: SqliteRepository, as_of: date
) -> dict[str, float]:
    events = repository.load_holding_events()
    if not events:
        return {}
    summary = build_positions(events)
    open_positions = summary.open_positions()
    if not open_positions:
        return {}
    prices = repository.load_latest_prices(as_of)
    price_map = {
        str(row["instrument_id"]): float(row["close"])
        for row in prices.to_dict("records")
        if row["close"] is not None and not pd.isna(row["close"])
    }
    values = {
        instrument_id: position.quantity * price_map[instrument_id]
        for instrument_id, position in open_positions.items()
        if instrument_id in price_map
    }
    total = sum(values.values())
    if total <= 0:
        return {}
    return {instrument_id: value / total for instrument_id, value in values.items()}


def _instrument_meta(
    repository: SqliteRepository, weights: dict[str, float]
) -> dict[str, str]:
    if not weights:
        return {}
    names: dict[str, str] = {}
    frame = repository.load_instruments()
    if not frame.empty:
        names.update(dict(zip(frame["instrument_id"], frame["name"], strict=True)))
    fund_codes: set[str] = set()
    funds = repository.load_funds()
    if not funds.empty:
        fund_codes = {str(code) for code in funds["fund_code"].tolist()}
    meta = {code: names.get(code, code) for code in weights}
    meta.update(
        {"asset:" + code: "基金" if code in fund_codes else "股票" for code in weights}
    )
    return meta


def _resolve_runs(
    repository: SqliteRepository,
    baseline_run_id: str | None,
    current_run_id: str | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    current = _resolve_current(repository, current_run_id)

    if baseline_run_id:
        baseline = repository.load_research_run(baseline_run_id)
        if baseline is None or baseline["run_type"] not in TARGET_RUN_TYPES:
            raise ValueError(f"上期目标不存在：{baseline_run_id}")
        if baseline["status"] != "completed":
            raise ValueError(f"上期目标未完成：{baseline_run_id}")
        return baseline, current

    runs = repository.load_research_runs(limit=200, status="completed")
    prefers = runs[runs["run_type"].isin(DEFAULT_TARGET_RUN_TYPES)]
    if not prefers.empty:
        runs = prefers
    runs = runs[runs["run_type"].isin(TARGET_RUN_TYPES)]
    candidates = [
        row
        for row in runs.to_dict("records")
        if row["run_id"] != current["run_id"]
        and (row.get("start_date") or "") < (current.get("start_date") or "")
    ]
    if not candidates:
        candidates = [
            row
            for row in runs.to_dict("records")
            if row["run_id"] != current["run_id"]
            and (row.get("start_date") or "") == (current.get("start_date") or "")
            and row.get("created_at") < (current.get("created_at") or "")
        ]
    if not candidates:
        raise ValueError("需要至少两次已完成的选股运行才能生成调仓专项")
    baseline = repository.load_research_run(candidates[0]["run_id"])
    return baseline, current


def _load_candidates(
    repository: SqliteRepository, record: dict[str, Any]
) -> tuple[dict[str, float], dict[str, str]]:
    if record.get("run_type") == "execution_portfolio":
        return _load_execution_candidates(record)
    if record.get("run_type") == "hybrid_portfolio":
        return _load_hybrid_candidates(repository, record)
    path = Path(record["output_dir"]) / "candidates.csv"
    if not path.is_file():
        raise ValueError(f"候选池文件不存在：{path}")
    frame = pd.read_csv(path, encoding="utf-8-sig")
    if frame.empty or "instrument_id" not in frame.columns:
        raise ValueError(f"候选池为空：{path}")
    weights: dict[str, float] = {}
    meta: dict[str, str] = {}
    for row in frame.to_dict("records"):
        instrument_id = str(row["instrument_id"])
        weight = float(row.get("weight") or 0.0)
        if weight > 0:
            weights[instrument_id] = weight
        meta[instrument_id] = str(row.get("name") or instrument_id)
        meta["track:" + instrument_id] = str(row.get("track_id") or "")
        meta["asset:" + instrument_id] = "股票"
    return weights, meta


def _load_execution_candidates(
    record: dict[str, Any],
) -> tuple[dict[str, float], dict[str, str]]:
    """执行版组合：权重已整手化，直接作为本期目标。"""
    path = Path(record["output_dir"]) / "execution_portfolio.json"
    if not path.is_file():
        raise ValueError(f"执行版组合文件不存在：{path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    weights = {
        str(code): float(weight)
        for code, weight in (payload.get("weights") or {}).items()
        if float(weight or 0.0) > 0
    }
    if not weights:
        raise ValueError("执行版组合没有目标权重")
    names = payload.get("names") or {}
    assets = payload.get("asset_types") or {}
    tracks = payload.get("tracks") or {}
    meta = {code: str(names.get(code) or code) for code in weights}
    meta.update({"track:" + code: str(tracks.get(code) or "") for code in weights})
    meta.update(
        {"asset:" + code: str(assets.get(code) or "股票") for code in weights}
    )
    return weights, meta


def _load_hybrid_candidates(
    repository: SqliteRepository, record: dict[str, Any]
) -> tuple[dict[str, float], dict[str, str]]:
    """混合组合只取股票袖套与海外基金袖套，现金不进入个股对比。"""
    path = Path(record["output_dir"]) / "hybrid_portfolio.json"
    if not path.is_file():
        raise ValueError(f"混合组合结果文件不存在：{path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    weights: dict[str, float] = {}
    asset_types: dict[str, str] = {}
    sleeve_keys = ("stock_weights", "a_fund_weights", "overseas_fund_weights")
    missing = [key for key in sleeve_keys if not isinstance(payload.get(key), dict)]
    for key in sleeve_keys:
        for code, weight in (payload.get(key) or {}).items():
            value = float(weight or 0.0)
            if value > 0:
                weights[str(code)] = value
                asset_types[str(code)] = "股票" if key == "stock_weights" else "基金"
    if not weights:
        if len(missing) == len(sleeve_keys):
            raise ValueError(
                f"混合组合文件缺少目标权重字段：{', '.join(missing)}（{path}）"
            )
        raise ValueError("混合组合没有股票或基金目标权重")
    names = _name_map(repository, weights)
    tracks = {
        item.instrument_id: item.track_id
        for item in repository.load_track_memberships()
    }
    meta = {code: names.get(code, code) for code in weights}
    meta.update({"track:" + code: tracks.get(code, "") for code in weights})
    meta.update({"asset:" + code: asset_types.get(code, "股票") for code in weights})
    return weights, meta


def _name_map(
    repository: SqliteRepository, codes: set[str]
) -> dict[str, str]:
    names: dict[str, str] = {}
    frame = repository.load_instruments()
    if not frame.empty:
        names.update(dict(zip(frame["instrument_id"], frame["name"], strict=True)))
    funds = repository.load_funds()
    if not funds.empty:
        for row in funds.to_dict("records"):
            names[str(row["fund_code"])] = str(row["name"])
    return {code: names.get(code, code) for code in codes}


def _latest_fund_prices(
    repository: SqliteRepository, as_of: date, codes: set[str]
) -> tuple[dict[str, float], str]:
    """补基金价格：场内优先用行情，场外没有行情时退回最近单位净值。"""
    prices: dict[str, float] = {}
    latest = ""
    for code in sorted(codes):
        frame = repository.load_fund_prices(fund_code=code, end=as_of)
        if not frame.empty:
            row = frame.iloc[-1]
            close = row["close"]
            if close is not None and not pd.isna(close):
                prices[str(code)] = float(close)
                latest = max(latest, str(row["trade_date"]))
                continue
        nav = repository.load_fund_nav(fund_code=code, end=as_of)
        if nav.empty:
            continue
        row = nav.iloc[-1]
        value = row.get("unit_nav")
        if value is None or pd.isna(value):
            value = row.get("accum_nav")
        if value is None or pd.isna(value):
            continue
        prices[str(code)] = float(value)
        latest = max(latest, str(row["nav_date"]))
    return prices, latest


def _turnover(baseline: dict[str, float], target: dict[str, float]) -> float:
    if not baseline:
        return sum(target.values())
    return 0.5 * sum(
        abs(target.get(item, 0.0) - baseline.get(item, 0.0))
        for item in set(baseline) | set(target)
    )


def _quantity(delta_weight: float, price: float | None, notional: float) -> int | None:
    if price is None or price <= 0 or abs(delta_weight) < 1e-12:
        return None
    shares = abs(delta_weight) * notional / price
    # 买入必须整手，不足 1 手不下单；A 股卖出允许零股，按就近整手近似。
    lots = (
        math.floor(shares / 100.0 + 1e-9)
        if delta_weight > 0
        else round(shares / 100.0)
    )
    rounded = int(lots) * 100
    if rounded <= 0:
        return None
    return rounded if delta_weight > 0 else -rounded


def _executability(
    *, price: float | None, quantity: int | None, target_delta: float, notional: float
) -> str:
    """标注一行调仓能否按整手下单，以及整手粒度带来的偏离。"""
    if abs(target_delta) < 1e-12:
        return "无需调仓"
    if price is None:
        return "缺行情"
    if quantity is None:
        return "不足1手"
    if 100.0 * price / notional > LOT_GRANULARITY_LIMIT:
        return "整手占比高"
    return "可下单"


def _apply_etf_downgrade(
    repository: SqliteRepository,
    rows: list[TrackingRow],
    banded: dict[str, float],
    *,
    as_of: date,
    notional: float,
    baseline_weights: dict[str, float],
    etf_map: Mapping[str, str],
) -> list[str]:
    """本金不足（不足 1 手）的个股目标权重改配同赛道 ETF，无映射的保持原样即转现金。"""
    moved: dict[str, float] = {}
    moved_tracks: dict[str, set[str]] = {}
    downgraded = 0
    for row in rows:
        if row.asset_type != "股票" or row.executability != "不足1手":
            continue
        delta = row.target_weight - row.baseline_weight
        if abs(delta) < 1e-12:
            continue
        fund_code = etf_map.get(row.track_id)
        if not fund_code:
            continue
        moved[fund_code] = moved.get(fund_code, 0.0) + delta
        moved_tracks.setdefault(fund_code, set()).add(row.track_id or "未分类")
        downgraded += 1
        row.target_weight = row.baseline_weight
        row.delta = 0.0
        row.action = "保留" if row.baseline_weight > 0 else "降级"
        row.reason = f"本金不足，{delta:+.2%} 改配 {fund_code}"
        row.quantity = None
        row.amount = None
        row.executability = "降级为ETF"
        banded[row.instrument_id] = row.baseline_weight
    if not moved:
        return []

    prices, _ = _latest_fund_prices(repository, as_of, set(moved))
    names = _name_map(repository, set(moved))
    for fund_code, delta in moved.items():
        before = baseline_weights.get(fund_code, 0.0)
        target = before + delta
        price = prices.get(fund_code)
        quantity = _quantity(target - before, price, notional)
        rows.append(
            TrackingRow(
                instrument_id=fund_code,
                name=names.get(fund_code, fund_code),
                track_id="/".join(sorted(moved_tracks[fund_code])),
                baseline_weight=before,
                current_weight=target,
                target_weight=target,
                delta=target - before,
                action="加仓" if before > 0 else "建仓",
                reason="本金不足降级：个股目标改配赛道 ETF",
                price=price,
                quantity=quantity,
                amount=None if quantity is None or price is None else quantity * price,
                asset_type="基金",
                executability=_executability(
                    price=price,
                    quantity=quantity,
                    target_delta=target - before,
                    notional=notional,
                ),
                lot_ratio=None if price is None else 100.0 * price / notional,
            )
        )
        banded[fund_code] = target
    total = sum(moved.values())
    return [
        f"本金不足降级：{downgraded} 只个股共 {total:.2%} 权重改配 "
        f"{len(moved)} 只赛道 ETF（{', '.join(sorted(moved))}）。"
    ]


def _alerts(
    report: TrackingReport,
    baseline: dict[str, Any],
    current: dict[str, Any],
) -> list[TrackingAlert]:
    alerts: list[TrackingAlert] = []
    if report.price_date and report.price_date < report.as_of.isoformat():
        alerts.append(
            TrackingAlert(
                "warn",
                f"行情截至 {report.price_date}，数据时点 {report.as_of}；报告按截至日生成。",
            )
        )
    if report.current_date and report.current_date != report.as_of.isoformat():
        alerts.append(
            TrackingAlert(
                "info",
                f"本期目标来自 {report.current_date} 的信号日，不是数据时点 {report.as_of}。",
            )
        )
    if baseline.get("strategy_id") != current.get("strategy_id") or baseline.get(
        "strategy_version"
    ) != current.get("strategy_version"):
        alerts.append(
            TrackingAlert("warn", "上期与本期方案或版本不一致，权重差异不能直接归因于市场变化。")
        )
    baseline_snapshot = baseline.get("data_snapshot_id")
    current_snapshot = current.get("data_snapshot_id")
    if baseline_snapshot and current_snapshot and baseline_snapshot != current_snapshot:
        alerts.append(
            TrackingAlert(
                "info",
                f"两期数据快照不同：{baseline_snapshot} → {current_snapshot}。",
            )
        )
    if report.cash_banded < -1e-6:
        alerts.append(
            TrackingAlert(
                "warn",
                f"不交易带使目标权重合计超过 100%（{1 - report.cash_banded:.2%}），需人工确认。",
            )
        )
    if report.turnover_banded > 0.30:
        alerts.append(
            TrackingAlert(
                "warn",
                f"单边换手 {report.turnover_banded:.1%} 超过 30%，请确认是否由不交易带或方案变化导致。",
            )
        )
    if not any(row.action != "保留" for row in report.rows):
        alerts.append(TrackingAlert("info", "本期没有超出不交易带的调仓动作。"))
    return alerts


def _write_rows(path: Path, report: TrackingReport) -> None:
    header = [
        "instrument_id",
        "name",
        "asset_type",
        "track_id",
        "baseline_weight",
        "current_weight",
        "target_weight",
        "delta",
        "action",
        "reason",
        "price",
        "quantity",
        "amount",
        "lot_ratio",
        "executability",
    ]
    rows = [
        [
            item.instrument_id,
            item.name,
            item.asset_type,
            item.track_id,
            f"{item.baseline_weight:.6f}",
            f"{item.current_weight:.6f}",
            f"{item.target_weight:.6f}",
            f"{item.delta:+.6f}",
            item.action,
            item.reason,
            "" if item.price is None else f"{item.price:.4f}",
            "" if item.quantity is None else str(item.quantity),
            "" if item.amount is None else f"{item.amount:.2f}",
            "" if item.lot_ratio is None else f"{item.lot_ratio:.6f}",
            item.executability,
        ]
        for item in report.rows
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


__all__ = [
    "CAVEATS",
    "TrackingAlert",
    "TrackingReport",
    "TrackingRow",
    "build_tracking_report",
    "run_tracking_and_archive",
]
