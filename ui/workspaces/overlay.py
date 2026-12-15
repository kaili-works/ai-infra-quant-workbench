"""风险叠加页签：极端估值与下行波动门槛的 what-if 回测。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from quant_workbench.application.export_service import read_report
from quant_workbench.application.overlay_service import run_overlay_whatif_and_archive
from quant_workbench.domain.strategy import ConfigError
from quant_workbench.infrastructure.config import load_strategy_config

from . import common


def render_tab(repo) -> None:
    st.caption(
        "复用同一份选股结果，只改变目标组合的剔除与权重调制。"
        "极端估值按 PE/PB 历史分位，下行波动按最近 120 个交易日；不改默认配置。"
    )
    notice = st.session_state.pop("overlay_notice", None)
    if notice:
        st.info(notice)
    options = common.config_options()
    if not options:
        st.error("configs/ 下没有可用方案")
        return
    controls = st.columns(
        [1.2, 0.65, 0.65, 0.65, 0.65, 0.65, 1.25, 1.3], vertical_alignment="bottom"
    )
    config_path = controls[0].selectbox(
        "方案",
        options,
        index=options.index(common.default_config_path(options)),
        format_func=common.config_label,
        key="ovl_config",
    )
    start = controls[1].date_input("开始", value=date(2021, 1, 1), key="ovl_start")
    end = controls[2].date_input("结束", value=date.today(), key="ovl_end")
    frequency = controls[3].selectbox("频率", ["quarterly", "monthly"], key="ovl_freq")
    extreme = controls[4].selectbox(
        "极端估值", [0.85, 0.90, 0.95], index=1, key="ovl_extreme"
    )
    downside = controls[5].selectbox(
        "下行门槛", [0.75, 0.80, 0.90], index=1, key="ovl_downside"
    )
    if controls[6].button("运行风险叠加 what-if", type="primary", key="ovl_run"):
        try:
            strategy = load_strategy_config(common.ROOT / config_path)
        except ConfigError as exc:
            st.error(str(exc))
            return
        with st.spinner("正在跑基线、估值、下行波动与叠加变体…"):
            outcome = run_overlay_whatif_and_archive(
                repo,
                strategy,
                start,
                end,
                frequency=frequency,
                extreme_percentile=float(extreme),
                downside_quantile=float(downside),
                out_root=common.ROOT / "output" / "overlay",
                strategy_source=config_path,
            )
        if common.show_outcome(outcome):
            st.session_state["overlay_run_id"] = outcome.run_id
            st.session_state["overlay_notice"] = f"what-if 完成：{outcome.run_id}"
            st.rerun()
        else:
            st.session_state.pop("overlay_run_id", None)

    runs = repo.load_research_runs(limit=30, run_type="overlay_whatif")
    if runs.empty:
        common.empty_state("还没有风险叠加 what-if 记录。")
    else:
        ids = runs["run_id"].tolist()
        selected = st.session_state.get("overlay_run_id")
        index = ids.index(selected) if selected in ids else 0
        run_id = controls[7].selectbox("历史试验", ids, index=index, key="ovl_select")
        record = repo.load_research_run(run_id)
        if record is None:
            st.warning("试验记录不存在")
        elif record["status"] != "completed":
            st.error(record.get("error_message") or "试验失败")
            common.render_log(Path(record["output_dir"]))
        else:
            _render(Path(record["output_dir"]), record)

    _validation_section(
        repo,
        config_path=config_path,
        start=start,
        end=end,
        frequency=frequency,
        extreme=float(extreme),
        downside=float(downside),
    )


def _validation_section(
    repo,
    *,
    config_path: str,
    start: date,
    end: date,
    frequency: str,
    extreme: float,
    downside: float,
) -> None:
    st.divider()
    st.subheader("下行波动门槛：滚动起点与样本外")
    st.caption(
        "只跑基线与下行波动门槛两个变体，再从同一份回测净值切片。"
        "滚动起点不是从该年重新建仓；样本外分段也不重新选参。"
    )
    if st.button("运行下行波动门槛验证", type="primary", key="ovl_validate_run"):
        try:
            strategy = load_strategy_config(common.ROOT / config_path)
        except ConfigError as exc:
            st.error(str(exc))
            return
        with st.spinner("正在跑基线与下行波动门槛，并计算滚动起点/样本外分段…"):
            outcome = run_overlay_whatif_and_archive(
                repo,
                strategy,
                start,
                end,
                frequency=frequency,
                extreme_percentile=extreme,
                downside_quantile=downside,
                variant_labels=("下行波动门槛",),
                include_slices=True,
                run_type="overlay_validation",
                out_root=common.ROOT / "output" / "overlay_validation",
                strategy_source=config_path,
            )
        if common.show_outcome(outcome):
            st.session_state["overlay_validation_run_id"] = outcome.run_id
            st.rerun()
        else:
            st.session_state.pop("overlay_validation_run_id", None)

    runs = repo.load_research_runs(limit=20, run_type="overlay_validation")
    if runs.empty:
        common.empty_state("还没有下行波动门槛验证记录。")
        return
    ids = runs["run_id"].tolist()
    selected = st.session_state.get("overlay_validation_run_id")
    index = ids.index(selected) if selected in ids else 0
    run_id = st.selectbox("历史验证", ids, index=index, key="ovl_validate_select")
    record = repo.load_research_run(run_id)
    if record is None:
        st.warning("验证记录不存在")
        return
    if record["status"] != "completed":
        st.error(record.get("error_message") or "验证失败")
        common.render_log(Path(record["output_dir"]))
        return
    _render_validation(Path(record["output_dir"]), record)


def _render_validation(out_dir: Path, record: dict[str, Any]) -> None:
    payload = common.load_json(out_dir / "whatif.json")
    if not payload:
        st.warning("验证结果文件缺失或损坏")
        common.render_log(out_dir)
        return
    rows = payload.get("rows") or []
    gate = next(
        (item for item in rows if item.get("label") == "下行波动门槛"), {}
    )
    baseline = rows[0] if rows else {}
    common.metric_strip(
        [
            {"label": "滚动窗口", "value": len(payload.get("rolling_rows") or [])},
            {"label": "分段窗口", "value": len(payload.get("split_rows") or [])},
            {
                "label": "基线年化",
                "value": common.format_pct(baseline.get("annualized_return")),
                "tone": "pos" if (baseline.get("annualized_return") or 0) >= 0 else "neg",
            },
            {
                "label": "门槛年化",
                "value": common.format_pct(gate.get("annualized_return")),
                "tone": "pos" if (gate.get("annualized_return") or 0) >= 0 else "neg",
            },
        ]
    )
    st.info(payload.get("verdict") or "—")
    st.markdown("**滚动起点**")
    _slice_table(payload.get("rolling_rows") or [])
    st.markdown("**样本外分段**")
    _slice_table(payload.get("split_rows") or [], with_role=True)
    _downloads(out_dir, record)
    with st.expander("口径与局限"):
        for item in payload.get("caveats") or []:
            st.markdown(f"- {item}")


def _slice_table(rows: list[dict[str, Any]], *, with_role: bool = False) -> None:
    common.html_table(
        [
            "窗口",
            "起止",
            "基线年化",
            "门槛年化",
            "年化差",
            "基线回撤",
            "门槛回撤",
            "回撤差",
            "IR 差",
        ],
        [
            [
                (
                    f"{item.get('label', '')}（{item.get('role', '')}）"
                    if with_role
                    else item.get("label", "")
                ),
                f"{item.get('start')} ~ {item.get('end')}",
                common.format_pct(item.get("baseline_annualized")),
                common.format_pct(item.get("gate_annualized")),
                _signed_pct(item.get("delta_annualized")),
                common.format_pct(item.get("baseline_max_drawdown")),
                common.format_pct(item.get("gate_max_drawdown")),
                _signed_pct(item.get("delta_max_drawdown")),
                common.format_value(item.get("delta_ir"), 2),
            ]
            for item in rows
        ],
        numeric=(2, 3, 4, 5, 6, 7, 8),
        empty_text="没有足够样本",
    )


def _render(out_dir: Path, record: dict[str, Any]) -> None:
    payload = common.load_json(out_dir / "whatif.json")
    if not payload:
        st.warning("试验结果文件缺失或损坏")
        common.render_log(out_dir)
        return
    rows = payload.get("rows") or []
    thresholds = payload.get("thresholds") or {}
    baseline = rows[0] if rows else {}
    common.metric_strip(
        [
            {"label": "变体", "value": len(rows)},
            {"label": "调仓次数", "value": payload.get("rebalances", 0)},
            {
                "label": "基线年化",
                "value": common.format_pct(baseline.get("annualized_return")),
                "tone": "pos" if (baseline.get("annualized_return") or 0) >= 0 else "neg",
            },
            {
                "label": "基线最大回撤",
                "value": common.format_pct(baseline.get("max_drawdown")),
                "tone": "neg",
            },
            {
                "label": "极端/下行阈值",
                "value": (
                    f"{common.format_pct(thresholds.get('extreme'))} / "
                    f"{common.format_pct(thresholds.get('downside_quantile'))}"
                ),
            },
        ]
    )
    st.caption(
        f"区间 {payload.get('start')} ~ {payload.get('end')}，"
        f"频率 {payload.get('frequency')}；{payload.get('takeaway') or ''}"
    )
    _chart(rows)
    _table(rows)
    _downloads(out_dir, record)
    with st.expander("口径与局限"):
        for item in payload.get("caveats") or []:
            st.markdown(f"- {item}")


def _table(rows: list[dict[str, Any]]) -> None:
    common.html_table(
        [
            "变体",
            "年化",
            "相对基线",
            "最大回撤",
            "相对基线",
            "夏普",
            "信息比率",
            "年化单边换手",
            "影响持仓次数",
            "平均每次影响",
        ],
        [
            [
                item.get("label", ""),
                common.format_pct(item.get("annualized_return")),
                _signed_pct(item.get("delta_annualized")),
                common.format_pct(item.get("max_drawdown")),
                _signed_pct(item.get("delta_max_drawdown")),
                common.format_value(item.get("sharpe"), 2),
                common.format_value(item.get("information_ratio"), 2),
                common.format_value(item.get("annualized_turnover"), 2),
                item.get("affected_events", 0),
                common.format_value(item.get("average_affected"), 2),
            ]
            for item in rows
        ],
        numeric=(1, 2, 3, 4, 5, 6, 7, 8, 9),
    )


def _signed_pct(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value):+.2%}"


def _chart(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    labels = [item.get("label", "") for item in rows]
    annual = [item.get("annualized_return") or 0.0 for item in rows]
    drawdown = [item.get("max_drawdown") or 0.0 for item in rows]
    figure = go.Figure()
    figure.add_trace(
        go.Bar(
            x=labels,
            y=annual,
            name="年化",
            marker_color=common.TW["accent"],
        )
    )
    figure.add_trace(
        go.Bar(
            x=labels,
            y=drawdown,
            name="最大回撤",
            marker_color=common.TW["risk"],
        )
    )
    figure.update_layout(barmode="group", yaxis_tickformat=".1%")
    st.plotly_chart(
        common.style_figure(figure, 300), use_container_width=True, theme=None
    )


def _downloads(out_dir: Path, record: dict[str, Any]) -> None:
    run_id = record["run_id"]
    columns = st.columns(3)
    report = read_report(out_dir)
    if report:
        columns[0].download_button(
            "试验报告 Markdown",
            data=report.encode("utf-8"),
            file_name=f"{run_id}.md",
            mime="text/markdown",
            use_container_width=True,
        )
    payload = out_dir / "whatif.json"
    if payload.is_file():
        columns[1].download_button(
            "试验 JSON",
            data=payload.read_bytes(),
            file_name=f"{run_id}_whatif.json",
            mime="application/json",
            use_container_width=True,
        )
    variants = out_dir / "variants.csv"
    if variants.is_file():
        columns[2].download_button(
            "变体 CSV",
            data=variants.read_bytes(),
            file_name=f"{run_id}_variants.csv",
            mime="text/csv",
            use_container_width=True,
        )
