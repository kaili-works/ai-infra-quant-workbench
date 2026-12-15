"""运行编排（M3）：执行选股或回测，落盘产物并写入 research_run。

页面与 CLI 必须走同一入口，保证同一 ``run_id`` 的数值一致。
运行状态固定为 running → completed / failed；失败时保留 run.log 与错误信息。
"""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .. import __version__
from ..data.repositories.sqlite_repo import SqliteRepository
from ..data.snapshots import list_snapshots
from ..domain.backtest.costs import CostModel, default_a_share_cost
from ..domain.portfolio.constraints import PortfolioResult, build_target_portfolio
from ..domain.strategy import StrategyConfig
from .backtest_service import StrategyBacktest, run_strategy_backtest
from .report_service import render_backtest_report, render_selection_report
from .research_service import SelectionResult, run_selection

DEFAULT_DB = "data/quant_workbench.db"
DEFAULT_SNAPSHOT_DIR = "data/snapshots"
DEFAULT_NOTIONAL = 100_000.0


@dataclass
class RunOutcome:
    run_id: str
    run_type: str
    status: str
    out_dir: Path
    summary: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    selection: SelectionResult | None = None
    portfolio: PortfolioResult | None = None
    backtest: StrategyBacktest | None = None


class _RunLog:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("", encoding="utf-8")

    def write(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{stamp}] {message}\n")


def latest_snapshot_id(snapshot_dir: str | Path = DEFAULT_SNAPSHOT_DIR) -> str | None:
    snapshots = list_snapshots(snapshot_dir)
    return snapshots[-1].snapshot_id if snapshots else None


def execute_selection_run(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    as_of: date,
    out_root: str | Path = "output/selections",
    *,
    snapshot_dir: str | Path = DEFAULT_SNAPSHOT_DIR,
    strategy_source: str = "",
    notional: float | None = None,
) -> RunOutcome:
    notional_value = (
        float(notional) if notional is not None and float(notional) > 0 else DEFAULT_NOTIONAL
    )
    config_json = strategy.model_dump_json(indent=2)
    digest = hashlib.sha256(f"{config_json}{as_of}".encode()).hexdigest()[:8]
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    run_id = f"sel_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log = _RunLog(out_dir / "run.log")
    snapshot_id = latest_snapshot_id(snapshot_dir)

    log.write(f"选股运行 {run_id}")
    log.write(f"方案：{strategy.name}（{strategy.strategy_id} v{strategy.version}）")
    log.write(f"配置来源：{strategy_source or '内存'}")
    log.write(f"信号日：{as_of.isoformat()}，数据快照：{snapshot_id or '无'}")
    log.write(f"账户本金：{notional_value:,.0f} 元")
    repository.save_research_run(
        run_id=run_id,
        run_type="selection",
        status="running",
        strategy_id=strategy.strategy_id,
        strategy_version=strategy.version,
        start_date=as_of.isoformat(),
        end_date=as_of.isoformat(),
        config_json=config_json,
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=snapshot_id,
        code_version=__version__,
        log_path=str(out_dir / "run.log"),
        started_at=_stamp(),
    )

    try:
        selection = run_selection(repository, strategy, as_of)
        log.write(
            f"时点数据：评分 {len(selection.scores)}，剔除 {len(selection.exclusions)}"
        )
        if not selection.scores:
            raise ValueError("没有可评分标的，请检查行情、财务、赛道归属")
        portfolio = build_target_portfolio(strategy, selection.scores, selection.memberships)
        names = {
            item.instrument_id: item.name for item in repository.load_instrument_models()
        }

        ordered = sorted(
            selection.scores,
            key=lambda item: (
                -portfolio.weights.get(item, 0.0),
                -selection.scores[item],
                item,
            ),
        )
        _write_csv(
            out_dir / "candidates.csv",
            [
                "instrument_id",
                "name",
                "track_id",
                "tier",
                "purity",
                "score",
                "coverage",
                "weight",
            ],
            [
                [
                    instrument_id,
                    names.get(instrument_id, ""),
                    selection.memberships[instrument_id].track_id,
                    selection.memberships[instrument_id].tier.value,
                    f"{selection.memberships[instrument_id].purity:.6f}",
                    f"{selection.scores[instrument_id]:.6f}",
                    f"{selection.coverage.get(instrument_id, 0.0):.4f}",
                    f"{portfolio.weights.get(instrument_id, 0.0):.6f}",
                ]
                for instrument_id in ordered
            ],
        )
        _write_csv(
            out_dir / "exclusions.csv",
            ["instrument_id", "reason"],
            [[instrument_id, reason] for instrument_id, reason in sorted(selection.exclusions.items())],
        )
        (out_dir / "report.md").write_text(
            render_selection_report(strategy, as_of, selection, portfolio, names),
            encoding="utf-8",
        )
        (out_dir / "config.json").write_text(config_json, encoding="utf-8")

        summary = {
            "scored": len(selection.scores),
            "excluded": len(selection.exclusions),
            "holdings": len(portfolio.weights),
            "cash_weight": portfolio.cash_weight,
            "notional": notional_value,
        }
        repository.update_research_run(
            run_id,
            status="completed",
            summary_json=json.dumps(summary, ensure_ascii=False),
            finished_at=_stamp(),
        )
        log.write(
            f"[OK] 完成：持仓 {len(portfolio.weights)}，现金 {portfolio.cash_weight:.2%}"
        )
        return RunOutcome(
            run_id=run_id,
            run_type="selection",
            status="completed",
            out_dir=out_dir,
            summary=summary,
            selection=selection,
            portfolio=portfolio,
        )
    except Exception as exc:  # noqa: BLE001 - 运行失败必须落库并保留日志
        message = str(exc) or exc.__class__.__name__
        log.write(f"[FAIL] {message}")
        repository.update_research_run(
            run_id,
            status="failed",
            summary_json="{}",
            error_message=message,
            finished_at=_stamp(),
        )
        return RunOutcome(
            run_id=run_id,
            run_type="selection",
            status="failed",
            out_dir=out_dir,
            error=message,
        )


def execute_backtest_run(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    start: date,
    end: date,
    out_root: str | Path = "output/backtests",
    *,
    initial_cash: float = 1_000_000.0,
    frequency: str = "quarterly",
    benchmark_code: str | None = "sh.000300",
    snapshot_dir: str | Path = DEFAULT_SNAPSHOT_DIR,
    strategy_source: str = "",
) -> RunOutcome:
    if end <= start:
        raise ValueError("结束日期必须晚于开始日期")
    config_json = strategy.model_dump_json(indent=2)
    digest = hashlib.sha256(f"{config_json}{start}{end}".encode()).hexdigest()[:8]
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    run_id = f"bt_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log = _RunLog(out_dir / "run.log")
    snapshot_id = latest_snapshot_id(snapshot_dir)

    log.write(f"回测运行 {run_id}")
    log.write(f"方案：{strategy.name}（{strategy.strategy_id} v{strategy.version}）")
    log.write(f"配置来源：{strategy_source or '内存'}")
    log.write(
        f"区间：{start.isoformat()} ~ {end.isoformat()}，初始资金 {initial_cash:,.0f}，"
        f"频率 {frequency}，基准 {benchmark_code or '股票池等权'}"
    )
    log.write(f"数据快照：{snapshot_id or '无'}")
    repository.save_research_run(
        run_id=run_id,
        run_type="backtest",
        status="running",
        strategy_id=strategy.strategy_id,
        strategy_version=strategy.version,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        config_json=config_json,
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=snapshot_id,
        code_version=__version__,
        log_path=str(out_dir / "run.log"),
        started_at=_stamp(),
    )

    try:
        report = run_strategy_backtest(
            repository,
            strategy,
            start,
            end,
            initial_cash=initial_cash,
            frequency=frequency,  # type: ignore[arg-type]
            cost=default_a_share_cost(),
            benchmark_code=benchmark_code or None,
        )
        result = report.result
        nav = sorted(result.nav.items())
        benchmark = sorted(report.benchmark_nav.items())
        log.write(
            f"交易日 {len(nav)}，交易 {len(result.trades)} 笔，"
            f"拒绝 {len(result.rejections)} 笔，警告 {len(result.warnings)} 条"
        )

        _write_csv(
            out_dir / "nav.csv",
            ["date", "nav"],
            [[day.isoformat(), f"{value:.2f}"] for day, value in nav],
        )
        _write_csv(
            out_dir / "benchmark.csv",
            ["date", "nav"],
            [[day.isoformat(), f"{value:.2f}"] for day, value in benchmark],
        )
        _write_csv(
            out_dir / "trades.csv",
            ["date", "instrument_id", "side", "quantity", "price", "fee"],
            [
                [
                    trade.trade_date.isoformat(),
                    trade.instrument_id,
                    trade.side.value,
                    f"{trade.quantity:.0f}",
                    f"{trade.price:.4f}",
                    f"{trade.fee:.2f}",
                ]
                for trade in result.trades
            ],
        )
        _write_csv(
            out_dir / "rejections.csv",
            ["date", "instrument_id", "side", "reason"],
            [
                [
                    rejection.trade_date.isoformat(),
                    rejection.instrument_id,
                    rejection.side.value,
                    rejection.reason,
                ]
                for rejection in result.rejections
            ],
        )
        _write_positions(repository, result, end, nav[-1][1], out_dir / "positions.csv")

        metrics = dict(report.metrics)
        metrics.update(
            {
                "initial_cash": float(initial_cash),
                "final_nav": float(nav[-1][1]),
                "final_cash": float(result.final_cash),
                "benchmark_label": report.benchmark_label,
                "benchmark_code": benchmark_code or "",
                "frequency": frequency,
            }
        )
        (out_dir / "metrics.json").write_text(
            json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (out_dir / "config.json").write_text(config_json, encoding="utf-8")

        benchmark_total = (
            benchmark[-1][1] / benchmark[0][1] - 1.0 if len(benchmark) > 1 else None
        )
        (out_dir / "report.md").write_text(
            render_backtest_report(
                strategy,
                run_id,
                start,
                end,
                metrics,
                initial_cash=initial_cash,
                final_nav=nav[-1][1],
                benchmark_total=benchmark_total,
                benchmark_label=report.benchmark_label,
                trade_count=len(result.trades),
                rejection_count=len(result.rejections),
                warning_count=len(result.warnings),
            ),
            encoding="utf-8",
        )

        repository.update_research_run(
            run_id,
            status="completed",
            summary_json=json.dumps(metrics, ensure_ascii=False),
            finished_at=_stamp(),
        )
        log.write(f"[OK] 期末净值 {nav[-1][1]:,.2f}，输出目录 {out_dir}")
        return RunOutcome(
            run_id=run_id,
            run_type="backtest",
            status="completed",
            out_dir=out_dir,
            summary=metrics,
            backtest=report,
        )
    except Exception as exc:  # noqa: BLE001 - 运行失败必须落库并保留日志
        message = str(exc) or exc.__class__.__name__
        log.write(f"[FAIL] {message}")
        repository.update_research_run(
            run_id,
            status="failed",
            summary_json="{}",
            error_message=message,
            finished_at=_stamp(),
        )
        return RunOutcome(
            run_id=run_id,
            run_type="backtest",
            status="failed",
            out_dir=out_dir,
            error=message,
        )


def retry_run(
    repository: SqliteRepository,
    run_id: str,
    *,
    out_root: str | Path | None = None,
    snapshot_dir: str | Path = DEFAULT_SNAPSHOT_DIR,
) -> RunOutcome:
    """按已保存的配置与参数重跑；新运行生成新的 run_id。"""
    record = repository.load_research_run(run_id)
    if record is None:
        raise ValueError(f"运行不存在：{run_id}")
    strategy = StrategyConfig.model_validate_json(record["config_json"])
    summary = _loads(record.get("summary_json"))
    if record["run_type"] == "selection":
        return execute_selection_run(
            repository,
            strategy,
            date.fromisoformat(record["start_date"]),
            out_root or "output/selections",
            snapshot_dir=snapshot_dir,
            strategy_source=f"retry:{run_id}",
        )
    return execute_backtest_run(
        repository,
        strategy,
        date.fromisoformat(record["start_date"]),
        date.fromisoformat(record["end_date"]),
        out_root or "output/backtests",
        initial_cash=float(summary.get("initial_cash", 1_000_000.0)),
        frequency=str(summary.get("frequency", "quarterly")),
        benchmark_code=str(summary.get("benchmark_code") or "sh.000300"),
        snapshot_dir=snapshot_dir,
        strategy_source=f"retry:{run_id}",
    )


def _write_positions(
    repository: SqliteRepository,
    result: Any,
    as_of: date,
    final_nav: float,
    path: Path,
) -> None:
    prices = repository.load_latest_prices(as_of)
    price_map = {
        row["instrument_id"]: float(row["close"])
        for row in prices.to_dict("records")
        if row["close"] is not None
    }
    names = {item.instrument_id: item.name for item in repository.load_instrument_models()}
    rows: list[list[str]] = []
    for instrument_id, quantity in sorted(result.final_positions.items()):
        if quantity <= 0:
            continue
        price = price_map.get(instrument_id)
        value = quantity * price if price is not None else None
        rows.append(
            [
                instrument_id,
                names.get(instrument_id, ""),
                f"{quantity:.0f}",
                "" if price is None else f"{price:.4f}",
                "" if value is None else f"{value:.2f}",
                "" if value is None or final_nav <= 0 else f"{value / final_nav:.6f}",
            ]
        )
    _write_csv(
        path,
        ["instrument_id", "name", "quantity", "last_price", "market_value", "weight"],
        rows,
    )


def _write_csv(path: Path, header: list[str], rows: list[list[Any]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _loads(value: Any) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}
