"""方案 A 实验：赛道内等权 vs 评分×纯度加权（只读副本库，不改主干）。

隔离“评分/纯度加权”这一层的增量：同一信号日、同一批入选标的、同一赛道权重、
同一成本与成交规则，只把赛道内权重分配从 Score^α × Purity^β 换成等权。

不写 research_run、不改配置、不改 src；结果只落在 output/experiments/。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_workbench.application.backtest_service import (  # noqa: E402
    _execute,
    fundized_targets,
    prepare_market,
)
from quant_workbench.application.research_service import run_selection  # noqa: E402
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository  # noqa: E402
from quant_workbench.domain.performance import (  # noqa: E402
    annualized_return,
    summarize,
)
from quant_workbench.domain.portfolio.constraints import (  # noqa: E402
    _cap_stock_weights,
    build_target_portfolio,
)
from quant_workbench.infrastructure.config import load_strategy_config  # noqa: E402


def copy_db(source: Path, target: Path) -> None:
    """用 sqlite backup API 复制，避免直接拷贝 WAL 活跃文件。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(str(source))
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def equalize(
    weights: dict[str, float],
    memberships,
    cap: float,
) -> dict[str, float]:
    """保持各赛道总权重不变，赛道内按等权重新分配，再套同一单票上限。"""
    by_track: dict[str, list[str]] = defaultdict(list)
    for code, weight in weights.items():
        if weight <= 0:
            continue
        membership = memberships.get(code)
        if membership is None:
            continue
        by_track[membership.track_id].append(code)

    result: dict[str, float] = {}
    for codes in by_track.values():
        total = sum(weights[code] for code in codes)
        part = {code: total / len(codes) for code in codes}
        part, _leftover = _cap_stock_weights(part, cap)
        result.update(part)
    return result


def yearly_returns(nav: dict[date, float]) -> dict[str, float | None]:
    by_year: dict[int, list[tuple[date, float]]] = defaultdict(list)
    for day, value in nav.items():
        by_year[day.year].append((day, value))
    out: dict[str, float | None] = {}
    for year in sorted(by_year):
        series = sorted(by_year[year])
        if len(series) < 2 or series[0][1] <= 0:
            out[str(year)] = None
            continue
        out[str(year)] = series[-1][1] / series[0][1] - 1.0
    return out


def slice_nav(nav: dict[date, float], start: date, end: date) -> dict[date, float]:
    return {day: value for day, value in nav.items() if start <= day <= end}


def pct(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{value * 100:.{digits}f}%"


def num(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def main() -> int:
    parser = argparse.ArgumentParser(description="赛道内等权 vs 评分加权 对照实验")
    parser.add_argument("--source-db", default="data/quant_workbench.db")
    parser.add_argument("--work-db", default="data/probe/quant_probe.db")
    parser.add_argument("--config", default="configs/default.yaml")
    parser.add_argument("--start", default="2021-01-01")
    parser.add_argument("--end", default="2026-12-11")
    parser.add_argument("--benchmark", default="sh.000300")
    parser.add_argument("--frequency", default="quarterly")
    parser.add_argument("--initial-cash", type=float, default=1_000_000.0)
    parser.add_argument("--out", default="output/experiments/equal_weight_probe")
    args = parser.parse_args()

    source = ROOT / args.source_db
    work = ROOT / args.work_db
    if not source.is_file():
        raise SystemExit(f"源数据库不存在：{source}")
    print(f"[copy] {source.name} -> {work}")
    copy_db(source, work)

    strategy = load_strategy_config(ROOT / args.config)
    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    repo = SqliteRepository(str(work))

    memberships = repo.load_track_memberships(end)
    universe = sorted({m.instrument_id for m in memberships})
    substitutes = strategy.hybrid.board_substitutes
    print(f"[market] 赛道成员 {len(universe)} 只，替代基金 {len(substitutes)} 条")

    market = prepare_market(
        repo,
        universe,
        start,
        end,
        frequency=args.frequency,
        benchmark_code=args.benchmark,
        initial_cash=args.initial_cash,
        funds={item.fund_code: item.market for item in substitutes},
    )
    print(
        f"[market] {len(market.dates)} 个交易日，"
        f"{len(market.rebalance_dates)} 个调仓日，基准 {market.benchmark_label}"
    )

    cache = {}
    diagnostics: dict[str, list[dict]] = {"strategy": [], "equal": []}

    def provider(label: str, equal: bool):
        def target(signal_date: date) -> dict[str, float]:
            selection = cache.get(signal_date)
            if selection is None:
                selection = run_selection(repo, strategy, signal_date)
                cache[signal_date] = selection
                print(f"[select] {signal_date} 完成，缓存 {len(cache)} 期")
            portfolio = build_target_portfolio(
                strategy, selection.scores, selection.memberships
            )
            weights = portfolio.weights
            if equal:
                weights = equalize(
                    weights, selection.memberships, strategy.portfolio.max_stock_weight
                )
            targets = weights
            if substitutes:
                targets = fundized_targets(
                    weights,
                    substitutes,
                    {
                        code: membership.track_id
                        for code, membership in selection.memberships.items()
                    },
                )
            total = sum(targets.values())
            diagnostics[label].append(
                {
                    "signal_date": signal_date.isoformat(),
                    "holdings": len(targets),
                    "invested": total,
                    "hhi": sum(value * value for value in targets.values()),
                    "top1": max(targets.values()) if targets else 0.0,
                }
            )
            return targets

        return target

    results = {}
    for label, equal in (("strategy", False), ("equal", True)):
        print(f"[run] {label} ...")
        execution = _execute(
            market, provider(label, equal), args.initial_cash, None
        )
        metrics = summarize(
            execution.nav,
            [(trade.quantity * trade.price, trade.fee) for trade in execution.trades],
            market.benchmark_nav,
        )
        results[label] = {
            "result": execution,
            "metrics": metrics,
            "yearly": yearly_returns(execution.nav),
        }

    out_dir = ROOT / args.out
    out_dir.mkdir(parents=True, exist_ok=True)

    rows = [
        ("累计收益", "total_return", True),
        ("年化收益", "annualized_return", True),
        ("年化波动", "annualized_volatility", True),
        ("夏普", "sharpe", False),
        ("最大回撤", "max_drawdown", True),
        ("卡玛", "calmar", False),
        ("年化换手", "annualized_turnover", False),
        ("累计成本占比", "cost_ratio", True),
        ("超额年化", "excess_annualized", True),
        ("跟踪误差", "tracking_error", True),
        ("信息比率", "information_ratio", False),
        ("成交笔数", "trade_count", False),
    ]

    lines = [
        "# 方案 A：赛道内等权 vs 评分×纯度加权",
        "",
        f"- 配置：`{args.config}`",
        f"- 区间：{args.start} ~ {args.end}，{args.frequency}，初始 {args.initial_cash:,.0f}",
        f"- 基准：{market.benchmark_label}",
        f"- 调仓日：{len(market.rebalance_dates)} 个，赛道成员 {len(universe)} 只",
        "- 说明：两版使用同一批入选标的与同一赛道权重，仅赛道内分配方式不同",
        "",
        "| 指标 | 评分×纯度加权 | 赛道内等权 | 差异 |",
        "| --- | ---: | ---: | ---: |",
    ]
    payload: dict[str, object] = {"config": args.config, "window": [args.start, args.end]}

    for name, key, is_pct in rows:
        left = results["strategy"]["metrics"].get(key)
        right = results["equal"]["metrics"].get(key)
        if is_pct:
            cells = (pct(left), pct(right), pct(None if left is None or right is None else right - left))
        else:
            cells = (num(left), num(right), num(None if left is None or right is None else right - left))
        lines.append(f"| {name} | {cells[0]} | {cells[1]} | {cells[2]} |")
        payload.setdefault("metrics", {})[key] = {"strategy": left, "equal": right}

    years = sorted(
        set(results["strategy"]["yearly"]) | set(results["equal"]["yearly"])
    )
    lines += ["", "## 年度收益", "", "| 年度 | 评分×纯度加权 | 赛道内等权 | 差异 |", "| --- | ---: | ---: | ---: |"]
    for year in years:
        left = results["strategy"]["yearly"].get(year)
        right = results["equal"]["yearly"].get(year)
        lines.append(
            f"| {year} | {pct(left)} | {pct(right)} | "
            f"{pct(None if left is None or right is None else right - left)} |"
        )

    windows = [
        ("2021-01-01", "2023-12-31", "2021 — 2023（AI 行情前）"),
        ("2024-01-01", args.end, "2024 — 至今（AI 行情）"),
    ]
    lines += ["", "## 分段年化", "", "| 区间 | 评分×纯度加权 | 赛道内等权 | 差异 |", "| --- | ---: | ---: | ---: |"]
    for start_text, end_text, label in windows:
        s, e = date.fromisoformat(start_text), date.fromisoformat(end_text)
        left = annualized_return(slice_nav(results["strategy"]["result"].nav, s, e))
        right = annualized_return(slice_nav(results["equal"]["result"].nav, s, e))
        lines.append(
            f"| {label} | {pct(left)} | {pct(right)} | "
            f"{pct(None if left is None or right is None else right - left)} |"
        )
        payload.setdefault("windows", {})[label] = {"strategy": left, "equal": right}

    lines += ["", "## 组合结构（各调仓日平均）", "", "| 指标 | 评分×纯度加权 | 赛道内等权 |", "| --- | ---: | ---: |"]
    for name, key in (("持仓只数", "holdings"), ("投入权重", "invested"), ("HHI", "hhi"), ("单只最大权重", "top1")):
        left = [row[key] for row in diagnostics["strategy"]]
        right = [row[key] for row in diagnostics["equal"]]
        left_avg = sum(left) / len(left) if left else None
        right_avg = sum(right) / len(right) if right else None
        if key == "holdings":
            lines.append(f"| {name} | {num(left_avg, 1)} | {num(right_avg, 1)} |")
        else:
            lines.append(f"| {name} | {pct(left_avg)} | {pct(right_avg)} |")

    text = "\n".join(lines) + "\n"
    (out_dir / "comparison.md").write_text(text, encoding="utf-8")
    payload["diagnostics"] = {
        label: {
            key: (sum(row[key] for row in rows_) / len(rows_) if rows_ else None)
            for key in ("holdings", "invested", "hhi", "top1")
        }
        for label, rows_ in diagnostics.items()
    }
    (out_dir / "comparison.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(text)
    print(f"[out] {out_dir / 'comparison.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
