"""C 线实验：小资金直接买赛道 ETF 的基准（只读副本库，不改主干）。

组合固定为三条赛道 ETF + 现金（液冷/电源无对应 ETF，按 15% 现金处理）：
512760 芯片 30% / 515880 通信 30% / 516510 云计算 25% / 现金 15%。
不做任何选股，只按季度或半年再平衡，用于回答“自建组合是否优于直接买 ETF”。

不写 research_run、不改配置、不改 src；结果只落在 output/experiments/。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_workbench.application.backtest_service import prepare_market  # noqa: E402
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository  # noqa: E402
from quant_workbench.domain.backtest.costs import CostModel  # noqa: E402
from quant_workbench.domain.backtest.engine import run_backtest  # noqa: E402
from quant_workbench.domain.performance import annualized_return, summarize  # noqa: E402

ETF_WEIGHTS = {"512760": 0.30, "515880": 0.30, "516510": 0.25}
CASH_WEIGHT = 0.15
FUND_COST = CostModel(stamp_duty_rate=0.0)


def semiannual_dates(dates: list[date]) -> set[date]:
    """半年末（6 月 / 12 月最后一个交易日）。"""
    result: set[date] = set()
    for index, day in enumerate(dates):
        if index == len(dates) - 1:
            result.add(day)
            continue
        following = dates[index + 1]
        if day.month in (6, 12) and following.month != day.month:
            result.add(day)
    return result


def yearly_returns(nav: dict[date, float]) -> dict[str, float | None]:
    by_year: dict[int, list[tuple[date, float]]] = {}
    for day, value in nav.items():
        by_year.setdefault(day.year, []).append((day, value))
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


def run_case(market, cash: float, rebalance: set[date]):
    def target(_signal_date: date) -> dict[str, float]:
        return dict(ETF_WEIGHTS)

    result = run_backtest(
        market.dates,
        market.opens,
        market.closes,
        market.actions,
        target,
        rebalance,
        initial_cash=cash,
        cost=FUND_COST,
        cost_buffer=0.01,
        limit_states=market.limit_states,
        asset_types={code: "fund" for code in ETF_WEIGHTS},
        asset_costs={"fund": FUND_COST},
    )
    metrics = summarize(
        result.nav,
        [(trade.quantity * trade.price, trade.fee) for trade in result.trades],
        market.benchmark_nav,
    )
    cash_ratios = [
        result.cash_series[day] / value
        for day, value in result.nav.items()
        if value > 0 and day in result.cash_series
    ]
    return {
        "result": result,
        "metrics": metrics,
        "avg_cash": sum(cash_ratios) / len(cash_ratios) if cash_ratios else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="小资金赛道 ETF 基准对照")
    parser.add_argument("--db", default="data/probe/quant_probe.db")
    parser.add_argument("--start", default="2021-01-01")
    parser.add_argument("--end", default="2026-12-11")
    parser.add_argument("--benchmark", default="sh.000300")
    parser.add_argument("--out", default="output/experiments/etf_only_probe")
    args = parser.parse_args()

    repo = SqliteRepository(str(ROOT / args.db))
    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    memberships = repo.load_track_memberships(end)
    universe = sorted({m.instrument_id for m in memberships})
    market = prepare_market(
        repo,
        universe,
        start,
        end,
        frequency="quarterly",
        benchmark_code=args.benchmark,
        initial_cash=1_000_000.0,
        funds={code: "etf" for code in ETF_WEIGHTS},
    )
    print(
        f"[market] {len(market.dates)} 个交易日，"
        f"季度 {len(market.rebalance_dates)} 次，基准 {market.benchmark_label}"
    )

    half = semiannual_dates(market.dates)
    semiannual_market = dataclasses.replace(market, rebalance_dates=half)
    print(f"[market] 半年调仓 {len(half)} 次")

    cases = {
        "季度·100万": (run_case(market, 1_000_000.0, market.rebalance_dates), "quarterly", 1_000_000.0),
        "季度·3万": (run_case(market, 30_000.0, market.rebalance_dates), "quarterly", 30_000.0),
        "半年·3万": (run_case(semiannual_market, 30_000.0, half), "semiannual", 30_000.0),
        "半年·1万": (run_case(semiannual_market, 10_000.0, half), "semiannual", 10_000.0),
    }

    rows = [
        ("累计收益", "total_return", True),
        ("年化收益", "annualized_return", True),
        ("年化波动", "annualized_volatility", True),
        ("夏普", "sharpe", False),
        ("最大回撤", "max_drawdown", True),
        ("年化换手", "annualized_turnover", False),
        ("累计成本占比", "cost_ratio", True),
        ("超额年化", "excess_annualized", True),
        ("信息比率", "information_ratio", False),
        ("成交笔数", "trade_count", False),
    ]

    lines = [
        "# C 线：小资金直接买赛道 ETF（无选股）",
        "",
        f"- 区间：{args.start} ~ {args.end}，基准 {market.benchmark_label}",
        "- 组合：512760 芯片 30% / 515880 通信 30% / 516510 云计算 25% / 现金 15%",
        "- 成本：佣金 3bp（最低 5 元）、滑点 20bp、免印花税",
        "",
        "| 指标 | 季度·100万 | 季度·3万 | 半年·3万 | 半年·1万 |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for name, key, is_pct in rows:
        cells = []
        for label in cases:
            value = cases[label][0]["metrics"].get(key)
            cells.append(pct(value) if is_pct else num(value))
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    cash_cells = [pct(cases[label][0]["avg_cash"]) for label in cases]
    lines.append("| 平均现金占比 | " + " | ".join(cash_cells) + " |")

    years = sorted(set(cases["季度·3万"][0]["result"].nav) | set(cases["季度·100万"][0]["result"].nav))
    lines += ["", "## 年度收益", "", "| 年度 | 季度·100万 | 季度·3万 | 半年·3万 |", "| --- | ---: | ---: | ---: |"]
    for year in sorted({str(day.year) for day in years}):
        cells = []
        for label in ("季度·100万", "季度·3万", "半年·3万"):
            cells.append(pct(yearly_returns(cases[label][0]["result"].nav).get(year)))
        lines.append(f"| {year} | " + " | ".join(cells) + " |")

    windows = [
        ("2021-01-01", "2023-12-31", "2021 — 2023"),
        ("2024-01-01", args.end, "2024 — 至今"),
    ]
    lines += ["", "## 分段年化", "", "| 区间 | 季度·100万 | 季度·3万 | 半年·3万 |", "| --- | ---: | ---: | ---: |"]
    for start_text, end_text, label in windows:
        s, e = date.fromisoformat(start_text), date.fromisoformat(end_text)
        cells = [
            pct(annualized_return(slice_nav(cases[key][0]["result"].nav, s, e)))
            for key in ("季度·100万", "季度·3万", "半年·3万")
        ]
        lines.append(f"| {label} | " + " | ".join(cells) + " |")

    out_dir = ROOT / args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    text = "\n".join(lines) + "\n"
    (out_dir / "comparison.md").write_text(text, encoding="utf-8")
    payload = {
        label: {
            "frequency": spec[1],
            "initial_cash": spec[2],
            "metrics": spec[0]["metrics"],
            "avg_cash": spec[0]["avg_cash"],
            "yearly": yearly_returns(spec[0]["result"].nav),
        }
        for label, spec in cases.items()
    }
    (out_dir / "comparison.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
