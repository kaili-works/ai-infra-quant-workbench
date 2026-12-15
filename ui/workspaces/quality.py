"""研究质量页：因子诊断、样本外与敏感性、压力测试（M4）。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from quant_workbench.application.diagnostics_service import run_diagnostics_and_archive
from quant_workbench.application.export_service import read_report
from quant_workbench.application.stress_service import run_stress_and_archive
from quant_workbench.application.validation_service import run_validation_and_archive
from quant_workbench.domain.strategy import ConfigError
from quant_workbench.infrastructure.config import load_strategy_config

from . import common, etf_quality, fund_map, global_map, overlay, risk, risk_factors, valuation

_TRACK_ORDER = (
    "semiconductor_equipment",
    "optical_module",
    "idc_compute",
    "power_cooling",
)


def render(repo, db_path: str) -> None:
    common.page_head(
        "06 / QUALITY",
        "研究质量",
        "从因子有效性、策略稳定性、风险抗性三个维度检查组合。",
    )
    notice = st.session_state.pop("quality_notice", None)
    if notice:
        st.info(notice)
    (
        diag_tab,
        validation_tab,
        stress_tab,
        fund_tab,
        global_tab,
        etf_tab,
        risk_tab,
        risk_factor_tab,
        valuation_tab,
        overlay_tab,
    ) = st.tabs(
        [
            "因子诊断",
            "样本外与敏感性",
            "压力测试",
            "基金映射",
            "全球映射",
            "基金质量与归因",
            "风险监控",
            "风险因子",
            "估值风险",
            "风险叠加",
        ]
    )
    with diag_tab:
        _diagnostics(repo)
    with validation_tab:
        _validation(repo)
    with stress_tab:
        _stress(repo)
    with fund_tab:
        fund_map.render_tab(repo)
    with global_tab:
        global_map.render_tab(repo)
    with etf_tab:
        etf_quality.render_tab(repo)
    with risk_tab:
        risk.render_tab(repo)
    with risk_factor_tab:
        risk_factors.render_tab(repo)
    with valuation_tab:
        valuation.render_tab(repo)
    with overlay_tab:
        overlay.render_tab(repo)


def _diagnostics(repo) -> None:
    options = common.config_options()
    columns = st.columns([1.8, 0.85, 0.85, 0.75, 1.4, 1.3], vertical_alignment="bottom")
    config_path = columns[0].selectbox(
        "方案",
        options,
        index=options.index(common.default_config_path(options)),
        format_func=common.config_label,
        key="q_diag_config",
    )
    start = columns[1].date_input("开始", value=date(2021, 1, 1), key="q_diag_start")
    end = columns[2].date_input("结束", value=date.today(), key="q_diag_end")
    frequency = columns[3].selectbox(
        "频率", ["monthly", "quarterly"], key="q_diag_freq"
    )
    if columns[5].button("运行因子诊断", type="primary", key="q_diag_run"):
        try:
            strategy = load_strategy_config(common.ROOT / config_path)
        except ConfigError as exc:
            st.error(str(exc))
            return
        with st.spinner("正在计算逐期 IC、分组与消融…"):
            outcome = run_diagnostics_and_archive(
                repo,
                strategy,
                start,
                end,
                common.ROOT / "output" / "diagnostics",
                frequency=frequency,
                strategy_source=config_path,
            )
        if common.show_outcome(outcome):
            st.session_state["diag_run_id"] = outcome.run_id
            st.success(f"诊断完成：{outcome.run_id}")
        else:
            st.session_state.pop("diag_run_id", None)

    record = _select_run(
        repo, "diagnostics", "diag_run_id", "诊断运行", column=columns[4]
    )
    if record is None:
        st.info("还没有因子诊断记录。")
        return
    out_dir = Path(record["output_dir"])
    payload = _read_json(out_dir / "diagnostics.json")
    if not payload:
        st.warning("诊断结果文件缺失或损坏")
        common.render_log(out_dir)
        return

    composite = payload.get("composite", {})
    ic = composite.get("ic", {})
    common.metric_strip(
        [
            {"label": "综合 IC 均值", "value": common.format_value(ic.get("mean"), 4)},
            {"label": "IR", "value": common.format_value(ic.get("ir"), 3)},
            {"label": "t 值", "value": common.format_value(ic.get("t_stat"), 2)},
            {
                "label": "IC>0 占比",
                "value": common.format_pct(ic.get("positive_ratio")),
                "tone": "pos",
            },
        ]
    )
    st.caption(
        f"区间 {payload.get('start')} ~ {payload.get('end')}，"
        f"有效截面 {len(payload.get('signal_dates', []))} 个，"
        f"频率 {payload.get('frequency')}"
    )

    factors = payload.get("factors", {})

    selected = st.selectbox(
        "查看因子", list(factors), format_func=lambda key: factors[key].get("name", key),
        key="q_diag_factor",
    )
    chart_left, chart_right = st.columns(2)
    series = (payload.get("ic_series") or {}).get(selected, {})
    with chart_left:
        if series:
            frame = pd.DataFrame(
                {"date": pd.to_datetime(list(series)), "ic": list(series.values())}
            ).sort_values("date")
            figure = go.Figure(
                go.Scatter(x=frame["date"], y=frame["ic"], mode="lines+markers")
            )
            figure.update_layout(title="逐期 IC", yaxis_range=[-1, 1])
            st.plotly_chart(common.style_figure(figure, 280), use_container_width=True, theme=None)
        else:
            st.caption("该运行没有保存逐期 IC 序列")
    with chart_right:
        groups = (factors.get(selected) or {}).get("quintiles", {}).get("returns", {})
        if groups:
            figure = go.Figure(
                go.Bar(
                    x=list(groups),
                    y=[value if value is not None else 0 for value in groups.values()],
                )
            )
            figure.update_layout(title="分组平均前向收益", yaxis_tickformat=".2%")
            st.plotly_chart(common.style_figure(figure, 280), use_container_width=True, theme=None)

    common.section_label("// 因子明细")
    factor_rows = []
    for factor_id, factor in factors.items():
        factor_ic = factor.get("ic", {})
        factor_rows.append(
            {
                "因子": factor.get("name", factor_id),
                "维度": factor.get("dimension", ""),
                "IC 均值": factor_ic.get("mean"),
                "IR": factor_ic.get("ir"),
                "IC>0": factor_ic.get("positive_ratio"),
                "覆盖率": factor.get("coverage"),
                "早期 IC": factor.get("ic_early"),
                "近期 IC": factor.get("ic_recent"),
                "观察": "；".join(factor.get("flags", [])) or "—",
            }
        )
    st.dataframe(
        pd.DataFrame(factor_rows),
        hide_index=True,
        use_container_width=True,
        column_config={
            "IC 均值": st.column_config.NumberColumn(format="%.4f"),
            "IR": st.column_config.NumberColumn(format="%.3f"),
            "IC>0": st.column_config.NumberColumn(format="percent"),
            "覆盖率": st.column_config.NumberColumn(format="percent"),
            "早期 IC": st.column_config.NumberColumn(format="%.4f"),
            "近期 IC": st.column_config.NumberColumn(format="%.4f"),
        },
    )

    track_mix = (factors.get(selected) or {}).get("quintiles", {}).get("tracks", {})
    counts = (factors.get(selected) or {}).get("quintiles", {}).get("counts", {})
    if track_mix:
        with st.expander("分组赛道分布与样本数"):
            rows = []
            for group in ("Q1", "Q2", "Q3", "Q4", "Q5"):
                row = {"分组": group, "平均样本": counts.get(group)}
                for track, share in (track_mix.get(group) or {}).items():
                    row[track] = share
                rows.append(row)
            st.dataframe(
                pd.DataFrame(rows),
                hide_index=True,
                use_container_width=True,
                column_config={
                    "平均样本": st.column_config.NumberColumn(format="%.1f"),
                },
            )

    ablation = pd.DataFrame(payload.get("ablation", []))
    if not ablation.empty:
        st.caption("因子消融：移除该因子后的综合 IC 与相对变化。")
        st.dataframe(
            ablation[["name", "ic_mean_without", "delta", "note"]].rename(
                columns={
                    "name": "因子",
                    "ic_mean_without": "移除后 IC",
                    "delta": "相对变化",
                    "note": "说明",
                }
            ),
            hide_index=True,
            use_container_width=True,
        )
    _downloads(out_dir, record, ("diagnostics.json",))
    _caveats(payload.get("caveats", []))


def _validation(repo) -> None:
    st.caption("训练/验证/测试区间预先固定；参数敏感性所有试验都会保留，耗时约 1—2 分钟。")
    options = common.config_options()
    columns = st.columns(
        [1.8, 0.8, 0.8, 0.75, 0.85, 1.3, 1.3], vertical_alignment="bottom"
    )
    config_path = columns[0].selectbox(
        "方案",
        options,
        index=options.index(common.default_config_path(options)),
        format_func=common.config_label,
        key="q_val_config",
    )
    start = columns[1].date_input("开始", value=date(2021, 1, 1), key="q_val_start")
    end = columns[2].date_input("结束", value=date.today(), key="q_val_end")
    frequency = columns[3].selectbox("频率", ["quarterly", "monthly"], key="q_val_freq")
    sensitivity = columns[4].checkbox("参数敏感性", value=True, key="q_val_sens")
    if columns[6].button("运行样本外验证", type="primary", key="q_val_run"):
        try:
            strategy = load_strategy_config(common.ROOT / config_path)
        except ConfigError as exc:
            st.error(str(exc))
            return
        with st.spinner("正在运行训练/验证/测试、敏感性试验与 walk-forward…"):
            outcome = run_validation_and_archive(
                repo,
                strategy,
                start,
                end,
                common.ROOT / "output" / "validations",
                benchmark_code="sh.000300",
                frequency=frequency,
                include_sensitivity=sensitivity,
                strategy_source=config_path,
            )
        if common.show_outcome(outcome):
            st.session_state["val_run_id"] = outcome.run_id
            st.success(f"验证完成：{outcome.run_id}")
        else:
            st.session_state.pop("val_run_id", None)

    record = _select_run(repo, "validation", "val_run_id", "验证运行", column=columns[5])
    if record is None:
        st.info("还没有样本外验证记录。")
        return
    out_dir = Path(record["output_dir"])
    payload = _read_json(out_dir / "validation.json")
    if not payload:
        st.warning("验证结果文件缺失或损坏")
        common.render_log(out_dir)
        return

    split_rows = []
    for row in payload.get("splits", []):
        metrics = row.get("metrics") or {}
        split_rows.append(
            {
                "区间": row["name"],
                "角色": row["role"],
                "起止": f"{row['start']} ~ {row['end']}",
                "累计收益": metrics.get("total_return"),
                "年化": metrics.get("annualized_return"),
                "夏普": metrics.get("sharpe"),
                "最大回撤": metrics.get("max_drawdown"),
                "信息比率": metrics.get("information_ratio"),
            }
        )
    st.dataframe(
        pd.DataFrame(split_rows),
        hide_index=True,
        use_container_width=True,
        column_config={
            "累计收益": st.column_config.NumberColumn(format="percent"),
            "年化": st.column_config.NumberColumn(format="percent"),
            "夏普": st.column_config.NumberColumn(format="%.2f"),
            "最大回撤": st.column_config.NumberColumn(format="percent"),
            "信息比率": st.column_config.NumberColumn(format="%.2f"),
        },
    )

    trials = pd.DataFrame(payload.get("trials", []))
    if not trials.empty:
        st.caption("参数敏感性：一次只改一个参数，所有试验保留。")
        if len(trials) > 1:
            figure = go.Figure(go.Bar(x=trials["label"], y=trials["sharpe"]))
            st.plotly_chart(
                common.style_figure(figure, 260), use_container_width=True, theme=None
            )
        else:
            st.caption("本次运行只包含基线试验（未开启参数敏感性或未生成对照），不绘制单柱图。")
        st.dataframe(
            trials[
                [
                    "label",
                    "annualized_return",
                    "sharpe",
                    "max_drawdown",
                    "information_ratio",
                    "annualized_turnover",
                ]
            ].rename(
                columns={
                    "label": "试验",
                    "annualized_return": "年化",
                    "sharpe": "夏普",
                    "max_drawdown": "最大回撤",
                    "information_ratio": "信息比率",
                    "annualized_turnover": "年化单边换手",
                }
            ),
            hide_index=True,
            use_container_width=True,
            column_config={
                "年化": st.column_config.NumberColumn(format="percent"),
                "夏普": st.column_config.NumberColumn(format="%.2f"),
                "最大回撤": st.column_config.NumberColumn(format="percent"),
                "信息比率": st.column_config.NumberColumn(format="%.2f"),
                "年化单边换手": st.column_config.NumberColumn(format="%.2f"),
            },
        )

    windows = pd.DataFrame(payload.get("walk_forward", []))
    if not windows.empty:
        st.caption("Walk-forward：每期只用之前的数据选择 top_n，再记录样本外表现。")
        st.dataframe(
            windows.rename(
                columns={
                    "year": "年份",
                    "selected": "选中参数",
                    "in_sample_sharpe": "历史夏普",
                    "oos_return": "样本外收益",
                    "benchmark_return": "基准收益",
                    "excess": "超额",
                }
            ),
            hide_index=True,
            use_container_width=True,
            column_config={
                "历史夏普": st.column_config.NumberColumn(format="%.2f"),
                "样本外收益": st.column_config.NumberColumn(format="percent"),
                "基准收益": st.column_config.NumberColumn(format="percent"),
                "超额": st.column_config.NumberColumn(format="percent"),
            },
        )
        aggregate = payload.get("aggregate") or {}
        st.caption(
            f"样本外累计 {common.format_pct(aggregate.get('total_return'))}，"
            f"年化 {common.format_pct(aggregate.get('annualized_return'))}，"
            f"正收益窗口 {aggregate.get('positive_windows')}/{aggregate.get('windows')}"
        )

    _downloads(out_dir, record, ("validation.json", "trials.csv"))
    _caveats(payload.get("caveats", []))


def _stress(repo) -> None:
    backtests = repo.load_research_runs(limit=50, run_type="backtest", status="completed")
    selections = repo.load_research_runs(limit=50, run_type="selection", status="completed")
    if backtests.empty or selections.empty:
        st.info("需要至少一次已完成的回测和选股运行。")
        return

    columns = st.columns([1, 1, 0.95, 0.8, 1.3, 1.3], vertical_alignment="bottom")
    backtest_id = columns[0].selectbox(
        "回测运行", backtests["run_id"].tolist(), key="q_stress_backtest"
    )
    selection_id = columns[1].selectbox(
        "目标权重来源", selections["run_id"].tolist(), key="q_stress_selection"
    )
    confidence = columns[2].selectbox(
        "VaR 置信度", [0.95, 0.99], key="q_stress_confidence"
    )
    use_custom = columns[3].checkbox("添加自定义情景", value=False, key="q_stress_custom_on")
    shocks: dict[str, float] = {}
    if use_custom:
        shock_columns = st.columns(4)
        for column, track in zip(shock_columns, _TRACK_ORDER, strict=True):
            value = column.number_input(
                f"{track} 冲击(%)",
                min_value=-100.0,
                max_value=100.0,
                value=-30.0,
                step=5.0,
                key=f"q_shock_{track}",
            )
            shocks[track] = float(value) / 100.0

    if columns[5].button("运行压力测试", type="primary", key="q_stress_run"):
        try:
            outcome = run_stress_and_archive(
                repo,
                backtest_run_id=backtest_id,
                selection_run_id=selection_id,
                out_root=common.ROOT / "output" / "stress",
                confidence=confidence,
                custom_shocks=shocks or None,
            )
        except ValueError as exc:
            st.error(str(exc))
            return
        if common.show_outcome(outcome):
            st.session_state["stress_run_id"] = outcome.run_id
            st.success(f"压力测试完成：{outcome.run_id}")
        else:
            st.session_state.pop("stress_run_id", None)

    record = _select_run(repo, "stress", "stress_run_id", "压力运行", column=columns[4])
    if record is None:
        st.info("还没有压力测试记录。")
        return
    out_dir = Path(record["output_dir"])
    payload = _read_json(out_dir / "stress.json")
    if not payload:
        st.warning("压力测试结果文件缺失或损坏")
        common.render_log(out_dir)
        return

    st.subheader("历史阶段（实际数据）")
    historical = pd.DataFrame(payload.get("historical", []))
    if not historical.empty:
        st.dataframe(
            historical[
                [
                    "name",
                    "start",
                    "end",
                    "return",
                    "max_drawdown",
                    "benchmark_return",
                    "recovery_days",
                    "observations",
                ]
            ].rename(
                columns={
                    "name": "情景",
                    "start": "开始",
                    "end": "结束",
                    "return": "收益",
                    "max_drawdown": "最大回撤",
                    "benchmark_return": "基准收益",
                    "recovery_days": "恢复交易日",
                    "observations": "样本日",
                }
            ),
            hide_index=True,
            use_container_width=True,
            column_config={
                "收益": st.column_config.NumberColumn(format="percent"),
                "最大回撤": st.column_config.NumberColumn(format="percent"),
                "基准收益": st.column_config.NumberColumn(format="percent"),
            },
        )

    var = payload.get("var") or {}
    common.metric_strip(
        [
            {
                "label": "历史 VaR",
                "value": common.format_pct(var.get("historical_var")),
                "tone": "neg",
            },
            {
                "label": "历史 CVaR",
                "value": common.format_pct(var.get("historical_cvar")),
                "tone": "neg",
            },
            {
                "label": "正态 VaR",
                "value": common.format_pct(var.get("normal_var")),
                "tone": "neg",
            },
            {
                "label": "正态 CVaR",
                "value": common.format_pct(var.get("normal_cvar")),
                "tone": "neg",
            },
        ]
    )
    st.caption(
        f"样本 {var.get('observations')} 个交易日，{var.get('start')} ~ {var.get('end')}；"
        "VaR 不是最大可能损失。"
    )

    st.subheader("假设情景（非实际历史）")
    scenarios = pd.DataFrame(payload.get("scenarios", []))
    if not scenarios.empty:
        display = scenarios.copy()
        display["shocks"] = display["shocks"].apply(
            lambda item: "；".join(
                f"{track} {value:+.0%}" for track, value in sorted(item.items())
            )
        )
        figure = go.Figure(
            go.Bar(
                x=scenarios["name"],
                y=scenarios["impact"],
                marker_color=common.TW["risk"],
            )
        )
        figure.update_layout(yaxis_tickformat=".1%")
        st.plotly_chart(common.style_figure(figure, 260), use_container_width=True, theme=None)
        st.dataframe(
            display.rename(columns={"name": "情景", "impact": "组合冲击", "shocks": "冲击假设"}),
            hide_index=True,
            use_container_width=True,
            column_config={"组合冲击": st.column_config.NumberColumn(format="percent")},
        )

    exposures = payload.get("exposures") or {}
    st.caption(
        "目标权重暴露：" + "；".join(
            f"{track} {common.format_pct(weight)}"
            for track, weight in sorted(exposures.items())
        )
    )
    _downloads(out_dir, record, ("stress.json",))
    _caveats(payload.get("caveats", []))


def _select_run(repo, run_type: str, session_key: str, label: str, column=None):
    runs = repo.load_research_runs(limit=100, run_type=run_type, status="completed")
    if runs.empty:
        return None
    ids = runs["run_id"].tolist()
    selected = st.session_state.get(session_key)
    index = ids.index(selected) if selected in ids else 0
    target = column if column is not None else st
    run_id = target.selectbox(label, ids, index=index, key=f"{session_key}_select")
    st.session_state[session_key] = run_id
    return repo.load_research_run(run_id)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _downloads(out_dir: Path, record: dict, extra: tuple[str, ...]) -> None:
    run_id = record["run_id"]
    columns = st.columns(1 + len(extra))
    report = read_report(out_dir)
    if report:
        columns[0].download_button(
            "下载报告 Markdown",
            data=report.encode("utf-8"),
            file_name=f"{run_id}.md",
            mime="text/markdown",
            use_container_width=True,
        )
    for index, name in enumerate(extra, start=1):
        path = out_dir / name
        if path.is_file() and index < len(columns):
            columns[index].download_button(
                f"下载 {name}",
                data=path.read_bytes(),
                file_name=f"{run_id}_{name}",
                mime="application/json" if name.endswith(".json") else "text/csv",
                use_container_width=True,
            )


def _caveats(items: list[str]) -> None:
    if not items:
        return
    with st.expander("口径与局限"):
        for item in items:
            st.markdown(f"- {item}")
