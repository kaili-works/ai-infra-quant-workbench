"""首页：介绍产品、解释数据与选股逻辑，把用户送到唯一选股入口。"""

from __future__ import annotations

import html

import streamlit as st

from . import common


def render(repo, db_path: str) -> None:
    _render_hero()
    _render_flow()
    _render_logic_and_data()
    _render_faq()


def _render_hero() -> None:
    st.markdown(
        "<div class='tw-kicker'>AI INFRA QUANT WORKBENCH · 本地 A 股科技基础设施研究台</div>",
        unsafe_allow_html=True,
    )
    st.markdown(
        "<h1 class='tw-hero-title'>聚焦 AI 基础设施，<br/>寻找确定的长期价值。</h1>",
        unsafe_allow_html=True,
    )
    st.markdown(
        "<p class='tw-hero-lede'>聚焦半导体与芯片、光模块、IDC 与算力、电源液冷等 "
        "AI 基础设施关键硬件环节，用四维评分、赛道门控和纯度加权生成候选组合，"
        "再用回测、跟踪和复盘验证它。</p>",
        unsafe_allow_html=True,
    )
    st.markdown(
        "<div class='tw-hero-note'>不是交易软件 · 不自动下单 · 历史回测不代表未来收益</div>",
        unsafe_allow_html=True,
    )
    action_left, action_right = st.columns([1, 1])
    with action_left:
        if st.button(
            "进入选股",
            type="primary",
            key="home_enter_selection",
            use_container_width=True,
        ):
            st.session_state["workbench_default_tab"] = "运行选股"
            common.switch_page("backtest")
    with action_right:
        if st.button(
            "先看历史回测",
            key="home_goto_backtest",
            use_container_width=True,
        ):
            st.session_state["workbench_default_tab"] = "历史回测"
            common.switch_page("backtest")


def _render_flow() -> None:
    common.section_label("// 它怎么工作")
    st.markdown(
        "<div class='tw-flow'>"
        "<div class='tw-flow-step'><span>01 · INPUT</span><b>数据</b>"
        "<p>行情、财务、公告日、赛道归属先对齐时点。</p></div>"
        "<div class='tw-flow-step'><span>02 · SIGNAL</span><b>选股</b>"
        "<p>四维评分 × 赛道权重 × 铲子纯度，生成候选池。</p></div>"
        "<div class='tw-flow-step'><span>03 · TEST</span><b>回测</b>"
        "<p>回放历史调仓，和沪深300、等权基准比较。</p></div>"
        "<div class='tw-flow-step'><span>04 · FOLLOW</span><b>组合</b>"
        "<p>建立跟踪基线，对比真实持仓，定期复盘。</p></div>"
        "</div>",
        unsafe_allow_html=True,
    )


def _render_logic_and_data() -> None:
    left, right = st.columns([1.15, 1], gap="large")
    with left:
        common.section_label("// 选股逻辑")
        st.markdown(
            "**先选赛道，再选公司。** 不是先筛出一堆股票再贴标签。\n\n"
            "- **四维评分**：盈利质量、成长能力、估值安全边际、长期风险抗性。"
            "分数只表示同一批标的里的相对排序。\n"
            "- **赛道门控**：先决定钱分给哪条赛道。默认核心 60%、次核心 25%、"
            "间接配套 15%，核心铲子合计不低于 60%。\n"
            "- **纯度加权**：赛道内按 `评分^α × 纯度^β` 分配。纯度 = 业务暴露 × "
            "证据置信度 × 层级系数，纯度为零不拿钱。\n"
            "- **输出目标权重**：不是买卖指令，也不自动下单。"
        )
        with st.expander("四维评分具体看什么"):
            st.markdown(
                "- **盈利质量**：ROE、毛利率、现金转化，判断赚钱是否扎实。\n"
                "- **成长能力**：营收和净利同比，判断赛道景气是否落到报表。\n"
                "- **估值安全边际**：TTM 盈利收益率（缺历史时回退最新报告期 EPS），避免为同样的增长付太贵的价格。\n"
                "- **长期风险抗性**：基于复权收盘价的 252 日年化波动率、252 日最大回撤，以及近 8 季 ROE 同比波动，三项均为越低越好，避免只看短期爆发。"
            )
        with st.expander("为什么回测不能直接当未来收益"):
            st.markdown(
                "当前回测使用当前赛道名单回溯历史，存在前视与幸存者偏差；"
                "财务修订链、停牌成交和费用也没有完全建模。"
                "所以回测只用来验证机制和比较方案，不构成收益承诺。"
            )

    with right:
        common.section_label("// 你需要的数据")
        st.markdown(_data_rows(), unsafe_allow_html=True)


def _data_rows() -> str:
    rows = [
        ("行情日线", "判断价格、停牌和 ST；风险因子使用复权收盘价，回测按日线成交。"),
        ("财务与公告日", "计算盈利质量、成长和估值；只用公告日之后可见的数据。"),
        ("赛道归属", "决定钱分给哪条赛道；来源是主营构成关键词 + 人工复核。"),
        ("基准", "回测时判断是否跑赢；默认使用沪深300。"),
    ]
    body = []
    for title, description in rows:
        body.append(
            "<div class='tw-data-row'>"
            f"<div><b>{html.escape(title)}</b><p>{html.escape(description)}</p></div>"
            "<span class='tw-chip core'>必需</span>"
            "</div>"
        )
    return "".join(body)


def _render_faq() -> None:
    common.section_label("// 常见问题")
    with st.expander("这是荐股软件吗？"):
        st.markdown(
            "不是。它输出候选池、目标权重和研究报告，不自动下单，也不承诺收益。"
            "最终决策仍然由你做出。"
        )
    with st.expander("为什么选股要先看赛道？"):
        st.markdown(
            "这套方法先决定钱分给哪条产业链，再在赛道内选公司。"
            "赛道权重和铲子纯度直接决定个股权重，所以选股页会先展示“本次将使用”的赛道摘要。"
        )
    with st.expander("数据要准备到什么程度？"):
        st.markdown(
            "至少需要行情日线、财务与公告日、赛道归属和基准。"
            "行情决定价格与停牌，财务决定评分，赛道决定权重，基准决定回测是否跑赢。"
            "缺任何一项，选股或回测都会失败或覆盖不足。"
        )
    with st.expander("历史回测能代表未来吗？"):
        st.markdown(
            "不能。回测是历史模拟，且当前仍使用当前赛道名单回溯历史，存在前视与幸存者偏差。"
            "它只用来验证机制、比较方案和观察风险，不是未来收益承诺。"
        )
