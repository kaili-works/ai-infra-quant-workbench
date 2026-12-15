"""场内跨境 ETF 质量（M5-5B 第二步）。

行情用 Sina 场内日线，净值用 `fund_nav`，基准用 Sina 美股/港股指数。
折溢价按“收盘价 / 最近已披露单位净值 - 1”计算，净值滞后必须显式标注；
跟踪误差用月度收益差年化，至少 6 个月观测，不冒充日频精确跟踪。
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from .. import __version__
from ..data.adapters.base import AdapterError
from ..data.repositories.sqlite_repo import SqliteRepository
from ..data.schemas.funds import FundInfo, normalize_fund_price
from .fund_nav_service import _target_funds, is_exchange_fund
from .run_service import RunOutcome, latest_snapshot_id

BENCHMARK_RULES: tuple[tuple[tuple[str, ...], str, str, str], ...] = (
    (("纳斯达克生物科技", "纳指生物科技"), "us.NBI", ".NBI", "美股"),
    (("纳斯达克", "纳指"), "us.NDX", ".NDX", "美股"),
    (("标普500", "S&P 500"), "us.INX", ".INX", "美股"),
    (("道琼斯", "道指"), "us.DJI", ".DJI", "美股"),
    (("恒生科技",), "hk.HSTECH", "HSTECH", "港股"),
    (("恒生",), "hk.HSI", "HSI", "港股"),
)

CAVEATS = [
    "折溢价 = 场内收盘价 / 最近已披露单位净值 - 1；QDII 净值通常滞后 1—2 个交易日，折溢价不是实时套利空间。",
    "跟踪误差用月度收益差的标准差 × √12，至少 6 个月；海外基准与净值存在时区、交易日和汇率口径差异。",
    "成交额与成交量来自 Sina 日线，未区分做市、申赎和停牌，只作流动性观察。",
    "没有匹配到基准的 ETF 只展示折溢价与流动性，不用其他指数替代。",
    "本页只做研究与复盘，不构成交易建议，也不生成订单。",
]


def resolve_benchmark(name: str) -> dict[str, str] | None:
    label = str(name or "").upper()
    for keywords, code, sina_symbol, market in BENCHMARK_RULES:
        if any(keyword.upper() in label for keyword in keywords):
            return {"code": code, "sina_symbol": sina_symbol, "market": market}
    return None


def sina_symbol(fund_code: str) -> str:
    code = str(fund_code).strip()
    prefix = "sh" if code[:2] in {"50", "51", "52", "56", "58"} else "sz"
    return f"{prefix}{code}"


def sync_etf_prices(
    repository: SqliteRepository,
    adapter: Any,
    *,
    fund_codes: list[str] | None = None,
    start: date | None = None,
    end: date | None = None,
    progress: Any = None,
) -> dict[str, Any]:
    start = start or date(2021, 1, 1)
    end = end or date.today()
    if end < start:
        raise ValueError("结束日期早于开始日期")
    funds = _exchange_funds(repository, fund_codes)
    failures: list[str] = []
    rows = 0
    latest: date | None = None
    for index, fund in enumerate(funds, start=1):
        try:
            frame = adapter.fetch_etf_daily(sina_symbol(fund.fund_code))
        except AdapterError as exc:
            failures.append(f"{fund.fund_code}: {exc}")
            continue
        records = [
            item
            for item in normalize_fund_price(frame, fund.fund_code)
            if start <= item.trade_date <= end
        ]
        if records:
            rows += repository.upsert_fund_prices(records)
            last = records[-1].trade_date
            latest = last if latest is None or last > latest else latest
        if progress is not None:
            progress(index, len(funds), fund.fund_code, len(records))
    return {
        "funds": len(funds),
        "rows": rows,
        "failures": failures,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "latest_price_date": None if latest is None else latest.isoformat(),
    }


def sync_etf_benchmarks(
    repository: SqliteRepository,
    adapter: Any,
    *,
    fund_codes: list[str] | None = None,
    start: date | None = None,
    end: date | None = None,
) -> dict[str, Any]:
    start = start or date(2021, 1, 1)
    end = end or date.today()
    funds = _exchange_funds(repository, fund_codes)
    wanted: dict[str, dict[str, str]] = {}
    for fund in funds:
        benchmark = resolve_benchmark(fund.name)
        if benchmark is not None:
            wanted.setdefault(benchmark["code"], benchmark)
    failures: list[str] = []
    rows = 0
    for code, benchmark in wanted.items():
        try:
            frame = (
                adapter.fetch_index_us_daily(benchmark["sina_symbol"])
                if benchmark["market"] == "美股"
                else adapter.fetch_index_hk_daily(benchmark["sina_symbol"])
            )
        except AdapterError as exc:
            failures.append(f"{code}: {exc}")
            continue
        bars = _index_bars(frame, start, end)
        rows += repository.upsert_benchmark_daily(code, bars, "akshare.index_sina")
    return {"benchmarks": len(wanted), "rows": rows, "failures": failures}


def build_etf_quality(
    repository: SqliteRepository,
    *,
    fund_codes: list[str] | None = None,
    days: int = 60,
    as_of: date | None = None,
) -> list[dict[str, Any]]:
    as_of = as_of or date.today()
    funds = _exchange_funds(repository, fund_codes)
    rows: list[dict[str, Any]] = []
    for fund in funds:
        row = _quality_row(repository, fund, days=days, as_of=as_of)
        if row is not None:
            rows.append(row)
    rows.sort(key=lambda item: (item["premium"] is None, -abs(item["premium"] or 0.0)))
    return rows


def run_etf_quality_and_archive(
    repository: SqliteRepository,
    adapter: Any,
    *,
    fund_codes: list[str] | None = None,
    days: int = 60,
    as_of: date | None = None,
    sync: bool = True,
    out_root: str | Path = "output/etf_quality",
    snapshot_dir: str | Path = "data/snapshots",
) -> RunOutcome:
    as_of = as_of or date.today()
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(
        f"etf{as_of}{days}{','.join(fund_codes or [])}".encode()
    ).hexdigest()[:8]
    run_id = f"etfq_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(f"ETF 质量 {run_id}\n数据时点 {as_of}\n", encoding="utf-8")

    try:
        sync_stats: dict[str, Any] = {}
        if sync:
            price_stats = sync_etf_prices(
                repository,
                adapter,
                fund_codes=fund_codes,
                start=as_of - timedelta(days=365 * 3),
                end=as_of,
            )
            benchmark_stats = sync_etf_benchmarks(
                repository,
                adapter,
                fund_codes=fund_codes,
                start=as_of - timedelta(days=365 * 3),
                end=as_of,
            )
            sync_stats = {"price": price_stats, "benchmark": benchmark_stats}
            _append(
                log_path,
                f"行情 {price_stats['rows']} 行，基准 {benchmark_stats['rows']} 行，"
                f"失败 {len(price_stats['failures']) + len(benchmark_stats['failures'])} 个",
            )
        rows = build_etf_quality(
            repository, fund_codes=fund_codes, days=days, as_of=as_of
        )
        if not rows:
            raise ValueError("没有可用的 ETF 行情与净值，请先运行 fund-nav-sync 并检查场内基金")
        payload = {
            "as_of": as_of.isoformat(),
            "days": days,
            "funds": len(rows),
            "sync": sync_stats,
            "rows": rows,
            "caveats": list(CAVEATS),
        }
        (out_dir / "etf_quality.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        _write_rows(out_dir / "etf_quality.csv", rows)
        (out_dir / "report.md").write_text(
            render_etf_quality_report(run_id, payload), encoding="utf-8"
        )
        summary = {
            "funds": len(rows),
            "with_benchmark": sum(1 for row in rows if row.get("benchmark_code")),
            "with_tracking_error": sum(
                1 for row in rows if row.get("tracking_error") is not None
            ),
            "average_premium": _average(row.get("premium") for row in rows),
        }
        repository.save_research_run(
            run_id=run_id,
            run_type="etf_quality",
            status="completed",
            strategy_id="etf_quality",
            strategy_version="",
            start_date=as_of.isoformat(),
            end_date=as_of.isoformat(),
            config_json=json.dumps({"days": days, "codes": fund_codes or []}),
            summary_json=json.dumps(summary, ensure_ascii=False),
            output_dir=str(out_dir),
            data_snapshot_id=latest_snapshot_id(snapshot_dir),
            code_version=__version__,
            log_path=str(log_path),
            started_at=datetime.now(UTC).isoformat(timespec="seconds"),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        _append(log_path, f"[OK] ETF {len(rows)} 只，平均折溢价 {summary['average_premium']}")
        return RunOutcome(
            run_id=run_id,
            run_type="etf_quality",
            status="completed",
            out_dir=out_dir,
            summary=summary,
        )
    except Exception as exc:  # noqa: BLE001 - 失败必须落库并保留日志
        message = str(exc) or exc.__class__.__name__
        _append(log_path, f"[FAIL] {message}")
        repository.save_research_run(
            run_id=run_id,
            run_type="etf_quality",
            status="failed",
            strategy_id="etf_quality",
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
            run_type="etf_quality",
            status="failed",
            out_dir=out_dir,
            summary={},
            error=message,
        )


def render_etf_quality_report(run_id: str, payload: dict[str, Any]) -> str:
    lines = [
        f"# 场内 ETF 质量 {run_id}",
        "",
        f"- 数据时点：{payload['as_of']}",
        f"- 基金：{payload['funds']} 只",
        "",
        "## 折溢价与流动性",
        "",
        "| 代码 | 名称 | 价格日 | 收盘 | 净值日 | 单位净值 | 折溢价 | 溢价p90 | 20日均成交额 | 跟踪误差 |",
        "|---|---|---|---:|---|---:|---:|---:|---:|---:|",
    ]
    for row in payload["rows"]:
        lines.append(
            "| {code} | {name} | {price_date} | {close} | {nav_date} | {nav} | "
            "{premium} | {premium_p90} | {amount} | {te} |".format(
                code=row.get("fund_code", ""),
                name=row.get("name", ""),
                price_date=row.get("price_date") or "—",
                close=_fmt(row.get("close")),
                nav_date=row.get("nav_date") or "—",
                nav=_fmt(row.get("unit_nav"), digits=4),
                premium=_pct(row.get("premium")),
                premium_p90=_pct(row.get("premium_p90")),
                amount=_fmt(row.get("amount_avg_20d"), digits=0),
                te=_pct(row.get("tracking_error")),
            )
        )
    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in payload["caveats"])
    return "\n".join(lines) + "\n"


def _exchange_funds(
    repository: SqliteRepository, fund_codes: list[str] | None
) -> list[FundInfo]:
    funds = _target_funds(repository, fund_codes)
    return [
        fund
        for fund in funds
        if is_exchange_fund(fund.fund_code, fund.name, fund.fund_type)
    ]


def _index_bars(
    frame: pd.DataFrame, start: date, end: date
) -> list[tuple[date, float]]:
    if frame is None or frame.empty or "close" not in frame.columns:
        return []
    data = frame.copy()
    data["date"] = pd.to_datetime(data["date"], errors="coerce")
    data["close"] = pd.to_numeric(data["close"], errors="coerce")
    data = data.dropna(subset=["date", "close"])
    data = data[data["close"] > 0]
    bars: list[tuple[date, float]] = []
    for row in data.itertuples(index=False):
        # itertuples 的字段 date 是 Timestamp，再取 .date() 得到 datetime.date
        day = row.date.date()
        if start <= day <= end:
            bars.append((day, float(row.close)))
    return bars


def _quality_row(
    repository: SqliteRepository, fund: FundInfo, *, days: int, as_of: date
) -> dict[str, Any] | None:
    prices = repository.load_fund_prices(fund.fund_code, end=as_of)
    navs = repository.load_fund_nav(fund.fund_code, end=as_of)
    if prices.empty and navs.empty:
        return None
    warnings: list[str] = []
    if prices.empty:
        return {
            "fund_code": fund.fund_code,
            "name": fund.name,
            "benchmark_code": "",
            "premium": None,
            "tracking_error": None,
            "warnings": ["没有场内行情，请先同步 ETF 日线"],
        }
    premium_frame = _premium_frame(prices, navs)
    if navs.empty:
        warnings.append("没有净值数据，无法计算折溢价；请先运行 fund-nav-sync")
    window = premium_frame.tail(max(1, days))
    premium_values = window["premium"].dropna()
    latest = premium_frame.iloc[-1] if not premium_frame.empty else None
    amount_avg = _mean(window["amount"].tail(20)) if "amount" in window else None
    volume_avg = _mean(window["volume"].tail(20)) if "volume" in window else None
    zero_volume = (
        int((window["volume"].fillna(0) <= 0).sum()) if "volume" in window else 0
    )
    nav_lag_days = None
    if latest is not None and pd.notna(latest.get("nav_date")):
        nav_lag_days = int(latest["lag_days"])
        if nav_lag_days > 5:
            warnings.append(f"净值滞后 {nav_lag_days} 天，折溢价只作方向参考")
    premium = None if latest is None else _float(latest.get("premium"))
    long_premium = premium_frame["premium"].dropna().tail(250)
    premium_p90 = (
        _float(long_premium.quantile(0.9)) if len(long_premium) >= 20 else None
    )
    nav_date = None
    if latest is not None and pd.notna(latest.get("nav_date")):
        nav_date = str(pd.Timestamp(latest["nav_date"]).date())

    benchmark = resolve_benchmark(fund.name)
    benchmark_code = ""
    tracking_error = None
    tracking_obs = 0
    if benchmark is None:
        warnings.append("未匹配到基准指数，不计算跟踪误差")
    else:
        benchmark_code = benchmark["code"]
        bench = repository.load_benchmark_daily(benchmark_code, end=as_of)
        if bench.empty:
            warnings.append(f"缺少基准行情 {benchmark_code}，请先同步基准")
        else:
            tracking_error, tracking_obs = _tracking_error(navs, bench)
            if tracking_error is None:
                warnings.append(f"跟踪误差样本不足（{tracking_obs} 个月）")

    price_date = None
    if latest is not None and pd.notna(latest.get("price_date")):
        price_date = str(pd.Timestamp(latest["price_date"]).date())
    return {
        "fund_code": fund.fund_code,
        "name": fund.name,
        "price_date": price_date,
        "close": None if latest is None else _float(latest.get("close")),
        "nav_date": nav_date,
        "unit_nav": None if latest is None else _float(latest.get("unit_nav")),
        "nav_lag_days": nav_lag_days,
        "premium": premium,
        "premium_p90": premium_p90,
        "premium_mean": _float(premium_values.mean()) if len(premium_values) else None,
        "premium_std": _float(premium_values.std()) if len(premium_values) > 1 else None,
        "premium_min": _float(premium_values.min()) if len(premium_values) else None,
        "premium_max": _float(premium_values.max()) if len(premium_values) else None,
        "amount_avg_20d": amount_avg,
        "volume_avg_20d": volume_avg,
        "zero_volume_days": zero_volume,
        "benchmark_code": benchmark_code,
        "tracking_error": tracking_error,
        "tracking_obs": tracking_obs,
        "warnings": warnings,
    }


def _premium_frame(prices: pd.DataFrame, navs: pd.DataFrame) -> pd.DataFrame:
    price_view = prices.copy()
    price_view["price_date"] = pd.to_datetime(price_view["trade_date"])
    price_view["close"] = pd.to_numeric(price_view["close"], errors="coerce")
    price_view = price_view.dropna(subset=["price_date", "close"]).sort_values("price_date")
    if navs.empty:
        for column in ("premium", "unit_nav", "nav_date", "lag_days"):
            price_view[column] = None
        return price_view
    nav_view = navs.copy()
    nav_view["nav_date"] = pd.to_datetime(nav_view["nav_date"])
    nav_view["unit_nav"] = pd.to_numeric(nav_view["unit_nav"], errors="coerce")
    nav_view = nav_view.dropna(subset=["nav_date", "unit_nav"]).sort_values("nav_date")
    merged = pd.merge_asof(
        price_view,
        nav_view[["nav_date", "unit_nav"]],
        left_on="price_date",
        right_on="nav_date",
        direction="backward",
    )
    merged["premium"] = merged["close"] / merged["unit_nav"] - 1.0
    merged["lag_days"] = (merged["price_date"] - merged["nav_date"]).dt.days
    return merged


def _tracking_error(
    navs: pd.DataFrame, bench: pd.DataFrame
) -> tuple[float | None, int]:
    nav_series = navs.copy()
    nav_series["nav_date"] = pd.to_datetime(nav_series["nav_date"])
    nav_series["unit_nav"] = pd.to_numeric(nav_series["unit_nav"], errors="coerce")
    nav_series = nav_series.dropna(subset=["nav_date", "unit_nav"]).set_index("nav_date")
    bench_series = bench.copy()
    bench_series["trade_date"] = pd.to_datetime(bench_series["trade_date"])
    bench_series["close"] = pd.to_numeric(bench_series["close"], errors="coerce")
    bench_series = bench_series.dropna(subset=["trade_date", "close"]).set_index("trade_date")
    if nav_series.empty or bench_series.empty:
        return None, 0
    nav_month = nav_series["unit_nav"].resample("ME").last().dropna()
    bench_month = bench_series["close"].resample("ME").last().dropna()
    nav_return = nav_month.pct_change().dropna()
    bench_return = bench_month.pct_change().dropna()
    if nav_return.empty or bench_return.empty:
        return None, 0
    joined = pd.concat(
        [nav_return.rename("fund"), bench_return.rename("bench")], axis=1, join="inner"
    ).dropna()
    if len(joined) < 6:
        return None, len(joined)
    diff = joined["fund"] - joined["bench"]
    return float(diff.std() * math.sqrt(12)), len(joined)


def _write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    header = [
        "fund_code",
        "name",
        "price_date",
        "close",
        "nav_date",
        "unit_nav",
        "nav_lag_days",
        "premium",
        "premium_mean",
        "premium_std",
        "premium_min",
        "premium_max",
        "amount_avg_20d",
        "volume_avg_20d",
        "zero_volume_days",
        "benchmark_code",
        "tracking_error",
        "tracking_obs",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        for row in rows:
            writer.writerow(["" if row.get(key) is None else row.get(key) for key in header])


def _append(path: Path, message: str) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(message + "\n")


def _float(value: Any) -> float | None:
    if value is None or pd.isna(value):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _mean(series: pd.Series) -> float | None:
    values = pd.to_numeric(series, errors="coerce").dropna()
    return None if values.empty else float(values.mean())


def _average(values: Any) -> float | None:
    cleaned = [float(item) for item in values if item is not None]
    return None if not cleaned else sum(cleaned) / len(cleaned)


def _pct(value: Any) -> str:
    number = _float(value)
    return "—" if number is None else f"{number:.2%}"


def _fmt(value: Any, digits: int = 2) -> str:
    number = _float(value)
    return "—" if number is None else f"{number:,.{digits}f}"


__all__ = [
    "BENCHMARK_RULES",
    "CAVEATS",
    "build_etf_quality",
    "render_etf_quality_report",
    "resolve_benchmark",
    "run_etf_quality_and_archive",
    "sina_symbol",
    "sync_etf_benchmarks",
    "sync_etf_prices",
]
