"""历史记录页：筛选、打开、重跑、克隆配置、比较与导出。"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import streamlit as st

from quant_workbench.application.config_service import (
    next_version,
    save_strategy_version,
)
from quant_workbench.application.run_maintenance_service import set_run_archived
from quant_workbench.application.run_service import retry_run
from quant_workbench.domain.strategy import ConfigError, StrategyConfig

from . import common

_TYPE_LABELS = {
    "全部": None,
    "选股": "selection",
    "回测": "backtest",
    "因子诊断": "diagnostics",
    "样本外": "validation",
    "压力测试": "stress",
    "景气度": "prosperity",
    "定期追踪": "tracking",
    "基金映射": "fund_mapping",
    "全球映射": "global_mapping",
    "ETF 质量": "etf_quality",
    "基金归因": "fund_attribution",
    "混合组合": "hybrid_portfolio",
    "执行版组合": "execution_portfolio",
    "混合基准": "hybrid_benchmark",
    "风险监控": "risk_monitor",
    "风险因子": "risk_factors",
    "估值风险": "valuation_risk",
    "风险叠加": "overlay_whatif",
    "下行验证": "overlay_validation",
    "持仓复盘": "holdings_review",
}
_STATUS_LABELS = {"全部": None, "已完成": "completed", "失败": "failed", "运行中": "running"}
_COMPARE_KEYS = (
    ("total_return", "累计收益", "pct"),
    ("annualized_return", "年化收益", "pct"),
    ("sharpe", "夏普", "num"),
    ("max_drawdown", "最大回撤", "pct"),
    ("excess_annualized", "超额年化", "pct"),
    ("information_ratio", "信息比率", "num"),
)


def render(repo, db_path: str) -> None:
    common.page_head(
        "07 / ARCHIVE",
        "运行历史",
        "筛选并打开历史运行，查看参数、结果和产物，可重跑、可对比、可导出。",
    )

    left, middle, right = st.columns([1, 1, 3])
    type_label = left.selectbox("类型", list(_TYPE_LABELS), key="hist_type")
    status_label = middle.selectbox("状态", list(_STATUS_LABELS), key="hist_status")
    show_archived = right.checkbox("显示已归档", value=False, key="hist_archived")
    frame = common.runs_frame(
        repo,
        run_type=_TYPE_LABELS[type_label],
        status=_STATUS_LABELS[status_label],
        include_archived=show_archived,
    )
    right.caption(f"共 {len(frame)} 条记录")
    if frame.empty:
        st.info("没有符合条件的运行记录")
        return

    st.dataframe(
        frame.drop(columns=["run_id"]),
        hide_index=True,
        use_container_width=True,
        height=280,
    )
    run_id = st.selectbox("查看运行", frame["run_id"].tolist(), key="hist_run")
    record = common.record_by_id(repo, run_id)
    if record is None:
        st.warning("运行记录不存在")
        return
    _render_detail(repo, record)
    st.divider()
    _render_compare(repo)


def _render_detail(repo, record: dict) -> None:
    out_dir = Path(record["output_dir"])
    common.section_label("// 运行详情")
    st.markdown(
        f"<span class='tw-chip'>{record['run_id']}</span>　"
        f"<span class='tw-chip'>{record['run_type']}</span>　"
        f"<span class='tw-chip'>{record['strategy_id']} v{record['strategy_version']}</span>　"
        f"<span class='tw-chip'>{record['start_date']} ~ {record['end_date']}</span>　"
        f"<span class='tw-chip'>状态 {record['status']}</span>",
        unsafe_allow_html=True,
    )
    archived = record.get("archived_at")
    if archived:
        st.caption(f"已归档：{archived}（下拉默认隐藏，可恢复）")
        if st.button("恢复此运行", key=f"restore_{record['run_id']}"):
            set_run_archived(repo, record["run_id"], False)
            st.success("已恢复")
            st.rerun()
    else:
        if st.button("归档此运行", key=f"archive_{record['run_id']}"):
            set_run_archived(repo, record["run_id"], True)
            st.success("已归档，下拉默认不再显示")
            st.rerun()

    if record.get("data_snapshot_id"):
        st.caption(f"数据快照：{record['data_snapshot_id']}　代码版本：{record.get('code_version')}")

    if record["status"] != "completed":
        st.error(record.get("error_message") or "运行失败")
        common.render_log(out_dir)
    else:
        summary = common.parse_summary(record)
        if record["run_type"] == "backtest":
            common.metric_row(summary)
        elif record["run_type"] == "selection":
            common.metric_strip(
                [
                    {"label": "有评分标的", "value": summary.get("scored", 0)},
                    {"label": "剔除标的", "value": summary.get("excluded", 0)},
                    {"label": "目标持仓", "value": summary.get("holdings", 0)},
                    {"label": "现金权重", "value": common.format_pct(summary.get("cash_weight"))},
                ]
            )
        else:
            st.dataframe(
                pd.DataFrame(
                    [
                        {"指标": key, "数值": "" if value is None else str(value)}
                        for key, value in summary.items()
                        if not isinstance(value, (dict, list))
                    ]
                ),
                hide_index=True,
                use_container_width=True,
            )

    action_left, action_middle, action_right = st.columns([1, 1, 2])
    if action_left.button("打开结果", disabled=record["status"] != "completed"):
        if record["run_type"] == "backtest":
            st.session_state["backtest_run_id"] = record["run_id"]
            st.session_state["workbench_default_tab"] = "历史回测"
            common.switch_page("backtest")
        elif record["run_type"] == "selection":
            st.session_state["selection_run_id"] = record["run_id"]
            st.session_state["workbench_default_tab"] = "运行选股"
            common.switch_page("backtest")
        elif record["run_type"] == "holdings_review":
            st.session_state["holdings_review_run_id"] = record["run_id"]
            st.session_state["nav"] = "持仓复盘"
        elif record["run_type"] == "prosperity":
            st.session_state["prosperity_run_id"] = record["run_id"]
            st.session_state["nav"] = "景气度看板"
        elif record["run_type"] == "tracking":
            st.session_state["tracking_run_id"] = record["run_id"]
            st.session_state["nav"] = "定期追踪"
        elif record["run_type"] == "fund_mapping":
            st.session_state["fund_map_run_id"] = record["run_id"]
            st.session_state["nav"] = "研究质量"
            st.session_state["quality_notice"] = (
                f"已定位基金映射：{record['run_id']}，请打开“基金映射”页签。"
            )
        elif record["run_type"] == "global_mapping":
            st.session_state["global_map_run_id"] = record["run_id"]
            st.session_state["nav"] = "研究质量"
            st.session_state["quality_notice"] = (
                f"已定位全球映射：{record['run_id']}，请打开“全球映射”页签。"
            )
        elif record["run_type"] == "etf_quality":
            st.session_state["etf_quality_run_id"] = record["run_id"]
            st.session_state["nav"] = "研究质量"
            st.session_state["quality_notice"] = (
                f"已定位 ETF 质量：{record['run_id']}，请打开“基金质量与归因”页签。"
            )
        elif record["run_type"] == "fund_attribution":
            st.session_state["fund_attribution_run_id"] = record["run_id"]
            st.session_state["nav"] = "研究质量"
            st.session_state["quality_notice"] = (
                f"已定位基金归因：{record['run_id']}，请打开“基金质量与归因”页签。"
            )
        elif record["run_type"] == "hybrid_portfolio":
            st.session_state["hybrid_run_id"] = record["run_id"]
            common.switch_page("hybrid")
        elif record["run_type"] == "execution_portfolio":
            st.session_state["execution_run_id"] = record["run_id"]
            common.switch_page("hybrid")
        elif record["run_type"] == "hybrid_benchmark":
            common.switch_page("hybrid")
        elif record["run_type"] == "risk_monitor":
            st.session_state["risk_run_id"] = record["run_id"]
            st.session_state["nav"] = "研究质量"
            st.session_state["quality_notice"] = (
                f"已定位风险监控：{record['run_id']}，请打开“风险监控”页签。"
            )
        else:
            st.session_state["nav"] = "研究质量"
            session_keys = {
                "diagnostics": "diag_run_id",
                "validation": "val_run_id",
                "stress": "stress_run_id",
                "risk_factors": "risk_factor_run_id",
                "valuation_risk": "valuation_run_id",
                "overlay_whatif": "overlay_run_id",
                "overlay_validation": "overlay_validation_run_id",
            }
            key = session_keys.get(record["run_type"])
            if key:
                st.session_state[key] = record["run_id"]
            st.session_state["quality_notice"] = (
                f"已从历史记录定位：{record['run_type']} / {record['run_id']}"
            )
        st.rerun()

    if action_middle.button(
        "重跑",
        disabled=record["run_type"] not in {"selection", "backtest"},
    ):
        with st.spinner("正在重跑…"):
            outcome = retry_run(repo, record["run_id"], out_root=common.ROOT / "output")
        if outcome.status == "completed":
            st.success(f"重跑完成：{outcome.run_id}")
            st.session_state["hist_run"] = outcome.run_id
        else:
            st.error(f"重跑失败：{outcome.error}")
            common.render_log(outcome.out_dir)

    with action_right.expander("克隆为新的方案版本"):
        version = st.text_input(
            "版本号",
            value=next_version(record.get("strategy_version") or "0.1.0"),
            key=f"hist_version_{record['run_id']}",
        )
        if st.button("保存配置版本", key=f"hist_save_{record['run_id']}"):
            try:
                strategy = StrategyConfig.model_validate_json(record["config_json"])
                path = save_strategy_version(
                    strategy.model_copy(update={"version": version.strip()}),
                    config_dir=common.VERSION_DIR,
                    note=f"克隆自 {record['run_id']}",
                )
            except (ConfigError, ValueError) as exc:
                st.error(str(exc))
            else:
                st.success(f"已保存：{path.relative_to(common.ROOT).as_posix()}")

    common.download_buttons(out_dir, record)
    with st.expander("配置"):
        payload = json.loads(record["config_json"]) if record.get("config_json") else {}
        st.json(payload, expanded=False)
    common.render_log(out_dir)


def _render_compare(repo) -> None:
    st.subheader("运行比较")
    runs = repo.load_research_runs(limit=200, run_type="backtest", status="completed")
    if runs.empty:
        st.caption("暂无可比较的回测运行")
        return
    options = runs["run_id"].tolist()
    chosen = st.multiselect(
        "选择 2 个及以上回测运行", options, default=options[: min(2, len(options))], key="hist_compare"
    )
    if len(chosen) < 2:
        st.info("至少选择 2 个运行才能比较")
        return

    rows = []
    intervals = set()
    for run_id in chosen:
        record = repo.load_research_run(run_id)
        summary = common.parse_summary(record)
        intervals.add((record["start_date"], record["end_date"]))
        row = {
            "run_id": run_id,
            "方案": record["strategy_id"],
            "版本": record["strategy_version"],
            "区间": f"{record['start_date']} ~ {record['end_date']}",
            "数据快照": record.get("data_snapshot_id") or "无",
        }
        for key, label, kind in _COMPARE_KEYS:
            value = summary.get(key)
            row[label] = common.format_pct(value) if kind == "pct" else common.format_num(value)
        rows.append(row)
    st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
    if len(intervals) > 1:
        st.warning("所选运行的回测区间不一致，指标不能直接排序或比较。")
    else:
        st.caption("同区间下才适合直接比较；不同快照仍需结合样本外结果判断。")
