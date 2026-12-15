"""基金映射页签：A 股基金/ETF 持仓穿透与覆盖率（M4-4D 一期）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import streamlit as st
import plotly.graph_objects as go

from quant_workbench.application.export_service import read_report
from quant_workbench.application.fund_service import run_fund_mapping_and_archive

from . import common


def render_tab(repo) -> None:
    st.caption(
        "基金持仓无真实公告日，可用日为推断值；季度披露通常只有前十大，"
        "覆盖率不足时降低置信度。QDII/海外持仓只展示，不参与 A 股评分。"
    )
    notice = st.session_state.pop("fund_map_notice", None)
    if notice:
        st.info(notice)

    funds = repo.load_funds()
    holdings = repo.load_fund_holdings()
    columns = st.columns([1, 1, 1.6, 1, 1.4], vertical_alignment="bottom")
    columns[0].metric("已同步基金", len(funds))
    columns[1].metric("持仓行", len(holdings))
    if holdings.empty:
        columns[2].caption(
            "还没有基金持仓。先运行：`python -m quant_workbench.cli fund-sync "
            "--max-funds 20 --years 2024,2025,2026`"
        )
    else:
        columns[2].caption(
            f"最新可用日 {holdings['available_date'].max()}；"
            "点击右侧生成映射报告。"
        )

    if columns[3].button("生成基金映射", type="primary", key="fund_map_run"):
        with st.spinner("正在计算基金持仓覆盖与模型重合…"):
            try:
                outcome = run_fund_mapping_and_archive(
                    repo,
                    out_root=common.ROOT / "output" / "fund_mapping",
                )
            except ValueError as exc:
                st.error(str(exc))
            else:
                if common.show_outcome(outcome):
                    st.session_state["fund_map_run_id"] = outcome.run_id
                    st.session_state["fund_map_notice"] = (
                        f"基金映射已生成：{outcome.run_id}"
                    )
                    st.rerun()

    runs = repo.load_research_runs(limit=30, run_type="fund_mapping")
    if runs.empty:
        common.empty_state("还没有基金映射归档。")
        return
    ids = runs["run_id"].tolist()
    selected = st.session_state.get("fund_map_run_id")
    index = ids.index(selected) if selected in ids else 0
    run_id = columns[4].selectbox("历史映射", ids, index=index, key="fund_map_select")
    record = repo.load_research_run(run_id)
    if record is None:
        st.warning("映射记录不存在")
        return
    if record["status"] != "completed":
        st.error(record.get("error_message") or "映射运行失败")
        common.render_log(Path(record["output_dir"]))
        return
    _render(Path(record["output_dir"]), record)


def _render(out_dir: Path, record: dict[str, Any]) -> None:
    payload = common.load_json(out_dir / "fund_mapping.json")
    if not payload:
        st.warning("映射结果文件缺失或损坏")
        common.render_log(out_dir)
        return
    common.metric_strip(
        [
            {"label": "基金数", "value": payload.get("funds", 0)},
            {"label": "持仓行", "value": payload.get("holdings_rows", 0)},
            {
                "label": "平均披露覆盖",
                "value": common.format_pct(payload.get("average_disclosed")),
            },
            {
                "label": "低置信基金",
                "value": payload.get("low_confidence", 0),
                "tone": "amber" if payload.get("low_confidence") else "",
            },
            {"label": "对照选股", "value": payload.get("selection_run_id") or "—"},
        ]
    )
    rows = payload.get("rows") or []
    _coverage_chart(rows)
    _table(rows)
    _detail(rows)
    _downloads(out_dir, record)
    _caveats(payload.get("caveats") or [])


_TRACK_COLORS = ("accent", "cyan", "violet", "amber")
_TRACK_LABELS = {
    "semiconductor_equipment": "半导体与芯片",
    "optical_module": "光模块",
    "idc_compute": "IDC/算力",
    "power_cooling": "电源温控",
}


def _clip(text: str, limit: int = 11) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _coverage_chart(rows: list[dict[str, Any]]) -> None:
    """每只基金在各赛道的持仓占比，堆叠条形；图表在前、明细表在后。"""
    items = sorted(
        (row for row in rows if row.get("tracks")),
        key=lambda row: row.get("track_weight") or 0.0,
        reverse=True,
    )[:12]
    if not items:
        return
    tracks = sorted(
        {track for row in items for track in (row.get("tracks") or {})},
        key=lambda track: -sum(
            (row.get("tracks") or {}).get(track, 0.0) for row in items
        ),
    )
    figure = go.Figure()
    for index, track in enumerate(tracks):
        figure.add_trace(
            go.Bar(
                y=[
                    f"{row.get('fund_code', '')} {_clip(row.get('name', ''), 12)}"
                    for row in items
                ],
                x=[(row.get("tracks") or {}).get(track, 0.0) for row in items],
                orientation="h",
                name=_TRACK_LABELS.get(track, track),
                marker_color=common.TW[_TRACK_COLORS[index % len(_TRACK_COLORS)]],
                hovertemplate="%{y}　%{x:.1%}<extra></extra>",
            )
        )
    figure.update_layout(
        barmode="stack",
        xaxis={"tickformat": ".0%", "range": [0, 1]},
        yaxis={"autorange": "reversed"},
    )
    styled = common.style_figure(figure, min(150 + 24 * len(items), 420))
    styled.update_layout(
        margin={"l": 208, "r": 12, "t": 64, "b": 30},
        legend={
            "orientation": "h",
            "yanchor": "bottom",
            "y": 1.02,
            "x": 0,
            "xanchor": "left",
            "bgcolor": "rgba(0,0,0,0)",
        },
    )
    st.plotly_chart(styled, use_container_width=True, theme=None)
    st.caption(
        "每只基金在各赛道的持仓占比（同基金 A/C 份额仅保留一个代表），"
        "按赛道权重合计取前 12 只；覆盖率与置信度见下表。"
    )


def _table(rows: list[dict[str, Any]]) -> None:
    headers = [
        "代码",
        "名称",
        "类型",
        "映射报告期",
        "最近披露",
        "可用日",
        "披露",
        "披露覆盖",
        "A股覆盖",
        "赛道覆盖",
        "模型重合",
        "置信度",
    ]
    body = []
    classes = []
    for row in rows:
        confidence = row.get("confidence", "")
        tone = "pos" if confidence == "高" else "amber" if confidence == "低" else ""
        body.append(
            [
                row.get("fund_code", ""),
                row.get("name", ""),
                row.get("fund_type", ""),
                row.get("report_period", ""),
                row.get("latest_report_period", ""),
                row.get("available_date", ""),
                row.get("coverage_label", ""),
                common.format_pct(row.get("disclosed_weight")),
                common.format_pct(row.get("a_share_weight")),
                common.format_pct(row.get("track_weight")),
                common.format_pct(row.get("model_overlap")),
                confidence,
            ]
        )
        classes.append([None] * 11 + [tone])
    common.html_table(
        headers,
        body,
        numeric=(7, 8, 9, 10),
        empty_text="没有可展示的基金映射",
        cell_classes=classes,
    )


def _detail(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    labels = {row["fund_code"]: f"{row['fund_code']} {row['name']}" for row in rows}
    selected = st.selectbox(
        "查看持仓穿透", list(labels), format_func=lambda key: labels[key], key="fund_map_detail"
    )
    target = next(row for row in rows if row["fund_code"] == selected)
    body = []
    for holding in target.get("top_holdings") or []:
        flag = "海外" if holding.get("is_global") else (holding.get("track_id") or "A股")
        body.append(
            [
                holding.get("instrument_id", ""),
                holding.get("name", ""),
                flag,
                common.format_pct(holding.get("weight")),
            ]
        )
    common.html_table(
        ["代码", "名称", "归属", "占净值"],
        body,
        numeric=(3,),
        empty_text="该基金没有可展示的持仓",
    )


def _downloads(out_dir: Path, record: dict[str, Any]) -> None:
    run_id = record["run_id"]
    columns = st.columns(4)
    report = read_report(out_dir)
    if report:
        columns[0].download_button(
            "映射报告 Markdown",
            data=report.encode("utf-8"),
            file_name=f"{run_id}.md",
            mime="text/markdown",
            use_container_width=True,
        )
    for index, (name, label) in enumerate(
        (
            ("fund_mapping.json", "映射 JSON"),
            ("funds.csv", "基金 CSV"),
            ("holdings.csv", "持仓 CSV"),
        ),
        start=1,
    ):
        path = out_dir / name
        if path.is_file():
            columns[index].download_button(
                label,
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
