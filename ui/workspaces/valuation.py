"""估值风险页签：PE/PB 历史分位与组合暴露（不进入默认评分）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from quant_workbench.application.export_service import read_report
from quant_workbench.application.valuation_service import run_valuation_risk_and_archive

from . import common

_FLAG_LABELS = {
    "extreme": "极端估值",
    "watch": "高估观察",
    "normal": "正常",
    "insufficient": "样本不足",
}


def render_tab(repo) -> None:
    st.caption(
        "只做诊断，不改写默认评分与目标权重。PE 用滚动 12 个月 EPS，PB 用最新每股净资产；"
        "历史分位基于同一标的的季度末估值序列，不含当前时点，默认至少 8 个有效历史季度。"
    )
    notice = st.session_state.pop("valuation_notice", None)
    if notice:
        st.info(notice)
    selections = repo.load_research_runs(
        limit=50, run_type="selection", status="completed"
    )
    if selections.empty:
        common.empty_state("需要至少一次已完成的选股运行，才能评估组合估值暴露。")
        return

    controls = st.columns([1.5, 0.75, 0.75, 0.65, 1.3, 1.25], vertical_alignment="bottom")
    selection_id = controls[0].selectbox(
        "选股运行", selections["run_id"].tolist(), key="val_selection"
    )
    record = repo.load_research_run(selection_id)
    if record is None:
        st.warning("选股运行不存在")
        return
    st.caption(
        f"信号日 {record['start_date']}，方案 {record['strategy_id']} "
        f"v{record['strategy_version']}"
    )
    watch = controls[1].selectbox(
        "高估观察", [0.75, 0.80, 0.85, 0.90], index=1, key="val_watch"
    )
    extreme = controls[2].selectbox(
        "极端估值", [0.90, 0.95, 0.98], index=0, key="val_extreme"
    )
    min_observations = controls[3].number_input(
        "最少季度", min_value=4, max_value=24, value=8, step=1, key="val_min_obs"
    )
    if extreme <= watch:
        st.error("极端估值阈值必须高于高估观察阈值。")
        return
    if controls[5].button("运行估值风险诊断", type="primary", key="val_run"):
        with st.spinner("正在计算 PE/PB 历史分位与组合暴露…"):
            outcome = run_valuation_risk_and_archive(
                repo,
                selection_run_id=selection_id,
                watch_percentile=float(watch),
                extreme_percentile=float(extreme),
                min_observations=int(min_observations),
                out_root=common.ROOT / "output" / "valuation",
            )
        if common.show_outcome(outcome):
            st.session_state["valuation_run_id"] = outcome.run_id
            st.session_state["valuation_notice"] = f"估值风险诊断完成：{outcome.run_id}"
            st.rerun()
        else:
            st.session_state.pop("valuation_run_id", None)

    runs = repo.load_research_runs(limit=30, run_type="valuation_risk")
    if runs.empty:
        common.empty_state("还没有估值风险诊断记录。")
        return
    ids = runs["run_id"].tolist()
    selected = st.session_state.get("valuation_run_id")
    index = ids.index(selected) if selected in ids else 0
    run_id = controls[4].selectbox("历史诊断", ids, index=index, key="val_select")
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
    payload = common.load_json(out_dir / "valuation.json")
    if not payload:
        st.warning("诊断结果文件缺失或损坏")
        common.render_log(out_dir)
        return
    portfolio = payload.get("portfolio") or {}
    thresholds = payload.get("thresholds") or {}
    common.metric_strip(
        [
            {
                "label": "估值覆盖权重",
                "value": common.format_pct(portfolio.get("coverage")),
            },
            {
                "label": "PE 加权分位",
                "value": common.format_pct(portfolio.get("pe_weighted_percentile")),
                "tone": _tone(portfolio.get("pe_weighted_percentile"), thresholds),
            },
            {
                "label": "PB 加权分位",
                "value": common.format_pct(portfolio.get("pb_weighted_percentile")),
                "tone": _tone(portfolio.get("pb_weighted_percentile"), thresholds),
            },
            {
                "label": "高估权重",
                "value": common.format_pct(portfolio.get("high_valuation_weight")),
                "tone": "amber",
            },
            {
                "label": "极端估值权重",
                "value": common.format_pct(portfolio.get("extreme_valuation_weight")),
                "tone": "neg",
            },
        ]
    )
    st.caption(
        f"选股运行 {payload.get('selection_run_id')}，数据时点 {payload.get('as_of')}；"
        f"观察阈值 {common.format_pct(thresholds.get('watch'))}，"
        f"极端阈值 {common.format_pct(thresholds.get('extreme'))}。"
    )
    common.alerts_block(payload.get("alerts") or [])
    _percentile_chart(payload.get("rows") or [], thresholds)
    _table(payload.get("rows") or [])
    _downloads(out_dir, record)
    with st.expander("口径与局限"):
        for item in payload.get("caveats") or []:
            st.markdown(f"- {item}")


def _tone(value: float | None, thresholds: dict[str, Any]) -> str:
    if value is None:
        return ""
    extreme = thresholds.get("extreme")
    watch = thresholds.get("watch")
    if extreme is not None and value >= float(extreme):
        return "neg"
    if watch is not None and value >= float(watch):
        return "amber"
    return "pos"


def _percentile_chart(
    rows: list[dict[str, Any]], thresholds: dict[str, Any]
) -> None:
    """估值分位条形：优先 PE、缺失时用 PB，按分位降序；图表在前、明细表在后。"""
    items: list[tuple[dict[str, Any], float, str]] = []
    for row in rows:
        if row.get("pe_percentile") is not None:
            items.append((row, float(row["pe_percentile"]), "PE"))
        elif row.get("pb_percentile") is not None:
            items.append((row, float(row["pb_percentile"]), "PB"))
    if not items:
        return
    items.sort(key=lambda item: item[1], reverse=True)
    watch = thresholds.get("watch")
    extreme = thresholds.get("extreme")
    colors = []
    for row, value, _ in items:
        if row.get("flag") == "insufficient":
            colors.append(common.TW["muted"])
        elif extreme is not None and value >= float(extreme):
            colors.append(common.TW["risk"])
        elif watch is not None and value >= float(watch):
            colors.append(common.TW["amber"])
        else:
            colors.append(common.TW["accent"])
    values = [value * 100 for _, value, _ in items]
    figure = go.Figure(
        go.Bar(
            x=values,
            y=[
                f"{row.get('instrument_id', '')} {row.get('name', '')}（{kind}）"
                for row, _, kind in items
            ],
            orientation="h",
            marker_color=colors,
            text=[f"{value:.0f}%" for value in values],
            textposition="outside",
            cliponaxis=False,
            hovertemplate="%{y}　分位 %{x:.1f}%<extra></extra>",
        )
    )
    watch = thresholds.get("watch")
    extreme = thresholds.get("extreme")
    if watch is not None:
        figure.add_vline(
            x=float(watch) * 100, line_dash="dot", line_color=common.TW["amber"]
        )
    if extreme is not None:
        figure.add_vline(
            x=float(extreme) * 100, line_dash="dash", line_color=common.TW["risk"]
        )
    figure.update_layout(
        xaxis_range=[0, 115],
        xaxis_ticksuffix="%",
        yaxis={"autorange": "reversed"},
    )
    styled = common.style_figure(figure, min(140 + 24 * len(items), 460))
    styled.update_layout(margin={"l": 150, "r": 42, "t": 26, "b": 28})
    st.plotly_chart(styled, use_container_width=True, theme=None)
    st.caption(
        "估值分位（0–100%，越高越贵），优先 PE 分位、缺失时用 PB；"
        "虚线为关注/极端阈值，颜色表示当前分位是否越线。"
    )


def _table(rows: list[dict[str, Any]]) -> None:
    common.html_table(
        ["代码", "名称", "赛道", "权重", "PE(TTM)", "PE 分位", "PB", "PB 分位", "标记"],
        [
            [
                item.get("instrument_id", ""),
                item.get("name", ""),
                item.get("track_id") or "—",
                common.format_pct(item.get("weight")),
                common.format_value(item.get("pe_ttm"), 2),
                common.format_pct(item.get("pe_percentile")),
                common.format_value(item.get("pb"), 2),
                common.format_pct(item.get("pb_percentile")),
                _FLAG_LABELS.get(item.get("flag", ""), item.get("flag", "")),
            ]
            for item in rows
        ],
        numeric=(3, 4, 5, 6, 7),
    )


def _downloads(out_dir: Path, record: dict[str, Any]) -> None:
    run_id = record["run_id"]
    columns = st.columns(3)
    report = read_report(out_dir)
    if report:
        columns[0].download_button(
            "诊断报告 Markdown",
            data=report.encode("utf-8"),
            file_name=f"{run_id}.md",
            mime="text/markdown",
            use_container_width=True,
        )
    valuation = out_dir / "valuation.json"
    if valuation.is_file():
        columns[1].download_button(
            "诊断 JSON",
            data=valuation.read_bytes(),
            file_name=f"{run_id}_valuation.json",
            mime="application/json",
            use_container_width=True,
        )
    holdings = out_dir / "holdings.csv"
    if holdings.is_file():
        columns[2].download_button(
            "持仓估值 CSV",
            data=holdings.read_bytes(),
            file_name=f"{run_id}_holdings.csv",
            mime="text/csv",
            use_container_width=True,
        )
