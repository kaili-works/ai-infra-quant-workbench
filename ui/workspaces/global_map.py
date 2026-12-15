"""全球映射页签：QDII 持仓反推全球股票池的当前评分与覆盖率（M5-5A-1）。

只做当前快照：美股 Sina 日线 + Eastmoney 财务，港股 Sina 日线 + Eastmoney 当前快照。
不生成历史时点结论，也不进入正式回测。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import streamlit as st
import plotly.graph_objects as go

from quant_workbench.application.export_service import read_report
from quant_workbench.application.global_service import run_global_mapping_and_archive
from quant_workbench.data.adapters.akshare_adapter import AkShareAdapter
from quant_workbench.data.adapters.base import RawStore

from . import common


def render_tab(repo) -> None:
    st.caption(
        "全球股票池来自 QDII/科技主题基金披露持仓；美股用 Sina 日线 + Eastmoney 财务，"
        "港股财务只有当前快照。评分是独立体系，不与 A 股四维评分直接比较。"
    )
    notice = st.session_state.pop("global_map_notice", None)
    if notice:
        st.info(notice)

    funds = repo.load_funds()
    holdings = repo.load_fund_holdings()
    global_holdings = (
        holdings[holdings["is_global"] == 1] if not holdings.empty else holdings
    )
    columns = st.columns([1, 1, 2])
    columns[0].metric("已同步基金", len(funds))
    columns[1].metric("海外持仓行", len(global_holdings))
    if global_holdings.empty:
        columns[2].caption(
            "还没有海外持仓。先运行：`python -m quant_workbench.cli global-sync "
            "--max-funds 10 --years 2025,2026`"
        )
    else:
        columns[2].caption(
            f"覆盖 {global_holdings['fund_code'].nunique()} 只基金、"
            f"{global_holdings['instrument_id'].nunique()} 只海外标的。"
        )

    controls = st.columns([1, 1, 1.4, 1.5], vertical_alignment="bottom")
    max_stocks = controls[0].number_input(
        "最多抓取", min_value=1, max_value=100, value=20, key="global_map_max"
    )
    run_clicked = controls[1].button(
        "生成全球映射", type="primary", key="global_map_run"
    )
    controls[2].caption(f"本次最多抓取 {int(max_stocks)} 只，约 {int(max_stocks) * 2} 次行情/财务请求。")
    if run_clicked:
        _run(repo, int(max_stocks))

    runs = repo.load_research_runs(limit=30, run_type="global_mapping")
    if runs.empty:
        common.empty_state("还没有全球映射归档。")
        return
    ids = runs["run_id"].tolist()
    selected = st.session_state.get("global_map_run_id")
    index = ids.index(selected) if selected in ids else 0
    run_id = controls[3].selectbox("历史映射", ids, index=index, key="global_map_select")
    record = repo.load_research_run(run_id)
    if record is None:
        st.warning("映射记录不存在")
        return
    if record["status"] != "completed":
        st.error(record.get("error_message") or "映射运行失败")
        common.render_log(Path(record["output_dir"]))
        return
    _render(Path(record["output_dir"]), record)


def _run(repo, max_stocks: int) -> None:
    if repo.load_fund_holdings().empty:
        st.error("没有基金持仓，请先运行 global-sync 同步 QDII 基金。")
        return
    adapter = AkShareAdapter(raw_store=RawStore(common.ROOT / "data" / "raw"))
    with st.spinner("正在抓取美股/港股当前快照并评分，请稍候…"):
        outcome = run_global_mapping_and_archive(
            repo,
            adapter,
            max_stocks=max_stocks,
            out_root=common.ROOT / "output" / "global_mapping",
        )
    if common.show_outcome(outcome):
        st.session_state["global_map_run_id"] = outcome.run_id
        st.session_state["global_map_notice"] = f"全球映射已生成：{outcome.run_id}"
        st.rerun()


def _render(out_dir: Path, record: dict[str, Any]) -> None:
    payload = common.load_json(out_dir / "global_mapping.json")
    if not payload:
        st.warning("映射结果文件缺失或损坏")
        common.render_log(out_dir)
        return
    common.metric_strip(
        [
            {"label": "股票池", "value": payload.get("pool_rows", 0)},
            {"label": "快照", "value": payload.get("snapshot_rows", 0)},
            {"label": "有评分", "value": payload.get("scored", 0)},
            {
                "label": "平均覆盖",
                "value": common.format_pct(payload.get("average_coverage")),
            },
            {"label": "基金数", "value": payload.get("fund_count", 0)},
        ]
    )
    rows = payload.get("rows") or []
    _score_chart(rows)
    _table(rows)
    _detail(rows)
    _downloads(out_dir, record)
    _caveats(payload.get("caveats") or [])


def _clip(text: str, limit: int = 12) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _score_chart(rows: list[dict[str, Any]]) -> None:
    """全球标的综合评分条形，取前 12；图表在前、明细表在后。"""
    items = sorted(
        (row for row in rows if row.get("score") is not None),
        key=lambda row: row["score"],
        reverse=True,
    )[:12]
    if not items:
        return
    values = [row["score"] * 100 for row in items]
    figure = go.Figure(
        go.Bar(
            x=values,
            y=[
                f"{row.get('instrument_id', '')} "
                f"{_clip(row.get('name') or row.get('instrument_id', ''), 12)}"
                for row in items
            ],
            orientation="h",
            marker_color=common.TW["accent"],
            text=[f"{value:.0f}%" for value in values],
            textposition="outside",
            cliponaxis=False,
            hovertemplate="%{y}　%{x:.1f}%<extra></extra>",
        )
    )
    figure.update_layout(
        xaxis_range=[0, 100],
        yaxis={"autorange": "reversed"},
    )
    styled = common.style_figure(figure, min(150 + 24 * len(items), 420))
    styled.update_layout(margin={"l": 164, "r": 16, "t": 30, "b": 30})
    st.plotly_chart(styled, use_container_width=True, theme=None)
    st.caption("全球标的综合评分（取前 12）；覆盖率、估值与财务字段见下表。")


def _table(rows: list[dict[str, Any]]) -> None:
    headers = [
        "代码",
        "名称",
        "市场",
        "基金数",
        "基金权重",
        "价格",
        "PE",
        "PB",
        "评分",
        "覆盖",
        "置信度",
    ]
    body = []
    classes = []
    for row in rows:
        confidence = row.get("confidence", "")
        tone = "pos" if confidence == "高" else "amber" if confidence == "低" else ""
        body.append(
            [
                row.get("instrument_id", ""),
                row.get("name", ""),
                row.get("market", ""),
                row.get("fund_count", 0),
                common.format_pct(row.get("fund_weight")),
                common.format_value(row.get("price")),
                common.format_value(row.get("pe")),
                common.format_value(row.get("pb")),
                common.format_pct(row.get("score")),
                common.format_pct(row.get("coverage")),
                confidence,
            ]
        )
        classes.append([None] * 10 + [tone])
    common.html_table(
        headers,
        body,
        numeric=(3, 4, 5, 6, 7, 8, 9),
        empty_text="没有可展示的全球快照",
        cell_classes=classes,
    )


def _detail(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    labels = {
        row["instrument_id"]: f"{row['instrument_id']} {row.get('name', '')}"
        for row in rows
    }
    selected = st.selectbox(
        "查看单只明细",
        list(labels),
        format_func=lambda key: labels[key],
        key="global_map_detail",
    )
    target = next(row for row in rows if row["instrument_id"] == selected)
    fields = [
        ("价格日", target.get("price_date") or "—"),
        ("近1日", common.format_pct(target.get("return_1d"))),
        ("60日动量", common.format_pct(target.get("momentum_60d"))),
        ("年化波动", common.format_pct(target.get("volatility_252d"))),
        ("近一年最大回撤", common.format_pct(target.get("max_drawdown_252d"))),
        ("ROE", common.format_pct(target.get("roe"))),
        ("毛利率", common.format_pct(target.get("gross_margin"))),
        ("净利率", common.format_pct(target.get("net_margin"))),
        ("营收增速", common.format_pct(target.get("revenue_yoy"))),
        ("净利增速", common.format_pct(target.get("profit_yoy"))),
        ("币种", target.get("currency") or "—"),
    ]
    common.html_table(
        ["指标", "数值"],
        [[label, value] for label, value in fields],
        empty_text="没有可展示的明细",
    )
    for warning in target.get("warnings") or []:
        st.caption(f"注意：{warning}")


def _downloads(out_dir: Path, record: dict[str, Any]) -> None:
    run_id = record["run_id"]
    columns = st.columns(3)
    report = read_report(out_dir)
    if report:
        columns[0].download_button(
            "映射报告 Markdown",
            data=report.encode("utf-8"),
            file_name=f"{run_id}.md",
            mime="text/markdown",
            use_container_width=True,
        )
    for index, (name, label, mime) in enumerate(
        (
            ("global_mapping.json", "映射 JSON", "application/json"),
            ("global_snapshot.csv", "快照 CSV", "text/csv"),
        ),
        start=1,
    ):
        path = out_dir / name
        if path.is_file():
            columns[index].download_button(
                label,
                data=path.read_bytes(),
                file_name=f"{run_id}_{name}",
                mime=mime,
                use_container_width=True,
            )


def _caveats(items: list[str]) -> None:
    if not items:
        return
    with st.expander("口径与局限"):
        for item in items:
            st.markdown(f"- {item}")
