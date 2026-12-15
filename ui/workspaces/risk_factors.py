"""风险因子诊断页签：盈利稳定性与下行波动（不进入默认评分）。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from quant_workbench.application.export_service import read_report
from quant_workbench.application.risk_factor_service import run_risk_factor_and_archive
from quant_workbench.domain.strategy import ConfigError
from quant_workbench.infrastructure.config import load_strategy_config

from . import common


def render_tab(repo) -> None:
    st.caption(
        "只做独立诊断，不改写默认选股评分；盈利稳定性用最近 8 个报告期，"
        "下行波动用最近 120 个交易日。默认长期风险抗性使用 252 日年化波动率、"
        "252 日最大回撤与近 8 季 ROE 同比波动另一组因子。"
    )
    notice = st.session_state.pop("risk_factor_notice", None)
    if notice:
        st.info(notice)
    options = common.config_options()
    if not options:
        st.error("configs/ 下没有可用方案")
        return
    controls = st.columns([1.8, 0.8, 0.8, 0.75, 1.3, 1.3], vertical_alignment="bottom")
    config_path = controls[0].selectbox(
        "方案",
        options,
        index=options.index(common.default_config_path(options)),
        format_func=common.config_label,
        key="rfac_config",
    )
    start = controls[1].date_input("开始", value=date(2021, 1, 1), key="rfac_start")
    end = controls[2].date_input("结束", value=date.today(), key="rfac_end")
    frequency = controls[3].selectbox("频率", ["quarterly", "monthly"], key="rfac_freq")
    if controls[5].button("运行风险因子诊断", type="primary", key="rfac_run"):
        try:
            strategy = load_strategy_config(common.ROOT / config_path)
        except ConfigError as exc:
            st.error(str(exc))
            return
        with st.spinner("正在计算盈利稳定性、下行波动与逐期 IC…"):
            outcome = run_risk_factor_and_archive(
                repo,
                strategy,
                start,
                end,
                frequency=frequency,
                out_root=common.ROOT / "output" / "risk_factors",
            )
        if common.show_outcome(outcome):
            st.session_state["risk_factor_run_id"] = outcome.run_id
            st.session_state["risk_factor_notice"] = (
                f"风险因子诊断完成：{outcome.run_id}"
            )
            st.rerun()
        else:
            st.session_state.pop("risk_factor_run_id", None)

    runs = repo.load_research_runs(limit=30, run_type="risk_factors")
    if runs.empty:
        common.empty_state("还没有风险因子诊断记录。")
        return
    ids = runs["run_id"].tolist()
    selected = st.session_state.get("risk_factor_run_id")
    index = ids.index(selected) if selected in ids else 0
    run_id = controls[4].selectbox("历史诊断", ids, index=index, key="rfac_select")
    record = repo.load_research_run(run_id)
    if record is None:
        st.warning("诊断记录不存在")
        return
    if record["status"] != "completed":
        st.error(record.get("error_message") or "诊断失败")
        common.render_log(Path(record["output_dir"]))
        return
    _render(Path(record["output_dir"]), record)


def _render(out_dir: Path, record: dict[str, Any]) -> None:
    payload = common.load_json(out_dir / "risk_factors.json")
    if not payload:
        st.warning("诊断结果文件缺失或损坏")
        common.render_log(out_dir)
        return
    factors = payload.get("factors") or []
    common.metric_strip(
        [
            {"label": "因子数", "value": len(factors)},
            {
                "label": "信号日",
                "value": len(payload.get("signal_dates") or []),
            },
            {"label": "区间", "value": f"{payload.get('start')} ~ {payload.get('end')}"},
        ]
    )
    _chart(payload.get("ic_series") or {})
    _table(factors)
    _downloads(out_dir, record)
    with st.expander("口径与局限"):
        for item in payload.get("caveats") or []:
            st.markdown(f"- {item}")


def _table(factors: list[dict[str, Any]]) -> None:
    common.html_table(
        ["因子", "覆盖率", "IC 均值", "IC IR", "IC>0", "Q1 收益", "Q5 收益", "Q5-Q1", "观测数"],
        [
            [
                item.get("name", ""),
                common.format_pct(item.get("coverage")),
                common.format_value(item.get("ic_mean"), 4),
                common.format_value(item.get("ic_ir"), 3),
                common.format_pct(item.get("positive_ratio")),
                common.format_pct(item.get("q1_return")),
                common.format_pct(item.get("q5_return")),
                common.format_pct(item.get("spread")),
                item.get("observations", 0),
            ]
            for item in factors
        ],
        numeric=(1, 2, 3, 4, 5, 6, 7, 8),
    )


def _chart(series: dict[str, dict[str, float]]) -> None:
    if not series:
        return
    common.section_label("// 逐期 IC")
    figure = go.Figure()
    for key, values in series.items():
        if not values:
            continue
        frame = pd.DataFrame(
            {"date": pd.to_datetime(list(values)), "ic": list(values.values())}
        ).sort_values("date")
        figure.add_trace(
            go.Scatter(x=frame["date"], y=frame["ic"], mode="lines+markers", name=key)
        )
    if not figure.data:
        return
    figure.update_layout(height=280, yaxis_range=[-1, 1])
    st.plotly_chart(
        common.style_figure(figure, 280), use_container_width=True, theme=None
    )


def _downloads(out_dir: Path, record: dict[str, Any]) -> None:
    run_id = record["run_id"]
    columns = st.columns(2)
    report = read_report(out_dir)
    if report:
        columns[0].download_button(
            "诊断报告 Markdown",
            data=report.encode("utf-8"),
            file_name=f"{run_id}.md",
            mime="text/markdown",
            use_container_width=True,
        )
    path = out_dir / "risk_factors.json"
    if path.is_file():
        columns[1].download_button(
            "诊断 JSON",
            data=path.read_bytes(),
            file_name=f"{run_id}_risk_factors.json",
            mime="application/json",
            use_container_width=True,
        )
