"""基金映射（M4-4D 一期）：A 股基金/ETF 持仓穿透与覆盖度。

基金持仓没有真实公告日，统一使用推断可用日；季度披露通常只有前十大，
半年/年报最多 100 行。覆盖率不足时降低置信度，不输出虚假的精确映射。
"""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from .. import __version__
from ..data.adapters.base import AdapterError
from ..data.repositories.sqlite_repo import SqliteRepository
from ..data.schemas.funds import FundInfo, normalize_fund_holdings, normalize_fund_list
from ..domain.selection.membership import primary_memberships
from .run_service import RunOutcome, latest_snapshot_id

FUND_KEYWORDS: tuple[str, ...] = (
    "半导体",
    "芯片",
    "科技",
    "人工智能",
    "通信",
    "电子",
    "算力",
    "纳斯达克",
    "信息技术",
    "软件",
    "云计算",
    "机器人",
)
FUND_EXCLUDES: tuple[str, ...] = (
    "债",
    "货币",
    "理财",
    "存单",
    "黄金",
    "原油",
    "白银",
    "地产",
    "医药",
    "白酒",
    "食品饮料",
    "农业",
    "军工",
    "银行",
    "证券",
    "保险",
    "联接",
    "QDII",
    "海外",
    "全球",
    "纳斯达克",
    "美国",
    "标普",
    "亚太",
    "日经",
    "德国",
    "法国",
    "恒生",
    "港股",
)
GLOBAL_FUND_KEYWORDS: tuple[str, ...] = (
    "纳斯达克",
    "标普",
    "恒生科技",
    "中概",
    "全球",
    "海外",
    "美国",
    "港股",
    "互联网",
    "科技",
    "半导体",
    "芯片",
    "人工智能",
    "云计算",
    "机器人",
)
GLOBAL_FUND_EXCLUDES: tuple[str, ...] = (
    "债",
    "货币",
    "理财",
    "存单",
    "黄金",
    "原油",
    "白银",
    "地产",
    "医药",
    "白酒",
    "食品饮料",
    "农业",
    "军工",
    "银行",
    "证券",
    "保险",
    "联接",
)

CAVEATS = [
    "基金持仓没有真实公告日；可用日按报告期 + 15 个工作日（季度）/ +90 天（半年、年报）推断。",
    "映射优先使用最近一期完整持仓（半年/年报）；季度披露通常只有前十大，仅在缺完整持仓时使用。",
    "半年/年报最多 100 行；覆盖率不足时自动降低置信度。",
    "QDII 与海外持仓可以展示，但不参与 A 股底层评分；当前数据层没有全球证券主数据与财务。",
    "映射只展示基金持仓穿透与覆盖率，不构成基金推荐，也不直接生成交易指令。",
    "基金持仓存在披露滞后与份额变化，穿透结果不能代表基金当前真实持仓。",
    "同一基金的 A/C 等份额持仓相同，映射按基金名称去重，只保留一个份额代表。",
]


@dataclass
class FundMappingRow:
    fund_code: str
    name: str
    fund_type: str
    report_period: str
    latest_report_period: str
    available_date: str
    disclosure_kind: str
    disclosed_weight: float
    a_share_weight: float
    track_weight: float
    model_overlap: float
    confidence: str
    coverage_label: str
    top_holdings: list[dict[str, Any]] = field(default_factory=list)
    tracks: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fund_code": self.fund_code,
            "name": self.name,
            "fund_type": self.fund_type,
            "report_period": self.report_period,
            "latest_report_period": self.latest_report_period,
            "available_date": self.available_date,
            "disclosure_kind": self.disclosure_kind,
            "disclosed_weight": round(self.disclosed_weight, 6),
            "a_share_weight": round(self.a_share_weight, 6),
            "track_weight": round(self.track_weight, 6),
            "model_overlap": round(self.model_overlap, 6),
            "confidence": self.confidence,
            "coverage_label": self.coverage_label,
            "top_holdings": self.top_holdings,
            "tracks": {key: round(value, 6) for key, value in self.tracks.items()},
        }


@dataclass
class FundMappingReport:
    as_of: date
    selection_run_id: str | None = None
    rows: list[FundMappingRow] = field(default_factory=list)
    holdings_rows: int = 0
    caveats: list[str] = field(default_factory=lambda: list(CAVEATS))

    @property
    def average_disclosed(self) -> float | None:
        if not self.rows:
            return None
        return sum(item.disclosed_weight for item in self.rows) / len(self.rows)

    @property
    def low_confidence(self) -> int:
        return sum(1 for item in self.rows if item.confidence == "低")

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "selection_run_id": self.selection_run_id,
            "funds": len(self.rows),
            "holdings_rows": self.holdings_rows,
            "average_disclosed": (
                None if self.average_disclosed is None else round(self.average_disclosed, 6)
            ),
            "low_confidence": self.low_confidence,
            "rows": [item.to_dict() for item in self.rows],
            "caveats": self.caveats,
        }


def select_tech_funds(
    funds: list[FundInfo],
    *,
    keywords: tuple[str, ...] = FUND_KEYWORDS,
    excludes: tuple[str, ...] = FUND_EXCLUDES,
    max_funds: int = 20,
) -> list[FundInfo]:
    selected = []
    for fund in funds:
        name = fund.name
        if not any(keyword in name for keyword in keywords):
            continue
        if any(word in name for word in excludes):
            continue
        if any(word in fund.fund_type for word in ("债券", "货币", "理财")):
            continue
        selected.append(fund)
    selected.sort(key=lambda item: (0 if "指数" in item.fund_type else 1, item.fund_code))
    return selected[:max_funds] if max_funds > 0 else selected


def select_global_funds(
    funds: list[FundInfo],
    *,
    keywords: tuple[str, ...] = GLOBAL_FUND_KEYWORDS,
    excludes: tuple[str, ...] = GLOBAL_FUND_EXCLUDES,
    max_funds: int = 10,
) -> list[FundInfo]:
    """筛选 QDII/全球科技基金；与 A 股主题基金分开，避免混入纯内需基金。"""
    selected = []
    for fund in funds:
        name = fund.name
        fund_type = fund.fund_type
        is_qdii = "QDII" in name.upper() or "QDII" in fund_type.upper()
        if not is_qdii and not any(keyword in name for keyword in keywords):
            continue
        if any(word in name for word in excludes):
            continue
        if any(word in fund_type for word in ("债券", "货币", "理财")):
            continue
        selected.append(fund)
    selected.sort(
        key=lambda item: (
            0 if "QDII" in item.fund_type.upper() or "QDII" in item.name.upper() else 1,
            item.fund_code,
        )
    )
    return selected[:max_funds] if max_funds > 0 else selected


def sync_global_fund_data(
    repository: SqliteRepository,
    adapter: Any,
    *,
    years: list[int],
    max_funds: int = 10,
) -> dict[str, Any]:
    """同步 QDII/全球科技基金列表与持仓，供 5A-1 全球股票池反推使用。"""
    frame = adapter.fetch_fund_list()
    funds = normalize_fund_list(frame)
    selected = select_global_funds(funds, max_funds=max_funds)
    repository.upsert_funds(selected)
    failures: list[str] = []
    holdings_rows = 0
    for fund in selected:
        for year in years:
            try:
                holdings_frame = adapter.fetch_fund_holdings(fund.fund_code, year)
            except AdapterError as exc:
                failures.append(f"{fund.fund_code}/{year}: {exc}")
                continue
            holdings = normalize_fund_holdings(holdings_frame, fund.fund_code)
            holdings_rows += repository.replace_fund_holdings(
                fund.fund_code, year, holdings
            )
    return {
        "funds": len(selected),
        "fund_codes": [fund.fund_code for fund in selected],
        "years": years,
        "holdings_rows": holdings_rows,
        "failures": failures,
    }


def sync_fund_data(
    repository: SqliteRepository,
    adapter: Any,
    *,
    years: list[int],
    max_funds: int = 20,
    keywords: tuple[str, ...] = FUND_KEYWORDS,
    excludes: tuple[str, ...] = FUND_EXCLUDES,
) -> dict[str, Any]:
    frame = adapter.fetch_fund_list()
    funds = normalize_fund_list(frame)
    selected = select_tech_funds(
        funds, keywords=keywords, excludes=excludes, max_funds=max_funds
    )
    repository.upsert_funds(selected)
    failures: list[str] = []
    holdings_rows = 0
    for fund in selected:
        for year in years:
            try:
                holdings_frame = adapter.fetch_fund_holdings(fund.fund_code, year)
            except AdapterError as exc:
                failures.append(f"{fund.fund_code}/{year}: {exc}")
                continue
            holdings = normalize_fund_holdings(holdings_frame, fund.fund_code)
            holdings_rows += repository.replace_fund_holdings(
                fund.fund_code, year, holdings
            )
    return {
        "funds": len(selected),
        "years": years,
        "holdings_rows": holdings_rows,
        "failures": failures,
    }


def _share_class_key(name: str) -> tuple[str, int]:
    """识别同一基金的 A/C 份额：返回（去后缀名称，份额优先级）。"""
    text = name.strip()
    if len(text) > 1 and text[-1] in {"A", "C"}:
        return text[:-1], 0 if text[-1] == "A" else 1
    return text, 2


def build_fund_mapping(
    repository: SqliteRepository,
    *,
    as_of: date | None = None,
    selection_run_id: str | None = None,
) -> FundMappingReport:
    as_of = as_of or date.today()
    report = FundMappingReport(as_of=as_of, selection_run_id=selection_run_id)
    funds = repository.load_funds()
    holdings = repository.load_fund_holdings(as_of=as_of)
    report.holdings_rows = len(holdings)
    if funds.empty or holdings.empty:
        return report

    memberships = primary_memberships(repository.load_track_memberships(as_of))
    selection = _selection_weights(repository, selection_run_id)
    report.selection_run_id = selection[0]
    target_weights = selection[1]

    latest = holdings.sort_values("report_period").drop_duplicates(
        ["fund_code"], keep="last"
    )
    latest_periods = dict(zip(latest["fund_code"], latest["report_period"], strict=True))
    fund_meta = {
        str(row["fund_code"]): row for row in funds.to_dict("records")
    }
    groups = {str(code): group for code, group in holdings.groupby("fund_code")}
    representatives: dict[str, str] = {}
    for fund_code in sorted(groups):
        meta = fund_meta.get(fund_code, {})
        name = str(meta.get("name") or fund_code)
        key, rank = _share_class_key(name)
        current = representatives.get(key)
        if current is None:
            representatives[key] = fund_code
            continue
        current_name = str(fund_meta.get(current, {}).get("name") or current)
        _, current_rank = _share_class_key(current_name)
        if (rank, fund_code) < (current_rank, current):
            representatives[key] = fund_code
    keep_codes = set(representatives.values())
    for fund_code, group in groups.items():
        if fund_code not in keep_codes:
            continue
        latest_period = latest_periods.get(fund_code)
        semiannual = group[group["disclosure_kind"] == "semiannual"]
        if not semiannual.empty:
            period = semiannual["report_period"].max()
        else:
            period = latest_period
        rows = group[group["report_period"] == period]
        if rows.empty:
            continue
        disclosed = float(rows["weight"].sum())
        a_share = float(rows.loc[rows["is_global"] == 0, "weight"].sum())
        track_weight = 0.0
        model_overlap = 0.0
        tracks: dict[str, float] = {}
        top: list[dict[str, Any]] = []
        for row in rows.to_dict("records"):
            instrument_id = str(row["instrument_id"])
            weight = float(row["weight"])
            membership = memberships.get(instrument_id)
            if membership is not None:
                track_weight += weight
                tracks[membership.track_id] = tracks.get(membership.track_id, 0.0) + weight
            if instrument_id in target_weights:
                model_overlap += weight
            top.append(
                {
                    "instrument_id": instrument_id,
                    "name": str(row["stock_name"] or instrument_id),
                    "weight": round(weight, 6),
                    "track_id": membership.track_id if membership else "",
                    "is_global": bool(row["is_global"]),
                }
            )
        top.sort(key=lambda item: -item["weight"])
        meta = fund_meta.get(str(fund_code), {})
        disclosure_kind = str(rows.iloc[0]["disclosure_kind"])
        confidence = _confidence(disclosure_kind, disclosed, a_share)
        report.rows.append(
            FundMappingRow(
                fund_code=str(fund_code),
                name=str(meta.get("name") or fund_code),
                fund_type=str(meta.get("fund_type") or ""),
                report_period=str(period)[:10],
                latest_report_period=str(latest_period)[:10],
                available_date=str(rows.iloc[0]["available_date"])[:10],
                disclosure_kind=disclosure_kind,
                disclosed_weight=disclosed,
                a_share_weight=a_share,
                track_weight=track_weight,
                model_overlap=model_overlap,
                confidence=confidence,
                coverage_label=(
                    "半年/年报完整持仓"
                    if disclosure_kind == "semiannual"
                    else "季度前十大"
                ),
                top_holdings=top[:8],
                tracks=dict(sorted(tracks.items(), key=lambda pair: -pair[1])),
            )
        )
    report.rows.sort(key=lambda item: (-item.track_weight, -item.disclosed_weight))
    return report


def run_fund_mapping_and_archive(
    repository: SqliteRepository,
    *,
    as_of: date | None = None,
    selection_run_id: str | None = None,
    out_root: str | Path = "output/fund_mapping",
    snapshot_dir: str | Path = "data/snapshots",
) -> RunOutcome:
    as_of = as_of or date.today()
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(f"{as_of}{selection_run_id}".encode()).hexdigest()[:8]
    run_id = f"fmap_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(f"基金映射 {run_id}\n数据时点 {as_of}\n", encoding="utf-8")

    try:
        report = build_fund_mapping(
            repository, as_of=as_of, selection_run_id=selection_run_id
        )
        if not report.rows:
            raise ValueError("没有可用的基金持仓，请先运行 fund-sync")
        from .quality_report import render_fund_mapping_report

        (out_dir / "fund_mapping.json").write_text(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        _write_funds(out_dir / "funds.csv", report)
        _write_holdings(out_dir / "holdings.csv", repository.load_fund_holdings(as_of=as_of))
        (out_dir / "report.md").write_text(
            render_fund_mapping_report(run_id, report), encoding="utf-8"
        )
        selection = _selection_weights(repository, selection_run_id)
        current = repository.load_research_run(selection[0]) if selection[0] else None
        summary = {
            "funds": len(report.rows),
            "holdings_rows": report.holdings_rows,
            "average_disclosed": report.average_disclosed,
            "low_confidence": report.low_confidence,
            "selection_run_id": report.selection_run_id,
        }
        repository.save_research_run(
            run_id=run_id,
            run_type="fund_mapping",
            status="completed",
            strategy_id=(current or {}).get("strategy_id") or "fund_mapping",
            strategy_version=(current or {}).get("strategy_version") or "",
            start_date=as_of.isoformat(),
            end_date=as_of.isoformat(),
            config_json=(current or {}).get("config_json") or "{}",
            summary_json=json.dumps(summary, ensure_ascii=False),
            output_dir=str(out_dir),
            data_snapshot_id=latest_snapshot_id(snapshot_dir),
            code_version=__version__,
            log_path=str(log_path),
            started_at=datetime.now(UTC).isoformat(timespec="seconds"),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[OK] 基金 {len(report.rows)}，低置信 {report.low_confidence}\n")
        return RunOutcome(
            run_id=run_id,
            run_type="fund_mapping",
            status="completed",
            out_dir=out_dir,
            summary=summary,
        )
    except Exception as exc:  # noqa: BLE001 - 失败必须落库并保留日志
        message = str(exc) or exc.__class__.__name__
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[FAIL] {message}\n")
        repository.save_research_run(
            run_id=run_id,
            run_type="fund_mapping",
            status="failed",
            strategy_id="fund_mapping",
            strategy_version="",
            start_date=as_of.isoformat(),
            end_date=as_of.isoformat(),
            config_json="{}",
            summary_json="{}",
            output_dir=str(out_dir),
            data_snapshot_id=latest_snapshot_id(snapshot_dir),
            code_version=__version__,
            log_path=str(log_path),
            error_message=message,
            started_at=datetime.now(UTC).isoformat(timespec="seconds"),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        return RunOutcome(
            run_id=run_id,
            run_type="fund_mapping",
            status="failed",
            out_dir=out_dir,
            error=message,
        )


def _selection_weights(
    repository: SqliteRepository, selection_run_id: str | None
) -> tuple[str | None, dict[str, float]]:
    if selection_run_id:
        record = repository.load_research_run(selection_run_id)
    else:
        runs = repository.load_research_runs(
            limit=1, run_type="selection", status="completed"
        )
        record = (
            None if runs.empty else repository.load_research_run(runs.iloc[0]["run_id"])
        )
    if record is None:
        return None, {}
    path = Path(record["output_dir"]) / "candidates.csv"
    if not path.is_file():
        return record["run_id"], {}
    frame = pd.read_csv(path, encoding="utf-8-sig")
    weights = {
        str(row["instrument_id"]): float(row.get("weight") or 0.0)
        for row in frame.to_dict("records")
        if float(row.get("weight") or 0.0) > 0
    }
    return record["run_id"], weights


def _confidence(disclosure_kind: str, disclosed: float, a_share: float) -> str:
    if a_share < 0.10:
        return "低"
    if disclosure_kind == "semiannual" and disclosed >= 0.70:
        return "高"
    if (disclosure_kind == "semiannual" and disclosed >= 0.40) or (
        disclosure_kind == "quarterly" and disclosed >= 0.50
    ):
        return "中"
    return "低"


def _write_funds(path: Path, report: FundMappingReport) -> None:
    header = [
        "fund_code",
        "name",
        "fund_type",
        "report_period",
        "latest_report_period",
        "available_date",
        "disclosure_kind",
        "disclosed_weight",
        "a_share_weight",
        "track_weight",
        "model_overlap",
        "confidence",
        "coverage_label",
    ]
    rows = [
        [
            item.fund_code,
            item.name,
            item.fund_type,
            item.report_period,
            item.latest_report_period,
            item.available_date,
            item.disclosure_kind,
            f"{item.disclosed_weight:.6f}",
            f"{item.a_share_weight:.6f}",
            f"{item.track_weight:.6f}",
            f"{item.model_overlap:.6f}",
            item.confidence,
            item.coverage_label,
        ]
        for item in report.rows
    ]
    _write_csv(path, header, rows)


def _write_holdings(path: Path, frame: pd.DataFrame) -> None:
    header = [
        "fund_code",
        "report_period",
        "instrument_id",
        "stock_name",
        "weight",
        "is_global",
        "available_date",
        "disclosure_kind",
    ]
    rows = [
        [
            str(row["fund_code"]),
            str(row["report_period"]),
            str(row["instrument_id"]),
            str(row["stock_name"]),
            f"{float(row['weight']):.6f}",
            str(int(row["is_global"])),
            str(row["available_date"]),
            str(row["disclosure_kind"]),
        ]
        for row in frame.to_dict("records")
    ]
    _write_csv(path, header, rows)


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


__all__ = [
    "CAVEATS",
    "FUND_EXCLUDES",
    "FUND_KEYWORDS",
    "FundMappingReport",
    "FundMappingRow",
    "build_fund_mapping",
    "run_fund_mapping_and_archive",
    "select_tech_funds",
    "sync_fund_data",
]
