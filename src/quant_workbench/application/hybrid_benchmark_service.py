"""混合基准（M5-5D 后续）。

股票袖套用沪深300或股票池等权，基金袖套优先用基金对应指数；
没有指数映射的基金用自身净值作为代理，并显式标注。
参考组合是“当前目标权重固定、每日再平衡”的示意组合，不含费用与滑点，
不是正式策略回测。
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

from .. import __version__
from ..data.repositories.sqlite_repo import SqliteRepository
from .fund_etf_service import resolve_benchmark
from .run_service import RunOutcome, latest_snapshot_id

CAVEATS = [
    "参考组合是当前目标权重固定、每日再平衡的示意组合，不含费用、税费与滑点，不是正式策略回测。",
    "基金袖套基准优先使用基金对应指数；没有指数映射时用基金自身净值作代理，只衡量配置，不衡量选基能力。",
    "非 A 股交易日按最近收盘向后填充，海外指数与净值存在时区、交易日和汇率差异。",
    "基准比较只用于研究复盘，不构成收益承诺或交易建议。",
]


def build_hybrid_benchmark(
    repository: SqliteRepository,
    payload: Mapping[str, Any],
    *,
    start: date | None = None,
    end: date | None = None,
    stock_benchmark: str = "sh.000300",
) -> dict[str, Any]:
    as_of = date.fromisoformat(str(payload["as_of"])[:10])
    end = end or as_of
    start = start or end - timedelta(days=365)
    if end <= start:
        raise ValueError("结束日期必须晚于开始日期")

    stock_weights = {
        str(code): float(weight)
        for code, weight in (payload.get("stock_weights") or {}).items()
        if float(weight) > 0
    }
    a_fund_weights = {
        str(code): float(weight)
        for code, weight in (payload.get("a_fund_weights") or {}).items()
        if float(weight) > 0
    }
    overseas_fund_weights = {
        str(code): float(weight)
        for code, weight in (payload.get("overseas_fund_weights") or {}).items()
        if float(weight) > 0
    }
    if not a_fund_weights and not overseas_fund_weights:
        # 兼容旧版混合组合：把 fund_weights 视为 A 股基金袖套。
        a_fund_weights = {
            str(code): float(weight)
            for code, weight in (payload.get("fund_weights") or {}).items()
            if float(weight) > 0
        }
    all_fund_weights = {**a_fund_weights, **overseas_fund_weights}
    cash_weight = float(payload.get("cash_weight") or 0.0)
    if not stock_weights and not all_fund_weights:
        raise ValueError("混合组合没有可比较的持仓")

    warnings: list[str] = []
    calendar = _calendar(repository, start, end)
    if calendar.empty:
        raise ValueError("区间内没有 A 股交易日，请检查行情数据")

    stock_returns = _price_returns(repository, stock_weights, calendar, warnings)
    fund_returns = _fund_returns(repository, all_fund_weights, calendar, warnings)
    stock_bench_returns, stock_label = _stock_benchmark(
        repository, stock_benchmark, stock_returns, stock_weights, calendar, warnings
    )
    a_sleeve_label = (
        "A股基金"
        if (payload.get("sleeves") or {}).get("a_fund_target")
        else "板块替代"
    )
    a_bench_returns, a_benchmarks = _fund_benchmarks(
        repository, a_fund_weights, fund_returns, calendar, warnings, sleeve=a_sleeve_label
    )
    overseas_bench_returns, overseas_benchmarks = _fund_benchmarks(
        repository,
        overseas_fund_weights,
        fund_returns,
        calendar,
        warnings,
        sleeve="海外基金",
    )
    fund_meta = _fund_meta(repository)
    return assemble_hybrid_benchmark(
        payload,
        calendar=calendar,
        stock_returns=stock_returns,
        a_fund_returns={
            code: series for code, series in fund_returns.items() if code in a_fund_weights
        },
        overseas_fund_returns={
            code: series for code, series in fund_returns.items() if code in overseas_fund_weights
        },
        stock_bench_returns=stock_bench_returns,
        stock_benchmark_label=stock_label,
        a_bench_returns=a_bench_returns,
        overseas_bench_returns=overseas_bench_returns,
        fund_benchmarks=a_benchmarks + overseas_benchmarks,
        fund_meta=fund_meta,
        warnings=warnings,
    )


def assemble_hybrid_benchmark(
    payload: Mapping[str, Any],
    *,
    calendar: pd.DatetimeIndex,
    stock_returns: Mapping[str, pd.Series],
    a_fund_returns: Mapping[str, pd.Series],
    overseas_fund_returns: Mapping[str, pd.Series],
    stock_bench_returns: pd.Series,
    stock_benchmark_label: str,
    a_bench_returns: Mapping[str, pd.Series],
    overseas_bench_returns: Mapping[str, pd.Series],
    fund_benchmarks: list[dict[str, Any]],
    fund_meta: Mapping[str, str],
    warnings: list[str],
) -> dict[str, Any]:
    stock_weights = {
        str(code): float(weight)
        for code, weight in (payload.get("stock_weights") or {}).items()
        if float(weight) > 0
    }
    a_weights = {
        str(code): float(weight)
        for code, weight in (payload.get("a_fund_weights") or {}).items()
        if float(weight) > 0
    }
    overseas_weights = {
        str(code): float(weight)
        for code, weight in (payload.get("overseas_fund_weights") or {}).items()
        if float(weight) > 0
    }
    if not a_weights and not overseas_weights:
        a_weights = {
            str(code): float(weight)
            for code, weight in (payload.get("fund_weights") or {}).items()
            if float(weight) > 0
        }
    cash_weight = float(payload.get("cash_weight") or 0.0)
    zeros = pd.Series(0.0, index=calendar)

    stock_reference = _weighted_returns(stock_weights, stock_returns, zeros, warnings, "股票")
    a_reference = _weighted_returns(a_weights, a_fund_returns, zeros, warnings, "A股基金")
    overseas_reference = _weighted_returns(
        overseas_weights, overseas_fund_returns, zeros, warnings, "海外基金"
    )

    a_benchmark_daily = _weighted_returns(
        a_weights, a_bench_returns, zeros, warnings, "A股基金基准"
    )
    overseas_benchmark_daily = _weighted_returns(
        overseas_weights, overseas_bench_returns, zeros, warnings, "海外基金基准"
    )

    stock_weight = sum(stock_weights.values())
    benchmark_daily = (
        stock_bench_returns * stock_weight
        + a_benchmark_daily
        + overseas_benchmark_daily
    )
    reference_daily = stock_reference + a_reference + overseas_reference

    reference_nav = (1.0 + reference_daily).cumprod()
    benchmark_nav = (1.0 + benchmark_daily).cumprod()
    stock_nav = (1.0 + stock_bench_returns).cumprod()
    a_nav = (
        (1.0 + a_benchmark_daily / sum(a_weights.values())).cumprod()
        if sum(a_weights.values()) > 1e-9
        else pd.Series(1.0, index=calendar)
    )
    overseas_nav = (
        (1.0 + overseas_benchmark_daily / sum(overseas_weights.values())).cumprod()
        if sum(overseas_weights.values()) > 1e-9
        else pd.Series(1.0, index=calendar)
    )

    reference_metrics = _metrics(reference_daily)
    benchmark_metrics = _metrics(benchmark_daily)
    excess_annualized = _difference(
        reference_metrics["annualized_return"], benchmark_metrics["annualized_return"]
    )
    tracking_error = float((reference_daily - benchmark_daily).std() * math.sqrt(252))
    information_ratio = (
        excess_annualized / tracking_error
        if excess_annualized is not None and tracking_error > 1e-9
        else None
    )
    daily_rows = [
        {
            "date": stamp.date().isoformat(),
            "reference_nav": float(reference_nav.loc[stamp]),
            "benchmark_nav": float(benchmark_nav.loc[stamp]),
            "stock_benchmark_nav": float(stock_nav.loc[stamp]),
            "a_fund_benchmark_nav": float(a_nav.loc[stamp]),
            "overseas_fund_benchmark_nav": float(overseas_nav.loc[stamp]),
        }
        for stamp in calendar
    ]
    fund_rows = []
    for code, weight in {**a_weights, **overseas_weights}.items():
        item = next((row for row in fund_benchmarks if row["fund_code"] == code), None)
        fund_rows.append(
            {
                "fund_code": code,
                "name": fund_meta.get(code, code),
                "weight": weight,
                "sleeve": "" if item is None else item.get("sleeve", ""),
                "benchmark_code": "" if item is None else item.get("benchmark_code", ""),
                "source": "" if item is None else item.get("source", ""),
            }
        )

    return {
        "hybrid_run_id": payload.get("run_id", ""),
        "as_of": str(payload.get("as_of", "")),
        "start": calendar[0].date().isoformat(),
        "end": calendar[-1].date().isoformat(),
        "stock_benchmark": stock_benchmark_label,
        "weights": {
            "stock": stock_weight,
            "a_fund": sum(a_weights.values()),
            "overseas_fund": sum(overseas_weights.values()),
            "cash": cash_weight,
        },
        "reference": reference_metrics,
        "benchmark": benchmark_metrics,
        "excess_annualized": excess_annualized,
        "tracking_error": tracking_error,
        "information_ratio": information_ratio,
        "fund_benchmarks": fund_rows,
        "daily": daily_rows,
        "warnings": warnings,
        "caveats": list(CAVEATS),
    }


def _weighted_returns(
    weights: Mapping[str, float],
    returns: Mapping[str, pd.Series],
    zeros: pd.Series,
    warnings: list[str],
    label: str,
) -> pd.Series:
    total = zeros.copy()
    for code, weight in weights.items():
        series = returns.get(code)
        if series is None:
            warnings.append(f"{label} {code} 缺少区间数据，按 0 收益处理")
            continue
        total = total.add(series * weight, fill_value=0.0)
    return total


def run_hybrid_benchmark_and_archive(
    repository: SqliteRepository,
    *,
    hybrid_run_id: str | None = None,
    start: date | None = None,
    end: date | None = None,
    stock_benchmark: str = "sh.000300",
    out_root: str | Path = "output/hybrid_benchmark",
    snapshot_dir: str | Path = "data/snapshots",
) -> RunOutcome:
    record, payload = _load_hybrid(repository, hybrid_run_id)
    as_of = date.fromisoformat(str(payload["as_of"])[:10])
    end = end or as_of
    start = start or end - timedelta(days=365)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(f"hbench{record['run_id']}{start}{end}".encode()).hexdigest()[:8]
    run_id = f"hbench_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(f"混合基准 {run_id}\n区间 {start} ~ {end}\n", encoding="utf-8")

    try:
        result = build_hybrid_benchmark(
            repository,
            {**payload, "run_id": record["run_id"]},
            start=start,
            end=end,
            stock_benchmark=stock_benchmark,
        )
        (out_dir / "hybrid_benchmark.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        _write_daily(out_dir / "benchmark_daily.csv", result["daily"])
        (out_dir / "report.md").write_text(
            render_hybrid_benchmark_report(run_id, result), encoding="utf-8"
        )
        summary = {
            "hybrid_run_id": record["run_id"],
            "reference_annualized": result["reference"]["annualized_return"],
            "benchmark_annualized": result["benchmark"]["annualized_return"],
            "excess_annualized": result["excess_annualized"],
            "tracking_error": result["tracking_error"],
        }
        repository.save_research_run(
            run_id=run_id,
            run_type="hybrid_benchmark",
            status="completed",
            strategy_id=record.get("strategy_id") or "hybrid_benchmark",
            strategy_version=record.get("strategy_version") or "",
            start_date=start.isoformat(),
            end_date=end.isoformat(),
            config_json=json.dumps(
                {
                    "hybrid_run_id": record["run_id"],
                    "stock_benchmark": stock_benchmark,
                },
                ensure_ascii=False,
            ),
            summary_json=json.dumps(summary, ensure_ascii=False),
            output_dir=str(out_dir),
            data_snapshot_id=latest_snapshot_id(snapshot_dir),
            code_version=__version__,
            log_path=str(log_path),
            started_at=datetime.now(UTC).isoformat(timespec="seconds"),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        _append(log_path, "[OK] 混合基准已生成")
        return RunOutcome(
            run_id=run_id,
            run_type="hybrid_benchmark",
            status="completed",
            out_dir=out_dir,
            summary=summary,
        )
    except Exception as exc:  # noqa: BLE001 - 失败必须落库并保留日志
        message = str(exc) or exc.__class__.__name__
        _append(log_path, f"[FAIL] {message}")
        repository.save_research_run(
            run_id=run_id,
            run_type="hybrid_benchmark",
            status="failed",
            strategy_id=record.get("strategy_id") or "hybrid_benchmark",
            strategy_version=record.get("strategy_version") or "",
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
            run_type="hybrid_benchmark",
            status="failed",
            out_dir=out_dir,
            summary={},
            error=message,
        )


def render_hybrid_benchmark_report(run_id: str, result: Mapping[str, Any]) -> str:
    reference = result["reference"]
    benchmark = result["benchmark"]
    lines = [
        f"# 混合基准对比 {run_id}",
        "",
        f"- 对应混合组合：{result.get('hybrid_run_id') or '—'}",
        f"- 区间：{result['start']} ~ {result['end']}",
        f"- 股票袖套基准：{result['stock_benchmark']}",
        (
            f"- 权重：股票 {result['weights']['stock']:.2%} / "
            f"A股基金 {result['weights']['a_fund']:.2%} / "
            f"海外基金 {result['weights']['overseas_fund']:.2%} / "
            f"现金 {result['weights']['cash']:.2%}"
        ),
        "",
        "## 收益与风险",
        "",
        "| 指标 | 参考组合 | 混合基准 |",
        "|---|---:|---:|",
        f"| 累计收益 | {_pct(reference.get('cumulative_return'))} | {_pct(benchmark.get('cumulative_return'))} |",
        f"| 年化收益 | {_pct(reference.get('annualized_return'))} | {_pct(benchmark.get('annualized_return'))} |",
        f"| 年化波动 | {_pct(reference.get('volatility'))} | {_pct(benchmark.get('volatility'))} |",
        f"| 最大回撤 | {_pct(reference.get('max_drawdown'))} | {_pct(benchmark.get('max_drawdown'))} |",
        "",
        f"- 超额年化：{_pct(result.get('excess_annualized'))}",
        f"- 跟踪误差：{_pct(result.get('tracking_error'))}",
        f"- 信息比率：{_num(result.get('information_ratio'))}",
        "",
        "## 基金袖套基准",
        "",
        "| 类型 | 代码 | 名称 | 权重 | 基准 | 来源 |",
        "|---|---|---|---:|---|---|",
    ]
    for row in result.get("fund_benchmarks", []):
        lines.append(
            f"| {row.get('sleeve') or '—'} | {row['fund_code']} | {row['name']} | "
            f"{_pct(row['weight'])} | {row['benchmark_code'] or '—'} | "
            f"{row['source'] or '净值代理'} |"
        )
    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in result.get("caveats", []))
    if result.get("warnings"):
        lines.extend(["", "## 运行提示", ""])
        lines.extend(f"- {item}" for item in result["warnings"])
    return "\n".join(lines) + "\n"


def _load_hybrid(
    repository: SqliteRepository, hybrid_run_id: str | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    if hybrid_run_id:
        record = repository.load_research_run(hybrid_run_id)
    else:
        runs = repository.load_research_runs(
            limit=1, run_type="hybrid_portfolio", status="completed"
        )
        record = (
            None if runs.empty else repository.load_research_run(runs.iloc[0]["run_id"])
        )
    if record is None:
        raise ValueError("没有可用的混合组合运行，请先生成混合组合")
    if record["status"] != "completed":
        raise ValueError("混合组合运行未完成")
    path = Path(record["output_dir"]) / "hybrid_portfolio.json"
    if not path.is_file():
        raise ValueError(f"混合组合结果文件缺失：{path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    return record, payload


def _calendar(
    repository: SqliteRepository, start: date, end: date
) -> pd.DatetimeIndex:
    frame = repository.load_trade_dates()
    if frame.empty:
        return pd.DatetimeIndex([])
    dates = pd.to_datetime(frame["trade_date"], errors="coerce")
    dates = dates[(dates.dt.date >= start) & (dates.dt.date <= end)].dropna()
    return pd.DatetimeIndex(dates.sort_values().unique())


def _price_returns(
    repository: SqliteRepository,
    weights: Mapping[str, float],
    calendar: pd.DatetimeIndex,
    warnings: list[str],
) -> dict[str, pd.Series]:
    if not weights:
        return {}
    frame = repository.load_prices_for(
        list(weights), calendar[0].date(), calendar[-1].date()
    )
    if frame.empty:
        return {}
    frame = frame.copy()
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    result: dict[str, pd.Series] = {}
    for code in weights:
        part = frame[frame["instrument_id"] == code]
        if part.empty:
            warnings.append(f"股票 {code} 在区间内没有行情")
            continue
        series = pd.Series(
            pd.to_numeric(part["close"], errors="coerce").to_numpy(),
            index=part["trade_date"],
        ).sort_index()
        series = series[~series.index.duplicated(keep="last")]
        series = series.reindex(calendar).ffill()
        result[code] = series.pct_change().fillna(0.0)
    return result


def _fund_returns(
    repository: SqliteRepository,
    weights: Mapping[str, float],
    calendar: pd.DatetimeIndex,
    warnings: list[str],
) -> dict[str, pd.Series]:
    result: dict[str, pd.Series] = {}
    for code in weights:
        frame = repository.load_fund_nav(
            code, start=calendar[0].date(), end=calendar[-1].date()
        )
        if frame.empty:
            warnings.append(f"基金 {code} 在区间内没有净值")
            continue
        series, _ = _nav_series(frame)
        if series.empty:
            continue
        aligned = series.reindex(calendar).ffill()
        result[code] = aligned.pct_change().fillna(0.0)
    return result


def _stock_benchmark(
    repository: SqliteRepository,
    code: str,
    stock_returns: Mapping[str, pd.Series],
    weights: Mapping[str, float],
    calendar: pd.DatetimeIndex,
    warnings: list[str],
) -> tuple[pd.Series, str]:
    if code in {"pool_equal", "equal", ""}:
        return _pool_equal(stock_returns, calendar), "股票池等权"
    frame = repository.load_benchmark_daily(
        code, start=calendar[0].date(), end=calendar[-1].date()
    )
    if frame.empty:
        warnings.append(f"缺少股票基准 {code}，回退股票池等权")
        return _pool_equal(stock_returns, calendar), "股票池等权（回退）"
    series = _close_series(frame).reindex(calendar).ffill()
    return series.pct_change().fillna(0.0), code


def _pool_equal(
    stock_returns: Mapping[str, pd.Series], calendar: pd.DatetimeIndex
) -> pd.Series:
    if not stock_returns:
        return pd.Series(0.0, index=calendar)
    frame = pd.DataFrame(stock_returns).reindex(calendar).fillna(0.0)
    return frame.mean(axis=1)


def _fund_benchmarks(
    repository: SqliteRepository,
    fund_weights: Mapping[str, float],
    fund_returns: Mapping[str, pd.Series],
    calendar: pd.DatetimeIndex,
    warnings: list[str],
    *,
    sleeve: str = "",
) -> tuple[dict[str, pd.Series], list[dict[str, Any]]]:
    result: dict[str, pd.Series] = {}
    rows: list[dict[str, Any]] = []
    funds = repository.load_funds()
    names = {
        str(row["fund_code"]): str(row["name"])
        for row in funds.to_dict("records")
    }
    for code in fund_weights:
        name = names.get(code, code)
        benchmark = resolve_benchmark(name)
        series = None
        benchmark_code = ""
        source = ""
        if benchmark is not None:
            frame = repository.load_benchmark_daily(
                benchmark["code"], start=calendar[0].date(), end=calendar[-1].date()
            )
            if not frame.empty:
                close = _close_series(frame).reindex(calendar).ffill()
                series = close.pct_change().fillna(0.0)
                benchmark_code = benchmark["code"]
                source = "指数"
            else:
                warnings.append(
                    f"基金 {code} 的基准 {benchmark['code']} 缺少行情，改用净值代理"
                )
        if series is None:
            series = fund_returns.get(code)
            source = "净值代理" if series is not None else ""
        if series is None:
            warnings.append(f"基金 {code} 既无基准也无净值，基准按现金处理")
            continue
        result[code] = series
        rows.append(
            {
                "fund_code": code,
                "weight": float(fund_weights[code]),
                "sleeve": sleeve,
                "benchmark_code": benchmark_code,
                "source": source,
            }
        )
    return result, rows


def _fund_meta(repository: SqliteRepository) -> dict[str, str]:
    funds = repository.load_funds()
    return {
        str(row["fund_code"]): str(row["name"]) for row in funds.to_dict("records")
    }


def _nav_series(frame: pd.DataFrame) -> tuple[pd.Series, str]:
    data = frame.copy()
    data["nav_date"] = pd.to_datetime(data["nav_date"], errors="coerce")
    unit = pd.to_numeric(data["unit_nav"], errors="coerce")
    accum = (
        pd.to_numeric(data["accum_nav"], errors="coerce")
        if "accum_nav" in data.columns
        else pd.Series(float("nan"), index=data.index)
    )
    if accum.notna().any():
        values = accum.fillna(unit)
        basis = "累计净值"
    else:
        values = unit
        basis = "单位净值"
    series = pd.Series(values.to_numpy(), index=data["nav_date"]).dropna().sort_index()
    series = series[series > 0]
    return series[~series.index.duplicated(keep="last")], basis


def _close_series(frame: pd.DataFrame) -> pd.Series:
    data = frame.copy()
    data["trade_date"] = pd.to_datetime(data["trade_date"], errors="coerce")
    data["close"] = pd.to_numeric(data["close"], errors="coerce")
    data = data.dropna(subset=["trade_date", "close"])
    series = pd.Series(data["close"].to_numpy(), index=data["trade_date"]).sort_index()
    return series[~series.index.duplicated(keep="last")]


def _metrics(daily: pd.Series) -> dict[str, Any]:
    clean = daily.dropna()
    if clean.empty:
        return {
            "cumulative_return": None,
            "annualized_return": None,
            "volatility": None,
            "max_drawdown": None,
        }
    nav = (1.0 + clean).cumprod()
    cumulative = float(nav.iloc[-1] - 1.0)
    annualized = (
        float((1.0 + cumulative) ** (252.0 / len(clean)) - 1.0)
        if len(clean) > 0 and cumulative > -1.0
        else None
    )
    volatility = float(clean.std() * math.sqrt(252))
    drawdown = float(abs((nav / nav.cummax() - 1.0).min()))
    return {
        "cumulative_return": cumulative,
        "annualized_return": annualized,
        "volatility": volatility,
        "max_drawdown": drawdown,
    }


def _difference(left: float | None, right: float | None) -> float | None:
    if left is None or right is None:
        return None
    return float(left - right)


def _write_daily(path: Path, rows: list[dict[str, Any]]) -> None:
    header = [
        "date",
        "reference_nav",
        "benchmark_nav",
        "stock_benchmark_nav",
        "a_fund_benchmark_nav",
        "overseas_fund_benchmark_nav",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        for row in rows:
            writer.writerow([row[key] for key in header])


def _append(path: Path, message: str) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(message + "\n")


def _pct(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value):.2%}"


def _num(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value):.2f}"


__all__ = [
    "CAVEATS",
    "assemble_hybrid_benchmark",
    "build_hybrid_benchmark",
    "render_hybrid_benchmark_report",
    "run_hybrid_benchmark_and_archive",
]
