"""定期追踪页：上期/本期目标权重差异、调仓专项与数据缺口（M4-4G）。"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from quant_workbench.application.data_service import sync_recent_prices
from quant_workbench.application.export_service import read_report
from quant_workbench.application.schedule_service import (
    PLANS,
    plan_statuses,
    run_plan,
)
from quant_workbench.application.tracking_service import (
    apply_virtual_weights,
    run_tracking_and_archive,
)

from . import common

_REPORT_TYPES = {"rebalance": "调仓专项", "daily": "日度简报", "weekly": "周度复盘"}
_RUN_TYPE_LABELS = {"hybrid_portfolio": "混合组合"}


def render(repo, db_path: str) -> None:
    common.page_head(
        "04 / TRACKING",
        "定期追踪",
        "对已建好组合进行追踪，可自动补齐行情、生成简报及输出调仓方案。",
    )
    notice = st.session_state.pop("tracking_notice", None)
    if notice:
        st.info(notice)

    left, right = st.columns([1, 1], gap="large")
    has_target = False
    with left:
        profile = _profile_panel(repo)
        if profile is None:
            common.empty_state("请先在左侧建立跟踪基线；首次运行会生成建仓清单，而不是调仓。")
        else:
            runs = _target_runs(repo)
            if runs.empty:
                common.empty_state(
                    "还没有混合组合。定期追踪只从混合组合取目标，请先到“混合组合”页生成混合组合。"
                )
                if st.button("去混合组合生成", key="trk_goto_hybrid"):
                    common.switch_page("hybrid")
            else:
                has_target = True
                run_ids = runs["run_id"].tolist()
                run_types = dict(zip(runs["run_id"], runs["run_type"], strict=True))
                common.section_label("// 本期目标")
                current_id = st.selectbox(
                    "本期目标（混合组合）",
                    run_ids,
                    index=0,
                    key="trk_current",
                    format_func=lambda run_id: (
                        f"{_RUN_TYPE_LABELS.get(run_types.get(run_id, ''), run_types.get(run_id, ''))}"
                        f" · {run_id}"
                    ),
                )
                controls = st.columns([1, 1, 1], vertical_alignment="bottom")
                band = controls[0].number_input(
                    "不交易带(%)",
                    min_value=0.0,
                    max_value=20.0,
                    value=2.0,
                    step=0.5,
                    format="%.1f",
                )
                notional = controls[1].number_input(
                    "名义本金",
                    min_value=10_000.0,
                    value=float(profile.get("notional") or 1_000_000.0),
                    step=10_000.0,
                )
                report_type_label = controls[2].selectbox(
                    "报告类型", list(_REPORT_TYPES.values()), key="trk_type"
                )
                report_type = next(
                    key
                    for key, label in _REPORT_TYPES.items()
                    if label == report_type_label
                )
                st.caption(
                    "本期目标来自混合组合：股票袖套 + 海外基金袖套按目标权重合并，现金不进入个股对比。"
                )

                if st.button("生成调仓专项", type="primary", key="trk_run"):
                    with st.spinner("正在对比跟踪基线与本期目标并估算交易成本…"):
                        try:
                            outcome = run_tracking_and_archive(
                                repo,
                                as_of=date.today(),
                                current_run_id=current_id,
                                band=band / 100.0,
                                notional=notional,
                                report_type=report_type,
                                profile_id="default",
                                out_root=common.ROOT / "output" / "tracking",
                            )
                        except ValueError as exc:
                            st.error(str(exc))
                        else:
                            if common.show_outcome(outcome):
                                st.session_state["tracking_run_id"] = outcome.run_id
                                st.session_state["tracking_notice"] = (
                                    f"调仓专项已生成：{outcome.run_id}"
                                )
                                st.rerun()
                            else:
                                st.session_state.pop("tracking_run_id", None)

    with right:
        _price_panel(repo)
        _plan_panel(repo)

    if not has_target:
        return

    archived = repo.load_research_runs(limit=50, run_type="tracking")
    if archived.empty:
        common.empty_state("还没有调仓专项归档。确认基线与本期目标后点击“生成调仓专项”。")
        return
    ids = archived["run_id"].tolist()
    selected = st.session_state.get("tracking_run_id")
    index = ids.index(selected) if selected in ids else 0
    run_id = st.selectbox("历史追踪", ids, index=index, key="trk_archive")
    record = repo.load_research_run(run_id)
    if record is None:
        st.warning("追踪记录不存在")
        return
    if record["status"] != "completed":
        st.error(record.get("error_message") or "追踪运行失败")
        common.render_log(Path(record["output_dir"]))
        return
    _render_report(repo, Path(record["output_dir"]), record)


_MODE_LABELS = {
    "hybrid": "虚拟+真实（真实优先）",
    "virtual": "仅虚拟组合",
    "actual": "仅真实持仓",
}


def _target_runs(repo) -> pd.DataFrame:
    """本期目标只取混合组合：股票袖套 + 海外基金袖套合并，现金不进入个股对比。"""
    frames = [
        repo.load_research_runs(limit=50, run_type=run_type, status="completed")
        for run_type in _RUN_TYPE_LABELS
    ]
    frames = [frame for frame in frames if not frame.empty]
    if not frames:
        return pd.DataFrame()
    merged = pd.concat(frames, ignore_index=True)
    return merged.sort_values("created_at", ascending=False).reset_index(drop=True)


def _profile_panel(repo):
    common.section_label("// 跟踪基线")
    profile = repo.load_tracking_profile("default")
    if profile is None:
        st.caption(
            "历史回测是 2021 年的假设模拟，不参与追踪。这里建立从今天起的跟踪基线；"
            "未买入时使用虚拟组合，实际买入后录入持仓，混合模式会优先使用真实持仓。"
        )
        top = st.columns([1, 1.2])
        start = top[0].date_input("跟踪起始日", value=date.today(), key="trk_start")
        mode = top[1].selectbox(
            "模式",
            list(_MODE_LABELS),
            format_func=lambda key: _MODE_LABELS[key],
            key="trk_mode",
        )
        bottom = st.columns([1, 1], vertical_alignment="bottom")
        notional = bottom[0].number_input(
            "名义本金", min_value=10_000.0, value=1_000_000.0, step=10_000.0
        )
        if bottom[1].button("建立跟踪基线", type="primary", key="trk_create_profile"):
            repo.upsert_tracking_profile(
                "default",
                name="默认跟踪",
                start_date=start,
                mode=mode,
                notional=notional,
            )
            repo.save_tracking_positions("default", {})
            st.session_state["tracking_notice"] = (
                "已建立空仓基线；首次运行会生成建仓清单。"
            )
            st.rerun()
        return None

    positions = repo.load_tracking_positions("default")
    holdings = len(repo.load_holding_events())
    mode = str(profile.get("mode") or "hybrid")
    st.caption(
        f"起始日 {str(profile.get('start_date'))[:10]}　"
        f"模式 {_MODE_LABELS.get(mode, mode)}　"
        f"虚拟持仓 {len(positions)} 只　真实持仓事件 {holdings} 条"
    )
    if mode == "actual" and holdings == 0:
        st.warning("当前是仅真实持仓模式，但还没有录入持仓；请先录入或改为混合/虚拟模式。")
    with st.expander("重置跟踪基线"):
        reset_top = st.columns([1, 1.2])
        reset_start = reset_top[0].date_input(
            "新起始日",
            value=date.fromisoformat(str(profile.get("start_date"))[:10]),
            key="trk_reset_start",
        )
        reset_mode = reset_top[1].selectbox(
            "新模式",
            list(_MODE_LABELS),
            index=list(_MODE_LABELS).index(mode) if mode in _MODE_LABELS else 0,
            format_func=lambda key: _MODE_LABELS[key],
            key="trk_reset_mode",
        )
        reset_bottom = st.columns([1, 1], vertical_alignment="bottom")
        reset_notional = reset_bottom[0].number_input(
            "新名义本金",
            min_value=10_000.0,
            value=float(profile.get("notional") or 1_000_000.0),
            step=10_000.0,
            key="trk_reset_notional",
        )
        if reset_bottom[1].button("重置为空仓", key="trk_reset_profile"):
            repo.upsert_tracking_profile(
                "default",
                name="默认跟踪",
                start_date=reset_start,
                mode=reset_mode,
                notional=reset_notional,
            )
            repo.save_tracking_positions("default", {})
            st.session_state["tracking_notice"] = "跟踪基线已重置为空仓。"
            st.rerun()
    return profile


def _price_panel(repo) -> None:
    common.section_label("// 行情补齐")
    memberships = repo.load_track_memberships()
    symbols = sorted({item.instrument_id for item in memberships})
    price_dates = repo.load_trade_dates()
    latest = str(price_dates["trade_date"].max()) if not price_dates.empty else "—"
    st.caption(
        f"行情截至 {latest} · 补齐 {len(symbols)} 只赛道成员 · 失败保留原数据"
    )
    if st.button("自动补齐行情", key="trk_sync_prices"):
        _sync_prices(repo, symbols, latest)


def _plan_panel(repo) -> None:
    common.section_label("// 计划状态")
    st.caption("计划任务定时触发，页面可手动补跑；行情未更新时拒绝生成报告")
    statuses = [
        item
        for item in plan_statuses(repo, date.today())
        if item.plan_id != "rebalance"
    ]
    rows = [
        [
            item.label,
            "是" if item.due else "否",
            _short_date(item.last_success),
            _short_date(item.data_cutoff),
            item.last_status or "—",
            _short_date(item.next_due),
        ]
        for item in statuses
    ]
    classes = [
        [None, "amber" if item.due else "pos", None, None, None, None]
        for item in statuses
    ]
    common.html_table(
        ["计划", "到期", "最后成功", "数据截至", "状态", "下次"],
        rows,
        empty_text="暂无计划",
        cell_classes=classes,
    )
    labels = {plan.plan_id: plan.label for plan in PLANS}
    plan_id = st.selectbox(
        "手动补跑计划", list(labels), format_func=lambda key: labels[key], key="trk_plan"
    )
    columns = st.columns([1, 2.4], vertical_alignment="center")
    if columns[0].button("立即补跑", key="trk_plan_run", use_container_width=True):
        with st.spinner("正在运行计划：选股 → 调仓报告 → 风险报告…"):
            try:
                result = run_plan(repo, plan_id, as_of=date.today())
            except ValueError as exc:
                st.error(str(exc))
            else:
                if result["status"] == "success":
                    st.session_state["tracking_run_id"] = result.get("tracking_run_id")
                    st.session_state["tracking_notice"] = (
                        f"{labels[plan_id]}完成：{result.get('tracking_run_id')}"
                    )
                    st.rerun()
                else:
                    st.error(result.get("error") or result.get("reason") or "计划运行失败")
    columns[1].caption("行情未更新时可先点上方“自动补齐行情”，再立即补跑。")


def _sync_prices(repo, symbols: list[str], latest: str) -> None:
    if not symbols:
        st.warning("没有可补齐的赛道成员")
        return
    start = (
        date.fromisoformat(latest) + timedelta(days=1)
        if latest and latest != "—"
        else date(2021, 1, 1)
    )
    end = date.today()
    if start > end:
        st.info("行情已经是最新交易日，无需补齐。")
        return

    progress = st.progress(0.0, text="正在连接行情源…")

    def _on_progress(done: int, total: int) -> None:
        progress.progress(done / total, text=f"正在补齐行情 {done}/{total}")

    try:
        result = sync_recent_prices(
            repo,
            symbols,
            start,
            end,
            raw_dir=common.ROOT / "data" / "raw",
            progress=_on_progress,
        )
    except Exception as exc:  # noqa: BLE001 - 网络/登录失败要显示给用户
        progress.empty()
        st.error(f"行情补齐失败：{exc}")
        return

    progress.empty()
    if result.rows:
        message = (
            f"行情补齐完成：成功 {result.ok}/{result.total} 只，写入 {result.rows} 行"
        )
    elif result.ok:
        message = "行情源已请求，但没有新的交易日数据。"
    else:
        message = "没有取到新行情，请检查网络或数据源。"
    if result.failures:
        message += f"；失败 {result.failed} 只"
    st.session_state["tracking_notice"] = message
    st.rerun()


def _render_report(repo, out_dir: Path, record: dict[str, Any]) -> None:
    payload = common.load_json(out_dir / "tracking.json")
    if not payload:
        st.warning("追踪结果文件缺失或损坏")
        common.render_log(out_dir)
        return
    rows = payload.get("rows") or []
    alerts = payload.get("alerts") or []
    common.metric_strip(
        [
            {"label": "调仓记录", "value": len(rows)},
            {
                "label": "宽带后单边换手",
                "value": _pct(payload.get("turnover_banded")),
                "tone": "amber",
            },
            {
                "label": "估算成本",
                "value": _money(payload.get("cost_estimate")),
                "delta": f"严格换手 {_pct(payload.get('turnover_strict'))}",
            },
            {"label": "行情日期", "value": payload.get("price_date") or "—"},
            {"label": "最新财务期", "value": payload.get("fundamental_period") or "—"},
            {
                "label": "整手转现金",
                "value": _money(payload.get("lot_cash_amount")),
                "delta": f"占本金 {_pct(payload.get('lot_cash_ratio'))}",
                "tone": "amber",
            },
            {
                "label": "告警",
                "value": len(alerts),
                "tone": "amber" if alerts else "",
            },
        ]
    )
    if alerts:
        common.alerts_block(alerts)
    st.caption(
        f"基线：{payload.get('baseline_source') or '上期目标'}（{payload.get('baseline_date')}）→ "
        f"本期 {payload.get('current_run_id')}（{payload.get('current_date')}）　"
        f"不交易带 {_pct(payload.get('band'))}　名义本金 {_money(payload.get('notional'))}"
    )
    _table(rows)
    profile_id = payload.get("profile_id")
    source = payload.get("baseline_source")
    if profile_id and source in {"空仓（首次建仓）", "虚拟持仓"}:
        if st.button("确认目标到虚拟持仓", key=f"trk_apply_{record['run_id']}"):
            weights = {
                row["instrument_id"]: float(row["target_weight"])
                for row in rows
                if float(row.get("target_weight") or 0.0) > 0
            }
            apply_virtual_weights(
                repo, str(profile_id), weights, payload.get("current_run_id")
            )
            st.session_state["tracking_notice"] = (
                "虚拟持仓已按本次目标更新；下次报告将以它为基线。"
            )
            st.rerun()
        st.caption("确认后，本次目标会成为下一次追踪的虚拟基线；不会生成真实交易。")
    _downloads(out_dir, record, payload.get("report_type", "rebalance"))
    _caveats(payload.get("caveats") or [])


def _asset_label(row: dict[str, Any]) -> str:
    value = row.get("asset_type")
    if value:
        return str(value)
    if row.get("track_id"):
        return "股票"
    name = str(row.get("name") or "")
    if any(keyword in name for keyword in ("ETF", "基金", "QDII", "LOF")):
        return "基金"
    return "股票"


def _table(rows: list[dict[str, Any]]) -> None:
    headers = [
        "代码",
        "名称",
        "类型",
        "赛道",
        "上期",
        "本期",
        "目标",
        "差异",
        "动作",
        "价格",
        "模拟数量",
        "模拟金额",
        "1手占比",
        "可执行性",
    ]
    body = []
    classes = []
    for row in rows:
        action = row.get("action", "")
        tone = (
            "pos"
            if action in {"加仓", "建仓"}
            else "neg"
            if action in {"减仓", "清仓"}
            else "amber"
        )
        if row.get("price") is None:
            quantity_text = amount_text = "—"
        elif row.get("quantity") is None:
            quantity_text = amount_text = "不足1手"
        else:
            quantity_text = f"{int(row['quantity']):+,}"
            amount_text = _money(row.get("amount"))
        body.append(
            [
                row.get("instrument_id", ""),
                row.get("name", ""),
                _asset_label(row),
                row.get("track_id") or "—",
                _pct(row.get("baseline_weight")),
                _pct(row.get("current_weight")),
                _pct(row.get("target_weight")),
                _signed_pct(row.get("delta")),
                action,
                f"{float(row['price']):,.3f}" if row.get("price") is not None else "—",
                quantity_text,
                amount_text,
                _pct(row.get("lot_ratio")),
                row.get("executability") or "—",
            ]
        )
        classes.append(
            [
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                tone,
                tone,
                None,
                None,
                None,
                None,
                None,
            ]
        )
    common.html_table(
        headers,
        body,
        numeric=(4, 5, 6, 7, 9, 10, 11, 12),
        empty_text="两期目标权重没有差异",
        cell_classes=classes,
    )


def _downloads(out_dir: Path, record: dict[str, Any], report_type: str) -> None:
    run_id = record["run_id"]
    columns = st.columns(3)
    report = read_report(out_dir)
    if report:
        columns[0].download_button(
            f"{_REPORT_TYPES.get(report_type, '报告')} Markdown",
            data=report.encode("utf-8"),
            file_name=f"{run_id}.md",
            mime="text/markdown",
            use_container_width=True,
        )
    for index, (name, label, mime) in enumerate(
        (
            ("tracking.json", "追踪 JSON", "application/json"),
            ("rebalance.csv", "调仓 CSV", "text/csv"),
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


def _pct(value: Any) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):.2%}"


def _signed_pct(value: Any) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):+.2%}"


def _money(value: Any) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):,.0f}"


def _short_date(value: Any) -> str:
    """右栏计划表较窄，当年日期只显示月-日，跨年保留完整日期。"""
    if not value:
        return "—"
    text = str(value)[:10]
    if text.startswith(f"{date.today().year}-"):
        return text[5:]
    return text
