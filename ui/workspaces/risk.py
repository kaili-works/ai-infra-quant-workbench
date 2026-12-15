"""风险监控页签：快变量事件复核与慢变量评分卡（M4-4F）。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import streamlit as st

from quant_workbench.application.export_service import read_report
from quant_workbench.application.risk_service import (
    ack_risk_event,
    add_risk_note,
    run_risk_and_archive,
)
from quant_workbench.data.schemas.risk import RISK_THEMES

from . import common


def render_tab(repo) -> None:
    st.caption(
        "公告与快讯为日批数据，不是实时监控；事件只触发复核，不改写评分或生成交易指令。"
        "慢变量评分由人工录入，必须保留来源与证据。"
    )
    notice = st.session_state.pop("risk_notice", None)
    if notice:
        st.info(notice)

    actions = st.columns([1, 2, 1.6], vertical_alignment="bottom")
    if actions[0].button("生成风险报告", type="primary", key="risk_run"):
        with st.spinner("正在汇总事件与评分卡…"):
            outcome = run_risk_and_archive(repo, out_root=common.ROOT / "output" / "risk")
        if common.show_outcome(outcome):
            st.session_state["risk_run_id"] = outcome.run_id
            st.session_state["risk_notice"] = f"风险报告已生成：{outcome.run_id}"
            st.rerun()
    actions[1].caption(
        "同步事件：`python -m quant_workbench.cli risk-sync --as-of 2026-12-09`；"
        "录入评分：`risk-note`。"
    )

    runs = repo.load_research_runs(limit=30, run_type="risk_monitor")
    if runs.empty:
        common.empty_state("还没有风险报告归档。")
    else:
        ids = runs["run_id"].tolist()
        selected = st.session_state.get("risk_run_id")
        index = ids.index(selected) if selected in ids else 0
        run_id = actions[2].selectbox("历史风险报告", ids, index=index, key="risk_select")
        record = repo.load_research_run(run_id)
        if record is None:
            st.warning("风险记录不存在")
        elif record["status"] != "completed":
            st.error(record.get("error_message") or "风险报告失败")
            common.render_log(Path(record["output_dir"]))
        else:
            _render(repo, Path(record["output_dir"]), record)

    st.divider()
    _note_form(repo)


def _render(repo, out_dir: Path, record: dict[str, Any]) -> None:
    payload = common.load_json(out_dir / "risk.json")
    if not payload:
        st.warning("风险结果文件缺失或损坏")
        common.render_log(out_dir)
        return
    summary = payload.get("summary") or {}
    common.metric_strip(
        [
            {"label": "事件", "value": summary.get("events", 0)},
            {
                "label": "未复核",
                "value": summary.get("unreviewed", 0),
                "tone": "amber" if summary.get("unreviewed") else "",
            },
            {
                "label": "风险/关注",
                "value": summary.get("risk_events", 0),
                "tone": "neg" if summary.get("risk_events") else "",
            },
            {"label": "评分项", "value": summary.get("scorecard", 0)},
            {"label": "覆盖主题", "value": summary.get("themes", 0)},
        ]
    )
    alerts = payload.get("alerts") or []
    if alerts:
        common.alerts_block(alerts)
    _events(payload.get("events") or [])
    _scorecard(payload.get("scorecard") or [])
    _ack(repo, payload.get("events") or [])
    _downloads(out_dir, record)
    _caveats(payload.get("caveats") or [])


def _events(events: list[dict[str, Any]]) -> None:
    common.section_label("// 快变量事件")
    rows = []
    classes = []
    for item in events[:60]:
        level = item.get("level", "info")
        tone = "neg" if level == "risk" else "amber" if level == "warn" else ""
        rows.append(
            [
                item.get("event_date", ""),
                item.get("event_type", ""),
                level,
                "是" if item.get("reviewed") else "否",
                item.get("title", ""),
                item.get("related_instruments") or "—",
                item.get("source", ""),
            ]
        )
        classes.append([None, None, tone, None, None, None, None])
    common.html_table(
        ["日期", "类型", "级别", "复核", "标题", "关联标的", "来源"],
        rows,
        empty_text="窗口内没有事件",
        cell_classes=classes,
    )


def _scorecard(items: list[dict[str, Any]]) -> None:
    common.section_label("// 慢变量评分卡")
    rows = [
        [
            item.get("theme", ""),
            item.get("scope", ""),
            item.get("track_id") or "—",
            f"{float(item.get('score', 0)):.1f}",
            f"{int(item.get('direction', 0)):+d}",
            item.get("as_of", ""),
            item.get("source", ""),
            item.get("evidence") or "—",
        ]
        for item in items
    ]
    common.html_table(
        ["主题", "范围", "赛道", "评分", "方向", "日期", "来源", "证据"],
        rows,
        numeric=(3, 4),
        empty_text="还没有人工评分",
    )


def _ack(repo, events: list[dict[str, Any]]) -> None:
    pending = [item for item in events if not item.get("reviewed")]
    if not pending:
        return
    labels = {
        item["event_id"]: f"{item['event_date']} {item['title'][:60]}" for item in pending
    }
    selected = st.selectbox(
        "待复核事件",
        list(labels),
        format_func=lambda key: labels[key],
        key="risk_ack_select",
    )
    if st.button("标记已复核", key="risk_ack_btn"):
        if ack_risk_event(repo, selected):
            st.session_state["risk_notice"] = f"已标记复核：{selected}"
            st.rerun()
        else:
            st.error("事件不存在或已复核")


def _note_form(repo) -> None:
    common.section_label("// 录入慢变量评分")
    with st.form("risk_note_form"):
        row_one = st.columns(3)
        scope = row_one[0].selectbox("范围", ["portfolio", "track"])
        track_id = row_one[1].text_input("赛道（track 范围必填）", value="")
        theme = row_one[2].selectbox("主题", list(RISK_THEMES))
        row_two = st.columns(3)
        score = row_two[0].number_input("评分（0-100）", min_value=0.0, max_value=100.0, value=50.0)
        direction = row_two[1].selectbox("方向", [-1, 0, 1], index=1)
        note_date = row_two[2].date_input("评分日期", value=date.today(), max_value=date.today())
        source = st.text_input("来源", value="manual")
        evidence = st.text_input("证据 / 链接", value="")
        note = st.text_input("备注", value="")
        submitted = st.form_submit_button("记录评分", type="primary")
    if not submitted:
        return
    try:
        saved = add_risk_note(
            repo,
            theme=theme,
            score=score,
            as_of=note_date,
            scope=scope,
            track_id=track_id,
            direction=direction,
            source=source,
            evidence=evidence,
            note=note,
        )
    except ValueError as exc:
        st.error(str(exc))
        return
    st.session_state["risk_notice"] = f"已记录 {saved.theme} 评分 {saved.score:.1f}。"
    st.rerun()


def _downloads(out_dir: Path, record: dict[str, Any]) -> None:
    run_id = record["run_id"]
    columns = st.columns(4)
    report = read_report(out_dir)
    if report:
        columns[0].download_button(
            "风险报告 Markdown",
            data=report.encode("utf-8"),
            file_name=f"{run_id}.md",
            mime="text/markdown",
            use_container_width=True,
        )
    for index, (name, label) in enumerate(
        (
            ("risk.json", "风险 JSON"),
            ("events.csv", "事件 CSV"),
            ("scorecard.csv", "评分卡 CSV"),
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
