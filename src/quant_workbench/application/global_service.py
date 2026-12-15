"""M5-5A-1 当前全球映射：QDII 持仓反推股票池、当前快照、独立评分与覆盖率。

只做当前研究，不生成历史时点结论，也不进入正式回测。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from .. import __version__
from ..data.adapters.base import AdapterError
from ..data.repositories.sqlite_repo import SqliteRepository
from .run_service import RunOutcome, latest_snapshot_id

CAVEATS = [
    "全球股票池由 QDII/科技主题基金披露持仓反推，基金只披露前十大或最多 100 行。",
    "美股用 Sina 日线 + Eastmoney 财务；港股用 Sina 日线 + Eastmoney 当前快照。",
    "港股财务没有历史期，不能用于历史时点评分或正式回测。",
    "全球评分是独立体系，分数不与 A 股四维评分直接比较。",
    "GAAP/IFRS 与 A 股口径、币种和交易日不同；结果只作当前研究参考。",
]


@dataclass
class GlobalMappingReport:
    as_of: date
    pool_rows: int = 0
    fund_count: int = 0
    rows: list[dict[str, Any]] = field(default_factory=list)
    caveats: list[str] = field(default_factory=lambda: list(CAVEATS))

    @property
    def scored(self) -> int:
        return sum(1 for row in self.rows if row.get("score") is not None)

    @property
    def average_coverage(self) -> float | None:
        values = [
            float(row["coverage"])
            for row in self.rows
            if row.get("coverage") is not None
        ]
        return sum(values) / len(values) if values else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "pool_rows": self.pool_rows,
            "fund_count": self.fund_count,
            "snapshot_rows": len(self.rows),
            "scored": self.scored,
            "average_coverage": (
                None
                if self.average_coverage is None
                else round(self.average_coverage, 6)
            ),
            "rows": self.rows,
            "caveats": self.caveats,
        }


def _market_for(instrument_id: str) -> tuple[str | None, str]:
    code = str(instrument_id).strip().upper()
    if code.endswith(".HK"):
        return "HK", code[:-3].zfill(5)
    if code.endswith(".US"):
        return "US", code[:-3]
    if re.fullmatch(r"\d{5}", code):
        return "HK", code
    if re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", code):
        return "US", code
    return None, code


def build_global_pool(
    repository: SqliteRepository, *, as_of: date | None = None
) -> list[dict[str, Any]]:
    """从基金最新一期持仓中提取海外股票，按标的聚合基金覆盖。"""
    as_of = as_of or date.today()
    holdings = repository.load_fund_holdings(as_of=as_of)
    if holdings.empty:
        return []
    latest = holdings.sort_values("report_period").drop_duplicates(
        ["fund_code"], keep="last"
    )
    latest_periods = dict(
        zip(latest["fund_code"], latest["report_period"], strict=True)
    )
    holdings = holdings.copy()
    holdings["_latest"] = holdings["fund_code"].map(latest_periods)
    rows = holdings[
        (holdings["report_period"] == holdings["_latest"])
        & (holdings["is_global"] == 1)
    ]
    if rows.empty:
        return []

    grouped: dict[str, dict[str, Any]] = {}
    for row in rows.to_dict("records"):
        instrument_id = str(row["instrument_id"]).strip().upper()
        market, code = _market_for(instrument_id)
        if market is None:
            continue
        item = grouped.setdefault(
            instrument_id,
            {
                "instrument_id": code,
                "name": str(row.get("stock_name") or code),
                "market": market,
                "fund_codes": set(),
                "fund_weight": 0.0,
                "report_periods": set(),
                "disclosure_kinds": set(),
            },
        )
        item["fund_codes"].add(str(row["fund_code"]))
        item["fund_weight"] += float(row.get("weight") or 0.0)
        item["report_periods"].add(str(row.get("report_period"))[:10])
        item["disclosure_kinds"].add(str(row.get("disclosure_kind") or ""))

    pool = []
    for item in grouped.values():
        fund_count = len(item["fund_codes"])
        kinds = item["disclosure_kinds"]
        confidence = (
            "高"
            if fund_count >= 3 and "semiannual" in kinds
            else "中"
            if fund_count >= 2
            else "低"
        )
        pool.append(
            {
                "instrument_id": item["instrument_id"],
                "name": item["name"],
                "market": item["market"],
                "fund_codes": sorted(item["fund_codes"]),
                "fund_count": fund_count,
                "fund_weight": round(item["fund_weight"], 6),
                "report_periods": sorted(item["report_periods"]),
                "pool_confidence": confidence,
            }
        )
    pool.sort(key=lambda item: (-item["fund_weight"], item["instrument_id"]))
    return pool


def _daily_metrics(frame: pd.DataFrame) -> dict[str, Any]:
    if frame is None or frame.empty or "close" not in frame.columns:
        return {}
    data = frame.copy()
    data["date"] = pd.to_datetime(data["date"], errors="coerce")
    data["close"] = pd.to_numeric(data["close"], errors="coerce")
    data = data.dropna(subset=["date", "close"]).sort_values("date")
    data = data[data["close"] > 0]
    if data.empty:
        return {}
    close = data["close"]
    returns = close.pct_change().dropna()
    window = close.tail(253)
    peak = window.cummax()
    # 存回撤绝对值：风险维度按“越小越好”排名，负值会导致回撤越深分数越高。
    drawdown = abs((window / peak - 1.0).min()) if len(window) else None
    return {
        "price": round(float(close.iloc[-1]), 4),
        "price_date": data["date"].iloc[-1].date().isoformat(),
        "return_1d": _round(returns.iloc[-1]) if len(returns) else None,
        "momentum_60d": (
            _round(close.iloc[-1] / close.iloc[-61] - 1.0) if len(close) > 60 else None
        ),
        "volatility_252d": (
            _round(returns.tail(252).std() * math.sqrt(252)) if len(returns) else None
        ),
        "max_drawdown_252d": _round(drawdown),
    }


def _us_fundamentals(frame: pd.DataFrame) -> dict[str, Any]:
    if frame is None or frame.empty:
        return {}
    data = frame.copy()
    data["_report"] = pd.to_datetime(data.get("REPORT_DATE"), errors="coerce")
    data = data.sort_values("_report")
    row = data.iloc[-1]
    eps = _number(row.get("BASIC_EPS"))
    roe = _number(row.get("ROE_AVG"))
    return {
        "currency": str(row.get("CURRENCY_ABBR") or "USD"),
        "roe": roe,
        "gross_margin": _number(row.get("GROSS_PROFIT_RATIO")),
        "net_margin": _number(row.get("NET_PROFIT_RATIO")),
        "revenue_yoy": _number(row.get("OPERATE_INCOME_YOY")),
        "profit_yoy": _number(row.get("PARENT_HOLDER_NETPROFIT_YOY")),
        "eps": eps,
        "notice_date": str(row.get("NOTICE_DATE") or "")[:10],
        "report_date": str(row.get("REPORT_DATE") or "")[:10],
        "financial_warning": "",
    }


def _hk_fundamentals(frame: pd.DataFrame) -> dict[str, Any]:
    if frame is None or frame.empty:
        return {}
    row = frame.iloc[0]
    return {
        "currency": "HKD",
        "pe": _number(row.get("市盈率")),
        "pb": _number(row.get("市净率")),
        "roe": _number(row.get("股东权益回报率(%)")),
        "gross_margin": None,
        "net_margin": _number(row.get("销售净利率(%)")),
        "revenue_yoy": _number(row.get("营业总收入滚动环比增长(%)")),
        "profit_yoy": _number(row.get("净利润滚动环比增长(%)")),
        "notice_date": "",
        "report_date": "",
        "financial_warning": "港股财务为当前快照，增长率为滚动环比，不是同比",
    }


def _fetch_snapshot(
    adapter: Any, pool_row: dict[str, Any]
) -> dict[str, Any]:
    market = pool_row["market"]
    symbol = pool_row["instrument_id"]
    warnings: list[str] = []
    daily: dict[str, Any] = {}
    fundamentals: dict[str, Any] = {}
    try:
        frame = adapter.fetch_us_daily(symbol) if market == "US" else adapter.fetch_hk_daily(symbol)
        daily = _daily_metrics(frame)
    except AdapterError as exc:
        warnings.append(f"行情失败：{exc}")
    try:
        frame = (
            adapter.fetch_us_financial(symbol)
            if market == "US"
            else adapter.fetch_hk_financial(symbol)
        )
        fundamentals = (
            _us_fundamentals(frame) if market == "US" else _hk_fundamentals(frame)
        )
    except AdapterError as exc:
        warnings.append(f"财务失败：{exc}")

    price = daily.get("price")
    eps = fundamentals.get("eps")
    pe = fundamentals.get("pe")
    pb = fundamentals.get("pb")
    roe = fundamentals.get("roe")
    if market == "US":
        pe = price / eps if price and eps and eps > 0 else None
        pb = pe * roe / 100.0 if pe and roe and roe > 0 else None
    if fundamentals.get("financial_warning"):
        warnings.append(str(fundamentals["financial_warning"]))

    row = {
        **pool_row,
        **daily,
        **fundamentals,
        "pe": _round(pe),
        "pb": _round(pb),
        "warnings": warnings,
    }
    row.pop("eps", None)
    return row


def _score_rows(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    dimensions = {
        "profit_quality": (("roe", "gross_margin", "net_margin"), True),
        "growth": (("revenue_yoy", "profit_yoy", "momentum_60d"), True),
        "valuation": (("pe", "pb"), False),
        "risk": (("volatility_252d", "max_drawdown_252d"), False),
    }
    for row in rows:
        for field_name in ("pe", "pb"):
            value = row.get(field_name)
            if value is not None and value <= 0:
                row[field_name] = None

    for row in rows:
        dimension_scores: list[float] = []
        for fields, higher_better in dimensions.values():
            parts = [
                _rank_value(rows, field, row.get(field), higher_better)
                for field in fields
            ]
            parts = [value for value in parts if value is not None]
            if parts:
                dimension_scores.append(sum(parts) / len(parts))
        coverage = len(dimension_scores) / len(dimensions)
        score = sum(dimension_scores) / len(dimension_scores) if dimension_scores else None
        row["coverage"] = round(coverage, 4)
        row["score"] = _round(score)
        if coverage < 0.6:
            row["score"] = None
        if row["score"] is None:
            row["confidence"] = "低"
        elif coverage >= 0.75 and row.get("pool_confidence") == "高":
            row["confidence"] = "高"
        elif coverage >= 0.5:
            row["confidence"] = "中"
        else:
            row["confidence"] = "低"


def _rank_value(
    rows: list[dict[str, Any]], field: str, value: Any, higher_better: bool
) -> float | None:
    if value is None:
        return None
    series = pd.Series(
        [row.get(field) for row in rows], dtype="float64"
    ).dropna()
    if len(series) < 2 or pd.isna(value):
        return None
    ranked = series.rank(pct=True) if higher_better else (-series).rank(pct=True)
    position = series[series == value]
    if position.empty:
        return None
    return float(ranked.loc[position.index[0]])


def build_global_mapping(
    repository: SqliteRepository,
    adapter: Any,
    *,
    as_of: date | None = None,
    max_stocks: int = 50,
) -> GlobalMappingReport:
    as_of = as_of or date.today()
    pool = build_global_pool(repository, as_of=as_of)
    report = GlobalMappingReport(as_of=as_of, pool_rows=len(pool))
    report.fund_count = len(
        {code for item in pool for code in item.get("fund_codes", [])}
    )
    for item in pool[: max(0, max_stocks)]:
        report.rows.append(_fetch_snapshot(adapter, item))
    _score_rows(report.rows)
    report.rows.sort(
        key=lambda item: (
            item.get("score") is None,
            -(item.get("score") or 0),
            -float(item.get("fund_weight") or 0),
        )
    )
    return report


def run_global_mapping_and_archive(
    repository: SqliteRepository,
    adapter: Any,
    *,
    as_of: date | None = None,
    max_stocks: int = 50,
    out_root: str | Path = "output/global_mapping",
    snapshot_dir: str | Path = "data/snapshots",
) -> RunOutcome:
    as_of = as_of or date.today()
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(f"global{as_of}{max_stocks}".encode()).hexdigest()[:8]
    run_id = f"gmap_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(f"全球映射 {run_id}\n数据时点 {as_of}\n", encoding="utf-8")

    try:
        report = build_global_mapping(
            repository, adapter, as_of=as_of, max_stocks=max_stocks
        )
        if not report.rows:
            raise ValueError("没有可用的 QDII/全球基金持仓，请先运行 global-sync")
        (out_dir / "global_mapping.json").write_text(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        pd.DataFrame(report.rows).to_csv(
            out_dir / "global_snapshot.csv", index=False, encoding="utf-8-sig"
        )
        (out_dir / "report.md").write_text(
            render_global_mapping_report(run_id, report), encoding="utf-8"
        )
        summary = {
            "stocks": len(report.rows),
            "funds": report.fund_count,
            "scored": report.scored,
            "average_coverage": report.average_coverage,
            "high_confidence": sum(
                1 for row in report.rows if row.get("confidence") == "高"
            ),
        }
        repository.save_research_run(
            run_id=run_id,
            run_type="global_mapping",
            status="completed",
            strategy_id="global_mapping",
            strategy_version="",
            start_date=as_of.isoformat(),
            end_date=as_of.isoformat(),
            config_json="{}",
            summary_json=json.dumps(summary, ensure_ascii=False),
            output_dir=str(out_dir),
            data_snapshot_id=latest_snapshot_id(snapshot_dir),
            code_version=__version__,
            log_path=str(log_path),
            started_at=datetime.now(UTC).isoformat(timespec="seconds"),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(
                f"[OK] 股票 {len(report.rows)}，基金 {report.fund_count}，"
                f"评分 {report.scored}\n"
            )
        return RunOutcome(
            run_id=run_id,
            run_type="global_mapping",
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
            run_type="global_mapping",
            status="failed",
            strategy_id="global_mapping",
            strategy_version="",
            start_date=as_of.isoformat(),
            end_date=as_of.isoformat(),
            config_json="{}",
            summary_json="{}",
            output_dir=str(out_dir),
            data_snapshot_id=latest_snapshot_id(snapshot_dir),
            code_version=__version__,
            log_path=str(log_path),
            started_at=datetime.now(UTC).isoformat(timespec="seconds"),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
            error_message=message,
        )
        return RunOutcome(
            run_id=run_id,
            run_type="global_mapping",
            status="failed",
            out_dir=out_dir,
            summary={},
            error=message,
        )


def render_global_mapping_report(run_id: str, report: GlobalMappingReport) -> str:
    lines = [
        f"# 全球当前映射 {run_id}",
        "",
        f"- 数据时点：{report.as_of}",
        f"- 股票池：{report.pool_rows} 只；基金：{report.fund_count} 只",
        f"- 快照：{len(report.rows)} 只；有评分：{report.scored} 只",
        (
            "- 平均覆盖：—"
            if report.average_coverage is None
            else f"- 平均覆盖：{report.average_coverage:.1%}"
        ),
        "",
        "## 当前评分",
        "",
        "| 代码 | 名称 | 市场 | 基金数 | 基金权重 | 价格 | PE | 评分 | 覆盖 | 置信度 |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for row in report.rows[:30]:
        lines.append(
            "| {id} | {name} | {market} | {funds} | {weight} | {price} | {pe} | "
            "{score} | {coverage} | {confidence} |".format(
                id=row.get("instrument_id", ""),
                name=row.get("name", ""),
                market=row.get("market", ""),
                funds=row.get("fund_count", 0),
                weight=_pct(row.get("fund_weight")),
                price=_fmt(row.get("price")),
                pe=_fmt(row.get("pe")),
                score=_pct(row.get("score")),
                coverage=_pct(row.get("coverage")),
                confidence=row.get("confidence", ""),
            )
        )
    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in report.caveats)
    return "\n".join(lines) + "\n"


def _number(value: Any) -> float | None:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    try:
        result = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return None if math.isnan(result) else result


def _round(value: Any, digits: int = 6) -> float | None:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(result) else round(result, digits)


def _pct(value: Any) -> str:
    number = _number(value)
    return "—" if number is None else f"{number:.1%}"


def _fmt(value: Any) -> str:
    number = _number(value)
    return "—" if number is None else f"{number:,.2f}"


__all__ = [
    "GlobalMappingReport",
    "build_global_mapping",
    "build_global_pool",
    "render_global_mapping_report",
    "run_global_mapping_and_archive",
]
