"""持仓复盘页：录入真实持仓，查看估值、暴露、告警与模型差异（M4-4E）。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from quant_workbench.application.export_service import read_report
from quant_workbench.application.holdings_service import (
    add_holding_event,
    build_holdings_report,
    import_holdings,
    run_holdings_review_and_archive,
)
from quant_workbench.domain.holdings import HoldingError

from . import common

_TEMPLATE = (
    "event_date,instrument_id,event_type,quantity,price,fee,note\n"
    "2026-01-05,600000.SH,init,1000,10.00,5,初始持仓示例\n"
    "2026-03-02,600000.SH,buy,500,11.20,6,加仓示例\n"
    "2026-06-10,600000.SH,sell,300,12.50,4,减仓示例\n"
)


def render(repo, db_path: str) -> None:
    common.page_head(
        "05 / HOLDINGS",
        "持仓复盘",
        "支持虚拟和真实持仓双模式，看看我的持仓和理想模型差在哪？",
    )
    notice = st.session_state.pop("holdings_notice", None)
    if notice:
        st.info(notice)

    _rebalance_card(repo)

    controls = st.columns([1, 2, 3])
    as_of = controls[0].date_input(
        "数据时点", value=date.today(), max_value=date.today(), key="hold_as_of"
    )
    selections = repo.load_research_runs(limit=100, run_type="selection", status="completed")
    model_options = selections["run_id"].tolist() + ["不对比模型"]
    chosen = controls[1].selectbox("模型对照", model_options, index=0, key="hold_model")
    controls[2].caption("模型对照只做权重差异，不把真实持仓并入回测。")
    selection_id = None if chosen == "不对比模型" else chosen

    try:
        report = build_holdings_report(repo, as_of=as_of, selection_run_id=selection_id)
    except (ValueError, HoldingError) as exc:
        st.error(f"持仓重放失败：{exc}")
        return

    _overview(report)
    if report.alerts:
        common.alerts_block([item.to_dict() for item in report.alerts])

    detail, exposure, import_tab, archive = st.tabs(
        ["持仓明细", "暴露与模型差异", "录入与导入", "复盘归档"]
    )
    with detail:
        _positions(report)
    with exposure:
        _exposures(report)
        _model_diff(report)
    with import_tab:
        _manual_form(repo)
        st.divider()
        _import_form(repo)
    with archive:
        _archive(repo, as_of, selection_id)


def _rebalance_card(repo) -> None:
    runs = repo.load_research_runs(limit=1, run_type="tracking", status="completed")
    if runs.empty:
        common.section_label("// 本期调仓建议")
        st.caption("还没有调仓专项。可到“定期追踪”生成后再回来对照。")
        if st.button("去定期追踪", key="holding_goto_tracking"):
            common.switch_page("tracking")
        return

    run_id = str(runs.iloc[0]["run_id"])
    record = repo.load_research_run(run_id)
    payload = (
        common.load_json(Path(record["output_dir"]) / "tracking.json")
        if record
        else None
    )
    if not payload:
        common.section_label("// 本期调仓建议")
        st.warning("最近一次调仓专项文件缺失或损坏。")
        return

    rows = payload.get("rows") or []
    buys = sum(1 for row in rows if row.get("action") in {"建仓", "加仓"})
    sells = sum(1 for row in rows if row.get("action") in {"减仓", "清仓"})
    with st.container(border=True):
        left, right = st.columns([4, 1], vertical_alignment="center")
        with left:
            common.section_label("// 本期调仓建议")
            st.markdown(
                f"<span class='tw-chip core'>调仓专项 {run_id}</span>　"
                f"<span class='tw-chip'>调仓记录 {len(rows)}</span>　"
                f"<span class='tw-chip'>买入/加仓 {buys}</span>　"
                f"<span class='tw-chip'>卖出/减仓 {sells}</span>　"
                f"<span class='tw-chip'>估算成本 {_money(payload.get('cost_estimate'))}</span>",
                unsafe_allow_html=True,
            )
            st.caption(
                f"基线 {payload.get('baseline_date') or '—'} → "
                f"本期 {payload.get('current_date') or '—'}　"
                f"不交易带 {_pct(payload.get('band'))}　"
                f"宽带后单边换手 {_pct(payload.get('turnover_banded'))}"
            )
        with right:
            if st.button(
                "查看完整调仓专项",
                key="holding_open_tracking",
                use_container_width=True,
            ):
                common.switch_page("tracking")


def _overview(report) -> None:
    tone = ""
    if report.unrealized_pnl:
        tone = "pos" if report.unrealized_pnl >= 0 else "neg"
    realized_tone = ""
    if report.realized_pnl:
        realized_tone = "pos" if report.realized_pnl >= 0 else "neg"
    overlap = report.diff.overlap_weight if report.diff else None
    has_positions = bool(report.positions)
    common.metric_strip(
        [
            {"label": "持仓数", "value": len(report.positions)},
            {
                "label": "持仓市值",
                "value": _money(report.market_value) if has_positions else "—",
                "delta": f"成本 {_money(report.total_cost)}" if has_positions else "",
            },
            {
                "label": "浮动盈亏",
                "value": _money(report.unrealized_pnl) if has_positions else "—",
                "tone": tone,
            },
            {
                "label": "已实现盈亏",
                "value": _money(report.realized_pnl) if has_positions else "—",
                "tone": realized_tone,
            },
            {"label": "模型重合", "value": _pct(overlap), "tone": "pos" if overlap else ""},
            {
                "label": "缺失行情",
                "value": len(report.missing_prices),
                "tone": "amber" if report.missing_prices else "",
                "delta": f"行情日 {report.price_date or '—'}",
            },
        ]
    )


def _positions(report) -> None:
    if not report.positions:
        common.empty_state("还没有持仓。切到“录入与导入”添加初始持仓，或上传 CSV / XLSX。")
        return
    headers = ["代码", "名称", "赛道", "板块", "数量", "成本价", "现价", "市值", "权重", "浮动盈亏", "收益率"]
    rows = []
    classes = []
    for item in report.positions:
        pnl = item.unrealized_pnl
        pnl_class = "" if pnl is None else ("pos" if pnl >= 0 else "neg")
        rows.append(
            [
                item.instrument_id,
                item.name,
                item.track_id,
                item.board,
                f"{item.quantity:,.0f}",
                f"{item.average_cost:,.3f}",
                "—" if item.price is None else f"{item.price:,.3f}",
                _money(item.market_value),
                _pct(item.weight),
                "—" if pnl is None else f"{pnl:+,.0f}",
                _pct(item.unrealized_return),
            ]
        )
        classes.append([None, None, None, None, None, None, None, None, None, pnl_class, pnl_class])
    common.html_table(
        headers,
        rows,
        numeric=(4, 5, 6, 7, 8, 9, 10),
        cell_classes=classes,
    )
    st.caption(
        "成本价为加权买入成本（含费用），不随行情变化；现价为数据时点前最近收盘价，"
        "用于市值、权重与浮动盈亏。"
    )
    caption = f"共 {len(report.positions)} 只；已清仓 {len(report.closed_positions)} 只。"
    if report.missing_prices:
        caption += f" 未定价：{'、'.join(report.missing_prices[:5])}。"
    st.caption(caption)


def _exposures(report) -> None:
    left, right = st.columns(2)
    with left:
        common.section_label("// 赛道暴露")
        common.html_table(
            ["赛道", "权重"],
            [[key, _pct(value)] for key, value in report.track_exposure.items()],
            numeric=(1,),
            empty_text="暂无可计算的赛道暴露",
        )
    with right:
        common.section_label("// 板块暴露")
        common.html_table(
            ["板块", "权重"],
            [[key, _pct(value)] for key, value in report.board_exposure.items()],
            numeric=(1,),
            empty_text="暂无可计算的板块暴露",
        )


def _model_diff(report) -> None:
    common.section_label("// 与模型组合差异")
    if report.diff is None:
        common.empty_state("没有可用于对照的已完成选股运行。")
        return
    st.caption(
        f"对照 {report.diff.selection_run_id}　重合权重 {_pct(report.diff.overlap_weight)}　"
        f"单边偏离 {_pct(report.diff.tracking_diff)}　模型现金 {_pct(report.diff.model_cash)}"
    )
    rows = [
        [
            row.instrument_id,
            row.name,
            _pct(row.model_weight),
            _pct(row.holding_weight),
            f"{row.delta:+.2%}",
            row.status,
        ]
        for row in report.diff.rows
    ]
    common.html_table(
        ["代码", "名称", "模型权重", "持仓权重", "差异", "状态"],
        rows,
        numeric=(2, 3, 4),
        empty_text="模型与持仓都没有权重",
    )


def _manual_form(repo) -> None:
    common.section_label("// 追加事件")
    st.caption("init 用于建立初始持仓；同一标的不允许重复 init。卖出数量不能超过当前持仓。")
    with st.form("holding_add_form"):
        row_one = st.columns(3)
        instrument = row_one[0].text_input("证券代码", placeholder="600000.SH")
        event_type = row_one[1].selectbox(
            "类型",
            ["buy", "sell", "init"],
            format_func=lambda item: {"buy": "买入", "sell": "卖出", "init": "初始"}[item],
        )
        event_date = row_one[2].date_input("事件日期", value=date.today())
        row_two = st.columns(3)
        quantity = row_two[0].number_input("数量（股）", min_value=1.0, value=100.0, step=100.0)
        price = row_two[1].number_input("成交价", min_value=0.0, value=10.0, step=0.01, format="%.3f")
        fee = row_two[2].number_input("费用", min_value=0.0, value=0.0, step=1.0)
        note = st.text_input("备注", value="")
        submitted = st.form_submit_button("追加事件", type="primary")
    if not submitted:
        return
    try:
        event = add_holding_event(
            repo,
            instrument_id=instrument,
            event_type=event_type,
            event_date=event_date,
            quantity=quantity,
            price=price,
            fee=fee,
            note=note,
        )
    except (ValueError, HoldingError) as exc:
        st.error(str(exc))
        return
    st.session_state["holdings_notice"] = (
        f"已追加 {event.event_type} {event.instrument_id} {event.quantity:g} 股。"
    )
    st.rerun()


def _import_form(repo) -> None:
    common.section_label("// 批量导入")
    st.caption(
        "支持 CSV / XLSX，列：event_date、instrument_id、event_type、quantity、price，"
        "可选 fee、note。同一文件重复导入会自动跳过。"
    )
    st.download_button(
        "下载 CSV 模板",
        data=_TEMPLATE.encode("utf-8-sig"),
        file_name="holding_template.csv",
        mime="text/csv",
    )
    uploaded = st.file_uploader("选择文件", type=["csv", "xlsx"], key="hold_upload")
    if uploaded is None:
        return
    payload = uploaded.getvalue()
    try:
        preview = import_holdings(repo, payload, filename=uploaded.name, apply=False)
    except ValueError as exc:
        st.error(f"解析失败：{exc}")
        return

    st.caption(
        f"解析 {preview.rows} 行，有效 {len(preview.events)} 条，"
        f"重复 {len(preview.skipped)} 条，错误 {len(preview.errors)} 条。"
    )
    for message in preview.errors[:10]:
        st.error(message)
    if preview.events:
        common.html_table(
            ["日期", "代码", "类型", "数量", "价格", "费用", "备注"],
            [
                [
                    event.event_date.isoformat(),
                    event.instrument_id,
                    event.event_type,
                    f"{event.quantity:,.0f}",
                    f"{event.price:,.3f}",
                    f"{event.fee:,.2f}",
                    event.note,
                ]
                for event in preview.events[:50]
            ],
            numeric=(3, 4, 5),
        )
        if st.button(
            f"确认导入 {len(preview.events)} 条",
            type="primary",
            disabled=bool(preview.errors) or not preview.events,
        ):
            result = import_holdings(repo, payload, filename=uploaded.name, apply=True)
            if result.errors:
                st.error("导入失败：" + "；".join(result.errors[:3]))
            else:
                st.session_state["holdings_notice"] = f"已导入 {result.appended} 条持仓事件。"
                st.rerun()


def _archive(repo, as_of: date, selection_id: str | None) -> None:
    common.section_label("// 生成复盘归档")
    st.caption(
        "写入 output/holdings/，并在 research_run 留下 holdings_review 记录；"
        "报告、持仓、暴露与模型差异都可下载。"
    )
    if st.button("生成复盘归档", type="primary", key="hold_archive_run"):
        try:
            outcome = run_holdings_review_and_archive(
                repo,
                as_of=as_of,
                selection_run_id=selection_id,
            )
        except ValueError as exc:
            st.error(str(exc))
        else:
            if outcome.status == "completed":
                st.session_state["holdings_review_run_id"] = outcome.run_id
                st.session_state["holdings_notice"] = f"复盘归档完成：{outcome.run_id}"
                st.rerun()
            else:
                st.error(f"复盘归档失败：{outcome.error}")
                common.render_log(outcome.out_dir)

    runs = repo.load_research_runs(limit=50, run_type="holdings_review")
    if runs.empty:
        common.empty_state("还没有持仓复盘归档。")
        return
    ids = runs["run_id"].tolist()
    selected = st.session_state.get("holdings_review_run_id")
    index = ids.index(selected) if selected in ids else 0
    run_id = st.selectbox("历史复盘", ids, index=index, key="hold_archive_select")
    record = repo.load_research_run(run_id)
    if record is None:
        st.warning("复盘记录不存在")
        return
    summary = common.parse_summary(record)
    common.metric_strip(
        [
            {"label": "持仓数", "value": summary.get("positions", "—")},
            {"label": "市值", "value": _money(summary.get("market_value"))},
            {"label": "浮动盈亏", "value": _money(summary.get("unrealized_pnl"))},
            {"label": "告警", "value": summary.get("alerts", "—")},
            {"label": "模型偏离", "value": _pct(summary.get("tracking_diff"))},
        ]
    )
    out_dir = Path(record["output_dir"])
    if record["status"] != "completed":
        st.error(record.get("error_message") or "复盘运行失败")
        common.render_log(out_dir)
        return
    columns = st.columns(5)
    report_text = read_report(out_dir)
    if report_text:
        columns[0].download_button(
            "报告 Markdown",
            data=report_text.encode("utf-8"),
            file_name=f"{run_id}.md",
            mime="text/markdown",
            use_container_width=True,
        )
    for index, (name, label) in enumerate(
        (
            ("review.json", "复盘 JSON"),
            ("positions.csv", "持仓 CSV"),
            ("exposures.csv", "暴露 CSV"),
            ("model_diff.csv", "差异 CSV"),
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
    if report_text:
        with st.expander("复盘报告"):
            st.markdown(report_text)


def _money(value: Any) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):,.0f}"


def _pct(value: Any) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):.1%}"
