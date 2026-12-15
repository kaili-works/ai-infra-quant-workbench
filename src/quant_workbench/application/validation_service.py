"""样本外、参数敏感性与 walk-forward（M4-4B）。

固定训练/验证/测试区间；测试集只做最终评估。参数敏感性一次只改一个参数，
所有试验都记录，不只保留最优。walk-forward 只对 top_n 做窗口选择，
且每个窗口只使用该窗口之前的数据。
"""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from .. import __version__
from ..data.repositories.sqlite_repo import SqliteRepository
from ..domain.backtest.calendar import Frequency
from ..domain.performance import summarize
from ..domain.strategy import ConfigError, StrategyConfig
from .backtest_service import StrategyBacktest, run_variant_backtests
from .run_service import RunOutcome, latest_snapshot_id

DEFAULT_BENCHMARK = "sh.000300"
_TOP_N_LABELS = ("top_n=12", "基线", "top_n=20")


@dataclass(frozen=True)
class SplitSpec:
    name: str
    role: str
    start: date
    end: date


@dataclass
class ValidationResult:
    splits: list[dict[str, Any]] = field(default_factory=list)
    trials: list[dict[str, Any]] = field(default_factory=list)
    walk_forward: list[dict[str, Any]] = field(default_factory=list)
    aggregate: dict[str, Any] = field(default_factory=dict)
    caveats: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "splits": self.splits,
            "trials": self.trials,
            "walk_forward": self.walk_forward,
            "aggregate": self.aggregate,
            "caveats": self.caveats,
        }


def default_splits(start: date, end: date) -> list[SplitSpec]:
    anchors = (
        SplitSpec("训练集", "训练", start, min(end, date(2024, 6, 30))),
        SplitSpec("验证集", "验证", date(2024, 7, 1), min(end, date(2025, 6, 30))),
        SplitSpec("测试集", "测试", date(2025, 7, 1), end),
    )
    specs = [spec for spec in anchors if spec.end > spec.start]
    if len(specs) == 3:
        return specs
    return _fractional_splits(start, end)


def _fractional_splits(start: date, end: date) -> list[SplitSpec]:
    total = (end - start).days
    if total < 90:
        raise ValueError("回测区间过短，无法划分训练/验证/测试")
    first = start + timedelta(days=int(total * 0.6))
    second = start + timedelta(days=int(total * 0.8))
    return [
        SplitSpec("训练集", "训练", start, first),
        SplitSpec("验证集", "验证", first, second),
        SplitSpec("测试集", "测试", second, end),
    ]


def run_validation(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    start: date,
    end: date,
    *,
    splits: list[SplitSpec] | None = None,
    benchmark_code: str | None = DEFAULT_BENCHMARK,
    frequency: Frequency = "quarterly",
    include_sensitivity: bool = True,
) -> ValidationResult:
    specs = splits or default_splits(start, end)
    variants = _variants(strategy, include_sensitivity)
    reports = run_variant_backtests(
        repository,
        strategy,
        variants,
        start,
        end,
        frequency=frequency,
        benchmark_code=benchmark_code,
    )
    baseline = reports["基线"]

    split_rows: list[dict[str, Any]] = []
    for spec in specs:
        metrics = _slice_metrics(baseline, spec.start, spec.end)
        split_rows.append(
            {
                "name": spec.name,
                "role": spec.role,
                "start": spec.start.isoformat(),
                "end": spec.end.isoformat(),
                "metrics": metrics,
            }
        )

    trials: list[dict[str, Any]] = []
    for label, report in reports.items():
        parameter, value = _variant_meta(label)
        metrics = report.metrics
        trials.append(
            {
                "label": label,
                "parameter": parameter,
                "value": value,
                "total_return": metrics.get("total_return"),
                "annualized_return": metrics.get("annualized_return"),
                "sharpe": metrics.get("sharpe"),
                "max_drawdown": metrics.get("max_drawdown"),
                "information_ratio": metrics.get("information_ratio"),
                "annualized_turnover": metrics.get("annualized_turnover"),
                "cost_ratio": metrics.get("cost_ratio"),
            }
        )

    walk_forward, aggregate = _walk_forward(reports, start, end)
    caveats = [
        "训练/验证/测试区间是预先固定的候选切分，测试集不参与参数选择。",
        "参数敏感性一次只改一个参数，未覆盖参数组合；所有试验均保留。",
        "walk-forward 仅对 top_n 做逐窗口选择，其余参数固定；无独立拟合步骤。",
        "赛道归属使用当前名单回溯历史，样本外结果仍存在前视与幸存者偏差。",
        "结果用于判断稳健性，不构成交易建议。",
    ]
    return ValidationResult(
        splits=split_rows,
        trials=trials,
        walk_forward=walk_forward,
        aggregate=aggregate,
        caveats=caveats,
    )


def run_validation_and_archive(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    start: date,
    end: date,
    out_root: str | Path = "output/validations",
    *,
    benchmark_code: str | None = DEFAULT_BENCHMARK,
    frequency: Frequency = "quarterly",
    include_sensitivity: bool = True,
    snapshot_dir: str | Path = "data/snapshots",
    strategy_source: str = "",
) -> RunOutcome:
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(
        f"{strategy.model_dump_json()}{start}{end}{frequency}{include_sensitivity}".encode()
    ).hexdigest()[:8]
    run_id = f"val_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(
        f"样本外验证 {run_id}\n区间 {start} ~ {end}，频率 {frequency}\n"
        f"配置来源 {strategy_source or '内存'}\n",
        encoding="utf-8",
    )
    snapshot_id = latest_snapshot_id(snapshot_dir)
    repository.save_research_run(
        run_id=run_id,
        run_type="validation",
        status="running",
        strategy_id=strategy.strategy_id,
        strategy_version=strategy.version,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        config_json=strategy.model_dump_json(indent=2),
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=snapshot_id,
        code_version=__version__,
        log_path=str(log_path),
        started_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    try:
        result = run_validation(
            repository,
            strategy,
            start,
            end,
            benchmark_code=benchmark_code,
            frequency=frequency,
            include_sensitivity=include_sensitivity,
        )
        (out_dir / "validation.json").write_text(
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        _write_trials(out_dir / "trials.csv", result.trials)
        from .quality_report import render_validation_report

        (out_dir / "report.md").write_text(
            render_validation_report(strategy, run_id, result), encoding="utf-8"
        )
        test = next((row for row in result.splits if row["role"] == "测试"), {})
        test_metrics = test.get("metrics") or {}
        summary = {
            "trials": len(result.trials),
            "walk_forward_windows": len(result.walk_forward),
            "test_total_return": test_metrics.get("total_return"),
            "test_sharpe": test_metrics.get("sharpe"),
            "test_information_ratio": test_metrics.get("information_ratio"),
        }
        repository.update_research_run(
            run_id,
            status="completed",
            summary_json=json.dumps(summary, ensure_ascii=False),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        return RunOutcome(
            run_id=run_id,
            run_type="validation",
            status="completed",
            out_dir=out_dir,
            summary=summary,
        )
    except Exception as exc:  # noqa: BLE001 - 运行失败必须落库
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
            run_type="validation",
            status="failed",
            out_dir=out_dir,
            error=message,
        )


def _variants(strategy: StrategyConfig, include_sensitivity: bool) -> dict[str, StrategyConfig]:
    variants = {"基线": strategy}
    if not include_sensitivity:
        return variants
    settings = (
        ("top_n", 12),
        ("top_n", 20),
        ("score_exponent", 0.5),
        ("score_exponent", 1.5),
        ("purity_exponent", 0.5),
        ("purity_exponent", 1.5),
    )
    for parameter, value in settings:
        label = f"{parameter}={value}"
        portfolio = strategy.portfolio.model_copy(update={parameter: value})
        variants[label] = strategy.model_copy(
            update={"portfolio": portfolio, "version": f"{strategy.version}-{label}"}
        )
    return variants


def _variant_meta(label: str) -> tuple[str | None, float | None]:
    if label == "基线":
        return None, None
    parameter, _, raw = label.partition("=")
    try:
        return parameter, float(raw)
    except ValueError as exc:
        raise ConfigError(f"无法解析试验标签：{label}") from exc


def _slice_metrics(
    report: StrategyBacktest, start: date, end: date
) -> dict[str, Any]:
    nav = {
        day: value
        for day, value in report.result.nav.items()
        if start <= day <= end and value > 0
    }
    if len(nav) < 2:
        return {}
    days = sorted(nav)
    base = nav[days[0]]
    rebased = {day: nav[day] / base for day in days}
    benchmark = {
        day: value
        for day, value in report.benchmark_nav.items()
        if days[0] <= day <= days[-1] and value > 0
    }
    bench_rebased: dict[date, float] | None = None
    if len(benchmark) >= 2:
        bench_days = sorted(benchmark)
        bench_base = benchmark[bench_days[0]]
        bench_rebased = {day: benchmark[day] / bench_base for day in bench_days}
    trades = [
        (trade.quantity * trade.price, trade.fee)
        for trade in report.result.trades
        if start <= trade.trade_date <= end
    ]
    return summarize(rebased, trades, bench_rebased)


def _walk_forward(
    reports: dict[str, StrategyBacktest], start: date, end: date
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    baseline = reports["基线"]
    candidates = [label for label in _TOP_N_LABELS if label in reports]
    if len(candidates) < 2:
        return [], {}
    years = sorted({day.year for day in baseline.result.nav})
    windows: list[dict[str, Any]] = []
    for year in years[1:]:
        prior_end = date(year - 1, 12, 31)
        scores: dict[str, float | None] = {}
        for label in candidates:
            metrics = _slice_metrics(reports[label], start, prior_end)
            scores[label] = metrics.get("sharpe")
        available = {label: value for label, value in scores.items() if value is not None}
        if not available:
            continue
        selected = max(available, key=lambda label: (available[label], label))
        report = reports[selected]
        nav = report.result.nav
        year_days = sorted(day for day in nav if day.year == year)
        if len(year_days) < 60:
            continue
        first_day, last_day = year_days[0], year_days[-1]
        oos_return = nav[last_day] / nav[first_day] - 1.0
        benchmark_return = None
        bench_days = sorted(
            day for day in report.benchmark_nav if first_day <= day <= last_day
        )
        if len(bench_days) >= 2:
            benchmark_return = (
                report.benchmark_nav[bench_days[-1]] / report.benchmark_nav[bench_days[0]]
                - 1.0
            )
        windows.append(
            {
                "year": year,
                "selected": selected,
                "in_sample_sharpe": available[selected],
                "oos_return": oos_return,
                "benchmark_return": benchmark_return,
                "excess": (
                    None if benchmark_return is None else oos_return - benchmark_return
                ),
            }
        )
    if not windows:
        return [], {}
    compounded = 1.0
    for window in windows:
        compounded *= 1.0 + window["oos_return"]
    total_return = compounded - 1.0
    span_days = (date(windows[-1]["year"], 12, 31) - date(windows[0]["year"], 1, 1)).days
    annualized = (
        compounded ** (365.0 / span_days) - 1.0 if span_days > 0 and compounded > 0 else None
    )
    aggregate = {
        "windows": len(windows),
        "total_return": total_return,
        "annualized_return": annualized,
        "positive_windows": sum(1 for window in windows if window["oos_return"] > 0),
    }
    return windows, aggregate


def _write_trials(path: Path, trials: list[dict[str, Any]]) -> None:
    header = [
        "label",
        "parameter",
        "value",
        "total_return",
        "annualized_return",
        "sharpe",
        "max_drawdown",
        "information_ratio",
        "annualized_turnover",
        "cost_ratio",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        for trial in trials:
            writer.writerow([trial.get(key) for key in header])


__all__ = [
    "SplitSpec",
    "ValidationResult",
    "default_splits",
    "run_validation",
    "run_validation_and_archive",
]
