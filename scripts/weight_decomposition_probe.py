"""评分 / 纯度拆解实验（只读副本库，不改主干）。

同一批入选标的、同一赛道总权重、同一成本与成交规则，只改赛道内分配方式：
  baseline = 评分^1 × 纯度^1（现状）
  equal    = 等权
  purity   = 只用纯度
  score    = 只用评分
由此拆分：V0−V(purity) 为评分贡献，V0−V(score) 为纯度贡献。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_workbench.application.backtest_service import _execute, prepare_market  # noqa: E402
from quant_workbench.application.research_service import run_selection  # noqa: E402
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository  # noqa: E402
from quant_workbench.domain.performance import annualized_return, summarize  # noqa: E402
from quant_workbench.domain.portfolio.constraints import (  # noqa: E402
    _cap_stock_weights,
    build_target_portfolio,
)
from quant_workbench.infrastructure.config import load_strategy_config  # noqa: E402

MODES = ("baseline", "equal", "purity", "score")
LABELS = {"baseline": "评分×纯度", "equal": "等权", "purity": "只留纯度", "score": "只留评分"}


def reweight(
    weights: dict[str, float],
    memberships,
    scores: dict[str, float],
    mode: str,
    cap: float,
) -> dict[str, float]:
    if mode == "baseline":
        return dict(weights)
    by_track: dict[str, list[str]] = defaultdict(list)
    for code, weight in weights.items():
        if weight <= 0 or code not in memberships:
            continue
        by_track[memberships[code].track_id].append(code)

    result: dict[str, float] = {}
    for codes in by_track.values():
        total = sum(weights[code] for code in codes)
        if mode == "equal":
            raw = {code: 1.0 for code in codes}
        elif mode == "purity":
            raw = {code: max(memberships[code].purity or 0.0, 1e-6) for code in codes}
        else:
            raw = {code: max(scores.get(code, 0.0) or 0.0, 1e-6) for code in codes}
        base = sum(raw.values())
        part = {code: total * raw[code] / base for code in codes}
        part, _leftover = _cap_stock_weights(part, cap)
        result.update(part)
    return result


def yearly(nav: dict[date, float]) -> dict[str, float | None]:
    by_year: dict[int, list[tuple[date, float]]] = defaultdict(list)
    for day, value in nav.items():
        by_year[day.year].append((day, value))
    out: dict[str, float | None] = {}
    for year in sorted(by_year):
        series = sorted(by_year[year])
        out[str(year)] = (
            None if len(series) < 2 or series[0][1] <= 0
            else series[-1][1] / series[0][1] - 1.0
        )
    return out


def slice_nav(nav: dict[date, float], start: date, end: date) -> dict[date, float]:
    return {day: value for day, value in nav.items() if start <= day <= end}


def pct(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.2f}%"


def num(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f}"


def main() -> int:
    parser = argparse.ArgumentParser(description="评分与纯度的贡献拆解")
    parser.add_argument("--db", default="data/probe/quant_probe.db")
    parser.add_argument("--config", default="configs/default.yaml")
    parser.add_argument("--start", default="2021-01-01")
    parser.add_argument("--end", default="2026-12-11")
    parser.add_argument("--benchmark", default="sh.000300")
    parser.add_argument("--out", default="output/experiments/weight_decomposition")
    args = parser.parse_args()

    strategy = load_strategy_config(ROOT / args.config)
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    repo = SqliteRepository(str(ROOT / args.db))
    memberships = repo.load_track_memberships(end)
    universe = sorted({item.instrument_id for item in memberships})
    market = prepare_market(
        repo,
        universe,
        start,
        end,
        frequency="quarterly",
        benchmark_code=args.benchmark,
        initial_cash=1_000_000.0,
        funds={item.fund_code: item.market for item in strategy.hybrid.board_substitutes},
    )
    print(f"[market] {len(market.dates)} 个交易日，{len(market.rebalance_dates)} 次调仓")

    cache = {}
    diag = {mode: [] for mode in MODES}

    def provider(mode: str):
        def target(signal_date: date) -> dict[str, float]:
            selection = cache.get(signal_date)
            if selection is None:
                selection = run_selection(repo, strategy, signal_date)
                cache[signal_date] = selection
                print(f"[select] {signal_date}，缓存 {len(cache)} 期")
            portfolio = build_target_portfolio(
                strategy, selection.scores, selection.memberships
            )
            weights = reweight(
                portfolio.weights,
                selection.memberships,
                selection.scores,
                mode,
                strategy.portfolio.max_stock_weight,
            )
            total = sum(weights.values())
            diag[mode].append(
                {
                    "holdings": len(weights),
                    "hhi": sum(value * value for value in weights.values()),
                    "top1": max(weights.values()) if weights else 0.0,
                }
            )
            return weights

        return target

    cases = {}
    for mode in MODES:
        print(f"[run] {LABELS[mode]} ...")
        execution = _execute(market, provider(mode), 1_000_000.0, None)
        cases[mode] = {
            "result": execution,
            "metrics": summarize(
                execution.nav,
                [(trade.quantity * trade.price, trade.fee) for trade in execution.trades],
                market.benchmark_nav,
            ),
            "yearly": yearly(execution.nav),
        }

    rows = [
        ("年化收益", "annualized_return", True),
        ("年化波动", "annualized_volatility", True),
        ("夏普", "sharpe", False),
        ("最大回撤", "max_drawdown", True),
        ("超额年化", "excess_annualized", True),
        ("信息比率", "information_ratio", False),
        ("累计成本占比", "cost_ratio", True),
        ("单只最大权重", None, False),
        ("HHI", None, False),
    ]
    lines = [
        "# 评分与纯度贡献拆解",
        "",
        f"- 配置：`{args.config}`，区间 {args.start} ~ {args.end}，季度调仓，基准 {market.benchmark_label}",
        "- 同一批入选标的与赛道权重，只改赛道内分配",
        "",
        "| 指标 | " + " | ".join(LABELS[mode] for mode in MODES) + " |",
        "| --- | " + " | ".join("---:" for _ in MODES) + " |",
    ]
    for name, key, is_pct in rows:
        cells = []
        for mode in MODES:
            if key is None:
                rows_ = diag[mode]
                value = sum(row["top1" if name == "单只最大权重" else "hhi"] for row in rows_) / len(rows_)
            else:
                value = cases[mode]["metrics"].get(key)
            cells.append(pct(value) if is_pct else num(value))
        lines.append(f"| {name} | " + " | ".join(cells) + " |")

    years = sorted({str(day.year) for day in cases["baseline"]["result"].nav})
    lines += ["", "## 年度收益", "", "| 年度 | " + " | ".join(LABELS[m] for m in MODES) + " |",
              "| --- | " + " | ".join("---:" for _ in MODES) + " |"]
    for year in years:
        lines.append(f"| {year} | " + " | ".join(pct(cases[m]["yearly"].get(year)) for m in MODES) + " |")

    windows = [("2021-01-01", "2023-12-31", "2021 — 2023"), ("2024-01-01", args.end, "2024 — 至今")]
    lines += ["", "## 分段年化", "", "| 区间 | " + " | ".join(LABELS[m] for m in MODES) + " |",
              "| --- | " + " | ".join("---:" for _ in MODES) + " |"]
    for start_text, end_text, label in windows:
        s, e = date.fromisoformat(start_text), date.fromisoformat(end_text)
        cells = [pct(annualized_return(slice_nav(cases[m]["result"].nav, s, e))) for m in MODES]
        lines.append(f"| {label} | " + " | ".join(cells) + " |")

    base = cases["baseline"]["metrics"]["annualized_return"]
    deltas = {
        "评分贡献（只留纯度 差）": base - cases["purity"]["metrics"]["annualized_return"],
        "纯度贡献（只留评分 差）": base - cases["score"]["metrics"]["annualized_return"],
        "加权层总贡献（相对等权）": base - cases["equal"]["metrics"]["annualized_return"],
    }
    lines += ["", "## 拆解", ""]
    lines += [f"- {name}：{pct(value)}" for name, value in deltas.items()]

    out_dir = ROOT / args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    text = "\n".join(lines) + "\n"
    (out_dir / "comparison.md").write_text(text, encoding="utf-8")
    (out_dir / "comparison.json").write_text(
        json.dumps(
            {
                mode: {
                    "metrics": cases[mode]["metrics"],
                    "yearly": cases[mode]["yearly"],
                    "avg_top1": sum(row["top1"] for row in diag[mode]) / len(diag[mode]),
                    "avg_hhi": sum(row["hhi"] for row in diag[mode]) / len(diag[mode]),
                }
                for mode in MODES
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
