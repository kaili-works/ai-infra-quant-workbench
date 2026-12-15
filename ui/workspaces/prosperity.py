"""景气度看板：赛道财务、估值、动量、成交额与人工观察（M4-4H）。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from quant_workbench.application.export_service import read_report
from quant_workbench.application.prosperity_compare import (
    board_history_series,
    load_board_history,
)
from quant_workbench.application.prosperity_service import (
    add_prosperity_note,
    run_prosperity_and_archive,
)
from quant_workbench.domain.prosperity import PROSPERITY_ITEMS
from quant_workbench.domain.strategy import ConfigError
from quant_workbench.infrastructure.config import load_strategy_config

from . import common

_SHORT_NAMES = {
    "semiconductor_equipment": "半导体与芯片",
    "optical_module": "光模块",
    "idc_compute": "IDC/算力",
    "power_cooling": "电源温控",
}

# 指标 → (字段名, 单位)；pp 表示百分点，pct 表示 0—1 的比例
_TREND_METRICS = {
    "营收增速": ("revenue_yoy", "pp"),
    "净利增速": ("net_profit_yoy", "pp"),
    "毛利率": ("gross_margin", "pp"),
    "ROE": ("roe", "pp"),
    "盈利收益率": ("earnings_yield", "pct"),
    "估值分位": ("valuation_percentile", "pct"),
    "20 日动量": ("momentum_20d", "pct"),
    "60 日动量": ("momentum_60d", "pct"),
    "成交额占比": ("turnover_share", "pct"),
    "拥挤度": ("crowding", "pct"),
}


def _short_name(item: dict[str, Any]) -> str:
    return _SHORT_NAMES.get(item.get("track_id", ""), item.get("name", ""))


def render(repo, db_path: str) -> None:
    common.page_head(
        "01 / PROSPERITY",
        "景气度看板",
        "看4条赛道的财务、估值、动量，随时监测赛道热度",
    )
    notice = st.session_state.pop("prosperity_notice", None)
    if notice:
        st.info(notice)

    options = common.config_options()
    if not options:
        st.error("configs/ 下没有可用方案")
        return
    config_path = common.default_config_path(options)

    controls = st.columns([1, 1, 2, 1], vertical_alignment="bottom")
    as_of = controls[0].date_input(
        "数据时点", value=date.today(), max_value=date.today(), key="pros_as_of"
    )
    report_label = controls[1].selectbox(
        "报告类型", ["单期看板", "季度对比"], key="pros_type"
    )
    report_type = "quarterly" if report_label == "季度对比" else "snapshot"
    baseline_run_id: str | None = None
    if report_type == "quarterly":
        history = repo.load_research_runs(
            limit=20, run_type="prosperity", status="completed"
        )
        candidates = history["run_id"].tolist() if not history.empty else []
        picked = controls[2].selectbox(
            "上期看板（自动 = 更早的最近一次）",
            ["自动"] + candidates,
            key="pros_base",
        )
        baseline_run_id = None if picked == "自动" else picked
    run_clicked = controls[3].button("生成看板", type="primary", key="pros_run")
    controls[2].caption("看板只描述现状，不直接改写赛道权重，也不生成交易指令。")

    if run_clicked:
        try:
            strategy = load_strategy_config(common.ROOT / config_path)
        except ConfigError as exc:
            st.error(str(exc))
            return
        with st.spinner("正在聚合财务、估值、动量与成交额…"):
            try:
                outcome = run_prosperity_and_archive(
                    repo,
                    strategy,
                    as_of,
                    out_root=common.ROOT / "output" / "prosperity",
                    strategy_source=config_path,
                    report_type=report_type,
                    baseline_run_id=baseline_run_id,
                )
            except ValueError as exc:
                st.error(str(exc))
                return
        if common.show_outcome(outcome):
            st.session_state["prosperity_run_id"] = outcome.run_id
            st.session_state["prosperity_notice"] = f"景气度看板已生成：{outcome.run_id}"
            st.rerun()
        else:
            st.session_state.pop("prosperity_run_id", None)

    runs = repo.load_research_runs(limit=1, run_type="prosperity")
    if runs.empty:
        common.empty_state("还没有景气度看板。选择数据时点后点击“生成看板”。")
    else:
        run_id = str(runs.iloc[0]["run_id"])
        record = repo.load_research_run(run_id)
        if record is None:
            st.warning("看板记录不存在")
        elif record["status"] != "completed":
            st.error(record.get("error_message") or "看板生成失败")
            common.render_log(Path(record["output_dir"]))
        else:
            st.caption(f"显示最近一次看板：{run_id}")
            _render_board(repo, Path(record["output_dir"]), record)

    st.divider()
    _note_form(repo, config_path, as_of)
    _live_notes(repo, as_of)
    _caveats()


def _render_board(repo, out_dir: Path, record: dict[str, Any]) -> None:
    payload = common.load_json(out_dir / "prosperity.json")
    if not payload:
        st.warning("看板结果文件缺失或损坏")
        common.render_log(out_dir)
        return
    tracks = payload.get("tracks") or []
    common.metric_strip(
        [
            {"label": "赛道数", "value": len(tracks)},
            {"label": "人工观察", "value": payload.get("notes_count", 0)},
            {"label": "数据时点", "value": payload.get("as_of", "—")},
            {"label": "行情日期", "value": payload.get("price_date") or "—"},
        ]
    )
    left, right = st.columns(2, gap="large")
    with left:
        common.section_label("// 财务景气")
        _financial_chart(tracks)
    with right:
        common.section_label("// 动量与拥挤")
        _crowding_chart(tracks)
    _trend_section(repo)
    common.section_label("// 赛道横向对比")
    _table(tracks)
    _comparison(out_dir)
    _downloads(out_dir, record)


def _table(tracks: list[dict[str, Any]]) -> None:
    headers = [
        "赛道",
        "层级",
        "成员",
        "营收增速",
        "净利增速",
        "毛利率",
        "毛利率变化",
        "盈利收益率",
        "估值分位",
        "20日动量",
        "60日动量",
        "成交额占比",
        "拥挤度",
    ]
    rows = []
    classes = []
    for item in tracks:
        momentum = item.get("momentum_60d")
        crowding = item.get("crowding")
        growth = item.get("revenue_yoy")
        rows.append(
            [
                item.get("name", ""),
                item.get("tier", ""),
                item.get("members", 0),
                _pp(item.get("revenue_yoy")),
                _pp(item.get("net_profit_yoy")),
                _pp(item.get("gross_margin")),
                _pp(item.get("gross_margin_delta"), signed=True),
                _pct(item.get("earnings_yield")),
                _pct(item.get("valuation_percentile")),
                _pct(item.get("momentum_20d")),
                _pct(momentum),
                _pct(item.get("turnover_share")),
                _pct(crowding),
            ]
        )
        growth_class = _tone(growth)
        momentum_class = _tone(momentum)
        crowded_class = "amber" if crowding is not None and crowding >= 0.7 else ""
        classes.append(
            [
                None,
                None,
                None,
                growth_class,
                growth_class,
                None,
                _tone(item.get("gross_margin_delta")),
                None,
                None,
                None,
                momentum_class,
                None,
                crowded_class,
            ]
        )
    common.html_table(headers, rows, numeric=tuple(range(2, 13)), cell_classes=classes)


def _financial_chart(tracks: list[dict[str, Any]]) -> None:
    names = [_short_name(item) for item in tracks]
    figure = go.Figure()
    figure.add_trace(
        go.Bar(
            x=names,
            y=[item.get("revenue_yoy") for item in tracks],
            name="营收增速",
            marker_color=common.TW["accent"],
        )
    )
    figure.add_trace(
        go.Bar(
            x=names,
            y=[item.get("net_profit_yoy") for item in tracks],
            name="净利增速",
            marker_color=common.TW["violet"],
        )
    )
    figure.update_layout(barmode="group", yaxis_title="百分点")
    st.plotly_chart(common.style_figure(figure, 300), use_container_width=True, theme=None)


def _crowding_chart(tracks: list[dict[str, Any]]) -> None:
    points = [
        item
        for item in tracks
        if item.get("momentum_60d") is not None and item.get("crowding") is not None
    ]
    if not points:
        common.empty_state("动量或拥挤度样本不足，暂不绘制散点。")
        return
    figure = go.Figure(
        go.Scatter(
            x=[item["momentum_60d"] for item in points],
            y=[item["crowding"] for item in points],
            text=[_short_name(item) for item in points],
            mode="markers+text",
            textposition="top center",
            textfont={"size": 11},
            cliponaxis=False,
            marker={
                "size": [
                    18 + max(0.0, item.get("turnover_share") or 0.0) * 420
                    for item in points
                ],
                "opacity": 0.75,
                "color": [item["crowding"] for item in points],
                "colorscale": [
                    [0.0, common.TW["accent"]],
                    [1.0, common.TW["amber"]],
                ],
                "line": {"color": "rgba(223,231,246,0.5)", "width": 1},
            },
        )
    )
    figure.update_layout(
        xaxis_title="60 日动量",
        yaxis_title="拥挤度",
        xaxis_tickformat=".0%",
        yaxis_tickformat=".0%",
        xaxis_range=[
            min(item["momentum_60d"] for item in points) - 0.02,
            max(item["momentum_60d"] for item in points) + 0.09,
        ],
        yaxis_range=[0.0, 1.0],
        showlegend=False,
    )
    st.plotly_chart(common.style_figure(figure, 300), use_container_width=True, theme=None)
    st.caption("横轴 60 日动量、纵轴拥挤度（横截面分位），气泡大小 = 成交额占比。")


def _downloads(out_dir: Path, record: dict[str, Any]) -> None:
    run_id = record["run_id"]
    columns = st.columns(5)
    report = read_report(out_dir)
    if report:
        columns[0].download_button(
            "看板 Markdown",
            data=report.encode("utf-8"),
            file_name=f"{run_id}.md",
            mime="text/markdown",
            use_container_width=True,
        )
    for index, (name, label) in enumerate(
        (
            ("prosperity.json", "看板 JSON"),
            ("tracks.csv", "赛道 CSV"),
            ("notes.csv", "观察 CSV"),
            ("comparison.csv", "对比 CSV"),
        ),
        start=1,
    ):
        path = out_dir / name
        if not path.is_file():
            continue
        columns[index].download_button(
            label,
            data=path.read_bytes(),
            file_name=f"{run_id}_{name}",
            mime="application/json" if name.endswith(".json") else "text/csv",
            use_container_width=True,
        )


def _note_form(repo, config_path: str, as_of: date) -> None:
    common.section_label("// 录入人工观察")
    st.caption("产品价格、订单/招标、产能利用率、库存等无法稳定自动获取的字段由人工录入，保留日期与来源。")
    try:
        strategy = load_strategy_config(common.ROOT / config_path)
    except ConfigError as exc:
        st.error(str(exc))
        return
    track_labels = {track.track_id: track.name for track in strategy.tracks.items}
    with st.form("prosperity_note_form"):
        row_one = st.columns(3)
        track_id = row_one[0].selectbox(
            "赛道", list(track_labels), format_func=lambda key: track_labels[key]
        )
        item = row_one[1].selectbox("观察项", list(PROSPERITY_ITEMS))
        note_date = row_one[2].date_input("观察日期", value=as_of, max_value=date.today())
        row_two = st.columns(3)
        raw_value = row_two[0].text_input("数值（可空）", value="")
        unit = row_two[1].text_input("单位", value="", placeholder="元 / % / 天")
        source = row_two[2].text_input("来源", value="manual")
        note = st.text_input("备注", value="")
        submitted = st.form_submit_button("记录观察", type="primary")
    if not submitted:
        return
    try:
        value = float(raw_value) if raw_value.strip() else None
    except ValueError:
        st.error("数值必须是数字，或留空。")
        return
    try:
        saved = add_prosperity_note(
            repo,
            strategy,
            track_id=track_id,
            item=item,
            as_of=note_date,
            value=value,
            unit=unit,
            source=source,
            note=note,
        )
    except ValueError as exc:
        st.error(str(exc))
        return
    st.session_state["prosperity_notice"] = (
        f"已记录 {saved.track_id} / {saved.item}（{saved.as_of}）。重新生成看板可写入归档。"
    )
    st.rerun()


def _live_notes(repo, as_of: date) -> None:
    notes = repo.load_prosperity_notes(as_of)
    common.section_label("// 最近人工观察")
    if notes.empty:
        common.empty_state("还没有人工观察记录。")
        return
    rows = []
    for row in notes.head(12).to_dict("records"):
        value = "" if pd.isna(row["value"]) else f"{float(row['value']):g}"
        rows.append(
            [
                str(row["as_of"]),
                str(row["track_id"]),
                str(row["item"]),
                value,
                str(row["unit"] or ""),
                str(row["source"] or ""),
                str(row["note"] or ""),
            ]
        )
    common.html_table(
        ["日期", "赛道", "观察项", "数值", "单位", "来源", "备注"],
        rows,
        numeric=(3,),
    )


def _caveats() -> None:
    # 与 prosperity_service.CAVEATS 保持一致；页面只展示口径，不重复计算。
    from quant_workbench.application.prosperity_service import CAVEATS

    with st.expander("口径与局限"):
        for item in CAVEATS:
            st.markdown(f"- {item}")


def _comparison(out_dir: Path) -> None:
    payload = common.load_json(out_dir / "comparison.json")
    if not payload:
        return
    counts = payload.get("counts") or {}
    common.section_label(
        "// 季度对比（上期 "
        f"{payload.get('baseline_run_id') or '—'} · "
        f"{payload.get('baseline_as_of') or '—'}）"
    )
    common.metric_strip(
        [
            {"label": "改善", "value": counts.get("改善", 0), "tone": "pos"},
            {"label": "恶化", "value": counts.get("恶化", 0), "tone": "neg"},
            {"label": "过热", "value": counts.get("过热", 0), "tone": "amber"},
            {"label": "平稳", "value": counts.get("平稳", 0)},
        ]
    )
    headers = [
        "赛道",
        "信号",
        "营收增速",
        "变化",
        "净利增速",
        "变化",
        "毛利率",
        "变化",
        "拥挤度",
        "变化",
        "名次",
    ]
    rows = []
    classes = []
    for item in payload.get("changes") or []:
        signal = str(item.get("signal") or "")
        tone = {"改善": "pos", "恶化": "neg", "过热": "amber"}.get(signal, "")
        rows.append(
            [
                item.get("name", ""),
                signal,
                _pp(item.get("revenue_yoy")),
                _signed_pp(item.get("revenue_yoy_delta")),
                _pp(item.get("net_profit_yoy")),
                _signed_pp(item.get("net_profit_yoy_delta")),
                _pp(item.get("gross_margin")),
                _signed_pp(item.get("gross_margin_delta")),
                _pct(item.get("crowding")),
                _signed_pct(item.get("crowding_delta")),
                _rank(item.get("rank_before"), item.get("rank_after")),
            ]
        )
        classes.append(
            [None, tone, None, None, None, None, None, None, None, None, None]
        )
    common.html_table(
        headers,
        rows,
        numeric=(2, 3, 4, 5, 6, 7, 8, 9),
        cell_classes=classes,
        empty_text="没有可对比的赛道",
    )
    added = payload.get("added") or []
    removed = payload.get("removed") or []
    if added or removed:
        st.caption(
            "赛道口径变化："
            + (f"新增 {'、'.join(added)}；" if added else "")
            + (f"退出 {'、'.join(removed)}" if removed else "")
        )
    st.caption("信号阈值：增速变化 ≥5pp 或毛利率变化 ≥2pp 记改善/恶化；拥挤度 ≥80% 且 60 日动量回落记过热。")


def _trend_section(repo) -> None:
    boards = load_board_history(repo)
    if len(boards) < 2:
        return
    series = board_history_series(boards)
    if not series:
        return
    common.section_label("// 多期趋势")
    control, note = st.columns([1, 3], vertical_alignment="bottom")
    label = control.selectbox("指标", list(_TREND_METRICS), key="pros_trend_metric")
    key, unit = _TREND_METRICS[label]
    note.caption(
        f"共 {len(boards)} 期归档看板（{boards[0].get('as_of')} → {boards[-1].get('as_of')}）；"
        "同一数据时点只取最新一次；财务指标只在报告期更新时变化，"
        "动量和拥挤度随行情变化。"
    )
    figure = go.Figure()
    for item in series:
        points = [
            point for point in item["points"] if point["values"].get(key) is not None
        ]
        if not points:
            continue
        name = _short_name(item)
        figure.add_trace(
            go.Scatter(
                x=[point["as_of"] for point in points],
                y=[point["values"][key] for point in points],
                mode="lines+markers",
                name=name,
                line={"width": 2},
                marker={"size": 6},
                hovertemplate=(
                    "%{x}　%{y:.3f}<extra>" + name + "</extra>"
                    if unit == "pct"
                    else "%{x}　%{y:.1f}pp<extra>" + name + "</extra>"
                ),
            )
        )
    if not figure.data:
        common.empty_state("所选指标在已归档看板里都没有数值。")
        return
    figure.update_layout(
        xaxis={"type": "category", "title": "数据时点"},
        yaxis={
            "title": "百分点" if unit == "pp" else "比例",
            "tickformat": ".0f" if unit == "pp" else ".0%",
        },
    )
    st.plotly_chart(common.style_figure(figure, 320), use_container_width=True, theme=None)


def _signed_pp(value: Any) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):+.1f}pp"


def _signed_pct(value: Any) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):+.1%}"


def _rank(before: Any, after: Any) -> str:
    if before is None or after is None:
        return "—"
    shift = int(before) - int(after)
    if shift == 0:
        return f"{int(after)}（持平）"
    return f"{int(before)}→{int(after)}"


def _pp(value: Any, signed: bool = False) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):+.1f}pp" if signed else f"{float(value):.1f}%"


def _pct(value: Any) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):.1%}"


def _tone(value: Any) -> str:
    if value is None or pd.isna(value):
        return ""
    return "pos" if float(value) >= 0 else "neg"
