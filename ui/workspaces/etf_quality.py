"""ETF 质量页签：折溢价、流动性与近似跟踪误差（M5-5B 第二步）。

折溢价用场内收盘价与最近已披露净值，净值滞后必须显式展示；
跟踪误差用月度收益差年化，没有基准的 ETF 不强行计算。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import streamlit as st
import plotly.graph_objects as go

from quant_workbench.application.export_service import read_report
from quant_workbench.application.fund_etf_service import run_etf_quality_and_archive
from quant_workbench.data.adapters.akshare_adapter import AkShareAdapter
from quant_workbench.data.adapters.base import RawStore

from . import common, fund_attribution


def render_tab(repo) -> None:
    quality_tab, attribution_tab = st.tabs(["ETF 质量", "收益归因与费率"])
    with quality_tab:
        _render_quality(repo)
    with attribution_tab:
        fund_attribution.render_tab(repo)


def _render_quality(repo) -> None:
    st.caption(
        "折溢价 = 场内收盘价 / 最近已披露单位净值 - 1，净值可能滞后 1—2 个交易日；"
        "跟踪误差用月度收益差 × √12，至少 6 个月。只作研究观察，不构成交易建议。"
    )
    notice = st.session_state.pop("etf_quality_notice", None)
    if notice:
        st.info(notice)

    prices = repo.load_fund_prices()
    navs = repo.load_fund_nav()
    columns = st.columns([1, 1, 2])
    columns[0].metric("已入库 ETF 行情", prices["fund_code"].nunique() if not prices.empty else 0)
    columns[1].metric("已入库净值基金", navs["fund_code"].nunique() if not navs.empty else 0)
    if prices.empty:
        columns[2].caption(
            "还没有 ETF 行情。生成时会自动同步场内日线与基准；"
            "净值需先运行 `fund-nav-sync`。"
        )
    else:
        columns[2].caption(
            f"最新行情日 {prices['trade_date'].max()}；最新净值日 {navs['nav_date'].max() if not navs.empty else '—'}。"
        )

    controls = st.columns([1.8, 1, 1, 1.5], vertical_alignment="bottom")
    codes_text = controls[0].text_input(
        "基金代码",
        value="",
        key="etf_quality_codes",
        placeholder="例如 513100,513180；留空表示 fund 表中的全部场内基金",
        help="逗号分隔；留空表示 fund 表中的全部场内基金",
    )
    days = controls[1].number_input(
        "统计窗口（交易日）", min_value=20, max_value=250, value=60, key="etf_quality_days"
    )
    run_clicked = controls[2].button("生成 ETF 质量", type="primary", key="etf_quality_run")
    if run_clicked:
        _run(repo, codes_text, int(days))

    runs = repo.load_research_runs(limit=30, run_type="etf_quality")
    if runs.empty:
        common.empty_state("还没有 ETF 质量归档。")
        return
    ids = runs["run_id"].tolist()
    selected = st.session_state.get("etf_quality_run_id")
    index = ids.index(selected) if selected in ids else 0
    run_id = controls[3].selectbox("历史结果", ids, index=index, key="etf_quality_select")
    record = repo.load_research_run(run_id)
    if record is None:
        st.warning("结果记录不存在")
        return
    if record["status"] != "completed":
        st.error(record.get("error_message") or "生成失败")
        common.render_log(Path(record["output_dir"]))
        return
    _render(Path(record["output_dir"]), record)


def _run(repo, codes_text: str, days: int) -> None:
    codes = [item.strip() for item in codes_text.split(",") if item.strip()]
    if repo.load_fund_prices().empty and repo.load_fund_nav().empty:
        st.error("没有净值或行情，请先运行 fund-nav-sync。")
        return
    adapter = AkShareAdapter(raw_store=RawStore(common.ROOT / "data" / "raw"))
    with st.spinner("正在同步 ETF 行情与基准，并计算折溢价与跟踪误差…"):
        outcome = run_etf_quality_and_archive(
            repo,
            adapter,
            fund_codes=codes or None,
            days=days,
            out_root=common.ROOT / "output" / "etf_quality",
        )
    if common.show_outcome(outcome):
        st.session_state["etf_quality_run_id"] = outcome.run_id
        st.session_state["etf_quality_notice"] = f"ETF 质量已生成：{outcome.run_id}"
        st.rerun()


def _render(out_dir: Path, record: dict[str, Any]) -> None:
    payload = common.load_json(out_dir / "etf_quality.json")
    if not payload:
        st.warning("结果文件缺失或损坏")
        common.render_log(out_dir)
        return
    rows = payload.get("rows") or []
    common.metric_strip(
        [
            {"label": "ETF 数", "value": payload.get("funds", 0)},
            {
                "label": "有基准",
                "value": sum(1 for row in rows if row.get("benchmark_code")),
            },
            {
                "label": "有跟踪误差",
                "value": sum(1 for row in rows if row.get("tracking_error") is not None),
            },
            {
                "label": "平均折溢价",
                "value": common.format_pct(_average(row.get("premium") for row in rows)),
            },
        ]
    )
    _premium_chart(rows)
    _table(rows)
    _detail(rows)
    _downloads(out_dir, record)
    _caveats(payload.get("caveats") or [])


def _premium_chart(rows: list[dict[str, Any]]) -> None:
    """折溢价（基点）条形，正为溢价；图表在前、明细表在后。"""
    items = [row for row in rows if row.get("premium") is not None]
    if not items:
        return
    values = [float(row["premium"]) * 10000 for row in items]
    figure = go.Figure(
        go.Bar(
            x=[f"{row.get('fund_code', '')} {row.get('name', '')}" for row in items],
            y=values,
            marker_color=[
                common.TW["risk"] if value > 0 else common.TW["accent"]
                for value in values
            ],
            text=[f"{value:+.0f}bp" for value in values],
            textposition="outside",
            cliponaxis=False,
            hovertemplate="%{x}　%{y:+.1f}bp<extra></extra>",
        )
    )
    figure.update_layout(yaxis_title="折溢价（基点）")
    st.plotly_chart(
        common.style_figure(figure, 240), use_container_width=True, theme=None
    )
    st.caption("折溢价 = 收盘价相对单位净值（基点），正为溢价；跟踪误差与流动性见下表。")


def _table(rows: list[dict[str, Any]]) -> None:
    headers = ["代码", "名称", "价格日", "收盘", "净值日", "单位净值", "折溢价", "20日均成交额", "跟踪误差", "提示"]
    body = []
    classes = []
    for row in rows:
        premium = row.get("premium")
        tone = "amber" if premium is not None and abs(premium) >= 0.05 else ""
        warnings = row.get("warnings") or []
        body.append(
            [
                row.get("fund_code", ""),
                row.get("name", ""),
                row.get("price_date") or "—",
                common.format_value(row.get("close")),
                row.get("nav_date") or "—",
                common.format_value(row.get("unit_nav"), digits=4),
                common.format_pct(premium),
                common.format_num(row.get("amount_avg_20d")),
                common.format_pct(row.get("tracking_error")),
                "；".join(warnings) if warnings else "—",
            ]
        )
        classes.append([None] * 6 + [tone] + [None] * 3)
    common.html_table(
        headers,
        body,
        numeric=(3, 5, 6, 7, 8),
        empty_text="没有可展示的 ETF 质量结果",
        cell_classes=classes,
    )


def _detail(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    labels = {row["fund_code"]: f"{row['fund_code']} {row.get('name', '')}" for row in rows}
    selected = st.selectbox(
        "查看单只明细",
        list(labels),
        format_func=lambda key: labels[key],
        key="etf_quality_detail",
    )
    target = next(row for row in rows if row["fund_code"] == selected)
    fields = [
        ("净值滞后", "—" if target.get("nav_lag_days") is None else f"{target['nav_lag_days']} 天"),
        ("折溢价均值", common.format_pct(target.get("premium_mean"))),
        ("折溢价波动", common.format_pct(target.get("premium_std"))),
        ("折溢价区间", f"{common.format_pct(target.get('premium_min'))} ~ {common.format_pct(target.get('premium_max'))}"),
        ("20日均成交量", common.format_num(target.get("volume_avg_20d"))),
        ("窗口零成交日", target.get("zero_volume_days", 0)),
        ("基准", target.get("benchmark_code") or "未匹配"),
        ("跟踪误差观测", f"{target.get('tracking_obs', 0)} 个月"),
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
            "质量报告 Markdown",
            data=report.encode("utf-8"),
            file_name=f"{run_id}.md",
            mime="text/markdown",
            use_container_width=True,
        )
    for index, (name, label, mime) in enumerate(
        (
            ("etf_quality.json", "结果 JSON", "application/json"),
            ("etf_quality.csv", "结果 CSV", "text/csv"),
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


def _average(values: Any) -> float | None:
    cleaned = [float(item) for item in values if item is not None]
    return None if not cleaned else sum(cleaned) / len(cleaned)
