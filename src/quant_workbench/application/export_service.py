"""导出服务（M3）：只从已保存的运行产物生成，不在导出时重算。"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pandas as pd

_SHEETS: tuple[tuple[str, str], ...] = (
    ("candidates.csv", "候选池"),
    ("exclusions.csv", "剔除"),
    ("nav.csv", "净值"),
    ("benchmark.csv", "基准"),
    ("trades.csv", "交易"),
    ("rejections.csv", "拒绝"),
    ("positions.csv", "持仓"),
)


def export_run_excel(
    run_dir: str | Path, out_path: str | Path, record: dict[str, Any] | None = None
) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    _write_workbook(out_path, Path(run_dir), record)
    return out_path


def export_run_excel_bytes(
    run_dir: str | Path, record: dict[str, Any] | None = None
) -> bytes:
    buffer = io.BytesIO()
    _write_workbook(buffer, Path(run_dir), record)
    return buffer.getvalue()


def _write_workbook(target: Any, run_dir: Path, record: dict[str, Any] | None) -> None:
    with pd.ExcelWriter(target, engine="openpyxl") as writer:
        _overview_frame(run_dir, record).to_excel(writer, sheet_name="概览", index=False)
        for filename, sheet_name in _SHEETS:
            frame = _read_csv(run_dir / filename)
            if frame is not None:
                frame.to_excel(writer, sheet_name=sheet_name, index=False)
        _format_workbook(writer.book)


def read_report(run_dir: str | Path) -> str:
    path = Path(run_dir) / "report.md"
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def export_nav_png(run_dir: str | Path) -> bytes | None:
    """Plotly 静态导出不可用时，用 Matplotlib 基于已保存净值生成图片。"""
    nav = _read_csv(Path(run_dir) / "nav.csv")
    if nav is None or nav.empty:
        return None
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import PercentFormatter

    dates = pd.to_datetime(nav["date"])
    values = nav["nav"] / nav["nav"].iloc[0]
    figure, axes = plt.subplots(
        2, 1, figsize=(10, 6), sharex=True, gridspec_kw={"height_ratios": [3, 1]}
    )
    axes[0].plot(dates, values, label="Strategy", linewidth=1.8)
    benchmark = _read_csv(Path(run_dir) / "benchmark.csv")
    if benchmark is not None and not benchmark.empty:
        bench_dates = pd.to_datetime(benchmark["date"])
        axes[0].plot(
            bench_dates,
            benchmark["nav"] / benchmark["nav"].iloc[0],
            label="Benchmark",
            linestyle="--",
            linewidth=1.2,
        )
    axes[0].legend(loc="upper left")
    axes[0].set_ylabel("NAV")
    drawdown = nav["nav"] / nav["nav"].cummax() - 1.0
    axes[1].fill_between(dates, drawdown, 0, alpha=0.35, color="#d93025")
    axes[1].yaxis.set_major_formatter(PercentFormatter(1.0))
    axes[1].set_ylabel("Drawdown")
    figure.tight_layout()
    buffer = io.BytesIO()
    figure.savefig(buffer, format="png", dpi=140)
    plt.close(figure)
    return buffer.getvalue()


def _read_csv(path: Path) -> pd.DataFrame | None:
    if not path.is_file():
        return None
    try:
        return pd.read_csv(path, encoding="utf-8-sig")
    except pd.errors.EmptyDataError:
        return pd.DataFrame()


def _overview_frame(
    run_dir: Path, record: dict[str, Any] | None
) -> pd.DataFrame:
    rows: list[tuple[str, Any]] = [("运行目录", str(run_dir))]
    if record:
        labels = (
            ("run_id", "运行标识"),
            ("run_type", "类型"),
            ("status", "状态"),
            ("strategy_id", "方案"),
            ("strategy_version", "版本"),
            ("start_date", "开始日期"),
            ("end_date", "结束日期"),
            ("data_snapshot_id", "数据快照"),
            ("code_version", "代码版本"),
            ("created_at", "创建时间"),
            ("finished_at", "完成时间"),
            ("error_message", "错误信息"),
        )
        for key, label in labels:
            value = record.get(key)
            if value not in (None, ""):
                rows.append((label, value))

    metrics_path = run_dir / "metrics.json"
    if metrics_path.is_file():
        try:
            metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
        except ValueError:
            metrics = {}
        metric_labels = {
            "total_return": "累计收益",
            "annualized_return": "年化收益",
            "annualized_volatility": "年化波动",
            "sharpe": "夏普",
            "max_drawdown": "最大回撤",
            "calmar": "卡玛",
            "annualized_turnover": "年化单边换手",
            "cost_ratio": "成本占比",
            "excess_annualized": "超额年化",
            "excess_annualized_geometric": "超额年化（几何）",
            "tracking_error": "跟踪误差",
            "information_ratio": "信息比率",
            "final_nav": "期末净值",
            "final_cash": "期末现金",
            "initial_cash": "期初资金",
            "benchmark_label": "基准",
            "trade_count": "交易笔数",
        }
        for key, label in metric_labels.items():
            if key in metrics:
                rows.append((label, metrics[key]))
    return pd.DataFrame(rows, columns=["项目", "数值"])


def _format_workbook(book: Any) -> None:
    for sheet in book.worksheets:
        sheet.freeze_panes = "A2"
        if sheet.max_row >= 1 and sheet.max_column >= 1:
            sheet.auto_filter.ref = sheet.dimensions
        for column in sheet.columns:
            letter = column[0].column_letter
            longest = max(
                (len(str(cell.value)) if cell.value is not None else 0 for cell in column),
                default=0,
            )
            sheet.column_dimensions[letter].width = min(max(longest + 2, 10), 48)
