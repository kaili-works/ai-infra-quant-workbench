"""页面共享组件：数据访问、主题组件、图表、下载与提示。"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any, Iterable, Sequence

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
import yaml

from quant_workbench.application.export_service import (
    export_run_excel_bytes,
    read_report,
)
from quant_workbench.application.run_service import RunOutcome, latest_snapshot_id
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository

ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "configs"
VERSION_DIR = ROOT / "configs" / "versions"
# 新手默认口径：未开通任何板块权限，买不了的创业板/科创板个股换赛道 ETF
DEFAULT_CONFIG = "configs/fundized_tracks.yaml"
_CONFIG_NOTES = {
    "configs/default.yaml": "假设板块权限全开",
    "configs/fundized.yaml": "假设无创业板/科创板权限",
    "configs/fundized_chinext.yaml": "仅开通创业板权限",
    "configs/fundized_tracks.yaml": "假设无板块权限",
}
METRIC_KEYS: tuple[tuple[str, str], ...] = (
    ("total_return", "累计收益"),
    ("annualized_return", "年化收益"),
    ("sharpe", "夏普"),
    ("max_drawdown", "最大回撤"),
    ("information_ratio", "信息比率"),
    ("excess_annualized", "超额年化"),
)

# 与 theme.css 保持同一套 token，Plotly 图表也使用深色蓝调。
TW = {
    "panel": "#0c1220",
    "line": "rgba(120,150,210,0.16)",
    "grid": "rgba(120,150,210,0.10)",
    "text": "#dfe7f6",
    "muted": "#8b9bb8",
    "accent": "#4c8dff",
    "cyan": "#22d3ee",
    "violet": "#8b7cf6",
    "amber": "#f0b429",
    "risk": "#ff6b5e",
    "mono": "Cascadia Mono, JetBrains Mono, Consolas, monospace",
}


def page_head(
    kicker: str,
    title: str,
    subtitle: str,
) -> None:
    st.markdown(
        "<div class='tw-page-head'>"
        f"<div><div class='tw-kicker'>{html.escape(kicker)}</div>"
        f"<h1>{html.escape(title)}</h1>"
        f"<div class='tw-head-copy'><p>{html.escape(subtitle)}</p></div></div>"
        "</div>",
        unsafe_allow_html=True,
    )


def section_label(text: str) -> None:
    st.markdown(f"<div class='tw-section'>{html.escape(text)}</div>", unsafe_allow_html=True)


def prompt(text: str) -> None:
    st.markdown(f"<div class='tw-prompt'>{html.escape(text)}</div>", unsafe_allow_html=True)


def metric_strip(items: Iterable[dict[str, Any]], columns: int | None = None) -> None:
    """一条指标横带；items: label / value / tone(pos|neg|amber) / delta。"""
    entries = list(items)
    if not entries:
        return
    count = columns or len(entries)
    cells = []
    for item in entries:
        tone = item.get("tone") or ""
        value_class = f"v {tone}".strip()
        delta = item.get("delta")
        delta_html = f"<div class='d'>{html.escape(str(delta))}</div>" if delta else ""
        cells.append(
            "<div class='tw-metric'>"
            f"<div class='k'>{html.escape(str(item.get('label', '')))}</div>"
            f"<div class='{value_class}'>{html.escape(str(item.get('value', '—')))}</div>"
            f"{delta_html}</div>"
        )
    st.markdown(
        f"<div class='tw-metric-strip' style='grid-template-columns:repeat({count},minmax(0,1fr))'>"
        + "".join(cells)
        + "</div>",
        unsafe_allow_html=True,
    )


def html_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    numeric: Sequence[int] = (),
    empty_text: str = "暂无数据",
    cell_classes: Sequence[Sequence[str | None]] | None = None,
) -> None:
    if not rows:
        empty_state(empty_text)
        return
    numeric_set = set(numeric)
    head = "".join(
        f"<th class='num'>{html.escape(str(item))}</th>"
        if index in numeric_set
        else f"<th>{html.escape(str(item))}</th>"
        for index, item in enumerate(headers)
    )
    body = []
    for row_index, row in enumerate(rows):
        cells = []
        for index, value in enumerate(row):
            classes = ["num"] if index in numeric_set else []
            if cell_classes and row_index < len(cell_classes):
                extra = cell_classes[row_index][index]
                if extra:
                    classes.append(extra)
            class_attr = f" class='{' '.join(classes)}'" if classes else ""
            cells.append(f"<td{class_attr}>{html.escape(str(value))}</td>")
        body.append(f"<tr>{''.join(cells)}</tr>")
    st.markdown(
        "<div class='tw-table-wrap'><table class='tw-table'>"
        f"<thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table></div>",
        unsafe_allow_html=True,
    )


def empty_state(text: str) -> None:
    st.markdown(f"<div class='tw-empty'>{html.escape(text)}</div>", unsafe_allow_html=True)


def empty_state_cta(
    text: str,
    label: str,
    *,
    key: str,
    help_text: str = "",
) -> bool:
    """带主按钮的空状态；返回是否点击，由调用方决定跳转或执行。"""
    empty_state(text)
    if help_text:
        st.caption(help_text)
    return st.button(label, type="primary", key=key)


def status_strip(items: Iterable[dict[str, Any]], columns: int | None = None) -> None:
    """数据与运行状态横带，沿用指标条的视觉语言。"""
    metric_strip(items, columns=columns)


def guide_steps(steps: Iterable[dict[str, Any]]) -> None:
    """横向步骤条；step: title / body / status(done|active|todo)。"""
    entries = list(steps)
    if not entries:
        return
    columns = st.columns(len(entries))
    for index, (column, step) in enumerate(zip(columns, entries), start=1):
        with column:
            st.markdown(
                f"<div class='tw-section'>STEP {index:02d}</div>",
                unsafe_allow_html=True,
            )
            st.markdown(f"**{html.escape(str(step.get('title', '')))}**")
            st.caption(str(step.get("body", "")))
            status = step.get("status", "todo")
            if status == "done":
                st.markdown(chip("已完成"), unsafe_allow_html=True)
            elif status == "active":
                st.markdown(chip("现在做"), unsafe_allow_html=True)


def primary_action(
    label: str,
    reason: str,
    *,
    key: str,
    help_text: str = "",
    disabled: bool = False,
) -> bool:
    """一个页面只放一个主行动：先解释为什么做，再给按钮。"""
    st.markdown(
        f"<div class='tw-prompt'>{html.escape(reason)}</div>",
        unsafe_allow_html=True,
    )
    clicked = st.button(label, type="primary", key=key, disabled=disabled)
    if help_text:
        st.caption(help_text)
    return clicked


def explain_panel(
    meaning: str,
    *,
    why: Sequence[str] | None = None,
    caution: str = "",
    next_steps: Sequence[str] | None = None,
) -> None:
    """结果解读：这意味着什么 / 为什么 / 注意 / 下一步。"""
    st.markdown(
        "<div class='tw-alert info'><span class='tag'>READ</span>"
        f"<span><b>这意味着什么</b>　{html.escape(meaning)}</span></div>",
        unsafe_allow_html=True,
    )
    if why:
        st.markdown("**为什么会这样**")
        for line in why:
            st.markdown(f"- {line}")
    if caution:
        risk_note(caution)
    if next_steps:
        st.markdown("**下一步可以做什么**")
        for line in next_steps:
            st.markdown(f"- {line}")


def why_panel(title: str, rows: Sequence[tuple[str, Any]]) -> None:
    """单只标的或单条结果的“为什么”。"""
    with st.expander(f"为什么：{title}"):
        for label, value in rows:
            st.markdown(f"- **{label}**：{value}")


def term(label: str, explanation: str) -> None:
    """术语提示：点击展开，不打断页面。"""
    with st.popover(f"{label} · 这是什么？"):
        st.markdown(explanation)


def risk_note(text: str) -> None:
    st.markdown(
        "<div class='tw-alert warn'><span class='tag'>NOTE</span>"
        f"<span>{html.escape(text)}</span></div>",
        unsafe_allow_html=True,
    )


_PAGES: dict[str, Any] = {}


def register_pages(pages: dict[str, Any]) -> None:
    """由 app.py 注册 st.Page 对象，供页面按钮切换。"""
    _PAGES.clear()
    _PAGES.update(pages)


def switch_page(page_key: str) -> None:
    page = _PAGES.get(page_key)
    if page is not None:
        st.switch_page(page)





def alerts_block(items: Iterable[dict[str, str]]) -> None:
    blocks = []
    for item in items:
        level = item.get("level", "info")
        tag = {"risk": "RISK", "warn": "WARN", "info": "INFO"}.get(level, "INFO")
        blocks.append(
            f"<div class='tw-alert {level}'><span class='tag'>{tag}</span>"
            f"<span>{html.escape(item.get('message', ''))}</span></div>"
        )
    if blocks:
        st.markdown("".join(blocks), unsafe_allow_html=True)


def chip(text: str, tone: str = "") -> str:
    suffix = f" {tone}" if tone else ""
    return f"<span class='tw-chip{suffix}'>{html.escape(text)}</span>"


def style_figure(figure: go.Figure, height: int | None = None) -> go.Figure:
    if height is not None:
        figure.update_layout(height=height)
    figure.update_layout(
        template=None,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font={"family": TW["mono"], "color": TW["muted"], "size": 11},
        colorway=[TW["accent"], TW["cyan"], TW["violet"], TW["amber"], TW["risk"]],
        margin={"l": 44, "r": 8, "t": 32, "b": 30},
        legend={"orientation": "h", "y": 1.04, "bgcolor": "rgba(0,0,0,0)"},
        xaxis={"gridcolor": TW["grid"], "linecolor": TW["line"], "zeroline": False},
        yaxis={"gridcolor": TW["grid"], "linecolor": TW["line"], "zeroline": False},
    )
    return figure


@st.cache_resource(show_spinner=False)
def get_repo(db_path: str) -> SqliteRepository:
    repo = SqliteRepository(db_path)
    repo.init_schema()
    return repo


def _is_strategy_config(path: Path) -> bool:
    """只把带 strategy_id 与 tracks 的 YAML 当作可选方案，排除关键词表等辅助配置。"""
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return False
    return isinstance(payload, dict) and "strategy_id" in payload and "tracks" in payload


def config_options() -> list[str]:
    files = sorted(
        path.relative_to(ROOT).as_posix()
        for path in CONFIG_DIR.glob("*.yaml")
        if _is_strategy_config(path)
    )
    versions = sorted(
        path.relative_to(ROOT).as_posix() for path in VERSION_DIR.glob("*.yaml")
    )
    return files + versions


def config_label(path: str) -> str:
    note = _CONFIG_NOTES.get(path)
    return f"{path}（{note}）" if note else path


def default_config_path(options: Sequence[str] | None = None) -> str:
    options = list(options) if options is not None else config_options()
    if not options:
        return DEFAULT_CONFIG
    return DEFAULT_CONFIG if DEFAULT_CONFIG in options else options[0]


def snapshot_label() -> str:
    snapshot_id = latest_snapshot_id(ROOT / "data" / "snapshots")
    return snapshot_id or "无"


def load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def load_csv(path: Path) -> pd.DataFrame | None:
    if not path.is_file():
        return None
    try:
        return pd.read_csv(path, encoding="utf-8-sig")
    except pd.errors.EmptyDataError:
        return None


def parse_summary(record: dict[str, Any] | None) -> dict[str, Any]:
    if not record:
        return {}
    value = record.get("summary_json")
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def format_pct(value: Any) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):.2%}"


def format_num(value: Any) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):.2f}"


def format_value(value: Any, digits: int = 2) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):.{digits}f}"


def runs_frame(
    repo: SqliteRepository,
    *,
    run_type: str | None = None,
    status: str | None = None,
    limit: int = 200,
    include_archived: bool = False,
) -> pd.DataFrame:
    frame = repo.load_research_runs(
        limit=limit,
        run_type=run_type,
        status=status,
        include_archived=include_archived,
    )
    if frame.empty:
        return pd.DataFrame(
            columns=["run_id", "类型", "状态", "方案", "版本", "开始", "结束", "累计收益", "信息比率", "创建时间"]
        )
    rows = []
    for record in frame.to_dict("records"):
        summary = parse_summary(record)
        rows.append(
            {
                "run_id": record["run_id"],
                "类型": record["run_type"],
                "状态": record["status"],
                "方案": record.get("strategy_id") or "",
                "版本": record.get("strategy_version") or "",
                "开始": record.get("start_date") or "",
                "结束": record.get("end_date") or "",
                "累计收益": format_pct(summary.get("total_return")),
                "信息比率": format_num(summary.get("information_ratio")),
                "创建时间": record.get("created_at") or "",
            }
        )
    return pd.DataFrame(rows)


def show_outcome(outcome: RunOutcome) -> bool:
    if outcome.status == "completed":
        return True
    st.error(f"运行失败：{outcome.error}")
    render_log(outcome.out_dir)
    return False


def render_log(run_dir: Path) -> None:
    path = Path(run_dir) / "run.log"
    if not path.is_file():
        return
    with st.expander("运行日志", expanded=True):
        st.code(path.read_text(encoding="utf-8"), language="text")


def download_buttons(run_dir: str | Path, record: dict[str, Any]) -> None:
    run_dir = Path(run_dir)
    run_id = record.get("run_id", run_dir.name)
    columns = st.columns(5)
    try:
        columns[0].download_button(
            "下载 Excel",
            data=export_run_excel_bytes(run_dir, record),
            file_name=f"{run_id}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
        )
    except Exception as exc:  # noqa: BLE001 - 导出失败不能拖垮页面
        columns[0].caption(f"Excel 导出失败：{exc}")

    report = read_report(run_dir)
    if report:
        columns[1].download_button(
            "下载 Markdown",
            data=report.encode("utf-8"),
            file_name=f"{run_id}.md",
            mime="text/markdown",
            use_container_width=True,
        )

    for index, (name, label) in enumerate(
        (("candidates.csv", "候选池 CSV"), ("nav.csv", "净值 CSV"), ("trades.csv", "交易 CSV")),
        start=2,
    ):
        path = run_dir / name
        if path.is_file() and index < len(columns):
            columns[index].download_button(
                label,
                data=path.read_bytes(),
                file_name=f"{run_id}_{name}",
                mime="text/csv",
                use_container_width=True,
            )

def benchmark_label_text(label: str | None) -> str:
    value = (label or "基准").strip()
    if "sh.000300" in value:
        return "沪深300（sh.000300）"
    return value


def nav_figure(run_dir: Path, benchmark_label: str = "基准") -> go.Figure | None:
    nav = load_csv(run_dir / "nav.csv")
    if nav is None or nav.empty:
        return None
    nav["date"] = pd.to_datetime(nav["date"])
    nav["value"] = nav["nav"] / nav["nav"].iloc[0]

    figure = go.Figure()
    figure.add_trace(
        go.Scatter(
            x=nav["date"], y=nav["value"], name="策略", mode="lines", line={"width": 2}
        )
    )
    benchmark = load_csv(run_dir / "benchmark.csv")
    if benchmark is not None and not benchmark.empty:
        benchmark["date"] = pd.to_datetime(benchmark["date"])
        benchmark["value"] = benchmark["nav"] / benchmark["nav"].iloc[0]
        figure.add_trace(
            go.Scatter(
                x=benchmark["date"],
                y=benchmark["value"],
                name=benchmark_label_text(benchmark_label),
                mode="lines",
                line={"width": 1.5, "dash": "dot"},
            )
        )
    figure.update_layout(height=380, hovermode="x unified", yaxis_title="净值（起点=1）")
    return style_figure(figure)


def drawdown_figure(run_dir: Path) -> go.Figure | None:
    nav = load_csv(run_dir / "nav.csv")
    if nav is None or nav.empty:
        return None
    nav["date"] = pd.to_datetime(nav["date"])
    drawdown = nav["nav"] / nav["nav"].cummax() - 1.0
    figure = go.Figure(
        go.Scatter(
            x=nav["date"],
            y=drawdown,
            fill="tozeroy",
            mode="lines",
            name="回撤",
            line={"width": 1},
        )
    )
    figure.update_layout(height=220, yaxis_tickformat=".0%", showlegend=False)
    return style_figure(figure)


def metric_row(summary: dict[str, Any]) -> None:
    items = []
    for key, label in METRIC_KEYS:
        value = summary.get(key)
        if key in {"total_return", "annualized_return", "max_drawdown", "excess_annualized"}:
            text = format_pct(value)
            tone = ""
            if value is not None and not pd.isna(value):
                tone = "pos" if float(value) >= 0 else "neg"
        else:
            text = format_num(value)
            tone = ""
        items.append({"label": label, "value": text, "tone": tone})
    metric_strip(items)


def record_by_id(repo: SqliteRepository, run_id: str) -> dict[str, Any] | None:
    return repo.load_research_run(run_id)
