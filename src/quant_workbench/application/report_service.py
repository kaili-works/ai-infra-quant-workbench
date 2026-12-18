"""Markdown 报告生成（FR-RUN-004）。

只做排版，不重新计算任何数值；所有数据来自已保存的结果对象。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from datetime import date

from ..domain.portfolio.constraints import PortfolioResult
from ..domain.strategy import StrategyConfig
from .research_service import SelectionResult

_CAVEATS = (
    "本报告为研究辅助材料，不构成投资建议，也不代表未来收益。",
    "分数是同一日期、同一候选池内的相对排序，不能跨池子或跨日期直接比较。",
    "赛道归属来自主营构成匹配与人工复核，存在判断误差。",
)


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.2%}"


def _num(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def render_selection_report(
    strategy: StrategyConfig,
    as_of: date,
    selection: SelectionResult,
    portfolio: PortfolioResult,
    names: Mapping[str, str],
) -> str:
    track_tier = {track.track_id: track.tier.value for track in strategy.tracks.items}
    exclusions = Counter(selection.exclusions.values())

    lines: list[str] = [
        "# 选股结果",
        "",
        f"> 信号日：{as_of}　方案：{strategy.name}（v{strategy.version}）",
        "",
        "## 概览",
        "",
        f"- 有评分标的：{len(selection.scores)}",
        f"- 剔除标的：{len(selection.exclusions)}",
        f"- 目标持仓：{len(portfolio.weights)}",
        f"- 现金权重：{_pct(portfolio.cash_weight)}",
        "",
        "## 赛道配置与目标权重",
        "",
        "| 赛道 | 层级 | 目标权重 | 持仓数 |",
        "|---|---|---:|---:|",
    ]
    for track_id, weight in sorted(portfolio.track_weights.items()):
        lines.append(
            f"| {track_id} | {track_tier.get(track_id, '—')} | {_pct(weight)} | "
            f"{portfolio.track_holdings.get(track_id, 0)} |"
        )

    lines.extend(
        [
            "",
            "## 候选池（按目标权重）",
            "",
            "| 代码 | 名称 | 赛道 | 层级 | 纯度 | 综合分 | 目标权重 |",
            "|---|---|---|---|---:|---:|---:|",
        ]
    )
    ordered = sorted(
        selection.scores,
        key=lambda item: (-portfolio.weights.get(item, 0.0), -selection.scores[item], item),
    )
    for instrument_id in ordered:
        membership = selection.memberships.get(instrument_id)
        lines.append(
            f"| {instrument_id} | {names.get(instrument_id, '')} | "
            f"{membership.track_id if membership else '—'} | "
            f"{membership.tier.value if membership else '—'} | "
            f"{_pct(membership.purity) if membership else '—'} | "
            f"{selection.scores[instrument_id]:.4f} | "
            f"{_pct(portfolio.weights.get(instrument_id, 0.0))} |"
        )

    lines.extend(["", "## 剔除统计", "", "| 原因 | 数量 |", "|---|---:|"])
    for reason, count in sorted(exclusions.items(), key=lambda item: (-item[1], item[0])):
        lines.append(f"| {reason} | {count} |")

    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in _CAVEATS)
    for warning in portfolio.warnings:
        lines.append(f"- {warning}")
    lines.append("")
    return "\n".join(lines)


def render_backtest_report(
    strategy: StrategyConfig,
    run_id: str,
    start: date,
    end: date,
    metrics: Mapping[str, float | None],
    *,
    initial_cash: float,
    final_nav: float,
    benchmark_total: float | None,
    benchmark_label: str,
    trade_count: int,
    rejection_count: int,
    warning_count: int,
) -> str:
    lines: list[str] = [
        "# 回测报告",
        "",
        f"> 运行：`{run_id}`　方案：{strategy.name}（v{strategy.version}）",
        f"> 区间：{start} ~ {end}",
        "",
        "## 核心指标",
        "",
        "| 指标 | 数值 |",
        "|---|---:|",
        f"| 期初资金 | {initial_cash:,.0f} |",
        f"| 期末净值 | {final_nav:,.0f} |",
        f"| 累计收益 | {_pct(metrics.get('total_return'))} |",
        f"| 年化收益 | {_pct(metrics.get('annualized_return'))} |",
        f"| 年化波动 | {_pct(metrics.get('annualized_volatility'))} |",
        f"| 夏普比率 | {_num(metrics.get('sharpe'))} |",
        f"| 最大回撤 | {_pct(metrics.get('max_drawdown'))} |",
        f"| 卡玛比率 | {_num(metrics.get('calmar'))} |",
        f"| 年化单边换手 | {_num(metrics.get('annualized_turnover'))} |",
        f"| 成本占比 | {_pct(metrics.get('cost_ratio'))} |",
        f"| 交易笔数 | {trade_count} |",
        f"| 拒绝订单 | {rejection_count} |",
        f"| 警告 | {warning_count} |",
        "",
        "## 基准对比",
        "",
        "| 指标 | 数值 |",
        "|---|---:|",
        f"| 基准 | {benchmark_label} |",
        f"| 基准累计收益 | {_pct(benchmark_total)} |",
        f"| 超额年化 | {_pct(metrics.get('excess_annualized'))} |",
        f"| 超额年化（几何） | {_pct(metrics.get('excess_annualized_geometric'))} |",
        f"| 跟踪误差 | {_pct(metrics.get('tracking_error'))} |",
        f"| 信息比率 | {_num(metrics.get('information_ratio'))} |",
        "",
        "## 口径与局限",
        "",
        f"- 基准：{benchmark_label}；缺失外部指数时回退为策略股票池等权日再平衡。",
        "- 赛道归属使用当前名单回溯历史，存在前视与幸存者偏差；财务按公告日次日生效。",
        "- 夏普按无风险利率 2% 计算；超额年化同时给出算术与几何两种口径。",
        "- 调仓设 1% 不交易带，权重偏离小于带宽时不交易。",
        "- 涨跌停按开盘价是否触板判断，盘中触板不推断。",
        "- 历史回测不代表未来收益。",
        "",
    ]
    return "\n".join(lines)
