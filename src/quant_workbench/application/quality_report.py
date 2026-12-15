"""研究质量报告（M4）：因子诊断、样本外与压力测试的 Markdown 排版。

只做排版；所有数值来自服务层返回或已保存产物。
"""

from __future__ import annotations

from typing import Any

from ..domain.strategy import StrategyConfig
from .diagnostics_service import DiagnosticsResult
from .fund_service import FundMappingReport
from .holdings_service import HoldingsReport
from .overlay_service import OverlayResult
from .prosperity_compare import ProsperityComparison
from .prosperity_service import ProsperityBoard
from .risk_factor_service import RiskFactorResult
from .risk_service import RiskReport
from .tracking_service import TrackingReport
from .stress_service import StressResult
from .validation_service import ValidationResult
from .valuation_service import ValuationRiskResult


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.2%}"


def _num(value: float | None, digits: int = 3) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def render_diagnostics_report(
    strategy: StrategyConfig, run_id: str, result: DiagnosticsResult
) -> str:
    lines: list[str] = [
        "# 因子诊断报告",
        "",
        f"> 运行：`{run_id}`　方案：{strategy.name}（v{strategy.version}）",
        f"> 区间：{result.start} ~ {result.end}　调仓频率：{result.frequency}",
        f"> 有效截面：{len(result.signal_dates)} 个",
        "",
        "## 综合评分 IC",
        "",
        "| 指标 | 数值 |",
        "|---|---:|",
        f"| IC 均值 | {_num(result.composite['ic']['mean'], 4)} |",
        f"| IC 标准差 | {_num(result.composite['ic']['std'], 4)} |",
        f"| IR | {_num(result.composite['ic']['ir'])} |",
        f"| t 值 | {_num(result.composite['ic']['t_stat'], 2)} |",
        f"| IC>0 占比 | {_pct(result.composite['ic']['positive_ratio'])} |",
        f"| 早期 IC 均值 | {_num(result.composite['ic_early'], 4)} |",
        f"| 近期 IC 均值 | {_num(result.composite['ic_recent'], 4)} |",
        "",
        "## 单因子 IC",
        "",
        "| 因子 | 维度 | IC 均值 | IR | IC>0 | 覆盖率 | 早期 IC | 近期 IC | 观察 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for factor in result.factors.values():
        ic = factor["ic"]
        lines.append(
            f"| {factor['name']} | {factor['dimension']} | {_num(ic['mean'], 4)} | "
            f"{_num(ic['ir'])} | {_pct(ic['positive_ratio'])} | {_pct(factor['coverage'])} | "
            f"{_num(factor['ic_early'], 4)} | {_num(factor['ic_recent'], 4)} | "
            f"{'；'.join(factor['flags']) or '—'} |"
        )

    lines.extend(
        [
            "",
            "## 分组收益（按因子得分从低到高）",
            "",
            "| 因子 | Q1 | Q2 | Q3 | Q4 | Q5 | Q5-Q1 | 单调性 | 平均样本 | 平均换手 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for factor in result.factors.values():
        groups = factor["quintiles"]
        returns = groups["returns"]
        turnover = groups["turnover"]
        counts = [value for value in groups.get("counts", {}).values() if value is not None]
        average_count = sum(counts) / len(counts) if counts else None
        turnover_values = [value for value in turnover.values() if value is not None]
        average_turnover = (
            sum(turnover_values) / len(turnover_values) if turnover_values else None
        )
        lines.append(
            f"| {factor['name']} | "
            + " | ".join(_pct(returns.get(group)) for group in ("Q1", "Q2", "Q3", "Q4", "Q5"))
            + f" | {_pct(groups['q5_q1'])} | {_num(groups['monotonicity'])} | "
            f"{_num(average_count, 1)} | {_pct(average_turnover)} |"
        )

    lines.extend(
        [
            "",
            "## 因子消融（移除该因子后综合评分 IC 变化）",
            "",
            "| 因子 | 移除后 IC | 相对基准变化 |",
            "|---|---:|---:|",
        ]
    )
    for item in result.ablation:
        lines.append(
            f"| {item['name']} | {_num(item['ic_mean_without'], 4)} | "
            f"{_num(item['delta'], 4)} |"
        )
    if any(item.get("note") for item in result.ablation):
        lines.append("")
        for item in result.ablation:
            if item.get("note"):
                lines.append(f"- {item['name']}：{item['note']}")

    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in result.caveats)
    lines.append("")
    return "\n".join(lines)


def render_validation_report(
    strategy: StrategyConfig, run_id: str, result: ValidationResult
) -> str:
    lines: list[str] = [
        "# 样本外与参数敏感性报告",
        "",
        f"> 运行：`{run_id}`　方案：{strategy.name}（v{strategy.version}）",
        "",
        "## 训练 / 验证 / 测试",
        "",
        "| 区间 | 角色 | 起止 | 累计收益 | 年化 | 夏普 | 最大回撤 | 信息比率 |",
        "|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for row in result.splits:
        metrics = row["metrics"] or {}
        lines.append(
            f"| {row['name']} | {row['role']} | {row['start']} ~ {row['end']} | "
            f"{_pct(metrics.get('total_return'))} | {_pct(metrics.get('annualized_return'))} | "
            f"{_num(metrics.get('sharpe'), 2)} | {_pct(metrics.get('max_drawdown'))} | "
            f"{_num(metrics.get('information_ratio'), 2)} |"
        )

    lines.extend(
        [
            "",
            "## 参数敏感性（所有试验）",
            "",
            "| 试验 | 参数 | 年化 | 夏普 | 最大回撤 | 信息比率 | 年化单边换手 |",
            "|---|---|---:|---:|---:|---:|---:|",
        ]
    )
    for trial in result.trials:
        if trial["parameter"] is None:
            parameter = "参数"
            value = "基线"
        else:
            parameter = trial["parameter"]
            value = f"{trial['value']:g}" if trial["value"] is not None else "—"
        lines.append(
            f"| {trial['label']} | {parameter}={value} | "
            f"{_pct(trial['annualized_return'])} | {_num(trial['sharpe'], 2)} | "
            f"{_pct(trial['max_drawdown'])} | {_num(trial['information_ratio'], 2)} | "
            f"{_num(trial['annualized_turnover'], 2)} |"
        )

    lines.extend(
        [
            "",
            "## Walk-forward（仅选择 top_n）",
            "",
            "| 年份 | 选中参数 | 历史夏普 | 样本外收益 | 基准收益 | 超额 |",
            "|---|---|---:|---:|---:|---:|",
        ]
    )
    for window in result.walk_forward:
        lines.append(
            f"| {window['year']} | {window['selected']} | "
            f"{_num(window['in_sample_sharpe'], 2)} | {_pct(window['oos_return'])} | "
            f"{_pct(window['benchmark_return'])} | {_pct(window['excess'])} |"
        )
    if result.aggregate:
        lines.extend(
            [
                "",
                f"样本外累计收益 {_pct(result.aggregate.get('total_return'))}，"
                f"年化 {_pct(result.aggregate.get('annualized_return'))}，"
                f"正收益窗口 {result.aggregate.get('positive_windows')}/"
                f"{result.aggregate.get('windows')}。",
            ]
        )
    else:
        lines.extend(["", "有效窗口不足，未生成 walk-forward 汇总。"])

    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in result.caveats)
    lines.append("")
    return "\n".join(lines)


def render_stress_report(result: StressResult) -> str:
    lines: list[str] = [
        "# 压力测试报告",
        "",
        f"> 回测运行：`{result.backtest_run_id}`　目标权重来源：`{result.selection_run_id}`",
        "",
        "## 历史阶段（实际数据）",
        "",
        "| 情景 | 区间 | 收益 | 最大回撤 | 基准收益 | 恢复交易日 | 样本日 |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for row in result.historical:
        lines.append(
            f"| {row['name']} | {row['start']} ~ {row['end']} | {_pct(row['return'])} | "
            f"{_pct(row['max_drawdown'])} | {_pct(row['benchmark_return'])} | "
            f"{row['recovery_days'] if row['recovery_days'] is not None else '未恢复'} | "
            f"{row['observations']} |"
        )

    var = result.var
    lines.extend(
        [
            "",
            "## 尾部风险（VaR / CVaR）",
            "",
            "| 方法 | 置信度 | 样本 | VaR | CVaR | 区间 |",
            "|---|---:|---:|---:|---:|---|",
            f"| 历史模拟 | {var.get('confidence', 0):.0%} | {var.get('observations')} | "
            f"{_pct(var.get('historical_var'))} | {_pct(var.get('historical_cvar'))} | "
            f"{var.get('start')} ~ {var.get('end')} |",
            f"| 正态假设 | {var.get('confidence', 0):.0%} | {var.get('observations')} | "
            f"{_pct(var.get('normal_var'))} | {_pct(var.get('normal_cvar'))} | "
            f"{var.get('start')} ~ {var.get('end')} |",
            "",
            "## 假设情景（非实际历史）",
            "",
            "| 情景 | 组合冲击 | 冲击假设 |",
            "|---|---:|---|",
        ]
    )
    for scenario in result.scenarios:
        shocks = "；".join(
            f"{track} {value:+.0%}" for track, value in sorted(scenario["shocks"].items())
        )
        lines.append(f"| {scenario['name']} | {_pct(scenario['impact'])} | {shocks} |")

    lines.extend(["", "| 暴露 | 目标权重 |", "|---|---:|"])
    for track, weight in sorted(result.exposures.items()):
        lines.append(f"| {track} | {_pct(weight)} |")

    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in result.caveats)
    lines.append("")
    return "\n".join(lines)


def render_holdings_report(run_id: str, report: HoldingsReport) -> str:
    lines: list[str] = [
        "# 持仓复盘报告",
        "",
        f"> 运行：`{run_id}`　数据时点：{report.as_of}　行情日期：{report.price_date or '—'}",
        "",
        "## 组合概览",
        "",
        "| 指标 | 数值 |",
        "|---|---:|",
        f"| 持仓数 | {len(report.positions)} |",
        f"| 已清仓标的 | {len(report.closed_positions)} |",
        f"| 持仓成本 | {_money(report.total_cost)} |",
        f"| 持仓市值 | {_money(report.market_value)} |",
        f"| 浮动盈亏 | {_money(report.unrealized_pnl)} |",
        f"| 已实现盈亏 | {_money(report.realized_pnl)} |",
        "",
        "## 持仓明细",
        "",
        "| 代码 | 名称 | 数量 | 成本价 | 现价 | 市值 | 权重 | 赛道 | 浮动盈亏 |",
        "|---|---|---:|---:|---:|---:|---:|---|---:|",
    ]
    for item in report.positions:
        lines.append(
            f"| {item.instrument_id} | {item.name} | {item.quantity:,.0f} | "
            f"{_num(item.average_cost, 4)} | "
            f"{'—' if item.price is None else _num(item.price, 4)} | "
            f"{_money(item.market_value)} | {_pct(item.weight)} | "
            f"{item.track_id} | {_money(item.unrealized_pnl)} |"
        )

    lines.extend(
        [
            "",
            "## 赛道暴露",
            "",
            "| 赛道 | 权重 |",
            "|---|---:|",
        ]
    )
    for track, weight in report.track_exposure.items():
        lines.append(f"| {track} | {_pct(weight)} |")

    lines.extend(["", "## 板块暴露", "", "| 板块 | 权重 |", "|---|---:|"])
    for board, weight in report.board_exposure.items():
        lines.append(f"| {board} | {_pct(weight)} |")

    if report.diff is not None:
        lines.extend(
            [
                "",
                "## 与模型组合差异",
                "",
                f"> 对照选股运行：`{report.diff.selection_run_id}`　"
                f"重合权重 {_pct(report.diff.overlap_weight)}　"
                f"单边偏离 {_pct(report.diff.tracking_diff)}　"
                f"模型现金 {_pct(report.diff.model_cash)}",
                "",
                "| 代码 | 名称 | 模型权重 | 持仓权重 | 差异 | 状态 |",
                "|---|---|---:|---:|---:|---|",
            ]
        )
        for row in report.diff.rows:
            lines.append(
                f"| {row.instrument_id} | {row.name} | {_pct(row.model_weight)} | "
                f"{_pct(row.holding_weight)} | {row.delta:+.2%} | {row.status} |"
            )

    lines.extend(["", "## 风险提示", ""])
    if report.alerts:
        lines.extend(f"- [{item.level.upper()}] {item.message}" for item in report.alerts)
    else:
        lines.append("- 暂无自动提示。")

    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in report.caveats)
    lines.append("")
    return "\n".join(lines)


def _money(value: float | None) -> str:
    return "—" if value is None else f"{value:,.2f}"


def _pp(value: float | None) -> str:
    """财务源数据已是百分点（25.0 表示 25%），不再乘 100。"""
    return "—" if value is None else f"{value:.1f}%"


def render_risk_factor_report(run_id: str, result: RiskFactorResult) -> str:
    lines: list[str] = [
        "# 风险因子诊断",
        "",
        f"> 运行：`{run_id}`　区间：{result.start} ~ {result.end}　"
        f"频率：{result.frequency}　信号日：{len(result.signal_dates)} 个",
        "> 只做诊断，不进入默认选股评分；赛道归属仍有前视/幸存者偏差。",
        "",
        "## 指标",
        "",
        "| 因子 | 覆盖率 | IC 均值 | IC IR | IC>0 | Q1 收益 | Q5 收益 | Q5-Q1 | 观测数 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in result.factors:
        lines.append(
            f"| {item.name} | {_pct(item.coverage)} | {_num(item.ic_mean, 4)} | "
            f"{_num(item.ic_ir, 3)} | {_pct(item.positive_ratio)} | "
            f"{_pct(item.q1_return)} | {_pct(item.q5_return)} | "
            f"{_pct(item.spread)} | {item.observations} |"
        )
    lines.extend(
        [
            "",
            "## 解读",
            "",
            "- 盈利稳定性：原始值越高表示盈利波动越小；Q5 为最稳定组，IC 为正说明稳定组后续收益更高。",
            "- 下行波动：原始值越高表示下跌波动越大；Q5 为最高波动组，IC 为负说明高波动组后续收益更差。",
            "- IC 仅代表这段样本的相对排序能力，不等于可交易收益；分组收益未剔除涨跌停、停牌和成本。",
            "",
            "## 口径与局限",
            "",
        ]
    )
    lines.extend(f"- {item}" for item in result.caveats)
    lines.append("")
    return "\n".join(lines)


def render_overlay_report(
    run_id: str, strategy: StrategyConfig, result: OverlayResult
) -> str:
    title = "# 下行波动门槛验证" if result.rolling_rows else "# 风险叠加 what-if 回测"
    lines: list[str] = [
        title,
        "",
        f"> 运行：`{run_id}`　方案：{strategy.name}（v{strategy.version}）",
        f"> 区间：{result.start} ~ {result.end}　频率：{result.frequency}　"
        f"调仓 {result.rebalances} 次",
        f"> 阈值：极端估值 ≥{result.extreme_percentile:.0%}，"
        f"下行波动 ≥{result.downside_quantile:.0%} 分位",
        "> 只改变目标组合的剔除与权重调制，不改默认配置，也不生成交易指令。",
        "",
        "## 变体对比",
        "",
        "| 变体 | 年化 | 相对基线 | 最大回撤 | 相对基线 | 夏普 | 信息比率 | "
        "年化单边换手 | 影响持仓次数 | 平均每次影响 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in result.rows:
        lines.append(
            f"| {row.label} | {_pct(row.annualized_return)} | "
            f"{_signed_pct(row.delta_annualized)} | {_pct(row.max_drawdown)} | "
            f"{_signed_pct(row.delta_max_drawdown)} | {_num(row.sharpe, 2)} | "
            f"{_num(row.information_ratio, 2)} | {_num(row.annualized_turnover, 2)} | "
            f"{row.affected_events} | {_num(row.average_affected, 2)} |"
        )

    lines.extend(
        [
            "",
            "## 全期结论" if result.rolling_rows else "## 结论",
            "",
            result.takeaway or "—",
            "",
        ]
    )

    if result.rolling_rows:
        lines.extend(
            [
                "## 滚动起点验证",
                "",
                "| 窗口 | 起止 | 基线年化 | 门槛年化 | 年化差 | 基线回撤 | 门槛回撤 | 回撤差 | "
                "基线超额 | 门槛超额 | 超额差 |",
                "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for row in result.rolling_rows:
            lines.append(_slice_table_row(row))

    if result.split_rows:
        lines.extend(
            [
                "",
                "## 样本外分段",
                "",
                "| 分段 | 角色 | 起止 | 基线年化 | 门槛年化 | 年化差 | 基线回撤 | 门槛回撤 | "
                "回撤差 | 基线超额 | 门槛超额 | 超额差 |",
                "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for row in result.split_rows:
            lines.append(_slice_table_row(row, with_role=True))

    if result.verdict:
        lines.extend(["", "## 验证结论", "", result.verdict])

    lines.extend(["", "## 变体说明", ""])
    for row in result.rows:
        lines.append(f"- **{row.label}**：{row.note}")
    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in result.caveats)
    lines.append("")
    return "\n".join(lines)


def _signed_pct(value: float | None) -> str:
    return "—" if value is None else f"{value:+.2%}"


def _slice_table_row(row: dict[str, Any], *, with_role: bool = False) -> str:
    period = f"{row['start']} ~ {row['end']}"
    cells = [
        row["label"],
        row["role"] if with_role else period,
        _pct(row.get("baseline_annualized")),
        _pct(row.get("gate_annualized")),
        _signed_pct(row.get("delta_annualized")),
        _pct(row.get("baseline_max_drawdown")),
        _pct(row.get("gate_max_drawdown")),
        _signed_pct(row.get("delta_max_drawdown")),
        _pct(row.get("baseline_excess")),
        _pct(row.get("gate_excess")),
        _signed_pct(row.get("delta_excess")),
    ]
    if with_role:
        cells.insert(2, period)
    return "| " + " | ".join(cells) + " |"


def render_valuation_report(run_id: str, result: ValuationRiskResult) -> str:
    coverage = (
        None if result.total_weight <= 0 else result.covered_weight / result.total_weight
    )
    lines: list[str] = [
        "# 估值风险诊断（PE/PB 历史分位）",
        "",
        f"> 运行：`{run_id}`　选股运行：`{result.selection_run_id}`　数据时点：{result.as_of}",
        f"> 阈值：观察 {result.watch_percentile:.0%}，极端 {result.extreme_percentile:.0%}；"
        f"最少 {result.min_observations} 个季度观测",
        "> 只做诊断，不改写默认评分、目标权重或生成交易指令。",
        "",
        "## 组合暴露",
        "",
        "| 指标 | 数值 |",
        "|---|---:|",
        f"| 持仓权重合计 | {_pct(result.total_weight)} |",
        f"| 估值分位覆盖权重 | {_pct(result.covered_weight)}（{_pct(coverage)}） |",
        f"| PE 加权历史分位 | {_pct(result.pe_weighted_percentile)} |",
        f"| PB 加权历史分位 | {_pct(result.pb_weighted_percentile)} |",
        f"| 高估持仓权重（≥{result.watch_percentile:.0%}） | "
        f"{_pct(result.high_valuation_weight)} |",
        f"| 极端估值权重（≥{result.extreme_percentile:.0%}） | "
        f"{_pct(result.extreme_valuation_weight)} |",
        "",
        "## 风险提示",
        "",
    ]
    if result.alerts:
        for item in result.alerts:
            lines.append(f"- [{item['level'].upper()}] {item['message']}")
    else:
        lines.append("- 暂无自动提示。")

    lines.extend(
        [
            "",
            "## 持仓估值",
            "",
            "| 代码 | 名称 | 赛道 | 权重 | PE(TTM) | PE 分位 | PB | PB 分位 | 标记 |",
            "|---|---|---|---:|---:|---:|---:|---:|---|",
        ]
    )
    for item in result.rows:
        lines.append(
            f"| {item.instrument_id} | {item.name} | {item.track_id or '—'} | "
            f"{_pct(item.weight)} | {_num(item.pe_ttm, 2)} | "
            f"{_pct(item.pe_percentile)} | {_num(item.pb, 2)} | "
            f"{_pct(item.pb_percentile)} | {_flag_label(item.flag)} |"
        )

    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in result.caveats)
    lines.append("")
    return "\n".join(lines)


def _flag_label(flag: str) -> str:
    return {
        "extreme": "极端估值",
        "watch": "高估观察",
        "normal": "正常",
        "insufficient": "样本不足",
    }.get(flag, flag)


def render_fund_mapping_report(run_id: str, report: FundMappingReport) -> str:
    lines: list[str] = [
        "# 基金映射（A 股一期）",
        "",
        f"> 运行：`{run_id}`　数据时点：{report.as_of}　"
        f"对照选股：`{report.selection_run_id or '—'}`",
        "> 基金持仓无真实公告日，可用日为推断值；季度披露通常只有前十大。",
        "",
        "## 概览",
        "",
        "| 指标 | 数值 |",
        "|---|---:|",
        f"| 基金数 | {len(report.rows)} |",
        f"| 持仓行 | {report.holdings_rows} |",
        f"| 平均披露覆盖 | {_pct(report.average_disclosed)} |",
        f"| 低置信基金 | {report.low_confidence} |",
        "",
        "## 基金列表",
        "",
        "| 代码 | 名称 | 类型 | 映射报告期 | 最近披露 | 可用日 | 披露类型 | 披露覆盖 | "
        "A股覆盖 | 赛道覆盖 | 模型重合 | 置信度 |",
        "|---|---|---|---|---|---|---|---:|---:|---:|---:|---|",
    ]
    for item in report.rows:
        lines.append(
            f"| {item.fund_code} | {item.name} | {item.fund_type} | {item.report_period} | "
            f"{item.latest_report_period} | {item.available_date} | {item.coverage_label} | "
            f"{_pct(item.disclosed_weight)} | "
            f"{_pct(item.a_share_weight)} | {_pct(item.track_weight)} | "
            f"{_pct(item.model_overlap)} | {item.confidence} |"
        )

    lines.extend(["", "## 重点持仓", ""])
    for item in report.rows[:10]:
        lines.append(f"### {item.name}（{item.fund_code}）")
        lines.append("")
        if not item.top_holdings:
            lines.append("- 没有可展示的持仓。")
            lines.append("")
            continue
        for holding in item.top_holdings:
            flag = "海外" if holding.get("is_global") else holding.get("track_id") or "A股"
            lines.append(
                f"- {holding['instrument_id']} {holding['name']}："
                f"{_pct(holding['weight'])}（{flag}）"
            )
        lines.append("")

    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in report.caveats)
    lines.append("")
    return "\n".join(lines)


def render_risk_report(run_id: str, report: RiskReport) -> str:
    summary = report.to_dict()["summary"]
    lines: list[str] = [
        "# 风险监控（日批）",
        "",
        f"> 运行：`{run_id}`　数据时点：{report.as_of}　事件窗口：{report.days} 天",
        "> 快变量只触发风险复评，不直接改写评分或生成交易指令。",
        "",
        "## 概览",
        "",
        "| 指标 | 数值 |",
        "|---|---:|",
        f"| 事件 | {summary['events']} |",
        f"| 未复核 | {summary['unreviewed']} |",
        f"| 风险/关注事件 | {summary['risk_events']} |",
        f"| 人工评分项 | {summary['scorecard']} |",
        f"| 覆盖主题 | {summary['themes']} |",
        "",
        "## 风险提示",
        "",
    ]
    if report.alerts:
        lines.extend(f"- [{item.level.upper()}] {item.message}" for item in report.alerts)
    else:
        lines.append("- 暂无自动提示。")

    lines.extend(
        [
            "",
            "## 快变量事件",
            "",
            "| 日期 | 类型 | 级别 | 已复核 | 标题 | 关联标的 | 来源 |",
            "|---|---|---|---|---|---|---|",
        ]
    )
    for item in report.events[:200]:
        lines.append(
            f"| {item['event_date']} | {item['event_type']} | {item['level']} | "
            f"{'是' if item['reviewed'] else '否'} | {item['title']} | "
            f"{item['related_instruments'] or '—'} | {item['source']} |"
        )

    lines.extend(
        [
            "",
            "## 慢变量评分卡",
            "",
            "| 主题 | 范围 | 赛道 | 评分 | 方向 | 日期 | 来源 | 证据 |",
            "|---|---|---|---:|---|---|---|---|",
        ]
    )
    for item in report.scorecard:
        lines.append(
            f"| {item['theme']} | {item['scope']} | {item['track_id'] or '—'} | "
            f"{float(item['score']):.1f} | {item['direction']:+d} | {item['as_of']} | "
            f"{item['source']} | {item['evidence'] or '—'} |"
        )

    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in report.caveats)
    lines.append("")
    return "\n".join(lines)


def render_tracking_report(run_id: str, report: TrackingReport) -> str:
    titles = {
        "daily": "日度简报",
        "weekly": "周度复盘",
        "rebalance": "调仓专项",
    }
    lines: list[str] = [
        f"# {titles.get(report.report_type, '定期追踪')}",
        "",
        f"> 运行：`{run_id}`　数据时点：{report.as_of}　行情日期：{report.price_date or '—'}",
        f"> 基线：{report.baseline_source}（{report.baseline_date}）　"
        f"本期：`{report.current_run_id}`（{report.current_date}）",
        f"> 不交易带：{report.band:.2%}　名义本金：{report.notional:,.0f}",
        "",
        "## 摘要",
        "",
        "| 指标 | 数值 |",
        "|---|---:|",
        f"| 调仓记录 | {len(report.rows)} 条 |",
        f"| 严格目标单边换手 | {_pct(report.turnover_strict)} |",
        f"| 不交易带后单边换手 | {_pct(report.turnover_banded)} |",
        f"| 估算交易成本 | {_money(report.cost_estimate)} |",
        f"| 带宽后现金权重 | {_pct(report.cash_banded)} |",
        f"| 整手约束转现金 | {_money(report.lot_cash_amount)}"
        f"（占本金 {_pct(report.lot_cash_ratio)}） |",
        f"| 最新财务期 | {report.fundamental_period or '—'} |",
        "",
        "## 调仓清单",
        "",
        "| 代码 | 名称 | 类型 | 赛道 | 上期 | 本期 | 目标 | 差异 | 动作 | 价格 | 模拟数量 | 模拟金额 | 1手占比 | 可执行性 |",
        "|---|---|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---|",
    ]
    for item in report.rows:
        if item.price is None:
            quantity_text = amount_text = "—"
        elif item.quantity is None:
            quantity_text = amount_text = "不足1手"
        else:
            quantity_text = f"{item.quantity:+,}"
            amount_text = _money(item.amount)
        lines.append(
            f"| {item.instrument_id} | {item.name} | {item.asset_type or '股票'} | "
            f"{item.track_id or '—'} | "
            f"{_pct(item.baseline_weight)} | {_pct(item.current_weight)} | "
            f"{_pct(item.target_weight)} | {item.delta:+.2%} | {item.action} | "
            f"{_num(item.price, 3)} | {quantity_text} | {amount_text} | "
            f"{_pct(item.lot_ratio)} | {item.executability or '—'} |"
        )

    lines.extend(["", "## 风险提示", ""])
    if report.alerts:
        lines.extend(f"- [{item.level.upper()}] {item.message}" for item in report.alerts)
    else:
        lines.append("- 暂无自动提示。")

    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in report.caveats)
    lines.append("")
    return "\n".join(lines)


def render_prosperity_report(run_id: str, board: ProsperityBoard) -> str:
    lines: list[str] = [
        "# 赛道景气度看板",
        "",
        f"> 运行：`{run_id}`　数据时点：{board.as_of}　行情日期：{board.price_date or '—'}",
        "> 本看板只做描述性展示，不改写赛道权重，也不生成交易指令。",
        "",
        "## 赛道指标",
        "",
        "| 赛道 | 层级 | 成员 | 报告期 | 营收增速 | 净利增速 | 毛利率 | 毛利率变化 | ROE | "
        "盈利收益率 | 估值分位 | 20日动量 | 60日动量 | 成交额占比 | 拥挤度 |",
        "|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in board.tracks:
        lines.append(
            f"| {item.name} | {item.tier} | {item.members} | {item.report_period or '—'} | "
            f"{_pp(item.revenue_yoy)} | {_pp(item.net_profit_yoy)} | {_pp(item.gross_margin)} | "
            f"{_pp(item.gross_margin_delta)} | {_pp(item.roe)} | {_pct(item.earnings_yield)} | "
            f"{_pct(item.valuation_percentile)} | {_pct(item.momentum_20d)} | "
            f"{_pct(item.momentum_60d)} | {_pct(item.turnover_share)} | "
            f"{_pct(item.crowding)} |"
        )

    lines.extend(["", "## 人工观察", ""])
    has_notes = False
    for item in board.tracks:
        if not item.notes:
            continue
        has_notes = True
        lines.append(f"### {item.name}")
        lines.append("")
        for note in item.notes:
            value = (
                ""
                if note.get("value") is None
                else f"{note['value']:g}{note.get('unit') or ''}"
            )
            lines.append(
                f"- {note['item']}：{value or '人工记录'}　"
                f"（{note['as_of']}，{note.get('source') or 'manual'}）"
                + (f"　{note['note']}" if note.get("note") else "")
            )
        lines.append("")
    if not has_notes:
        lines.append("- 暂无人工观察记录。")

    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in board.caveats)
    lines.append("")
    return "\n".join(lines)


def render_prosperity_comparison_report(
    run_id: str, comparison: ProsperityComparison
) -> str:
    counts = comparison.counts()
    lines: list[str] = [
        "# 赛道景气度季度简报",
        "",
        f"> 本期：`{run_id}`（{comparison.current_as_of}）　"
        f"上期：`{comparison.baseline_run_id or '—'}`（{comparison.baseline_as_of or '—'}）",
        f"> 信号：改善 {counts.get('改善', 0)}　恶化 {counts.get('恶化', 0)}　"
        f"过热 {counts.get('过热', 0)}　平稳 {counts.get('平稳', 0)}",
        "> 简报只做跨期描述，不改写赛道权重，也不生成交易指令。",
        "",
        "## 信号分组",
        "",
    ]
    for signal in ("过热", "恶化", "改善"):
        members = [item for item in comparison.changes if item.signal == signal]
        if not members:
            lines.append(f"- {signal}：无")
            continue
        lines.append(f"- {signal}：" + "、".join(item.name for item in members))
    lines.extend(
        [
            "",
            "## 赛道变化",
            "",
            "| 赛道 | 层级 | 营收增速 | 变化 | 净利增速 | 变化 | 毛利率 | 变化 | "
            "估值分位 | 变化 | 拥挤度 | 变化 | 名次 | 信号 |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|",
        ]
    )
    for item in comparison.changes:
        lines.append(
            f"| {item.name} | {item.tier} | "
            f"{_pp(item.after.get('revenue_yoy'))} | {_signed_pp(item.deltas.get('revenue_yoy'))} | "
            f"{_pp(item.after.get('net_profit_yoy'))} | {_signed_pp(item.deltas.get('net_profit_yoy'))} | "
            f"{_pp(item.after.get('gross_margin'))} | {_signed_pp(item.deltas.get('gross_margin'))} | "
            f"{_pct(item.after.get('valuation_percentile'))} | "
            f"{_signed_pct(item.deltas.get('valuation_percentile'))} | "
            f"{_pct(item.after.get('crowding'))} | {_signed_pct(item.deltas.get('crowding'))} | "
            f"{_rank_text(item.rank_before, item.rank_after)} | {item.signal} |"
        )
    lines.extend(["", "## 赛道口径变化", ""])
    if comparison.added or comparison.removed:
        if comparison.added:
            lines.append("- 新增：" + "、".join(comparison.added))
        if comparison.removed:
            lines.append("- 退出：" + "、".join(comparison.removed))
    else:
        lines.append("- 两期赛道一致。")
    lines.extend(["", "## 人工观察（本期）", ""])
    if comparison.notes:
        for note in comparison.notes:
            value = (
                ""
                if note.get("value") is None
                else f"{note['value']:g}{note.get('unit') or ''}"
            )
            lines.append(
                f"- {note.get('track_id') or ''} {note['item']}：{value or '人工记录'}　"
                f"（{note['as_of']}，{note.get('source') or 'manual'}）"
            )
    else:
        lines.append("- 本期没有人工观察记录。")
    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in comparison.caveats)
    lines.append("")
    return "\n".join(lines)


def _signed_pp(value: float | None) -> str:
    return "—" if value is None else f"{value:+.1f}pp"


def _signed_pct(value: float | None) -> str:
    return "—" if value is None else f"{value:+.2%}"


def _rank_text(before: int | None, after: int | None) -> str:
    if before is None or after is None:
        return "—"
    shift = before - after
    if shift == 0:
        return f"{after}（持平）"
    return f"{before}→{after}（{shift:+d}）"
