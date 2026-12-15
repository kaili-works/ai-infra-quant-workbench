"""基准对照与起点敏感性（M4 回测补充）。

ETF 对照使用累计净值，包含分红再投资；滚动起点从同一份回测净值切片，
用于观察起点敏感性，不重新计算历史归属或选股。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from ..data.adapters.base import AdapterError
from ..data.repositories.sqlite_repo import SqliteRepository
from ..domain.performance import (
    annualized_return,
    benchmark_comparison,
    max_drawdown,
    total_return,
)

ETF_BENCHMARKS: tuple[tuple[str, str], ...] = (
    ("512480.SH", "半导体ETF"),
    ("159995.SZ", "芯片ETF"),
    ("515000.SH", "科技ETF"),
    ("515880.SH", "通信ETF"),
    ("588000.SH", "科创50ETF"),
)
CAVEATS = [
    "ETF 对照使用累计净值，包含分红再投资；未建模场内折溢价、交易费用与跟踪误差。",
    "不同 ETF 成立时间不同，比较只用策略与 ETF 的共同交易日；起始日会显示在表中。",
    "滚动起点是同一份 2021 回测净值的子区间，不是重新从该年建仓的独立回测。",
    "历史回测仍使用当前赛道归属，存在前视/幸存者偏差；结果只作机制验证。",
]


@dataclass
class BenchmarkReview:
    backtest_run_id: str
    strategy_metrics: dict[str, Any] = field(default_factory=dict)
    etf_rows: list[dict[str, Any]] = field(default_factory=list)
    rolling_rows: list[dict[str, Any]] = field(default_factory=list)
    caveats: list[str] = field(default_factory=lambda: list(CAVEATS))

    def to_dict(self) -> dict[str, Any]:
        return {
            "backtest_run_id": self.backtest_run_id,
            "strategy_metrics": self.strategy_metrics,
            "etf_rows": self.etf_rows,
            "rolling_rows": self.rolling_rows,
            "caveats": self.caveats,
        }


def sync_etf_benchmarks(
    repository: SqliteRepository,
    adapter: Any,
    *,
    start: date,
    end: date,
    codes: list[str] | None = None,
) -> dict[str, Any]:
    wanted = codes or [code for code, _ in ETF_BENCHMARKS]
    failures: list[str] = []
    rows = 0
    for code in wanted:
        try:
            frame = adapter.fetch_etf_nav(code, start, end)
            series = _normalize_etf_nav(frame)
        except (AdapterError, ValueError) as exc:
            failures.append(f"{code}: {exc}")
            continue
        rows += repository.replace_benchmark_nav(
            code, series, "akshare.fund_exchange_nav_hist_em"
        )
    return {"codes": wanted, "rows": rows, "failures": failures}


def build_benchmark_review(
    repository: SqliteRepository,
    backtest_run_id: str,
    *,
    codes: list[str] | None = None,
    start_years: tuple[int, ...] = (2021, 2022, 2023, 2024),
) -> BenchmarkReview:
    record = repository.load_research_run(backtest_run_id)
    if record is None or record["run_type"] != "backtest":
        raise ValueError(f"回测运行不存在：{backtest_run_id}")
    out_dir = Path(record["output_dir"])
    nav = _read_nav(out_dir / "nav.csv")
    benchmark = _read_nav(out_dir / "benchmark.csv")
    if not nav:
        raise ValueError("回测净值文件缺失或为空")
    review = BenchmarkReview(
        backtest_run_id=backtest_run_id,
        strategy_metrics=_metrics(nav),
    )
    review.etf_rows = _etf_rows(repository, nav, codes)
    review.rolling_rows = _rolling_rows(nav, benchmark, start_years)
    return review


def _normalize_etf_nav(frame: pd.DataFrame) -> list[tuple[date, float]]:
    if frame.empty:
        raise ValueError("ETF 净值为空")
    columns = set(frame.columns)
    value_column = "累计净值" if "累计净值" in columns else "单位净值"
    if "净值日期" not in columns or value_column not in columns:
        raise ValueError(f"ETF 净值缺少列：{sorted(columns)}")
    series: list[tuple[date, float]] = []
    for row in frame.to_dict("records"):
        parsed = pd.to_datetime(row["净值日期"], errors="coerce")
        if pd.isna(parsed):
            continue
        day = parsed.date()
        value = pd.to_numeric(row[value_column], errors="coerce")
        if pd.isna(value) or float(value) <= 0:
            continue
        series.append((day, float(value)))
    if not series:
        raise ValueError("ETF 净值没有有效记录")
    series.sort(key=lambda item: item[0])
    return series


def _read_nav(path: Path) -> dict[date, float]:
    if not path.is_file():
        return {}
    frame = pd.read_csv(path, encoding="utf-8-sig")
    if frame.empty:
        return {}
    return {
        date.fromisoformat(str(row["date"])[:10]): float(row["nav"])
        for row in frame.to_dict("records")
    }


def _metrics(nav: dict[date, float]) -> dict[str, Any]:
    series = sorted(nav)
    return {
        "start": series[0].isoformat() if series else "",
        "end": series[-1].isoformat() if series else "",
        "total_return": total_return(nav),
        "annualized_return": annualized_return(nav),
        "max_drawdown": max_drawdown(nav),
    }


def _etf_rows(
    repository: SqliteRepository,
    nav: dict[date, float],
    codes: list[str] | None,
) -> list[dict[str, Any]]:
    labels = dict(ETF_BENCHMARKS)
    wanted = codes or [code for code, _ in ETF_BENCHMARKS]
    rows: list[dict[str, Any]] = []
    for code in wanted:
        frame = repository.load_benchmark_nav(code)
        if frame.empty:
            continue
        etf_nav = {
            date.fromisoformat(str(row["trade_date"])[:10]): float(row["nav"])
            for row in frame.to_dict("records")
        }
        common = sorted(set(nav) & set(etf_nav))
        if len(common) < 20:
            continue
        strategy_slice = {day: nav[day] for day in common}
        etf_slice = {day: etf_nav[day] for day in common}
        comparison = benchmark_comparison(strategy_slice, etf_slice)
        strategy_annual = annualized_return(strategy_slice)
        etf_annual = annualized_return(etf_slice)
        rows.append(
            {
                "code": code,
                "name": labels.get(code, code),
                "start": common[0].isoformat(),
                "end": common[-1].isoformat(),
                "strategy_annualized": strategy_annual,
                "etf_annualized": etf_annual,
                "excess_annualized": comparison.get("excess_annualized"),
                "tracking_error": comparison.get("tracking_error"),
                "information_ratio": comparison.get("information_ratio"),
                "strategy_max_drawdown": max_drawdown(strategy_slice),
                "etf_max_drawdown": max_drawdown(etf_slice),
            }
        )
    rows.sort(
        key=lambda item: (
            item["excess_annualized"] is None,
            -(item["excess_annualized"] or 0),
        )
    )
    return rows


def _rolling_rows(
    nav: dict[date, float],
    benchmark: dict[date, float],
    start_years: tuple[int, ...],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    end = max(nav) if nav else None
    for year in start_years:
        start = date(year, 1, 1)
        days = sorted(day for day in nav if start <= day <= (end or start))
        if len(days) < 20:
            continue
        slice_nav = {day: nav[day] for day in days}
        benchmark_slice = {
            day: benchmark[day] for day in days if day in benchmark
        }
        comparison = (
            benchmark_comparison(slice_nav, benchmark_slice)
            if len(benchmark_slice) >= 2
            else {}
        )
        rows.append(
            {
                "start_year": year,
                "start": days[0].isoformat(),
                "end": days[-1].isoformat(),
                "total_return": total_return(slice_nav),
                "annualized_return": annualized_return(slice_nav),
                "max_drawdown": max_drawdown(slice_nav),
                "benchmark_annualized": annualized_return(benchmark_slice)
                if benchmark_slice
                else None,
                "excess_annualized": comparison.get("excess_annualized"),
                "information_ratio": comparison.get("information_ratio"),
            }
        )
    return rows


__all__ = [
    "CAVEATS",
    "ETF_BENCHMARKS",
    "BenchmarkReview",
    "build_benchmark_review",
    "sync_etf_benchmarks",
]
