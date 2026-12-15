"""混合组合页：股票袖套 + 基金袖套 + 现金，展示直接与穿透暴露（M5-5D）。

混合组合页：目标权重、穿透约束、混合基准，以及按方案目标权重定期再平衡的方案回测。

基金持仓来自最新披露，存在滞后；回测的场外申赎费与 QDII 确认未计入。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from quant_workbench.application.export_service import read_report
from quant_workbench.application.hybrid_backtest_service import (
    execution_mode_note,
    run_hybrid_plan_backtest_and_archive,
)
from quant_workbench.application.hybrid_benchmark_service import (
    run_hybrid_benchmark_and_archive,
)
from quant_workbench.application.hybrid_service import (
    load_execution_sources,
    load_hybrid_notional,
    load_selection_sources,
    load_source_strategy,
    run_hybrid_and_archive,
    suggest_sleeve_weights,
)
from quant_workbench.domain.strategy import ConfigError

from . import common


def render(repo, db_path: str) -> None:
    common.page_head(
        "03 / HYBRID",
        "混合组合",
        "买不到的海外敞口用 ETF 和现金补，还能给你仓位权重建议。",
    )
    notice = st.session_state.pop("hybrid_notice", None)
    if notice:
        st.info(notice)

    with st.container(key="hybrid_split"):
        control, result = st.columns([1.55, 1], gap="large")
        with control:
            source = _stock_source_selector(repo, st)
            _source_caption(repo, source)
            suggestion = _render_sleeve_suggestion(repo, source)
            if suggestion is None:
                use_suggestion = st.checkbox(
                    "使用建议权重",
                    key="hybrid_use_suggestion",
                    disabled=True,
                    help="先在“袖套权重建议”里计算，再勾选采用。",
                )
            else:
                use_suggestion = st.checkbox(
                    (
                        "使用建议权重"
                        f"（股票 {suggestion['stock_weight']:.1%} / "
                        f"海外 {suggestion['overseas_weight']:.1%} / "
                        f"现金 {suggestion['cash_weight']:.1%}）"
                    ),
                    key="hybrid_use_suggestion",
                    help="勾选后本次运行覆盖袖套比例，不修改方案文件。",
                )
            if st.button(
                "生成混合组合",
                type="primary",
                key="hybrid_run",
                disabled=source is None,
                use_container_width=True,
            ):
                _run(
                    repo,
                    source,
                    sleeve_override=_suggestion_override() if use_suggestion else None,
                )

        with result:
            runs = repo.load_research_runs(limit=30, run_type="hybrid_portfolio")
            if runs.empty:
                common.empty_state(
                    "还没有混合组合归档。先完成选股、基金持仓、净值与 ETF 行情，再生成混合组合。"
                )
                return
            ids = runs["run_id"].tolist()
            selected = st.session_state.get("hybrid_run_id")
            index = ids.index(selected) if selected in ids else 0
            run_id = st.selectbox("历史结果", ids, index=index, key="hybrid_select")
            record = repo.load_research_run(run_id)
            if record is None:
                st.warning("结果记录不存在")
                return
            if record["status"] != "completed":
                st.error(record.get("error_message") or "生成失败")
                common.render_log(Path(record["output_dir"]))
                return
            payload = _render(Path(record["output_dir"]), record)

    if payload:
        _render_tables(payload, Path(record["output_dir"]), record)
    _benchmark_section(repo, record)
    _backtest_section(repo, record)


def _suggestion_override() -> dict[str, float] | None:
    """把建议权重转成袖套覆盖参数；没有可用建议时返回 None。"""
    suggestion = st.session_state.get("hybrid_suggestion")
    if not suggestion:
        return None
    return {
        "stock_sleeve": float(suggestion["stock_weight"]),
        "overseas_fund_sleeve": float(suggestion["overseas_weight"]),
        "cash": float(suggestion["cash_weight"]),
    }


def _render_sleeve_suggestion(repo, source: tuple[str, str, Any] | None) -> dict | None:
    """展示袖套权重建议；返回可用于当前来源的建议值，否则 None。"""
    with st.expander("袖套权重建议：按风险预算分配股票与海外基金"):
        st.caption(
            "方案与信号日都取自上方所选来源，估算两袖套日收益，"
            "按波动率倒数让两袖套风险贡献相等；采用后只覆盖本次运行的袖套比例，不改方案。"
        )
        if st.button("计算建议权重", key="hybrid_suggest", disabled=source is None):
            try:
                strategy = load_source_strategy(repo, source[0], source[1])
            except (ConfigError, ValueError) as exc:
                st.error(str(exc))
            else:
                as_of = _source_date(source[2])
                if as_of is None:
                    st.error("来源运行缺少信号日，无法估算建议权重")
                else:
                    with st.spinner("正在估算股票与海外基金袖套的波动率…"):
                        suggestion = suggest_sleeve_weights(
                            repo,
                            strategy,
                            as_of=as_of,
                            selection_run_id=(
                                source[1] if source[0] == "selection" else None
                            ),
                            execution_run_id=(
                                source[1] if source[0] == "execution" else None
                            ),
                        )
                    st.session_state["hybrid_suggestion"] = suggestion
                    st.session_state["hybrid_suggestion_context"] = (
                        source[1],
                        as_of.isoformat(),
                    )

        suggestion = st.session_state.get("hybrid_suggestion")
        if suggestion is None:
            if "hybrid_suggestion" in st.session_state:
                st.caption("股票或海外基金袖套为空，或共同交易日不足 60 天，暂时给不出建议。")
            else:
                st.caption("还没有建议值；点“计算建议权重”后生成。")
            return None
        context = st.session_state.get("hybrid_suggestion_context")
        if context:
            st.caption(f"建议基于 {context[0]} · 信号日 {context[1]}")
        common.metric_strip(
            [
                {
                    "label": "股票波动",
                    "value": common.format_pct(suggestion["stock_vol"]),
                },
                {
                    "label": "海外波动",
                    "value": common.format_pct(suggestion["overseas_vol"]),
                },
                {
                    "label": "建议股票",
                    "value": common.format_pct(suggestion["stock_weight"]),
                },
                {
                    "label": "建议海外",
                    "value": common.format_pct(suggestion["overseas_weight"]),
                },
                {
                    "label": "现金",
                    "value": common.format_pct(suggestion["cash_weight"]),
                },
            ]
        )
        st.caption(
            f"共同交易日 {suggestion['observations']} 天，两袖套相关系数 "
            f"{suggestion['correlation']:.2f}；原始股票占比 "
            f"{suggestion['raw_stock_share']:.1%}，按单袖套下限 "
            f"{suggestion['min_share']:.0%} 截断后 {suggestion['stock_share']:.1%}。"
        )
        for note in suggestion["notes"]:
            st.markdown(f"- {note}")
        if source is None or not context or context[0] != source[1]:
            st.caption("建议与当前所选来源不一致，请重新计算后再采用。")
            return None
        return suggestion


def _stock_source_selector(repo, container) -> tuple[str, str, Any] | None:
    """股票袖套来源：返回 (kind, run_id, 来源对象)；kind 为 selection 或 execution。"""
    selections = load_selection_sources(repo, limit=10)
    executions = load_execution_sources(repo, limit=10)
    if not selections and not executions:
        container.selectbox("股票袖套来源", ["暂无可用来源"], index=0, disabled=True)
        common.empty_state("没有可用的选股运行或执行版。请先在选股页运行一次选股。")
        return None
    labels = [f"选股 {item.run_id} · {item.as_of or '—'}" for item in selections]
    labels += [
        f"执行版 {item.run_id}｜本金 {item.notional:,.0f}" for item in executions
    ]
    chosen = container.selectbox(
        "股票袖套来源",
        labels,
        index=0,
        help=(
            "方案、信号日与袖套比例都取自这条已归档运行：选股运行读它的 config.json，"
            "执行版回溯它的来源运行；股票袖套按该运行的个股权重归一化后缩放。"
        ),
    )
    index = labels.index(chosen)
    if index < len(selections):
        source = selections[index]
        container.caption(f"信号日 {source.as_of or '—'} · 个股 {len(source.weights)} 只")
        return "selection", source.run_id, source
    source = executions[index - len(selections)]
    container.caption(f"来源选股 {source.source_run_id or '—'}")
    return "execution", source.run_id, source


def _run(
    repo,
    source: tuple[str, str, Any] | None,
    sleeve_override: dict[str, float] | None = None,
) -> None:
    if source is None:
        st.error("请先选择股票袖套来源；没有可用来源时请先在选股页运行一次选股。")
        return
    kind, run_id, item = source
    try:
        strategy = load_source_strategy(repo, kind, run_id)
    except (ConfigError, ValueError) as exc:
        st.error(str(exc))
        return
    as_of = _source_date(item)
    if as_of is None:
        st.error(f"来源 {run_id} 缺少信号日，无法生成混合组合")
        return
    with st.spinner("正在计算股票袖套、基金评分与穿透暴露…"):
        outcome = run_hybrid_and_archive(
            repo,
            strategy,
            as_of=as_of,
            out_root=common.ROOT / "output" / "hybrid",
            execution_run_id=run_id if kind == "execution" else None,
            selection_run_id=run_id if kind == "selection" else None,
            sleeve_override=sleeve_override,
        )
    if common.show_outcome(outcome):
        st.session_state["hybrid_run_id"] = outcome.run_id
        label = "选股运行" if kind == "selection" else "执行版"
        extra = ""
        if sleeve_override:
            extra = (
                f"，袖套覆盖 股票 {sleeve_override['stock_sleeve']:.1%} / "
                f"海外 {sleeve_override['overseas_fund_sleeve']:.1%} / "
                f"现金 {sleeve_override['cash']:.1%}"
            )
        st.session_state["hybrid_notice"] = (
            f"混合组合已生成：{outcome.run_id}（股票袖套来自{label} {run_id}{extra}）"
        )
        st.rerun()


def _source_date(item: Any) -> date | None:
    raw = str(getattr(item, "as_of", "") or "")[:10]
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _source_caption(repo, source: tuple[str, str, Any] | None) -> None:
    if source is None:
        return
    kind, run_id, item = source
    as_of_label = str(getattr(item, "as_of", "") or "—")
    try:
        strategy = load_source_strategy(repo, kind, run_id)
    except (ConfigError, ValueError) as exc:
        st.caption(f"来源：{run_id} · 信号日 {as_of_label} · 方案配置不可用：{exc}")
        return
    hybrid = strategy.hybrid
    st.caption(
        f"来源：{run_id} · 信号日 {as_of_label} · 袖套 "
        f"{hybrid.stock_sleeve * 100:.0f}/{hybrid.overseas_fund_sleeve * 100:.0f}/"
        f"{hybrid.cash * 100:.0f} · 方案 "
        f"{strategy.strategy_id} {strategy.version}"
    )


def _render(out_dir: Path, record: dict[str, Any]) -> dict[str, Any] | None:
    payload = common.load_json(out_dir / "hybrid_portfolio.json")
    if not payload:
        st.warning("结果文件缺失或损坏")
        common.render_log(out_dir)
        return None
    sleeves = payload.get("sleeves") or {}
    metrics = [
        {"label": "股票袖套", "value": common.format_pct(sleeves.get("stock_actual"))}
    ]
    if (sleeves.get("a_fund_actual") or 0) > 0:
        metrics.append(
            {
                "label": "板块替代",
                "value": common.format_pct(sleeves.get("a_fund_actual")),
            }
        )
    metrics.extend(
        [
            {
                "label": "海外基金",
                "value": common.format_pct(sleeves.get("overseas_fund_actual")),
            },
            {"label": "现金", "value": common.format_pct(sleeves.get("cash_actual"))},
            {
                "label": "海外暴露",
                "value": common.format_pct(payload.get("overseas_exposure")),
            },
        ]
    )
    with st.container(key="hybrid_result_summary"):
        common.metric_strip(metrics, columns=3)
        st.caption(
            f"目标 股票 {common.format_pct(sleeves.get('stock_target'))} · "
            f"海外 {common.format_pct(sleeves.get('overseas_fund_target'))} · "
            f"现金 {common.format_pct(sleeves.get('cash_target'))}；"
            f"差异来自单票上限、基金触顶与不可用标的。"
        )
    return payload


def _render_tables(
    payload: dict[str, Any], out_dir: Path, record: dict[str, Any]
) -> None:
    """宽表放在整宽区域，避免右栏过窄把表头挤成竖排。"""
    sleeves = payload.get("sleeves") or {}
    fund_note = (
        f"海外基金评分来源：{payload['global_run_id']}"
        if payload.get("global_run_id")
        else "未找到全球评分（global_mapping），海外基金使用指数动量代理。"
    )
    stock_note = ""
    if payload.get("source_execution_run_id"):
        stock_note = (
            f"股票袖套来自执行版 {payload['source_execution_run_id']}："
            f"执行版权重已剔除现金并归一化，再按 "
            f"{common.format_pct(sleeves.get('stock_target'))} 缩放。"
        )
    elif payload.get("source_selection_run_id"):
        stock_note = (
            f"股票袖套来自选股运行 {payload['source_selection_run_id']}："
            f"已按组合权重归一化，再按 "
            f"{common.format_pct(sleeves.get('stock_target'))} 缩放。"
        )
    _fund_table(payload.get("funds") or [], note=fund_note)
    _track_table(payload.get("track_exposure") or {}, note=stock_note)
    _overseas_table(payload.get("overseas_lookthrough") or [])
    _skipped(payload.get("skipped") or [])
    _warnings(payload.get("warnings") or [])
    _downloads(out_dir, record)
    _caveats(payload.get("caveats") or [])


def _benchmark_section(repo, record: dict[str, Any]) -> None:
    common.section_label("// 混合基准对比")
    controls = st.columns([1, 4], vertical_alignment="bottom")
    if controls[0].button("生成混合基准", key="hybrid_benchmark_run"):
        with st.spinner("正在合成股票/基金袖套基准并计算参考组合…"):
            outcome = run_hybrid_benchmark_and_archive(
                repo,
                hybrid_run_id=record["run_id"],
                out_root=common.ROOT / "output" / "hybrid_benchmark",
            )
        if common.show_outcome(outcome):
            st.session_state["hybrid_benchmark_notice"] = (
                f"混合基准已生成：{outcome.run_id}"
            )
            st.rerun()
    controls[1].caption(
        "参考组合 = 当前目标权重固定、每日再平衡；混合基准 = 股票袖套基准 + 基金袖套基准 + 现金。"
    )
    notice = st.session_state.pop("hybrid_benchmark_notice", None)
    if notice:
        st.info(notice)

    runs = repo.load_research_runs(limit=1, run_type="hybrid_benchmark", status="completed")
    if runs.empty:
        common.empty_state("还没有混合基准结果。点击上方按钮生成。")
        return
    bench_record = repo.load_research_run(runs.iloc[0]["run_id"])
    if bench_record is None:
        return
    payload = common.load_json(Path(bench_record["output_dir"]) / "hybrid_benchmark.json")
    if not payload:
        common.empty_state("混合基准结果文件缺失。")
        return
    reference = payload.get("reference") or {}
    benchmark = payload.get("benchmark") or {}
    common.metric_strip(
        [
            {"label": "参考组合年化", "value": common.format_pct(reference.get("annualized_return"))},
            {"label": "混合基准年化", "value": common.format_pct(benchmark.get("annualized_return"))},
            {
                "label": "超额年化",
                "value": common.format_pct(payload.get("excess_annualized")),
                "tone": "pos" if (payload.get("excess_annualized") or 0) > 0 else "neg",
            },
            {"label": "跟踪误差", "value": common.format_pct(payload.get("tracking_error"))},
            {"label": "信息比率", "value": common.format_num(payload.get("information_ratio"))},
        ]
    )
    st.caption(
        f"区间 {payload.get('start')} ~ {payload.get('end')}；"
        f"股票基准 {payload.get('stock_benchmark')}；"
        f"对应组合 {payload.get('hybrid_run_id') or '—'}。"
    )
    _benchmark_chart(payload.get("daily") or [])
    rows = payload.get("fund_benchmarks") or []
    if rows:
        body = [
            [
                row.get("sleeve") or "—",
                row.get("fund_code", ""),
                row.get("name", ""),
                common.format_pct(row.get("weight")),
                row.get("benchmark_code") or "—",
                row.get("source") or "净值代理",
            ]
            for row in rows
        ]
        common.html_table(
            ["类型", "代码", "名称", "权重", "基准", "来源"],
            body,
            numeric=(3,),
            empty_text="没有基金基准明细",
        )
    warnings = payload.get("warnings") or []
    if warnings:
        with st.expander(f"基准运行提示（{len(warnings)}）"):
            for item in warnings:
                st.markdown(f"- {item}")
    _caveats(payload.get("caveats") or [])


def _backtest_section(repo, record: dict[str, Any]) -> None:
    common.section_label("// 方案回测")
    with st.container(key="hybrid_bt_split"):
        control, result = st.columns([1.15, 1], gap="large")
        with control:
            try:
                notional, _ = load_hybrid_notional(repo, str(record["run_id"]))
            except ValueError:
                notional = None
            funding = (
                "本金：方案未记录，回测按 10 万计"
                if notional is None
                else f"本金 {notional:,.0f} 元"
            )
            st.caption(
                f"目标方案 {record['run_id']}：固定目标权重，区间内只按频率再平衡，"
                f"不重新选股；{funding}。"
            )
            st.caption(
                "股票与基金共用 T+1 开盘成交、100 股/份整手；股票卖出印花税按历史区间，"
                "基金卖出免印花税（申购赎回费未建模）；每个调仓日把组合拉回目标权重，基金此前没有行情的"
                "期间无法建仓，资金以现金体现，长区间年化会被稀释。"
            )
            start = st.date_input(
                "回测起点", value=date(2021, 1, 1), key="hybrid_bt_start"
            )
            frequency = st.selectbox(
                "调仓频率", ["quarterly", "monthly"], key="hybrid_bt_freq"
            )
            clicked = st.button(
                "运行回测", key="hybrid_bt_run", use_container_width=True
            )
            if clicked:
                with st.spinner("正在按方案目标权重回测：逐调仓日再平衡并逐日估值…"):
                    outcome = run_hybrid_plan_backtest_and_archive(
                        repo,
                        str(record["run_id"]),
                        start,
                        frequency=frequency,
                        out_root=common.ROOT / "output" / "backtests_hybrid",
                    )
                if common.show_outcome(outcome):
                    st.session_state["hybrid_bt_run_id"] = outcome.run_id
                    st.rerun()
                return

        with result:
            out_dir = _backtest_history(repo)
    if out_dir is None:
        return
    _execution_comparison(out_dir)
    _backtest_chart(out_dir)


def _backtest_history(repo) -> Path | None:
    runs = repo.load_research_runs(
        limit=20, run_type="hybrid_backtest", status="completed"
    )
    if runs.empty:
        common.empty_state("还没有混合回测结果。设置起点后点击运行。")
        return None
    ids = runs["run_id"].tolist()
    selected = st.session_state.get("hybrid_bt_run_id")
    index = ids.index(selected) if selected in ids else 0
    run_id = st.selectbox("回测历史", ids, index=index, key="hybrid_bt_select")
    record = repo.load_research_run(run_id)
    if record is None:
        st.warning("回测记录不存在")
        return None
    metrics = common.load_json(Path(record["output_dir"]) / "metrics.json") or {}
    common.metric_strip(
        [
            {"label": "年化", "value": common.format_pct(metrics.get("annualized_return"))},
            {"label": "波动", "value": common.format_pct(metrics.get("annualized_volatility"))},
            {"label": "夏普", "value": common.format_num(metrics.get("sharpe"))},
            {"label": "最大回撤", "value": common.format_pct(metrics.get("max_drawdown"))},
            {
                "label": "超额年化",
                "value": common.format_pct(metrics.get("excess_annualized")),
                "tone": "pos" if (metrics.get("excess_annualized") or 0) > 0 else "neg",
            },
            {"label": "信息比率", "value": common.format_num(metrics.get("information_ratio"))},
        ],
        columns=2,
    )
    st.caption(
        f"区间 {record['start_date']} ~ {record['end_date']}；"
        f"基准 {metrics.get('benchmark_label') or '—'}；"
        f"成交 {int(metrics.get('trade_count') or 0)} 笔。"
    )
    return Path(record["output_dir"])


def _execution_comparison(out_dir: Path) -> None:
    payload = common.load_json(out_dir / "comparison.json")
    if not payload:
        return
    rows = payload.get("rows") or []
    if not rows:
        return
    common.section_label(
        f"// 执行版对照（本金 {float(payload.get('notional') or 0):,.0f} 元）"
    )
    body = []
    for row in rows:
        is_pct = bool(row.get("is_pct"))
        body.append(
            [
                row.get("label", ""),
                common.format_pct(row.get("theoretical"))
                if is_pct
                else common.format_num(row.get("theoretical")),
                common.format_pct(row.get("executed"))
                if is_pct
                else common.format_num(row.get("executed")),
                _diff_text(row.get("diff"), is_pct),
            ]
        )
    common.html_table(
        ["指标", "理想权重", "执行权重", "差异"],
        body,
        numeric=(1, 2, 3),
        empty_text="没有执行版对照",
    )
    st.caption(execution_mode_note(payload.get("mode")))


def _diff_text(value: Any, is_pct: bool) -> str:
    if value is None:
        return "—"
    number = float(value)
    text = f"{number:+.2%}" if is_pct else f"{number:+.2f}"
    return text


def _backtest_chart(out_dir: Path) -> None:
    nav_path = out_dir / "nav.csv"
    if not nav_path.is_file():
        common.empty_state("回测净值文件缺失。")
        return
    nav = pd.read_csv(nav_path)
    if nav.empty:
        common.empty_state("回测净值为空。")
        return
    figure = go.Figure()
    figure.add_trace(
        go.Scatter(x=nav["date"], y=nav["nav"] / nav["nav"].iloc[0], name="组合")
    )
    bench_path = out_dir / "benchmark.csv"
    if bench_path.is_file():
        bench = pd.read_csv(bench_path)
        if not bench.empty:
            figure.add_trace(
                go.Scatter(
                    x=bench["date"],
                    y=bench["nav"] / bench["nav"].iloc[0],
                    name="混合基准",
                    line={"dash": "dot"},
                )
            )
    figure.update_layout(yaxis_title="净值（起点 1）", hovermode="x unified")
    st.plotly_chart(common.style_figure(figure, height=320), use_container_width=True)


def _benchmark_chart(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    dates = [row["date"] for row in rows]
    figure = go.Figure()
    figure.add_trace(
        go.Scatter(x=dates, y=[row["reference_nav"] for row in rows], name="参考组合")
    )
    figure.add_trace(
        go.Scatter(
            x=dates,
            y=[row["benchmark_nav"] for row in rows],
            name="混合基准",
            line={"dash": "dot"},
        )
    )
    figure.update_layout(yaxis_title="净值（起点 1）", hovermode="x unified")
    st.plotly_chart(common.style_figure(figure, height=320), use_container_width=True)


def _fund_table(rows: list[dict[str, Any]], note: str = "") -> None:
    common.section_label("// 基金袖套")
    if note:
        st.caption(note)
    sleeve_labels = {"海外基金": "海外", "A股基金": "A股"}
    body = []
    for row in rows:
        if (row.get("weight") or 0.0) <= 0:
            continue
        sleeve = str(row.get("sleeve") or "—")
        body.append(
            [
                sleeve_labels.get(sleeve, sleeve),
                row.get("fund_code", ""),
                row.get("name", ""),
                common.format_pct(row.get("weight")),
                common.format_num(row.get("score")),
                common.format_pct(row.get("attraction")),
                row.get("confidence", ""),
                common.format_pct(row.get("coverage")),
                common.format_pct(row.get("premium")),
            ]
        )
    common.html_table(
        [
            "类型",
            "代码",
            "名称",
            "权重",
            "评分",
            "底层吸引力",
            "置信度",
            "覆盖",
            "折溢价",
        ],
        body,
        numeric=(3, 4, 5, 7, 8),
        empty_text="没有进入基金袖套的标的",
    )


def _overseas_table(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    common.section_label("// 最大海外穿透暴露")
    body = [
        [
            row.get("instrument_id", ""),
            row.get("name", ""),
            common.format_pct(row.get("weight")),
            "、".join(row.get("funds") or []),
        ]
        for row in rows[:20]
    ]
    common.html_table(
        ["代码", "名称", "穿透权重", "来源基金"],
        body,
        numeric=(2,),
        empty_text="没有可展示的海外穿透暴露",
    )


def _track_table(exposure: dict[str, dict[str, Any]], note: str = "") -> None:
    common.section_label("// 赛道暴露（股票袖套）")
    if note:
        st.caption(note)
    body = [
        [
            item.get("name", track_id),
            common.format_pct(item.get("direct")),
        ]
        for track_id, item in exposure.items()
    ]
    common.html_table(
        ["赛道", "直接暴露"],
        body,
        numeric=(1,),
        empty_text="没有赛道暴露",
    )


def _skipped(rows: list[dict[str, str]]) -> None:
    if not rows:
        return
    with st.expander(f"未进入基金袖套（{len(rows)}）"):
        for row in rows:
            st.markdown(
                f"- `{row.get('fund_code', '')}` {row.get('name', '')}：{row.get('reason', '')}"
            )


def _warnings(items: list[str]) -> None:
    if not items:
        return
    with st.expander(f"运行提示（{len(items)}）"):
        for item in items:
            st.markdown(f"- {item}")


def _downloads(out_dir: Path, record: dict[str, Any]) -> None:
    run_id = record["run_id"]
    columns = st.columns(5)
    report = read_report(out_dir)
    if report:
        columns[0].download_button(
            "组合报告 Markdown",
            data=report.encode("utf-8"),
            file_name=f"{run_id}.md",
            mime="text/markdown",
            use_container_width=True,
        )
    for index, (name, label, mime) in enumerate(
        (
            ("hybrid_portfolio.json", "组合 JSON", "application/json"),
            ("fund_sleeve.csv", "基金袖套 CSV", "text/csv"),
            ("overseas_lookthrough.csv", "海外穿透 CSV", "text/csv"),
            ("target_weights.csv", "目标权重 CSV", "text/csv"),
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
