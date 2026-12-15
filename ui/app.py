"""Streamlit 入口：`streamlit run ui/app.py`。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import streamlit as st

UI_DIR = Path(__file__).resolve().parent
ROOT = UI_DIR.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(UI_DIR))

from workspaces import (  # noqa: E402
    backtest,
    common,
    history,
    holdings,
    hybrid,
    prosperity,
    quality,
    start,
    tracking,
)

st.set_page_config(
    page_title="AI INFRA 量化工作台 · AI INFRA QUANT WORKBENCH",
    layout="wide",
)
st.markdown(
    f"<style>{(UI_DIR / 'assets' / 'theme.css').read_text(encoding='utf-8')}</style>",
    unsafe_allow_html=True,
)
st.logo(str(UI_DIR / "assets" / "logo.svg"), size="large")

present = st.query_params.get("present") == "1"
if present:
    st.markdown(
        f"<style>{(UI_DIR / 'assets' / 'present.css').read_text(encoding='utf-8')}</style>",
        unsafe_allow_html=True,
    )
    st.markdown(
        "<a class='tw-exit-present' href='?present=0'>退出展示</a>",
        unsafe_allow_html=True,
    )

with st.sidebar.expander("数据源", expanded=False):
    db_path = st.text_input(
        "数据库", value="data/quant_workbench.db", label_visibility="collapsed"
    )
with st.sidebar.expander("展示模式", expanded=False):
    st.caption("隐藏侧栏与工具栏、放大字号，适合截图与投屏；右上角可退出。")
    if st.button("进入展示模式", use_container_width=True):
        st.query_params["present"] = "1"
        st.rerun()
if not Path(db_path).is_file():
    st.sidebar.error(f"数据库不存在：{db_path}")
    st.stop()

repo = common.get_repo(db_path)


def _page(render):
    def _run() -> None:
        render(repo, db_path)

    return _run


home_page = st.Page(_page(start.render), title="首页", url_path="home", default=True)
prosperity_page = st.Page(
    _page(prosperity.render), title="景气度看板", url_path="prosperity"
)
backtest_page = st.Page(_page(backtest.render), title="选股与回测", url_path="backtest")
hybrid_page = st.Page(_page(hybrid.render), title="混合组合", url_path="hybrid")
tracking_page = st.Page(_page(tracking.render), title="定期追踪", url_path="tracking")
holdings_page = st.Page(_page(holdings.render), title="持仓复盘", url_path="holdings")
quality_page = st.Page(_page(quality.render), title="研究质量", url_path="quality")
history_page = st.Page(_page(history.render), title="运行历史", url_path="history")

common.register_pages(
    {
        "home": home_page,
        "prosperity": prosperity_page,
        "backtest": backtest_page,
        "hybrid": hybrid_page,
        "tracking": tracking_page,
        "holdings": holdings_page,
        "quality": quality_page,
        "history": history_page,
    }
)

navigation = st.navigation(
    {
        "总览": [home_page],
        "赛道选股": [prosperity_page],
        "选股与回测": [backtest_page, hybrid_page],
        "持仓追踪": [tracking_page, holdings_page],
        "质量与风险": [quality_page],
        "档案": [history_page],
    }
)
st.sidebar.markdown(
    "<div class='tw-side-meta'>"
    f"<div>SNAPSHOT　<b>{common.snapshot_label()}</b></div>"
    "<div>ENGINE　<b>local · no network</b></div>"
    "<div>MODE　<b>research only · 不构成投资建议</b></div>"
    "</div>",
    unsafe_allow_html=True,
)
navigation.run()
