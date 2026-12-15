"""选股与回测页：跑选股、发起回测、查看指标与明细。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import streamlit as st

from quant_workbench.application.benchmark_service import build_benchmark_review
from quant_workbench.application.export_service import export_nav_png, read_report
from quant_workbench.application.run_service import execute_backtest_run
from quant_workbench.domain.strategy import ConfigError
from quant_workbench.infrastructure.config import load_strategy_config

from . import common, research


def render(repo, db_path: str) -> None:
    common.page_head(
        "02 / WORKBENCH",
        "选股与回测",
        "四维评分选出赛道潜力股，没权限？本金少？那就换ETF。",
    )
    tab_names = ["运行选股", "历史回测"]
    if st.session_state.get("workbench_default_tab") == "历史回测":
        tab_names.reverse()

    tabs = dict(zip(tab_names, st.tabs(tab_names)))
    with tabs["运行选股"]:
        research.render(repo, db_path, embedded=True)
    with tabs["历史回测"]:
        with st.expander("新建回测：方案、区间、资金与频率", expanded=False):
            _render_form(repo)
        common.section_label("// 历史结果")
        _render_results(repo)


def _render_form(repo) -> None:
    options = common.config_options()
    if not options:
        st.error("configs/ 下没有可用方案")
        return

    config_path = st.selectbox(
        "方案",
        options,
        index=options.index(common.default_config_path(options)),
        format_func=common.config_label,
        key="bt_config",
    )
    columns = st.columns(4)
    start = columns[0].date_input("开始日期", value=date(2021, 1, 1), key="bt_start")
    end = columns[1].date_input("结束日期", value=date.today(), key="bt_end")
    initial_cash = columns[2].number_input(
        "初始资金", min_value=100_000.0, value=1_000_000.0, step=100_000.0, key="bt_cash"
    )
    frequency = columns[3].selectbox(
        "调仓频率", ["quarterly", "monthly"], key="bt_freq"
    )
    benchmark = st.text_input(
        "基准指数代码（留空则用股票池等权）", value="sh.000300", key="bt_benchmark"
    )

    if st.button("运行回测", type="primary"):
        if end <= start:
            st.error("结束日期必须晚于开始日期")
            return
        try:
            strategy = load_strategy_config(common.ROOT / config_path)
        except ConfigError as exc:
            st.error(str(exc))
            return
        with st.spinner("正在按季度调仓回测，数据量较大时请稍候…"):
            outcome = execute_backtest_run(
                repo,
                strategy,
                start,
                end,
                common.ROOT / "output" / "backtests",
                initial_cash=initial_cash,
                frequency=frequency,
                benchmark_code=benchmark.strip() or None,
                strategy_source=config_path,
            )
        if common.show_outcome(outcome):
            st.session_state["backtest_run_id"] = outcome.run_id
            st.success(f"回测完成：{outcome.run_id}，结果见下方“历史结果”。")
        else:
            st.session_state.pop("backtest_run_id", None)


def _render_results(repo) -> None:
    runs = repo.load_research_runs(limit=200, run_type="backtest")
    if runs.empty:
        st.info("还没有回测记录，先在上方运行一次回测。")
        return

    run_ids = runs["run_id"].tolist()
    selected = st.session_state.get("backtest_run_id")
    index = run_ids.index(selected) if selected in run_ids else 0
    run_id = st.selectbox("运行", run_ids, index=index, key="bt_result_run")
    record = common.record_by_id(repo, run_id)
    if record is None:
        st.warning("运行记录不存在")
        return

    out_dir = Path(record["output_dir"])
    st.markdown(
        f"<span class='tw-chip'>{run_id}</span>　"
        f"<span class='tw-chip'>{record['start_date']} ~ {record['end_date']}</span>　"
        f"<span class='tw-chip'>状态 {record['status']}</span>",
        unsafe_allow_html=True,
    )
    if record["status"] != "completed":
        st.error(record.get("error_message") or "运行失败")
        common.render_log(out_dir)
        return

    summary = common.parse_summary(record)
    common.metric_row(summary)
    st.caption(
        f"基准：{summary.get('benchmark_label', '—')}　"
        f"期初 {summary.get('initial_cash', 0):,.0f}　"
        f"期末净值 {summary.get('final_nav', 0):,.0f}　"
        f"期末现金 {summary.get('final_cash', 0):,.0f}"
    )

    chart_tab, drawdown_tab = st.tabs(["净值曲线", "回撤"])
    with chart_tab:
        figure = common.nav_figure(
            out_dir, summary.get("benchmark_label") or "基准"
        )
        if figure is not None:
            st.plotly_chart(figure, use_container_width=True, theme=None)
    with drawdown_tab:
        figure = common.drawdown_figure(out_dir)
        if figure is not None:
            st.plotly_chart(figure, use_container_width=True, theme=None)
    image = export_nav_png(out_dir)
    if image:
        st.download_button(
            "下载净值图 PNG",
            data=image,
            file_name=f"{run_id}_nav.png",
            mime="image/png",
        )

    detail_tabs = st.tabs(["交易", "拒绝", "期末持仓", "配置", "报告", "ETF与起点"])
    with detail_tabs[0]:
        trades = common.load_csv(out_dir / "trades.csv")
        if trades is None or trades.empty:
            st.caption("没有成交记录")
        else:
            st.dataframe(trades, hide_index=True, use_container_width=True, height=320)
    with detail_tabs[1]:
        rejections = common.load_csv(out_dir / "rejections.csv")
        if rejections is None or rejections.empty:
            st.caption("没有拒绝订单")
        else:
            st.dataframe(rejections, hide_index=True, use_container_width=True)
    with detail_tabs[2]:
        positions = common.load_csv(out_dir / "positions.csv")
        if positions is None or positions.empty:
            st.caption("没有期末持仓明细")
        else:
            st.dataframe(positions, hide_index=True, use_container_width=True)
    with detail_tabs[3]:
        config_payload = common.load_json(out_dir / "config.json")
        st.json(config_payload, expanded=False)
    with detail_tabs[4]:
        report = read_report(out_dir)
        st.markdown(report or "没有报告文件")
    with detail_tabs[5]:
        _render_benchmark_review(repo, record)

    common.download_buttons(out_dir, record)


def _render_benchmark_review(repo, record: dict) -> None:
    st.caption(
        "ETF 对照使用累计净值，包含分红再投资；滚动起点是同一份回测净值的子区间，"
        "不是重新从该年建仓。"
    )
    try:
        review = build_benchmark_review(repo, record["run_id"])
    except ValueError as exc:
        st.warning(str(exc))
        return
    strategy = review.strategy_metrics
    common.metric_strip(
        [
            {
                "label": "策略累计",
                "value": common.format_pct(strategy.get("total_return")),
            },
            {
                "label": "策略年化",
                "value": common.format_pct(strategy.get("annualized_return")),
            },
            {
                "label": "最大回撤",
                "value": common.format_pct(strategy.get("max_drawdown")),
                "tone": "neg",
            },
            {"label": "区间", "value": f"{strategy.get('start')} ~ {strategy.get('end')}"},
        ]
    )
    common.section_label("// ETF 对照")
    if not review.etf_rows:
        common.empty_state(
            "还没有 ETF 净值。先运行：python -m quant_workbench.cli etf-benchmark-sync"
        )
    else:
        common.html_table(
            [
                "代码",
                "名称",
                "区间",
                "策略年化",
                "ETF年化",
                "超额",
                "信息比率",
                "策略回撤",
                "ETF回撤",
            ],
            [
                [
                    row["code"],
                    row["name"],
                    f"{row['start']} ~ {row['end']}",
                    common.format_pct(row.get("strategy_annualized")),
                    common.format_pct(row.get("etf_annualized")),
                    common.format_pct(row.get("excess_annualized")),
                    common.format_num(row.get("information_ratio")),
                    common.format_pct(row.get("strategy_max_drawdown")),
                    common.format_pct(row.get("etf_max_drawdown")),
                ]
                for row in review.etf_rows
            ],
            numeric=(3, 4, 5, 6, 7, 8),
        )
    common.section_label("// 滚动起点")
    common.html_table(
        ["起点", "区间", "策略年化", "基准年化", "超额", "信息比率", "最大回撤"],
        [
            [
                str(row["start_year"]),
                f"{row['start']} ~ {row['end']}",
                common.format_pct(row.get("annualized_return")),
                common.format_pct(row.get("benchmark_annualized")),
                common.format_pct(row.get("excess_annualized")),
                common.format_num(row.get("information_ratio")),
                common.format_pct(row.get("max_drawdown")),
            ]
            for row in review.rolling_rows
        ],
        numeric=(2, 3, 4, 5, 6),
    )
    with st.expander("口径与局限"):
        for item in review.caveats:
            st.markdown(f"- {item}")
