"""基金收益归因与费率页签：区间收益、超额、月度归因与运作费率（M5-5D 前置）。

净值收益已扣除运作费用；费率只作成本参考，不重复扣减。
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import streamlit as st
import plotly.graph_objects as go

from quant_workbench.application.export_service import read_report
from quant_workbench.application.fund_attribution_service import (
    run_fund_attribution_and_archive,
    sync_fund_fees,
)
from quant_workbench.data.adapters.akshare_adapter import AkShareAdapter
from quant_workbench.data.adapters.base import RawStore

from . import common


def render_tab(repo) -> None:
    st.caption(
        "净值收益已扣除管理费、托管费等运作费用；费率只作成本参考，不再从收益中二次扣减。"
        "超额收益 = 基金区间收益 - 基准区间收益，没有匹配基准的基金只展示自身收益。"
    )
    notice = st.session_state.pop("fund_attribution_notice", None)
    if notice:
        st.info(notice)

    navs = repo.load_fund_nav()
    fees = repo.load_fund_fees()
    columns = st.columns([1, 1, 2])
    columns[0].metric("有净值的基金", navs["fund_code"].nunique() if not navs.empty else 0)
    columns[1].metric("有费率的基金", fees["fund_code"].nunique() if not fees.empty else 0)
    columns[2].caption(
        "费率来自东财基金“运作费用”；申购/赎回费率分档且因渠道而异，本步未入库。"
        "先生成一次费率，再计算归因。"
    )

    controls = st.columns([1.8, 0.9, 0.9, 0.9, 1, 1.4], vertical_alignment="bottom")
    codes_text = controls[0].text_input(
        "基金代码",
        value="",
        key="fund_attr_codes",
        placeholder="例如 513100,513180；留空表示 fund 表全部基金",
    )
    start = controls[1].date_input(
        "开始", value=date.today() - timedelta(days=365), key="fund_attr_start"
    )
    end = controls[2].date_input("结束", value=date.today(), key="fund_attr_end")
    if controls[3].button("同步费率", key="fund_attr_fee_sync"):
        _sync_fees(repo, codes_text)
    run_clicked = controls[4].button("生成收益归因", type="primary", key="fund_attr_run")

    if run_clicked:
        _run(repo, codes_text, start, end)

    runs = repo.load_research_runs(limit=30, run_type="fund_attribution")
    if runs.empty:
        common.empty_state("还没有基金归因归档。")
        return
    ids = runs["run_id"].tolist()
    selected = st.session_state.get("fund_attribution_run_id")
    index = ids.index(selected) if selected in ids else 0
    run_id = controls[5].selectbox("历史结果", ids, index=index, key="fund_attr_select")
    record = repo.load_research_run(run_id)
    if record is None:
        st.warning("结果记录不存在")
        return
    if record["status"] != "completed":
        st.error(record.get("error_message") or "生成失败")
        common.render_log(Path(record["output_dir"]))
        return
    _render(Path(record["output_dir"]), record)


def _sync_fees(repo, codes_text: str) -> None:
    codes = [item.strip() for item in codes_text.split(",") if item.strip()]
    adapter = AkShareAdapter(raw_store=RawStore(common.ROOT / "data" / "raw"))
    with st.spinner("正在同步基金运作费率…"):
        stats = sync_fund_fees(repo, adapter, fund_codes=codes or None)
    if stats["failures"]:
        st.warning(
            f"费率同步完成：{stats['rows']} 条，{len(stats['failures'])} 只失败。"
        )
    else:
        st.success(f"费率同步完成：{stats['funds']} 只基金，{stats['rows']} 条。")
    st.rerun()


def _run(repo, codes_text: str, start: date, end: date) -> None:
    if end <= start:
        st.error("结束日期必须晚于开始日期")
        return
    if repo.load_fund_nav().empty:
        st.error("没有基金净值，请先运行 fund-nav-sync。")
        return
    codes = [item.strip() for item in codes_text.split(",") if item.strip()]
    with st.spinner("正在计算区间收益、超额与费率…"):
        outcome = run_fund_attribution_and_archive(
            repo,
            fund_codes=codes or None,
            start=start,
            end=end,
            out_root=common.ROOT / "output" / "fund_attribution",
        )
    if common.show_outcome(outcome):
        st.session_state["fund_attribution_run_id"] = outcome.run_id
        st.session_state["fund_attribution_notice"] = (
            f"基金归因已生成：{outcome.run_id}"
        )
        st.rerun()


def _render(out_dir: Path, record: dict[str, Any]) -> None:
    payload = common.load_json(out_dir / "fund_attribution.json")
    if not payload:
        st.warning("结果文件缺失或损坏")
        common.render_log(out_dir)
        return
    rows = payload.get("rows") or []
    with_fee = [row.get("annual_fee_rate") for row in rows if row.get("annual_fee_rate") is not None]
    common.metric_strip(
        [
            {"label": "基金数", "value": len(rows)},
            {"label": "有基准", "value": sum(1 for row in rows if row.get("benchmark_code"))},
            {
                "label": "平均年费率",
                "value": common.format_pct(sum(with_fee) / len(with_fee)) if with_fee else "—",
            },
            {
                "label": "平均超额年化",
                "value": common.format_pct(
                    _average(row.get("excess_annualized") for row in rows)
                ),
                "tone": "pos" if (_average(row.get("excess_annualized") for row in rows) or 0) > 0 else "neg",
            },
        ]
    )
    monthly = common.load_csv(out_dir / "monthly.csv")
    _monthly_chart(monthly)
    _table(rows)
    _detail(rows, monthly)
    _downloads(out_dir, record)
    _caveats(payload.get("caveats") or [])


def _monthly_chart(monthly) -> None:
    """月度超额累计曲线；图表在前、明细表在后。"""
    if monthly is None or monthly.empty:
        return
    figure = go.Figure()
    for code, group in monthly.groupby("fund_code"):
        ordered = group.sort_values("month")
        cumulative = (1 + ordered["excess"].fillna(0)).cumprod() - 1
        figure.add_trace(
            go.Scatter(
                x=ordered["month"],
                y=cumulative,
                mode="lines+markers",
                name=str(code),
                line={"width": 2},
                marker={"size": 4},
                hovertemplate="%{x}　%{y:.2%}<extra>" + str(code) + "</extra>",
            )
        )
    if not figure.data:
        return
    figure.update_layout(yaxis_tickformat=".0%")
    st.plotly_chart(
        common.style_figure(figure, 260), use_container_width=True, theme=None
    )
    st.caption("月度超额累计（基金 − 基准，未扣费率）；区间与费率见下表。")


def _table(rows: list[dict[str, Any]]) -> None:
    headers = ["代码", "名称", "实际区间", "区间收益", "年化", "波动", "最大回撤", "基准", "超额年化", "年费率"]
    body = []
    classes = []
    for row in rows:
        excess = row.get("excess_annualized")
        tone = "pos" if excess is not None and excess > 0 else "neg" if excess is not None else ""
        body.append(
            [
                row.get("fund_code", ""),
                row.get("name", ""),
                f"{row.get('start_date', '')} ~ {row.get('end_date', '')}",
                common.format_pct(row.get("period_return")),
                common.format_pct(row.get("annualized_return")),
                common.format_pct(row.get("volatility")),
                common.format_pct(row.get("max_drawdown")),
                row.get("benchmark_code") or "—",
                common.format_pct(excess),
                common.format_pct(row.get("annual_fee_rate")),
            ]
        )
        classes.append([None] * 8 + [tone] + [None])
    common.html_table(
        headers,
        body,
        numeric=(3, 4, 5, 6, 8, 9),
        empty_text="没有可展示的基金归因结果",
        cell_classes=classes,
    )


def _detail(rows: list[dict[str, Any]], monthly) -> None:
    if not rows:
        return
    labels = {row["fund_code"]: f"{row['fund_code']} {row.get('name', '')}" for row in rows}
    selected = st.selectbox(
        "查看单只明细",
        list(labels),
        format_func=lambda key: labels[key],
        key="fund_attr_detail",
    )
    target = next(row for row in rows if row["fund_code"] == selected)
    fields = [
        ("净值口径", target.get("nav_basis") or "—"),
        ("区间天数", target.get("days")),
        ("基准区间收益", common.format_pct(target.get("benchmark_return"))),
        ("基准年化", common.format_pct(target.get("benchmark_annualized"))),
        ("超额收益（区间）", common.format_pct(target.get("excess_return"))),
        ("年费率", common.format_pct(target.get("annual_fee_rate"))),
        ("区间费率拖累", common.format_pct(target.get("fee_drag_period"))),
        ("月度观测", target.get("monthly_obs")),
    ]
    common.html_table(
        ["指标", "数值"],
        [[label, value] for label, value in fields],
        empty_text="没有可展示的明细",
    )
    for warning in target.get("warnings") or []:
        st.caption(f"注意：{warning}")
    if monthly is not None and not monthly.empty:
        part = monthly[monthly["fund_code"] == selected].tail(12)
        if not part.empty:
            common.section_label("// 最近 12 个月归因")
            body = [
                [
                    row["month"],
                    common.format_pct(row.get("fund_return")),
                    common.format_pct(row.get("benchmark_return")),
                    common.format_pct(row.get("excess")),
                ]
                for row in part.to_dict("records")
            ]
            common.html_table(
                ["月份", "基金收益", "基准收益", "超额"],
                body,
                numeric=(1, 2, 3),
                empty_text="没有可展示的月度归因",
            )
    if not target.get("benchmark_code"):
        st.caption("该基金没有匹配到基准，只展示自身收益；不会用其他指数替代。")


def _downloads(out_dir: Path, record: dict[str, Any]) -> None:
    run_id = record["run_id"]
    columns = st.columns(4)
    report = read_report(out_dir)
    if report:
        columns[0].download_button(
            "归因报告 Markdown",
            data=report.encode("utf-8"),
            file_name=f"{run_id}.md",
            mime="text/markdown",
            use_container_width=True,
        )
    for index, (name, label, mime) in enumerate(
        (
            ("fund_attribution.json", "结果 JSON", "application/json"),
            ("attribution.csv", "汇总 CSV", "text/csv"),
            ("monthly.csv", "月度 CSV", "text/csv"),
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
