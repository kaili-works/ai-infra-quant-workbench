"""基金层收益归因与费率（M5-5D 前置）。

净值收益已经扣除运作费用，费率栏目只作为成本信息，不再次扣减收益。
超额收益 = 基金区间收益 - 基准区间收益；没有匹配基准的基金只展示自身收益。
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .. import __version__
from ..data.adapters.base import AdapterError
from ..data.repositories.sqlite_repo import SqliteRepository
from ..data.schemas.funds import normalize_fund_fee
from .fund_etf_service import resolve_benchmark
from .fund_nav_service import _target_funds
from .run_service import RunOutcome, latest_snapshot_id

CAVEATS = [
    "净值收益已经扣除管理费、托管费等运作费用；费率只作成本参考，不再从收益中二次扣减。",
    "申购/赎回费率分档且因渠道而异，本步未入库，也不用于交易成本估算。",
    "没有累计净值的基金使用单位净值，分红未还原，收益可能被低估。",
    "基准与净值的日期、时区与币种可能不同，超额收益是近似值，不是精确归因。",
    "QDII 净值通常滞后 1—2 个交易日，区间收益以实际可用净值为准。",
]


def sync_fund_fees(
    repository: SqliteRepository,
    adapter: Any,
    *,
    fund_codes: list[str] | None = None,
) -> dict[str, Any]:
    funds = _target_funds(repository, fund_codes)
    failures: list[str] = []
    rows = 0
    for fund in funds:
        try:
            frame = adapter.fetch_fund_operating_fees(fund.fund_code)
        except AdapterError as exc:
            failures.append(f"{fund.fund_code}: {exc}")
            continue
        records = normalize_fund_fee(frame, fund.fund_code)
        rows += repository.replace_fund_fees(fund.fund_code, records)
    return {"funds": len(funds), "rows": rows, "failures": failures}


def build_fund_attribution(
    repository: SqliteRepository,
    *,
    fund_codes: list[str] | None = None,
    start: date | None = None,
    end: date | None = None,
) -> dict[str, Any]:
    end = end or date.today()
    start = start or end - timedelta(days=365)
    if end <= start:
        raise ValueError("结束日期必须晚于开始日期")
    funds = _target_funds(repository, fund_codes)
    rows: list[dict[str, Any]] = []
    monthly_rows: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []

    for fund in funds:
        navs = repository.load_fund_nav(fund.fund_code, start=start, end=end)
        if len(navs) < 2:
            skipped.append({"fund_code": fund.fund_code, "name": fund.name, "reason": "净值不足"})
            continue
        series, basis = _nav_series(navs)
        if len(series) < 2:
            skipped.append({"fund_code": fund.fund_code, "name": fund.name, "reason": "净值无效"})
            continue
        warnings: list[str] = []
        if basis == "单位净值":
            warnings.append("没有累计净值，分红未还原，收益可能低估")
        if len(series) < 60:
            warnings.append(f"净值观测较少（{len(series)} 个交易日）")

        first_date = series.index[0].date()
        last_date = series.index[-1].date()
        days = (last_date - first_date).days
        if days <= 0:
            skipped.append({"fund_code": fund.fund_code, "name": fund.name, "reason": "区间过短"})
            continue
        period_return = float(series.iloc[-1] / series.iloc[0] - 1.0)
        annualized = _annualize(period_return, days)
        daily_returns = series.pct_change().dropna()
        volatility = (
            float(daily_returns.std() * math.sqrt(252)) if len(daily_returns) > 1 else None
        )
        drawdown = float(abs((series / series.cummax() - 1.0).min()))

        benchmark_code = ""
        benchmark_return = None
        benchmark_annualized = None
        excess_return = None
        excess_annualized = None
        monthly: list[dict[str, Any]] = []
        benchmark = resolve_benchmark(fund.name)
        if benchmark is None:
            warnings.append("未匹配到基准指数，只展示自身收益")
        else:
            benchmark_code = benchmark["code"]
            bench_frame = repository.load_benchmark_daily(
                benchmark_code, start=first_date, end=last_date
            )
            bench_series = _bench_series(bench_frame)
            if len(bench_series) < 2:
                warnings.append(f"缺少基准行情 {benchmark_code}")
            else:
                bench_first = bench_series.index[0].date()
                bench_last = bench_series.index[-1].date()
                bench_days = (bench_last - bench_first).days
                benchmark_return = float(
                    bench_series.iloc[-1] / bench_series.iloc[0] - 1.0
                )
                benchmark_annualized = _annualize(benchmark_return, bench_days)
                excess_return = period_return - benchmark_return
                excess_annualized = (
                    None
                    if annualized is None or benchmark_annualized is None
                    else annualized - benchmark_annualized
                )
                monthly = _monthly_attribution(
                    fund.fund_code, series, bench_series
                )
                monthly_rows.extend(monthly)

        annual_fee = _annual_fee(repository, fund.fund_code)
        if annual_fee is None:
            warnings.append("未同步运作费率")
        fee_drag = None if annual_fee is None else annual_fee * days / 365.0

        rows.append(
            {
                "fund_code": fund.fund_code,
                "name": fund.name,
                "start_date": str(first_date),
                "end_date": str(last_date),
                "days": days,
                "nav_basis": basis,
                "period_return": period_return,
                "annualized_return": annualized,
                "volatility": volatility,
                "max_drawdown": drawdown,
                "benchmark_code": benchmark_code,
                "benchmark_return": benchmark_return,
                "benchmark_annualized": benchmark_annualized,
                "excess_return": excess_return,
                "excess_annualized": excess_annualized,
                "monthly_obs": len(monthly),
                "annual_fee_rate": annual_fee,
                "fee_drag_period": fee_drag,
                "warnings": warnings,
            }
        )

    rows.sort(
        key=lambda item: (
            item["excess_annualized"] is None,
            -(item["excess_annualized"] or 0.0),
            -item["annualized_return"],
        )
    )
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "rows": rows,
        "monthly": monthly_rows,
        "skipped": skipped,
        "caveats": list(CAVEATS),
    }


def run_fund_attribution_and_archive(
    repository: SqliteRepository,
    *,
    fund_codes: list[str] | None = None,
    start: date | None = None,
    end: date | None = None,
    out_root: str | Path = "output/fund_attribution",
    snapshot_dir: str | Path = "data/snapshots",
) -> RunOutcome:
    end = end or date.today()
    start = start or end - timedelta(days=365)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(
        f"fatt{start}{end}{','.join(fund_codes or [])}".encode()
    ).hexdigest()[:8]
    run_id = f"fatt_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(f"基金归因 {run_id}\n区间 {start} ~ {end}\n", encoding="utf-8")

    try:
        payload = build_fund_attribution(
            repository, fund_codes=fund_codes, start=start, end=end
        )
        if not payload["rows"]:
            raise ValueError("没有可用的基金净值，请先运行 fund-nav-sync")
        (out_dir / "fund_attribution.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        _write_rows(out_dir / "attribution.csv", payload["rows"])
        _write_monthly(out_dir / "monthly.csv", payload["monthly"])
        (out_dir / "report.md").write_text(
            render_fund_attribution_report(run_id, payload), encoding="utf-8"
        )
        rows = payload["rows"]
        with_fee = [row["annual_fee_rate"] for row in rows if row["annual_fee_rate"] is not None]
        summary = {
            "funds": len(rows),
            "skipped": len(payload["skipped"]),
            "with_benchmark": sum(1 for row in rows if row["benchmark_code"]),
            "average_annual_fee": (sum(with_fee) / len(with_fee)) if with_fee else None,
            "average_excess_annualized": _average(
                row["excess_annualized"] for row in rows
            ),
        }
        repository.save_research_run(
            run_id=run_id,
            run_type="fund_attribution",
            status="completed",
            strategy_id="fund_attribution",
            strategy_version="",
            start_date=start.isoformat(),
            end_date=end.isoformat(),
            config_json=json.dumps({"codes": fund_codes or []}),
            summary_json=json.dumps(summary, ensure_ascii=False),
            output_dir=str(out_dir),
            data_snapshot_id=latest_snapshot_id(snapshot_dir),
            code_version=__version__,
            log_path=str(log_path),
            started_at=datetime.now(UTC).isoformat(timespec="seconds"),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        _append(log_path, f"[OK] 基金 {len(rows)}，跳过 {len(payload['skipped'])}")
        return RunOutcome(
            run_id=run_id,
            run_type="fund_attribution",
            status="completed",
            out_dir=out_dir,
            summary=summary,
        )
    except Exception as exc:  # noqa: BLE001 - 失败必须落库并保留日志
        message = str(exc) or exc.__class__.__name__
        _append(log_path, f"[FAIL] {message}")
        repository.save_research_run(
            run_id=run_id,
            run_type="fund_attribution",
            status="failed",
            strategy_id="fund_attribution",
            strategy_version="",
            start_date=start.isoformat(),
            end_date=end.isoformat(),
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
            run_type="fund_attribution",
            status="failed",
            out_dir=out_dir,
            summary={},
            error=message,
        )


def render_fund_attribution_report(run_id: str, payload: dict[str, Any]) -> str:
    lines = [
        f"# 基金收益归因与费率 {run_id}",
        "",
        f"- 区间：{payload['start']} ~ {payload['end']}",
        f"- 基金：{len(payload['rows'])} 只；跳过：{len(payload['skipped'])} 只",
        "",
        "## 区间收益与超额",
        "",
        "| 代码 | 名称 | 实际区间 | 区间收益 | 年化 | 波动 | 最大回撤 | 基准 | 超额年化 | 年费率 |",
        "|---|---|---|---:|---:|---:|---:|---|---:|---:|",
    ]
    for row in payload["rows"]:
        lines.append(
            "| {code} | {name} | {start} ~ {end} | {ret} | {ann} | {vol} | {dd} | "
            "{bench} | {excess} | {fee} |".format(
                code=row.get("fund_code", ""),
                name=row.get("name", ""),
                start=row.get("start_date", ""),
                end=row.get("end_date", ""),
                ret=_pct(row.get("period_return")),
                ann=_pct(row.get("annualized_return")),
                vol=_pct(row.get("volatility")),
                dd=_pct(row.get("max_drawdown")),
                bench=row.get("benchmark_code") or "—",
                excess=_pct(row.get("excess_annualized")),
                fee=_pct(row.get("annual_fee_rate")),
            )
        )
    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in payload["caveats"])
    return "\n".join(lines) + "\n"


def _nav_series(navs: pd.DataFrame) -> tuple[pd.Series, str]:
    data = navs.copy()
    data["nav_date"] = pd.to_datetime(data["nav_date"], errors="coerce")
    unit = pd.to_numeric(data["unit_nav"], errors="coerce")
    accum = (
        pd.to_numeric(data["accum_nav"], errors="coerce")
        if "accum_nav" in data.columns
        else pd.Series(np.nan, index=data.index)
    )
    if accum.notna().any():
        values = accum.fillna(unit)
        basis = "累计净值"
    else:
        values = unit
        basis = "单位净值"
    series = pd.Series(values.to_numpy(), index=data["nav_date"]).dropna().sort_index()
    series = series[series > 0]
    series = series[~series.index.duplicated(keep="last")]
    return series, basis


def _bench_series(frame: pd.DataFrame) -> pd.Series:
    if frame is None or frame.empty:
        return pd.Series(dtype="float64")
    data = frame.copy()
    data["trade_date"] = pd.to_datetime(data["trade_date"], errors="coerce")
    data["close"] = pd.to_numeric(data["close"], errors="coerce")
    data = data.dropna(subset=["trade_date", "close"])
    data = data[data["close"] > 0]
    series = pd.Series(data["close"].to_numpy(), index=data["trade_date"])
    series = series.sort_index()
    return series[~series.index.duplicated(keep="last")]


def _monthly_attribution(
    fund_code: str, fund_series: pd.Series, bench_series: pd.Series
) -> list[dict[str, Any]]:
    fund_month = fund_series.resample("ME").last().pct_change()
    bench_month = bench_series.resample("ME").last().pct_change()
    joined = pd.concat(
        [fund_month.rename("fund"), bench_month.rename("bench")], axis=1, join="inner"
    ).dropna()
    rows: list[dict[str, Any]] = []
    for stamp, row in joined.iterrows():
        rows.append(
            {
                "fund_code": fund_code,
                "month": stamp.strftime("%Y-%m"),
                "fund_return": float(row["fund"]),
                "benchmark_return": float(row["bench"]),
                "excess": float(row["fund"] - row["bench"]),
            }
        )
    return rows


def _annual_fee(repository: SqliteRepository, fund_code: str) -> float | None:
    fees = repository.load_fund_fees(fund_code)
    if fees.empty:
        return None
    operation = fees[fees["fee_type"] == "operation"]
    rates = pd.to_numeric(operation["rate"], errors="coerce").dropna()
    if rates.empty:
        return None
    return float(rates.sum())


def _annualize(period_return: float, days: int) -> float | None:
    if days <= 0 or period_return <= -1.0:
        return None
    return float((1.0 + period_return) ** (365.0 / days) - 1.0)


def _write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    header = [
        "fund_code",
        "name",
        "start_date",
        "end_date",
        "days",
        "nav_basis",
        "period_return",
        "annualized_return",
        "volatility",
        "max_drawdown",
        "benchmark_code",
        "benchmark_return",
        "benchmark_annualized",
        "excess_return",
        "excess_annualized",
        "monthly_obs",
        "annual_fee_rate",
        "fee_drag_period",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        for row in rows:
            writer.writerow(["" if row.get(key) is None else row.get(key) for key in header])


def _write_monthly(path: Path, rows: list[dict[str, Any]]) -> None:
    header = ["fund_code", "month", "fund_return", "benchmark_return", "excess"]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        for row in rows:
            writer.writerow([row.get(key) for key in header])


def _append(path: Path, message: str) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(message + "\n")


def _average(values: Any) -> float | None:
    cleaned = [float(item) for item in values if item is not None]
    return None if not cleaned else sum(cleaned) / len(cleaned)


def _pct(value: Any) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):.2%}"


__all__ = [
    "CAVEATS",
    "build_fund_attribution",
    "render_fund_attribution_report",
    "run_fund_attribution_and_archive",
    "sync_fund_fees",
]
