"""研究运行页：方案、权重编辑、数据时点、选股与结果。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from quant_workbench.application.config_service import (
    apply_weight_edits,
    next_version,
    preview_weight_changes,
    save_strategy_version,
)
from quant_workbench.application.execution_service import run_execution_and_archive
from quant_workbench.application.export_service import read_report
from quant_workbench.application.run_service import execute_selection_run
from quant_workbench.domain.portfolio.weights import resolve_track_weights
from quant_workbench.domain.strategy import TIER_LABELS, ConfigError
from quant_workbench.infrastructure.config import load_strategy_config, track_etf_map

from . import common


def _data_status(repo) -> dict:
    coverage = repo.fundamental_coverage()
    financial_period = (
        str(coverage["report_period"].max()) if not coverage.empty else "—"
    )
    trade_dates = repo.load_trade_dates()
    price_date = str(trade_dates["trade_date"].max()) if not trade_dates.empty else "—"
    return {
        "snapshot": common.snapshot_label(),
        "financial_period": financial_period,
        "price_date": price_date,
        "members": repo.count("track_membership"),
    }


def _latest_prices(repo, as_of: date) -> dict[str, float]:
    """as_of 当日（或之前最近一日）的收盘价，用于估算 1 手金额。"""
    prices = repo.load_latest_prices(as_of)
    mapping: dict[str, float] = {}
    if prices is None or prices.empty:
        return mapping
    for row in prices.to_dict("records"):
        close = row.get("close")
        if close is not None and not pd.isna(close):
            mapping[str(row["instrument_id"])] = float(close)
    return mapping


def _lot_labels(
    holdings: pd.DataFrame, prices: dict[str, float], notional: float
) -> list[str]:
    """每只目标持仓在给定本金下能否买入 1 手（100 股/份）。"""
    labels: list[str] = []
    for row in holdings.to_dict("records"):
        price = prices.get(str(row.get("instrument_id")))
        weight = float(row.get("weight") or 0.0)
        if price is None or price <= 0:
            labels.append("缺行情")
            continue
        one_lot = price * 100
        labels.append(
            "是" if notional * weight >= one_lot else f"否（1 手 {one_lot:,.0f} 元）"
        )
    return labels


_TIER_COLORS = {"core": "accent", "sub_core": "cyan", "indirect": "muted"}


def _weights_figure(strategy, weights: dict[str, float]) -> go.Figure:
    """赛道权重横条图：按权重从大到小，颜色区分核心/次核心/间接。"""
    pairs = sorted(
        ((item, weights.get(item.track_id, 0.0)) for item in strategy.tracks.items),
        key=lambda pair: pair[1],
        reverse=True,
    )
    labels = [item.name for item, _ in pairs]
    values = [value * 100 for _, value in pairs]
    colors = [common.TW[_TIER_COLORS.get(item.tier, "muted")] for item, _ in pairs]
    figure = go.Figure(
        go.Bar(
            x=values,
            y=labels,
            orientation="h",
            marker={"color": colors},
            text=[
                f"{value:.1f}%" for value in values
            ],
            textposition="outside",
            cliponaxis=False,
            hovertemplate="%{y}　%{x:.2f}%<extra></extra>",
        )
    )
    figure.update_layout(
        showlegend=False,
        xaxis={"range": [0, max(values + [1.0]) * 1.3], "ticksuffix": "%"},
        yaxis={"autorange": "reversed"},
    )
    return figure


def render(repo, db_path: str, embedded: bool = False) -> None:
    if not embedded:
        common.page_head(
            "02 / SELECTION",
            "选股运行",
            "用默认方案生成候选池；方案、信号日、数据状态和赛道权重都在高级设置里。",
        )

    notice = st.session_state.pop("research_notice", None)
    if notice:
        st.info(notice)

    options = common.config_options()
    if not options:
        st.error("configs/ 下没有可用方案")
        return
    default_path = common.default_config_path(options)
    config_path = default_path
    as_of = date.today()
    notional = 100_000.0
    strategy = None
    current = None
    edited_strategy: Any = None
    error: str | None = None

    with st.expander("高级设置：方案、信号日、本金、数据状态与赛道权重", expanded=True):
        settings, weights_col = st.container(key="selection_settings").columns(
            [1, 1.1], gap="large"
        )
        config_path = settings.selectbox(
            "方案文件",
            options,
            index=options.index(default_path),
            format_func=common.config_label,
            key="research_config",
        )
        pair = settings.columns(2)
        as_of = pair[0].date_input(
            "信号日", value=date.today(), max_value=date.today(), key="research_as_of"
        )
        notional = pair[1].number_input(
            "账户本金",
            min_value=5_000.0,
            value=100_000.0,
            step=10_000.0,
            key="research_notional",
            help="用于判断每只持仓能否买入 1 手，并作为替换为 ETF 的执行本金。",
        )
        status = _data_status(repo)
        settings.markdown(
            f"<span class='tw-chip'>数据快照 {status['snapshot']}</span>　"
            f"<span class='tw-chip'>财务 {status['financial_period']}</span>　"
            f"<span class='tw-chip'>行情 {status['price_date']}</span>　"
            f"<span class='tw-chip'>{status['members']} 只赛道成员</span>",
            unsafe_allow_html=True,
        )

        try:
            strategy = load_strategy_config(common.ROOT / config_path)
            current = resolve_track_weights(strategy.tracks)
        except ConfigError as exc:
            st.error(str(exc))

        if strategy is not None and current is not None:
            with settings:
                common.section_label("// 本次将使用")
                st.markdown(
                    f"<span class='tw-chip core'>方案 {strategy.name} v{strategy.version}</span>　"
                    f"<span class='tw-chip'>{len(strategy.tracks.items)} 条赛道</span>　"
                    f"<span class='tw-chip'>核心合计 {current.core_total:.0%}</span>　"
                    f"<span class='tw-chip'>单赛道上限 "
                    f"{strategy.tracks.constraints.single_track_max:.0%}</span>",
                    unsafe_allow_html=True,
                )

            with weights_col:
                common.section_label("// 赛道权重")
                st.caption(
                    f"核心合计 {current.core_total:.2%} · 单赛道上限 "
                    f"{strategy.tracks.constraints.single_track_max:.0%}；"
                    "改数值即校验，需另存为新版本。"
                )
                chart_slot = st.empty()
                weights_table = pd.DataFrame(
                    [
                        {
                            "track_id": track.track_id,
                            "赛道": track.name,
                            "层级": TIER_LABELS[track.tier],
                            "当前权重(%)": round(current.weights[track.track_id] * 100, 2),
                            "新权重(%)": round(current.weights[track.track_id] * 100, 2),
                        }
                        for track in strategy.tracks.items
                    ]
                )
                edited = st.data_editor(
                    weights_table,
                    hide_index=True,
                    use_container_width=True,
                    row_height=30,
                    height=38 + 30 * len(weights_table),
                    key=f"weights_{config_path}_{strategy.version}",
                    column_config={
                        "track_id": None,
                        "赛道": st.column_config.TextColumn(disabled=True),
                        "层级": st.column_config.TextColumn(disabled=True),
                        "当前权重(%)": st.column_config.NumberColumn(
                            disabled=True, format="%.2f"
                        ),
                        "新权重(%)": st.column_config.NumberColumn(
                            min_value=0.0,
                            max_value=100.0,
                            step=1.0,
                            format="%.2f",
                            help="核心可超上限（仅提示集中度）；次核心/间接配套为硬上限。",
                        ),
                    },
                )

                proposed = {
                    row["track_id"]: round(float(row["新权重(%)"]), 4) / 100
                    for row in edited.to_dict("records")
                }
                edited_strategy = strategy
                resolved = None
                try:
                    edited_strategy, resolved = apply_weight_edits(strategy, proposed)
                except ConfigError as exc:
                    error = str(exc)

                weight_figure = common.style_figure(
                    _weights_figure(strategy, proposed),
                    height=min(56 + 24 * len(strategy.tracks.items), 260),
                )
                weight_figure.update_layout(
                    margin={"l": 100, "r": 44, "t": 24, "b": 28}
                )
                chart_slot.plotly_chart(
                    weight_figure,
                    use_container_width=True,
                    theme=None,
                )

            if error:
                st.error(error)
            elif resolved is not None:
                changes = preview_weight_changes(strategy, proposed)
                diff = pd.DataFrame(
                    [
                        {
                            "赛道": item.name,
                            "原值 → 新值": f"{item.current:.1%} → {item.proposed:.1%}",
                            "变化": f"{item.delta:+.1%}",
                        }
                        for item in changes
                        if abs(item.delta) > 1e-12
                    ]
                )
                if not diff.empty:
                    st.dataframe(diff, hide_index=True, use_container_width=True)
                    st.caption(f"校验通过；核心合计 {resolved.core_total:.2%}。")
                for warning in resolved.warnings:
                    st.warning(warning)

                save_cols = settings.columns([1, 1.6], vertical_alignment="bottom")
                version = save_cols[0].text_input(
                    "新版本号",
                    value=next_version(strategy.version),
                    key=f"version_{config_path}",
                )
                if save_cols[1].button(
                    "保存为新方案版本", use_container_width=True
                ):
                    target = edited_strategy.model_copy(
                        update={"version": version.strip()}
                    )
                    try:
                        path = save_strategy_version(
                            target,
                            config_dir=common.VERSION_DIR,
                            note=f"来自 {config_path}，信号日 {as_of}",
                        )
                    except ConfigError as exc:
                        st.error(str(exc))
                    else:
                        st.success(
                            f"已保存：{path.relative_to(common.ROOT).as_posix()}"
                        )

    common.section_label("// 运行选股")
    action, history = st.columns([1, 2], vertical_alignment="bottom")
    with action:
        clicked = st.button(
            "运行选股",
            type="primary",
            key="selection_run_bottom",
            use_container_width=True,
        )
    with history:
        run_id = _render_history_selector(repo)
    st.caption("使用上方的方案与权重；只生成候选池和目标权重，不会下单。")

    if clicked:
        if strategy is None or current is None:
            st.error("高级设置中的方案不可用，无法运行选股。")
        elif error:
            st.error(f"赛道权重校验失败：{error}")
        else:
            run_strategy = edited_strategy or strategy
            with st.spinner("正在计算横截面评分与目标权重…"):
                outcome = execute_selection_run(
                    repo,
                    run_strategy,
                    as_of,
                    common.ROOT / "output" / "selections",
                    strategy_source=config_path,
                    notional=float(notional),
                )
            if common.show_outcome(outcome):
                st.session_state["selection_run_id"] = outcome.run_id
                st.session_state.pop("research_history_run", None)
                st.session_state["research_notice"] = f"选股完成：{outcome.run_id}"
                st.rerun()
            else:
                st.session_state.pop("selection_run_id", None)

    if run_id:
        _render_selection(repo, run_id, float(notional))
    else:
        common.empty_state("还没有可查看的选股结果。")


def _render_history_selector(repo) -> str | None:
    """历史选股下拉：默认最近一次，刷新后仍能看到上次结果。"""
    runs = repo.load_research_runs(limit=50, run_type="selection")
    if runs.empty:
        return None
    labels = {
        row["run_id"]: f"{row['run_id']} · 信号日 {row['start_date']}"
        for row in runs.to_dict("records")
    }
    run_ids = list(labels)
    preferred = st.session_state.get("selection_run_id")
    index = run_ids.index(preferred) if preferred in run_ids else 0
    run_id = st.selectbox(
        "历史选股",
        run_ids,
        index=index,
        key="research_history_run",
        format_func=lambda item: labels.get(item, item),
    )
    st.session_state["selection_run_id"] = run_id
    return run_id


def _render_selection(repo, run_id: str, notional: float) -> None:
    record = common.record_by_id(repo, run_id)
    if record is None:
        st.warning("运行记录不存在")
        return
    out_dir = Path(record["output_dir"])

    common.section_label("// 选股结果")
    st.markdown(
        f"<span class='tw-chip'>{run_id}</span>　"
        f"<span class='tw-chip'>信号日 {record['start_date']}</span>　"
        f"<span class='tw-chip'>快照 {record.get('data_snapshot_id') or '无'}</span>",
        unsafe_allow_html=True,
    )
    if record["status"] != "completed":
        st.error(record.get("error_message") or "运行失败")
        common.render_log(out_dir)
        return

    summary = common.parse_summary(record)
    common.metric_strip(
        [
            {"label": "有评分标的", "value": summary.get("scored", 0)},
            {"label": "剔除标的", "value": summary.get("excluded", 0)},
            {"label": "目标持仓", "value": summary.get("holdings", 0)},
            {"label": "现金权重", "value": common.format_pct(summary.get("cash_weight"))},
        ]
    )

    candidates = common.load_csv(out_dir / "candidates.csv")
    if candidates is not None:
        holdings = candidates
        if "weight" in candidates.columns:
            holdings = candidates[candidates["weight"].fillna(0) > 0].copy()
        if holdings.empty:
            common.empty_state("本次没有目标持仓；候选池里的权重均为 0。")
        else:
            holdings = holdings.sort_values("weight", ascending=False).copy()
            prices = _latest_prices(repo, date.fromisoformat(str(record["start_date"])))
            holdings["可买 1 手"] = _lot_labels(holdings, prices, notional)
            config_payload = common.load_json(out_dir / "config.json")
            track_names = {
                str(item.get("track_id")): str(item.get("name"))
                for item in (config_payload.get("tracks") or {}).get("items", [])
            }
            view = pd.DataFrame(
                {
                    "标的": holdings["name"].astype(str)
                    + " · "
                    + holdings["instrument_id"].astype(str),
                    "赛道": holdings["track_id"].map(
                        lambda key: track_names.get(str(key), str(key))
                    ),
                    "综合分": holdings["score"],
                    "纯度": holdings["purity"],
                    "目标权重(%)": holdings["weight"] * 100,
                    "可买 1 手": holdings["可买 1 手"],
                }
            )
            st.dataframe(
                view,
                hide_index=True,
                use_container_width=True,
                height=min(38 + 35 * len(view), 720),
                column_config={
                    "综合分": st.column_config.NumberColumn(format="%.4f"),
                    "纯度": st.column_config.NumberColumn(format="%.3f"),
                    "目标权重(%)": st.column_config.NumberColumn(format="%.2f"),
                },
            )
            st.caption(
                f"仅显示目标持仓 {len(holdings)} 只；按本金 {notional:,.0f} 元判断能否买入 1 手"
                f"（1 手 = 100 股），候选池共 {len(candidates)} 只，权重为 0 的候选股不显示。"
            )
            if "coverage" in holdings.columns:
                coverage_values = pd.to_numeric(
                    holdings["coverage"], errors="coerce"
                ).fillna(1.0)
                partial = holdings[coverage_values < 0.999]
                if not partial.empty:
                    detail = "、".join(
                        f"{row.get('name', row.get('instrument_id', ''))}"
                        f"（覆盖 {float(row.get('coverage', 0.0)):.0%}）"
                        for row in partial.to_dict("records")
                    )
                    common.risk_note(
                        f"以下标的缺失部分评分维度，综合分按可用维度权重归一化：{detail}"
                    )
            if st.button(
                "替换为赛道 ETF 并生成执行版",
                key=f"sel_etf_{run_id}",
                help="整条赛道聚合为赛道 ETF；无 ETF 映射的赛道保留个股。执行版可在混合组合页作为股票袖套来源。",
            ):
                try:
                    etf_map = track_etf_map(common.ROOT / "configs" / "fundized_tracks.yaml")
                except (ConfigError, OSError) as exc:
                    st.error(f"读取赛道 ETF 映射失败：{exc}")
                    return
                with st.spinner("正在按本金生成 ETF 优先执行版…"):
                    outcome = run_execution_and_archive(
                        repo,
                        run_id,
                        as_of=date.fromisoformat(str(record["start_date"])),
                        notional=notional,
                        etf_map=etf_map,
                        mode="etf_first",
                        out_root=common.ROOT / "output" / "executions",
                    )
                if common.show_outcome(outcome):
                    st.session_state["execution_run_id"] = outcome.run_id
                    st.session_state["research_notice"] = (
                        f"已生成 ETF 优先执行版：{outcome.run_id}"
                        f"（本金 {notional:,.0f} 元），可在混合组合页作为股票袖套来源。"
                    )
                    st.rerun()

            with st.expander("完整候选池（含覆盖度等字段）"):
                st.dataframe(holdings, hide_index=True, use_container_width=True)

    exclusions = common.load_csv(out_dir / "exclusions.csv")
    if exclusions is not None and not exclusions.empty:
        with st.expander("剔除原因统计"):
            counts = (
                exclusions["reason"]
                .value_counts()
                .rename_axis("原因")
                .reset_index(name="数量")
            )
            st.dataframe(counts, hide_index=True, use_container_width=True)

    common.download_buttons(out_dir, record)
    report = read_report(out_dir)
    if report:
        with st.expander("选股报告"):
            st.markdown(report)
