"""个股—基金混合组合（M5-5D）。

两段资产：A 股股票袖套 + 海外映射基金袖套 + 现金。
- 海外基金：A 股场内跨境 ETF/QDII，用全球吸引力 × 置信度 + 可交易质量做评分，
  只展示海外穿透暴露，不并入 A 股赛道约束。
这里只生成目标权重；方案回测由 hybrid_backtest_service 按固定目标再平衡。
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

import pandas as pd

from .. import __version__
from ..data.repositories.sqlite_repo import SqliteRepository
from ..domain.portfolio.boards import (
    BOARD_LABELS,
    SLEEVE_BOARD,
    apply_board_substitutes,
)
from ..domain.portfolio.constraints import PortfolioResult, build_target_portfolio
from ..domain.selection.membership import TrackMembership
from ..domain.strategy import (
    TOL,
    ConfigError,
    StrategyConfig,
    TrackTier,
    parse_strategy_config,
)
from .fund_etf_service import build_etf_quality, resolve_benchmark
from .fund_nav_service import is_exchange_fund
from .research_service import SelectionResult, run_selection
from .run_service import RunOutcome, latest_snapshot_id

CONFIDENCE_SCORES: dict[str, float] = {"高": 1.0, "中": 0.6, "低": 0.3}
OVERSEAS_MARKET_KEYWORDS: tuple[str, ...] = (
    "QDII",
    "海外",
    "全球",
    "美国",
    "美股",
    "港股",
    "恒生",
    "纳斯达克",
    "纳指",
    "标普",
    "中概",
    "日经",
    "德国",
    "法国",
    "亚太",
)
OVERSEAS_TECH_KEYWORDS: tuple[str, ...] = (
    "科技",
    "互联网",
    "半导体",
    "芯片",
    "人工智能",
    "云计算",
    "机器人",
    "信息技术",
    "软件",
    "通信",
    "电子",
    "算力",
    "纳指",
    "纳斯达克",
    "恒生科技",
    "中概",
)
BROAD_OVERSEAS_EXCLUDES: tuple[str, ...] = (
    "标普500",
    "日经225",
    "德国DAX",
    "法国CAC",
    "亚太",
)
US_MARKET_KEYWORDS: tuple[str, ...] = ("纳斯达克", "纳指", "标普", "美国", "美股")
CHINA_HK_KEYWORDS: tuple[str, ...] = ("港股", "恒生", "中概", "香港", "H股")

# 来源运行没有记录账户本金时的回退值（元）。
DEFAULT_NOTIONAL = 100_000.0

CAVEATS = [
    "海外基金袖套只配置美股科技映射基金（当前为纳指、标普信息科技、纳指生物科技），帮助无法直接买海外股票的用户获得美股暴露。",
    "海外基金评分优先使用 5A-1 全球评分：底层吸引力 × 映射置信度 + 可交易质量分；没有全球评分时回退指数动量代理。",
    "同一基准优先保留折溢价更低的一只基金，其次比较评分；单只上限 40%。",
    "跨境 ETF 存在溢价、额度限制和暂停申购风险；折溢价超过 max(20%, 2×p90) 的剔除，"
    "5% 至阈值之间按比例降权，未配置部分落现金。",
    "组合只含 A 股股票袖套与海外基金袖套，不再配置 A 股赛道基金。",
    "基金持仓来自最新一期披露，存在披露滞后；穿透暴露按披露权重估算，不是实时持仓。",
    "QDII 与场外基金暂未接入分资产成交模型；当前输出为目标权重与固定目标方案回测，不构成交易指令，回测未建模申购赎回费与汇率冲击。",
]

SLEEVE_OVERSEAS = "海外基金"
# 评分分配下方差极大时，单个袖套至少保留可投资资产的 25%，避免把一侧清零。
SLEEVE_MIN_SHARE = 0.25


@dataclass
class HybridPortfolioResult:
    as_of: date
    strategy_name: str
    stock_sleeve_target: float
    overseas_fund_sleeve_target: float
    cash_target: float
    stock_weights: dict[str, float] = field(default_factory=dict)
    a_fund_weights: dict[str, float] = field(default_factory=dict)
    overseas_fund_weights: dict[str, float] = field(default_factory=dict)
    cash_weight: float = 1.0
    fund_rows: list[dict[str, Any]] = field(default_factory=list)
    overseas_lookthrough: list[dict[str, Any]] = field(default_factory=list)
    track_exposure: dict[str, dict[str, float]] = field(default_factory=dict)
    overseas_exposure: float = 0.0
    uncovered_fund_weight: float = 0.0
    skipped: list[dict[str, str]] = field(default_factory=list)
    warnings: tuple[str, ...] = ()
    global_run_id: str | None = None
    sleeve_suggestion: dict[str, Any] | None = None
    sleeve_override: dict[str, float] | None = None
    source_execution_run_id: str | None = None
    source_selection_run_id: str | None = None
    notional: float = DEFAULT_NOTIONAL
    notional_source: str | None = None
    caveats: list[str] = field(default_factory=lambda: list(CAVEATS))

    @property
    def stock_weight(self) -> float:
        return sum(self.stock_weights.values())

    @property
    def a_fund_weight(self) -> float:
        return sum(self.a_fund_weights.values())

    @property
    def overseas_fund_weight(self) -> float:
        return sum(self.overseas_fund_weights.values())

    @property
    def fund_weight(self) -> float:
        return self.a_fund_weight + self.overseas_fund_weight

    @property
    def fund_weights(self) -> dict[str, float]:
        return {**self.a_fund_weights, **self.overseas_fund_weights}

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "strategy_name": self.strategy_name,
            "sleeves": {
                "stock_target": self.stock_sleeve_target,
                "overseas_fund_target": self.overseas_fund_sleeve_target,
                "cash_target": self.cash_target,
                "stock_actual": self.stock_weight,
                "a_fund_actual": self.a_fund_weight,
                "overseas_fund_actual": self.overseas_fund_weight,
                "cash_actual": self.cash_weight,
            },
            "stock_weights": self.stock_weights,
            "a_fund_weights": self.a_fund_weights,
            "overseas_fund_weights": self.overseas_fund_weights,
            "fund_weights": self.fund_weights,
            "cash_weight": self.cash_weight,
            "funds": self.fund_rows,
            "overseas_lookthrough": self.overseas_lookthrough,
            "track_exposure": self.track_exposure,
            "overseas_exposure": self.overseas_exposure,
            "uncovered_fund_weight": self.uncovered_fund_weight,
            "skipped": self.skipped,
            "warnings": list(self.warnings),
            "global_run_id": self.global_run_id,
            "sleeve_suggestion": self.sleeve_suggestion,
            "sleeve_override": self.sleeve_override,
            "source_execution_run_id": self.source_execution_run_id,
            "source_selection_run_id": self.source_selection_run_id,
            "notional": self.notional,
            "notional_source": self.notional_source,
            "caveats": self.caveats,
        }


@dataclass(frozen=True)
class ExecutionPortfolioSource:
    """A 股执行版作为股票袖套来源；`weights` 已剔除执行版现金并归一化。"""

    run_id: str
    notional: float
    source_run_id: str
    as_of: str
    cash: float
    weights: dict[str, float]


def load_execution_sources(
    repository: SqliteRepository, *, limit: int = 10
) -> list[ExecutionPortfolioSource]:
    """列出最近若干条执行版，供混合组合选作股票袖套来源。"""
    runs = repository.load_research_runs(
        limit=limit, run_type="execution_portfolio", status="completed"
    )
    if runs.empty:
        return []
    sources: list[ExecutionPortfolioSource] = []
    for record in runs.to_dict("records"):
        source = _execution_source(repository, str(record["run_id"]))
        if source is not None:
            sources.append(source)
    return sources


def load_execution_source(
    repository: SqliteRepository, run_id: str
) -> ExecutionPortfolioSource:
    """读取一条执行版；缺失或不可用时抛 ValueError。"""
    source = _execution_source(repository, run_id)
    if source is None:
        raise ValueError(
            f"执行版 {run_id} 不存在、未完成或缺少执行版权重；请先在选股页生成执行版"
        )
    return source


def _execution_source(
    repository: SqliteRepository, run_id: str
) -> ExecutionPortfolioSource | None:
    record = repository.load_research_run(run_id)
    if record is None or record.get("run_type") != "execution_portfolio":
        return None
    payload = _read_json(Path(str(record["output_dir"])) / "execution_portfolio.json")
    if payload is None:
        return None
    weights = {
        str(code): float(weight or 0.0)
        for code, weight in (payload.get("weights") or {}).items()
    }
    weights = {code: weight for code, weight in weights.items() if weight > TOL}
    total = sum(weights.values())
    if total <= TOL:
        return None
    # 执行版自带的现金（买不到 1 手）与混合组合的现金袖套是两回事，
    # 这里先剔除现金再归一化，避免现金被重复计算。
    return ExecutionPortfolioSource(
        run_id=run_id,
        notional=float(payload.get("notional") or 0.0),
        source_run_id=str(payload.get("source_run_id") or ""),
        as_of=str(payload.get("as_of") or ""),
        cash=float(payload.get("cash") or 0.0),
        weights={code: weight / total for code, weight in weights.items()},
    )


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


@dataclass(frozen=True)
class SelectionPortfolioSource:
    """选股运行作为股票袖套来源；`weights` 已按合计归一化。"""

    run_id: str
    as_of: str
    weights: dict[str, float]
    tracks: dict[str, str] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)
    tiers: dict[str, str] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return f"{self.run_id} · {self.as_of}" if self.as_of else self.run_id


def load_selection_sources(
    repository: SqliteRepository, *, limit: int = 10
) -> list[SelectionPortfolioSource]:
    """列出最近若干条选股运行，供混合组合选作股票袖套来源。"""
    runs = repository.load_research_runs(
        limit=limit, run_type="selection", status="completed"
    )
    if runs.empty:
        return []
    sources: list[SelectionPortfolioSource] = []
    for record in runs.to_dict("records"):
        source = _selection_source(repository, str(record["run_id"]))
        if source is not None:
            sources.append(source)
    return sources


def load_selection_source(
    repository: SqliteRepository, run_id: str
) -> SelectionPortfolioSource:
    """读取一条选股运行；缺失或不可用时抛 ValueError。"""
    source = _selection_source(repository, run_id)
    if source is None:
        raise ValueError(
            f"选股运行 {run_id} 不存在、未完成或缺少 candidates.csv；"
            "请先在选股页运行一次选股"
        )
    return source


def _selection_source(
    repository: SqliteRepository, run_id: str
) -> SelectionPortfolioSource | None:
    record = repository.load_research_run(run_id)
    if record is None or record.get("run_type") != "selection":
        return None
    path = Path(str(record["output_dir"])) / "candidates.csv"
    if not path.is_file():
        return None
    weights: dict[str, float] = {}
    tracks: dict[str, str] = {}
    names: dict[str, str] = {}
    tiers: dict[str, str] = {}
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                instrument_id = str(row.get("instrument_id") or "").strip()
                if not instrument_id:
                    continue
                try:
                    weight = float(row.get("weight") or 0.0)
                except ValueError:
                    continue
                if weight <= TOL:
                    continue
                weights[instrument_id] = weight
                tracks[instrument_id] = str(row.get("track_id") or "").strip()
                names[instrument_id] = str(row.get("name") or "").strip()
                tiers[instrument_id] = str(row.get("tier") or "").strip()
    except OSError:
        return None
    total = sum(weights.values())
    if total <= TOL:
        return None
    # 选股运行的个股权重合计约 1；这里仍然归一化，避免归档精度或残缺文件带来偏差。
    return SelectionPortfolioSource(
        run_id=run_id,
        as_of=str(record.get("end_date") or record.get("start_date") or ""),
        weights={code: weight / total for code, weight in weights.items()},
        tracks=tracks,
        names=names,
        tiers=tiers,
    )


def _selection_from_source(
    source: SelectionPortfolioSource, as_of: date
) -> SelectionResult:
    """把选股运行还原成 assemble_hybrid 需要的持仓结构（不重跑选股）。"""
    memberships: dict[str, TrackMembership] = {}
    for code, track_id in source.tracks.items():
        if not track_id:
            continue
        tier = source.tiers.get(code) or TrackTier.SUB_CORE.value
        memberships[code] = TrackMembership(
            instrument_id=code,
            track_id=track_id,
            tier=tier,
            business_exposure=0.0,
            confidence=0.0,
        )
    return SelectionResult(
        as_of=as_of,
        report_periods={},
        scores=dict(source.weights),
        dimension_scores={},
        coverage={},
        memberships=memberships,
        exclusions={},
    )


def load_run_strategy(repository: SqliteRepository, run_id: str) -> StrategyConfig:
    """从归档运行还原策略配置：优先 output_dir/config.json，其次记录的 config_json。"""
    record = repository.load_research_run(run_id)
    if record is None:
        raise ValueError(f"运行不存在：{run_id}")
    payload = _read_json(Path(str(record["output_dir"])) / "config.json")
    if payload is None:
        payload = _read_config_json(record.get("config_json"))
    if payload is None:
        raise ConfigError(f"运行 {run_id} 缺少可用的方案配置（config.json）")
    return _strategy_from_payload(payload, run_id)


def load_selection_strategy(
    repository: SqliteRepository, run_id: str
) -> StrategyConfig:
    record = repository.load_research_run(run_id)
    if record is None or record.get("run_type") != "selection":
        raise ValueError(f"选股运行不存在：{run_id}")
    return load_run_strategy(repository, run_id)


def load_execution_strategy(
    repository: SqliteRepository, run_id: str
) -> StrategyConfig:
    """执行版优先自带策略配置，否则回溯其来源运行的配置。"""
    record = repository.load_research_run(run_id)
    if record is None or record.get("run_type") != "execution_portfolio":
        raise ValueError(f"执行版不存在：{run_id}")
    own = _read_config_json(record.get("config_json")) or {}
    if _looks_like_strategy(own):
        return _strategy_from_payload(own, run_id)
    source_run_id = str(own.get("source_run_id") or "")
    if not source_run_id:
        payload = (
            _read_json(Path(str(record["output_dir"])) / "execution_portfolio.json") or {}
        )
        source_run_id = str(payload.get("source_run_id") or "")
    if not source_run_id:
        raise ConfigError("执行版缺少来源配置，请改用选股来源")
    try:
        return load_run_strategy(repository, source_run_id)
    except (ConfigError, ValueError) as exc:
        raise ConfigError("执行版缺少来源配置，请改用选股来源") from exc


def load_source_strategy(
    repository: SqliteRepository, kind: str, run_id: str
) -> StrategyConfig:
    """按股票袖套来源类型还原策略配置。"""
    if kind == "selection":
        return load_selection_strategy(repository, run_id)
    if kind == "execution":
        return load_execution_strategy(repository, run_id)
    raise ValueError(f"未知的股票袖套来源：{kind}")


def _read_config_json(value: Any) -> dict[str, Any] | None:
    if not value:
        return None
    try:
        payload = json.loads(str(value))
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _looks_like_strategy(payload: Mapping[str, Any]) -> bool:
    return {"strategy_id", "tracks", "hybrid"} <= set(payload)


def _strategy_from_payload(
    payload: Mapping[str, Any], run_id: str
) -> StrategyConfig:
    # 归档里可能混有运行级字段，只保留配置模型认识的键，避免 extra=forbid 误报。
    allowed = set(StrategyConfig.model_fields)
    filtered = {key: value for key, value in payload.items() if key in allowed}
    if not filtered:
        raise ConfigError(f"运行 {run_id} 的方案配置为空或字段不识别")
    try:
        return parse_strategy_config(filtered)
    except ConfigError as exc:
        raise ConfigError(f"运行 {run_id} 的方案配置无法解析：{exc}") from exc


def _summary_notional(record: Mapping[str, Any] | None) -> float | None:
    if not record:
        return None
    payload = _read_config_json(record.get("summary_json"))
    if not payload:
        return None
    value = payload.get("notional")
    try:
        notional = float(value)
    except (TypeError, ValueError):
        return None
    return notional if notional > 0 else None


def resolve_source_notional(
    repository: SqliteRepository,
    *,
    execution_run_id: str | None = None,
    selection_run_id: str | None = None,
) -> tuple[float, str | None]:
    """来源运行记录的账户本金；缺失时回退 DEFAULT_NOTIONAL。"""
    if execution_run_id:
        source = load_execution_source(repository, execution_run_id)
        if source.notional > 0:
            return float(source.notional), execution_run_id
        if source.source_run_id:
            value = _summary_notional(
                repository.load_research_run(source.source_run_id)
            )
            if value is not None:
                return value, source.source_run_id
        return DEFAULT_NOTIONAL, None
    if selection_run_id:
        value = _summary_notional(repository.load_research_run(selection_run_id))
        if value is not None:
            return value, selection_run_id
        return DEFAULT_NOTIONAL, None
    return DEFAULT_NOTIONAL, None


def load_hybrid_notional(
    repository: SqliteRepository, run_id: str
) -> tuple[float, str | None]:
    """读取混合组合方案记录的本金与来源运行；缺失时回退 DEFAULT_NOTIONAL。"""
    record = repository.load_research_run(run_id)
    if record is None:
        raise ValueError(f"混合组合不存在：{run_id}")
    payload = _read_json(Path(str(record["output_dir"])) / "hybrid_portfolio.json") or {}
    try:
        notional = float(payload.get("notional") or 0.0)
    except (TypeError, ValueError):
        notional = 0.0
    if notional > 0:
        source = payload.get("notional_source")
        return notional, str(source) if source else None
    return DEFAULT_NOTIONAL, None


def build_hybrid_portfolio(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    *,
    as_of: date | None = None,
    etf_days: int = 60,
    sleeve_override: Mapping[str, float] | None = None,
    execution_run_id: str | None = None,
    selection_run_id: str | None = None,
) -> HybridPortfolioResult:
    as_of = as_of or date.today()
    if execution_run_id and selection_run_id:
        raise ValueError(
            "股票袖套来源只能选一个：要么用选股运行，要么用 A 股执行版"
        )
    if selection_run_id:
        # 股票袖套直接用已归档的选股结果，这里不再重跑选股。
        selection_source = load_selection_source(repository, selection_run_id)
        selection = _selection_from_source(selection_source, as_of)
        stock_result = PortfolioResult(
            weights={},
            cash_weight=1.0,
            track_weights={},
            track_holdings={},
            warnings=(),
        )
        stock_override = selection_source.weights
        stock_tracks = None
        source_execution_run_id = None
    else:
        selection_source = None
        source_execution_run_id = execution_run_id
        execution_source = (
            load_execution_source(repository, execution_run_id)
            if execution_run_id
            else None
        )
        selection = run_selection(repository, strategy, as_of)
        stock_result = build_target_portfolio(
            strategy, selection.scores, selection.memberships
        )
        stock_override = None if execution_source is None else execution_source.weights
        stock_tracks = (
            {
                item.instrument_id: item.track_id
                for item in repository.load_track_memberships()
            }
            if execution_source is not None
            else None
        )
    holdings = repository.load_fund_holdings(as_of=as_of)
    etf_rows = {
        str(row["fund_code"]): row
        for row in build_etf_quality(repository, days=etf_days, as_of=as_of)
    }
    funds = repository.load_funds()
    fund_meta = {
        str(row["fund_code"]): {
            "name": str(row["name"]),
            "fund_type": str(row.get("fund_type") or ""),
        }
        for row in funds.to_dict("records")
    }
    names = {
        item.instrument_id: item.name
        for item in repository.load_instrument_models()
    }
    momentum = _benchmark_momentum(repository, fund_meta, as_of)
    global_scores, global_run_id = _load_global_scores(repository)
    notional, notional_source = resolve_source_notional(
        repository,
        execution_run_id=execution_run_id,
        selection_run_id=selection_run_id,
    )
    result = assemble_hybrid(
        strategy,
        as_of=as_of,
        selection=selection,
        stock_result=stock_result,
        holdings=holdings,
        etf_rows=etf_rows,
        fund_meta=fund_meta,
        stock_names=names,
        benchmark_momentum=momentum,
        global_scores=global_scores,
        global_run_id=global_run_id,
        sleeve_override=sleeve_override,
        stock_weight_override=stock_override,
        stock_tracks=stock_tracks,
        source_execution_run_id=source_execution_run_id,
        source_selection_run_id=(
            None if selection_source is None else selection_source.run_id
        ),
        notional=notional,
        notional_source=notional_source,
    )
    result.sleeve_suggestion = _risk_budget_suggestion(
        repository,
        stock_weights=result.stock_weights,
        overseas_weights=result.overseas_fund_weights,
        cash=result.cash_target,
        as_of=as_of,
    )
    return result


def suggest_sleeve_weights(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    *,
    as_of: date | None = None,
    execution_run_id: str | None = None,
    selection_run_id: str | None = None,
) -> dict[str, Any] | None:
    """按风险预算给出股票袖套与海外基金袖套的建议权重（不写运行）。"""
    result = build_hybrid_portfolio(
        repository,
        strategy,
        as_of=as_of,
        execution_run_id=execution_run_id,
        selection_run_id=selection_run_id,
    )
    return result.sleeve_suggestion


def assemble_hybrid(
    strategy: StrategyConfig,
    *,
    as_of: date,
    selection: SelectionResult,
    stock_result: PortfolioResult,
    holdings: pd.DataFrame,
    etf_rows: Mapping[str, dict[str, Any]],
    fund_meta: Mapping[str, dict[str, str]],
    stock_names: Mapping[str, str] | None = None,
    benchmark_momentum: Mapping[str, float] | None = None,
    global_scores: Mapping[str, float] | None = None,
    global_run_id: str | None = None,
    sleeve_override: Mapping[str, float] | None = None,
    stock_weight_override: Mapping[str, float] | None = None,
    stock_tracks: Mapping[str, str] | None = None,
    source_execution_run_id: str | None = None,
    source_selection_run_id: str | None = None,
    notional: float = DEFAULT_NOTIONAL,
    notional_source: str | None = None,
) -> HybridPortfolioResult:
    """把股票袖套、海外基金袖套与现金组装成目标组合（纯函数）。

    `stock_weight_override` 给定时用它替换股票袖套的构成（例如选股运行或
    A 股执行版归一化后的权重），仍然按配置的股票袖套比例缩放，其余袖套不变。
    """
    hybrid = strategy.hybrid
    override: dict[str, float] | None = None
    if sleeve_override:
        override = {key: float(value) for key, value in sleeve_override.items()}
        hybrid = hybrid.model_copy(update=override)
        total = hybrid.stock_sleeve + hybrid.overseas_fund_sleeve + hybrid.cash
        if abs(total - 1.0) > TOL:
            raise ValueError(
                "袖套覆盖权重合计必须为 1，当前为 "
                f"{total:.6f}；请检查股票、海外基金与现金"
            )
    result = HybridPortfolioResult(
        as_of=as_of,
        strategy_name=strategy.name,
        stock_sleeve_target=hybrid.stock_sleeve,
        overseas_fund_sleeve_target=hybrid.overseas_fund_sleeve,
        cash_target=hybrid.cash,
        sleeve_override=override,
        source_execution_run_id=source_execution_run_id,
        source_selection_run_id=source_selection_run_id,
        notional=float(notional),
        notional_source=notional_source,
    )
    warnings: list[str] = list(stock_result.warnings)
    if notional_source is None:
        warnings.append("来源运行未记录账户本金，按 10 万计")
    if stock_weight_override is not None and source_selection_run_id:
        warnings.append(
            f"股票袖套来自选股运行 {source_selection_run_id}："
            f"已按组合权重归一化，再按 {hybrid.stock_sleeve:.0%} 缩放"
        )
    if stock_weight_override is not None and source_execution_run_id:
        warnings.append(
            f"股票袖套来自执行版 {source_execution_run_id}："
            f"已剔除执行版现金并归一化，再按 {hybrid.stock_sleeve:.0%} 缩放"
        )
    if hybrid.overseas_fund_sleeve > TOL and not global_scores:
        warnings.append(
            "没有可用的全球评分（global_mapping），海外基金使用指数动量代理"
        )

    # 1) 股票袖套：按目标权重缩放，并把单票直接暴露压到混合上限以内。
    stock_weights = {
        instrument_id: weight * hybrid.stock_sleeve
        for instrument_id, weight in (
            stock_result.weights
            if stock_weight_override is None
            else stock_weight_override
        ).items()
        if weight > TOL
    }
    stock_weights, direct_cash = _cap_weights(
        stock_weights, hybrid.lookthrough_stock_max
    )
    if direct_cash > TOL:
        warnings.append(f"股票袖套直接单票触顶，{direct_cash:.2%} 转现金")

    # 1B) 板块/赛道替代：把买不了的个股权重换成对应基金。
    track_lookup: dict[str, str] = {
        code: item.track_id for code, item in selection.memberships.items()
    }
    for code, track_id in (stock_tracks or {}).items():
        if track_id:
            track_lookup.setdefault(code, track_id)
    stock_weights, board_rows, board_notes = apply_board_substitutes(
        stock_weights,
        hybrid.board_substitutes,
        track_lookup,
    )
    warnings.extend(board_notes)

    latest = _latest_holdings(holdings)
    holding_names: dict[str, str] = {}
    if holdings is not None and not holdings.empty:
        for row in holdings.to_dict("records"):
            stock_name = str(row.get("stock_name") or "").strip()
            if stock_name:
                holding_names.setdefault(str(row["instrument_id"]), stock_name)
    name_map = {**holding_names, **(stock_names or {})}
    skipped: list[dict[str, str]] = []

    # 2) 海外映射基金袖套。
    overseas_weights: dict[str, float] = {}
    overseas_rows: list[dict[str, Any]] = []
    if hybrid.overseas_fund_sleeve > TOL:
        candidates, skipped_o = _overseas_candidates(
            strategy,
            selection,
            holdings,
            etf_rows,
            fund_meta,
            benchmark_momentum or {},
            warnings,
            global_scores or {},
        )
        candidates = _dedupe_share_classes(candidates, skipped_o)
        candidates.sort(key=lambda item: (-item["score"], item["fund_code"]))
        selected = candidates[: hybrid.max_overseas_funds]
        for item in candidates[hybrid.max_overseas_funds :]:
            skipped_o.append(
                {
                    "fund_code": item["fund_code"],
                    "name": item["name"],
                    "reason": f"评分排名超出前 {hybrid.max_overseas_funds} 只",
                }
            )
        overseas_weights, leftover = _allocate_fund_weights(
            {item["fund_code"]: item["score"] for item in selected},
            hybrid.overseas_fund_sleeve,
            hybrid.overseas_fund_max_weight,
        )
        if leftover > TOL:
            warnings.append(f"海外基金全部触顶，{leftover:.2%} 转现金")
        if not overseas_weights and hybrid.overseas_fund_sleeve > TOL:
            warnings.append("没有可用的海外映射基金，该袖套转为现金")
        overseas_rows = [
            {**item, "sleeve": SLEEVE_OVERSEAS, "weight": overseas_weights.get(item["fund_code"], 0.0)}
            for item in selected
        ]
        skipped.extend(skipped_o)

    # 3) A 股赛道直接暴露。
    direct_track: dict[str, float] = defaultdict(float)
    for instrument_id, weight in stock_weights.items():
        track_id = track_lookup.get(instrument_id)
        if track_id:
            direct_track[track_id] += weight

    # 4) 海外暴露：只统计海外基金穿透，不并入 A 股赛道。
    overseas_stock: dict[str, float] = defaultdict(float)
    overseas_contributors: dict[str, list[str]] = defaultdict(list)
    overseas_exposure = 0.0
    for code, weight in overseas_weights.items():
        rows = latest.get(code, [])
        for stock, holding_weight, is_global in rows:
            if not is_global and stock in selection.memberships:
                continue
            amount = weight * holding_weight
            overseas_stock[stock] += amount
            overseas_contributors[stock].append(code)
            overseas_exposure += amount
    overseas_lookthrough = [
        {
            "instrument_id": stock,
            "name": _stock_name(stock, name_map),
            "weight": weight,
            "funds": sorted(set(overseas_contributors[stock])),
        }
        for stock, weight in sorted(overseas_stock.items(), key=lambda pair: -pair[1])
    ]
    overseas_uncovered = max(0.0, sum(overseas_weights.values()) - overseas_exposure)

    track_exposure: dict[str, dict[str, float]] = {}
    for track in strategy.tracks.items:
        direct = direct_track.get(track.track_id, 0.0)
        track_exposure[track.track_id] = {
            "name": track.name,
            "direct": direct,
            "total": direct,
        }

    fund_rows = board_rows + list(overseas_rows)
    fund_rows.sort(
        key=lambda row: (-row["weight"], -(row.get("score") or 0.0), row["fund_code"])
    )

    result.stock_weights = dict(sorted(stock_weights.items(), key=lambda pair: -pair[1]))
    result.a_fund_weights = {row["fund_code"]: row["weight"] for row in board_rows}
    result.overseas_fund_weights = dict(
        sorted(overseas_weights.items(), key=lambda pair: -pair[1])
    )
    result.cash_weight = max(
        0.0,
        1.0
        - sum(stock_weights.values())
        - sum(result.a_fund_weights.values())
        - sum(overseas_weights.values()),
    )
    result.fund_rows = fund_rows
    result.overseas_lookthrough = overseas_lookthrough
    result.track_exposure = track_exposure
    result.overseas_exposure = overseas_exposure
    result.uncovered_fund_weight = overseas_uncovered
    result.skipped = skipped
    result.warnings = tuple(warnings)
    result.global_run_id = global_run_id
    return result


def risk_budget_weights(
    stock_returns: pd.Series,
    overseas_returns: pd.Series,
    *,
    cash: float,
    min_share: float = SLEEVE_MIN_SHARE,
    min_obs: int = 60,
) -> dict[str, Any] | None:
    """按风险预算分配股票袖套与海外基金袖套（纯函数）。

    两袖套风险贡献相等，等价于权重与波动率成反比：
    股票占比 = 海外波动 / (股票波动 + 海外波动)。
    评分只决定「买什么」，不参与袖套权重，避免不同池子的分位被直接比较。
    """
    frame = pd.DataFrame(
        {"stock": stock_returns, "overseas": overseas_returns}
    ).dropna()
    if len(frame) < min_obs:
        return None
    vol_stock = float(frame["stock"].std(ddof=1)) * math.sqrt(252)
    vol_overseas = float(frame["overseas"].std(ddof=1)) * math.sqrt(252)
    investable = 1.0 - cash
    if vol_stock <= 1e-6 or vol_overseas <= 1e-6 or investable <= TOL:
        return None
    raw_share = vol_overseas / (vol_stock + vol_overseas)
    share = min(max(raw_share, min_share), 1.0 - min_share)
    stock_weight = investable * share
    notes = [
        "权重按风险预算：两袖套风险贡献相等，"
        "股票占比 = 海外波动 / (股票波动 + 海外波动)。",
        f"波动用过去约 1 年日收益估计（至少 {min_obs} 个共同交易日），"
        "不含汇率与跨境溢价冲击。",
        f"单个袖套占可投资资产不低于 {min_share:.0%}，避免一侧被清零。",
        "评分仍用于选股与选基，不参与袖套权重。",
        "历史波动不代表未来；高波动不等于风险全部，仍需人工复核。",
    ]
    return {
        "method": "风险预算：两袖套风险贡献相等（波动率倒数）",
        "stock_vol": vol_stock,
        "overseas_vol": vol_overseas,
        "correlation": float(frame["stock"].corr(frame["overseas"])),
        "observations": int(len(frame)),
        "raw_stock_share": raw_share,
        "stock_share": share,
        "min_share": min_share,
        "stock_weight": stock_weight,
        "overseas_weight": investable - stock_weight,
        "cash_weight": cash,
        "notes": notes,
    }


def _risk_budget_suggestion(
    repository: SqliteRepository,
    *,
    stock_weights: Mapping[str, float],
    overseas_weights: Mapping[str, float],
    cash: float,
    as_of: date,
    days: int = 400,
) -> dict[str, Any] | None:
    if not stock_weights or not overseas_weights:
        return None
    start = as_of - timedelta(days=days)
    stock_returns = _stock_portfolio_returns(
        repository, stock_weights, start, as_of
    )
    overseas_returns = _fund_portfolio_returns(
        repository, overseas_weights, start, as_of
    )
    if stock_returns is None or overseas_returns is None:
        return None
    return risk_budget_weights(stock_returns, overseas_returns, cash=cash)


def _stock_portfolio_returns(
    repository: SqliteRepository,
    weights: Mapping[str, float],
    start: date,
    end: date,
) -> pd.Series | None:
    codes = [code for code, weight in weights.items() if weight > TOL]
    if not codes:
        return None
    prices = repository.load_prices_for(codes, start, end)
    if prices.empty:
        return None
    close = prices.pivot_table(
        index="trade_date", columns="instrument_id", values="close"
    ).sort_index()
    returns = close.pct_change(fill_method=None)
    series_weights = pd.Series(
        {code: float(weights[code]) for code in codes if code in returns.columns},
        dtype=float,
    )
    if series_weights.empty:
        return None
    series_weights = series_weights / series_weights.sum()
    panel = returns[list(series_weights.index)]
    available = panel.notna().mul(series_weights, axis=1).sum(axis=1)
    weighted = panel.fillna(0.0).mul(series_weights, axis=1).sum(axis=1)
    result = (weighted / available).where(available > 0).dropna()
    return result if not result.empty else None


def _fund_portfolio_returns(
    repository: SqliteRepository,
    weights: Mapping[str, float],
    start: date,
    end: date,
) -> pd.Series | None:
    series: dict[str, pd.Series] = {}
    for code, weight in weights.items():
        if weight <= TOL:
            continue
        frame = repository.load_fund_prices(fund_code=code, start=start, end=end)
        if frame.empty:
            continue
        close = frame.set_index("trade_date")["close"].astype(float).sort_index()
        series[code] = close.pct_change(fill_method=None)
    if not series:
        return None
    panel = pd.DataFrame(series)
    series_weights = pd.Series(
        {code: float(weights[code]) for code in series}, dtype=float
    )
    available = panel.notna().mul(series_weights, axis=1).sum(axis=1)
    weighted = panel.fillna(0.0).mul(series_weights, axis=1).sum(axis=1)
    result = (weighted / available).where(available > 0).dropna()
    return result if not result.empty else None


def _overseas_candidates(
    strategy: StrategyConfig,
    selection: SelectionResult,
    holdings: pd.DataFrame,
    etf_rows: Mapping[str, dict[str, Any]],
    fund_meta: Mapping[str, dict[str, str]],
    momentum: Mapping[str, float],
    warnings: list[str] | None = None,
    global_scores: Mapping[str, float] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    global_scores = global_scores or {}
    candidates: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for code, meta in fund_meta.items():
        name = meta.get("name") or code
        fund_type = meta.get("fund_type") or ""
        if not _is_overseas_tech(
            name, fund_type, us_only=strategy.hybrid.overseas_us_only
        ):
            continue
        exchange = is_exchange_fund(code, name, fund_type)
        if strategy.hybrid.overseas_exchange_only and not exchange:
            skipped.append({"fund_code": code, "name": name, "reason": "需场内跨境 ETF"})
            continue
        benchmark = resolve_benchmark(name)
        fund_warnings: list[str] = []
        if benchmark is None:
            fund_warnings.append("缺少指数基准，使用净值动量与净值代理")
        raw_momentum = momentum.get(code)
        if raw_momentum is None:
            skipped.append({"fund_code": code, "name": name, "reason": "历史不足 60 日"})
            continue
        etf = etf_rows.get(code)
        if etf is not None:
            tradability = _tradability(etf)
            premium = etf.get("premium")
            tracking_error = etf.get("tracking_error")
            amount = etf.get("amount_avg_20d")
        else:
            tradability = 0.0
            premium = None
            tracking_error = None
            amount = None
            fund_warnings.append("缺少 ETF 行情，可交易质量按 0 处理")
        premium_p90 = None if etf is None else _to_float(etf.get("premium_p90"))
        threshold = premium_threshold(strategy.hybrid, premium_p90)
        factor = premium_factor(premium, strategy.hybrid, threshold)
        if premium is not None and factor <= 0.0:
            skipped.append(
                {
                    "fund_code": code,
                    "name": name,
                    "reason": (
                        f"折溢价 {float(premium):.2%} 超过阈值 {threshold:.2%}"
                    ),
                }
            )
            continue
        if premium is not None and factor < 1.0:
            fund_warnings.append(
                f"折溢价 {float(premium):.2%} 超过 {strategy.hybrid.premium_warn:.0%}，"
                f"权重系数压缩到 {factor:.0%}"
            )
        group = (
            holdings[holdings["fund_code"] == code]
            if holdings is not None and not holdings.empty
            else holdings
        )
        available_date = ""
        global_weight = 0.0
        covered_weight = 0.0
        weighted_score = 0.0
        if group is not None and not group.empty:
            period = group["report_period"].max()
            latest_group = group[group["report_period"] == period]
            available_date = str(latest_group["available_date"].max())[:10]
            for row in latest_group.to_dict("records"):
                stock = str(row["instrument_id"])
                if int(row.get("is_global") or 0) == 0 and stock in selection.memberships:
                    continue
                weight = float(row.get("weight") or 0.0)
                global_weight += weight
                score = global_scores.get(stock)
                if score is not None:
                    covered_weight += weight
                    weighted_score += weight * float(score)
        if global_weight <= TOL:
            fund_warnings.append("缺少海外持仓披露，无法展示海外穿透")
        coverage = covered_weight / global_weight if global_weight > TOL else 0.0
        global_attraction = (
            weighted_score / covered_weight if covered_weight > TOL else None
        )
        candidates.append(
            {
                "fund_code": code,
                "name": name,
                "fund_type": fund_type,
                "market": "场内" if exchange else "场外",
                "attraction": None,
                "coverage": coverage,
                "confidence": "低",
                "confidence_score": None,
                "tradability": tradability,
                "premium": premium,
                "premium_p90": premium_p90,
                "premium_threshold": threshold,
                "premium_factor": factor,
                "tracking_error": tracking_error,
                "amount_avg_20d": amount,
                "momentum_60d": raw_momentum,
                "momentum_score": None,
                "available_date": available_date,
                "track_breakdown": {},
                "benchmark_code": "" if benchmark is None else benchmark["code"],
                "warnings": fund_warnings,
                "_global_attraction": global_attraction,
            }
        )
    if not candidates:
        return [], skipped
    momenta = [float(item["momentum_60d"]) for item in candidates]
    ranks = pd.Series(momenta).rank(pct=True).to_list()
    for item, rank in zip(candidates, ranks, strict=True):
        item["momentum_score"] = float(rank)
        attraction = item.pop("_global_attraction", None)
        if attraction is not None:
            coverage = float(item["coverage"])
            confidence = "高" if coverage >= 0.6 else "中" if coverage >= 0.3 else "低"
            confidence_score = CONFIDENCE_SCORES[confidence]
            item["confidence"] = confidence
            item["confidence_score"] = confidence_score
            item["attraction"] = float(attraction)
            base_score = float(attraction) * confidence_score + float(
                item["tradability"]
            )
        else:
            item["attraction"] = float(rank)
            item["confidence"] = "低"
            item["confidence_score"] = 0.3
            base_score = float(rank) * 0.3 + float(item["tradability"])
            item["warnings"].append("缺少全球评分，底层吸引力用指数动量代理")
        item["score_base"] = base_score
        item["score"] = base_score * float(item["premium_factor"])
        if warnings is not None:
            warnings.extend(
                f"{item['fund_code']}：{message}" for message in item["warnings"]
            )
    candidates.sort(key=lambda item: (-item["score"], item["fund_code"]))
    candidates = _dedupe_benchmarks(candidates, skipped)
    return candidates, skipped


def _dedupe_benchmarks(
    candidates: list[dict[str, Any]], skipped: list[dict[str, str]]
) -> list[dict[str, Any]]:
    """同一基准优先保留折溢价更低的一只，溢价相同再按评分排序。"""
    kept: dict[str, dict[str, Any]] = {}
    for item in candidates:
        key = item.get("benchmark_code") or _share_class_key(item["name"])
        existing = kept.get(key)
        if existing is None:
            kept[key] = item
            continue
        keep, drop = _prefer_lower_premium(existing, item)
        kept[key] = keep
        skipped.append(
            {
                "fund_code": drop["fund_code"],
                "name": drop["name"],
                "reason": (
                    f"与 {keep['fund_code']} 同一基准 {key}，保留折溢价更低者"
                ),
            }
        )
    return list(kept.values())


def _prefer_lower_premium(
    left: dict[str, Any], right: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    def rank(item: dict[str, Any]) -> float:
        premium = item.get("premium")
        return float("inf") if premium is None else max(float(premium), 0.0)

    if rank(left) <= rank(right):
        return left, right
    return right, left


def premium_threshold(hybrid: Any, premium_p90: float | None) -> float:
    """剔除阈值：max(配置下限, p90 × 倍数)；p90 缺失时只用配置下限。"""
    floor = float(hybrid.premium_exclude)
    if premium_p90 is None:
        return floor
    return max(floor, max(float(premium_p90), 0.0) * float(hybrid.premium_p90_multiple))


def premium_factor(premium: float | None, hybrid: Any, threshold: float) -> float:
    """折溢价权重系数：折价与 5% 以内不惩罚，阈值以上剔除，中间线性压缩。"""
    if premium is None:
        return 1.0
    value = max(float(premium), 0.0)
    if value >= threshold - 1e-12:
        return 0.0
    if value <= float(hybrid.premium_warn):
        return 1.0
    span = max(threshold - float(hybrid.premium_warn), 1e-9)
    ratio = (value - float(hybrid.premium_warn)) / span
    return max(
        float(hybrid.premium_weight_floor),
        1.0 - (1.0 - float(hybrid.premium_weight_floor)) * ratio,
    )


def _to_float(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _is_overseas_tech(name: str, fund_type: str, *, us_only: bool = True) -> bool:
    text = f"{name} {fund_type}"
    if any(keyword in text for keyword in BROAD_OVERSEAS_EXCLUDES):
        return False
    if us_only:
        if any(keyword in text for keyword in CHINA_HK_KEYWORDS):
            return False
        if not any(keyword in text for keyword in US_MARKET_KEYWORDS):
            return False
        return True
    if "恒生" in text and "恒生科技" not in text:
        return False
    if not any(keyword in text for keyword in OVERSEAS_MARKET_KEYWORDS):
        return False
    return any(keyword in text for keyword in OVERSEAS_TECH_KEYWORDS)


def _load_global_scores(
    repository: SqliteRepository,
) -> tuple[dict[str, float], str | None]:
    """读取最近一次 5A-1 全球映射的个股评分；缺失时返回空表。"""
    runs = repository.load_research_runs(
        limit=1, run_type="global_mapping", status="completed"
    )
    if runs.empty:
        return {}, None
    record = repository.load_research_run(runs.iloc[0]["run_id"])
    if record is None:
        return {}, None
    path = Path(record["output_dir"]) / "global_mapping.json"
    if not path.is_file():
        return {}, None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, None
    scores: dict[str, float] = {}
    for row in payload.get("rows", []):
        code = str(row.get("instrument_id") or "")
        score = row.get("score")
        if code and score is not None:
            scores[code] = float(score)
    return scores, record["run_id"]


def _benchmark_momentum(
    repository: SqliteRepository,
    fund_meta: Mapping[str, dict[str, str]],
    as_of: date,
) -> dict[str, float]:
    momentum: dict[str, float] = {}
    for code, meta in fund_meta.items():
        benchmark = resolve_benchmark(meta.get("name") or "")
        if benchmark is not None:
            frame = repository.load_benchmark_daily(benchmark["code"], end=as_of)
            close = pd.to_numeric(frame["close"], errors="coerce").dropna() if not frame.empty else pd.Series(dtype="float64")
        else:
            nav = repository.load_fund_nav(code, end=as_of)
            if nav.empty:
                continue
            unit = pd.to_numeric(nav["unit_nav"], errors="coerce")
            accum = (
                pd.to_numeric(nav["accum_nav"], errors="coerce")
                if "accum_nav" in nav.columns
                else pd.Series(float("nan"), index=nav.index)
            )
            close = (accum.fillna(unit) if accum.notna().any() else unit).dropna()
        if len(close) < 61:
            continue
        momentum[code] = float(close.iloc[-1] / close.iloc[-61] - 1.0)
    return momentum


_SHARE_CLASS_SUFFIXES = frozenset({"A", "B", "C", "E", "H", "I", "Y", "D", "R"})


def _share_class_key(name: str) -> str:
    text = str(name).strip()
    if text and text[-1] in _SHARE_CLASS_SUFFIXES:
        return text[:-1].strip()
    return text


def _dedupe_share_classes(
    candidates: list[dict[str, Any]], skipped: list[dict[str, str]]
) -> list[dict[str, Any]]:
    """A/C 等份额类别只保留一个，避免同一底层基金重复占权重。"""
    kept: dict[str, dict[str, Any]] = {}
    for item in candidates:
        key = _share_class_key(item["name"])
        existing = kept.get(key)
        if existing is None:
            kept[key] = item
            continue
        keep, drop = (
            (item, existing)
            if item["fund_code"] < existing["fund_code"]
            else (existing, item)
        )
        kept[key] = keep
        skipped.append(
            {
                "fund_code": drop["fund_code"],
                "name": drop["name"],
                "reason": f"与 {keep['fund_code']} 为同一基金份额类别",
            }
        )
    return list(kept.values())


def _tradability(row: Mapping[str, Any]) -> float:
    amount = row.get("amount_avg_20d") or 0.0
    liquidity = min(float(amount) / 200_000_000.0, 1.0)
    premium = abs(float(row.get("premium") or 0.0))
    premium_penalty = min(premium / 0.05, 1.0)
    tracking = row.get("tracking_error")
    tracking_penalty = 0.5 if tracking is None else min(float(tracking) / 0.05, 1.0)
    return 0.5 * liquidity + 0.3 * (1.0 - premium_penalty) + 0.2 * (
        1.0 - tracking_penalty
    )


def _latest_holdings(
    holdings: pd.DataFrame,
) -> dict[str, list[tuple[str, float, bool]]]:
    """每只基金优先取最近一期半年/年报，否则取最近一期披露。"""
    if holdings is None or holdings.empty:
        return {}
    latest: dict[str, list[tuple[str, float, bool]]] = {}
    for fund_code, group in holdings.groupby("fund_code"):
        semiannual = group[group["disclosure_kind"] == "semiannual"]
        pool = semiannual if not semiannual.empty else group
        period = pool["report_period"].max()
        rows = group[group["report_period"] == period]
        latest[str(fund_code)] = [
            (
                str(row["instrument_id"]),
                float(row["weight"]),
                bool(int(row.get("is_global") or 0)),
            )
            for row in rows.to_dict("records")
            if float(row["weight"]) > TOL
        ]
    return latest


def _cap_weights(
    weights: Mapping[str, float], cap: float
) -> tuple[dict[str, float], float]:
    result: dict[str, float] = {}
    excess = 0.0
    for key, value in weights.items():
        if value > cap + TOL:
            excess += value - cap
            result[key] = cap
        else:
            result[key] = value
    return result, excess


def _allocate_fund_weights(
    scores: Mapping[str, float], total: float, cap: float
) -> tuple[dict[str, float], float]:
    total_score = sum(value for value in scores.values() if value > TOL)
    if total <= TOL or total_score <= TOL:
        return {}, 0.0
    weights = {
        code: total * value / total_score
        for code, value in scores.items()
        if value > TOL
    }
    leftover = 0.0
    for _ in range(50):
        over = {code: weight for code, weight in weights.items() if weight > cap + TOL}
        if not over:
            break
        freed = sum(weight - cap for weight in over.values())
        for code in over:
            weights[code] = cap
        under = {code: weight for code, weight in weights.items() if weight < cap - TOL}
        base = sum(under.values())
        if base <= TOL:
            leftover = freed
            break
        for code, weight in under.items():
            weights[code] += freed * weight / base
    return weights, leftover


def _stock_name(stock: str, stock_names: Mapping[str, str] | None) -> str:
    if stock_names and stock in stock_names:
        return stock_names[stock]
    return stock


def run_hybrid_and_archive(
    repository: SqliteRepository,
    strategy: StrategyConfig,
    *,
    as_of: date | None = None,
    out_root: str | Path = "output/hybrid",
    snapshot_dir: str | Path = "data/snapshots",
    sleeve_override: Mapping[str, float] | None = None,
    execution_run_id: str | None = None,
    selection_run_id: str | None = None,
) -> RunOutcome:
    as_of = as_of or date.today()
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(
        f"hybrid{strategy.strategy_id}{strategy.version}{as_of}"
        f"{execution_run_id or ''}{selection_run_id or ''}".encode()
    ).hexdigest()[:8]
    run_id = f"hyb_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(f"混合组合 {run_id}\n数据时点 {as_of}\n", encoding="utf-8")
    if execution_run_id:
        _append(log_path, f"股票袖套来源执行版：{execution_run_id}")
    if selection_run_id:
        _append(log_path, f"股票袖套来源选股运行：{selection_run_id}")
    if sleeve_override:
        _append(
            log_path,
            "袖套覆盖权重："
            + json.dumps({key: round(value, 4) for key, value in sleeve_override.items()}, ensure_ascii=False),
        )

    try:
        result = build_hybrid_portfolio(
            repository,
            strategy,
            as_of=as_of,
            sleeve_override=sleeve_override,
            execution_run_id=execution_run_id,
            selection_run_id=selection_run_id,
        )
        payload = result.to_dict()
        _append(
            log_path,
            f"账户本金：{result.notional:,.0f} 元"
            f"（来源 {result.notional_source or '缺失，按 10 万计'}）",
        )
        (out_dir / "hybrid_portfolio.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        _write_funds(out_dir / "fund_sleeve.csv", result.fund_rows)
        _write_overseas(out_dir / "overseas_lookthrough.csv", result.overseas_lookthrough)
        _write_targets(out_dir / "target_weights.csv", result)
        (out_dir / "report.md").write_text(
            render_hybrid_report(run_id, result), encoding="utf-8"
        )
        summary = {
            "stock_weight": result.stock_weight,
            "a_fund_weight": result.a_fund_weight,
            "overseas_fund_weight": result.overseas_fund_weight,
            "cash_weight": result.cash_weight,
            "funds": len(result.fund_weights),
            "overseas_exposure": result.overseas_exposure,
            "uncovered_fund_weight": result.uncovered_fund_weight,
            "skipped": len(result.skipped),
            "source_execution_run_id": result.source_execution_run_id,
            "source_selection_run_id": result.source_selection_run_id,
        }
        repository.save_research_run(
            run_id=run_id,
            run_type="hybrid_portfolio",
            status="completed",
            strategy_id=strategy.strategy_id,
            strategy_version=strategy.version,
            start_date=as_of.isoformat(),
            end_date=as_of.isoformat(),
            config_json=strategy.model_dump_json(indent=2),
            summary_json=json.dumps(summary, ensure_ascii=False),
            output_dir=str(out_dir),
            data_snapshot_id=latest_snapshot_id(snapshot_dir),
            code_version=__version__,
            log_path=str(log_path),
            started_at=datetime.now(UTC).isoformat(timespec="seconds"),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        _append(
            log_path,
            f"[OK] 股票 {summary['stock_weight']:.2%}，"
            f"板块替代 {summary['a_fund_weight']:.2%}，"
            f"海外基金 {summary['overseas_fund_weight']:.2%}，现金 {summary['cash_weight']:.2%}",
        )
        return RunOutcome(
            run_id=run_id,
            run_type="hybrid_portfolio",
            status="completed",
            out_dir=out_dir,
            summary=summary,
        )
    except Exception as exc:  # noqa: BLE001 - 失败必须落库并保留日志
        message = str(exc) or exc.__class__.__name__
        _append(log_path, f"[FAIL] {message}")
        repository.save_research_run(
            run_id=run_id,
            run_type="hybrid_portfolio",
            status="failed",
            strategy_id=strategy.strategy_id,
            strategy_version=strategy.version,
            start_date=as_of.isoformat(),
            end_date=as_of.isoformat(),
            config_json=strategy.model_dump_json(indent=2),
            summary_json="{}",
            output_dir=str(out_dir),
            data_snapshot_id=latest_snapshot_id(snapshot_dir),
            code_version=__version__,
            log_path=str(log_path),
            error_message=message,
            started_at=datetime.now(UTC).isoformat(timespec="seconds"),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        return RunOutcome(
            run_id=run_id,
            run_type="hybrid_portfolio",
            status="failed",
            out_dir=out_dir,
            summary={},
            error=message,
        )


def render_hybrid_report(run_id: str, result: HybridPortfolioResult) -> str:
    lines = [
        f"# 个股—海外基金混合组合 {run_id}",
        "",
        f"- 方案：{result.strategy_name}",
        f"- 数据时点：{result.as_of}",
        (
            f"- 袖套：股票 {result.stock_weight:.2%} / "
            f"板块替代 {result.a_fund_weight:.2%} / "
            f"海外基金 {result.overseas_fund_weight:.2%} / 现金 {result.cash_weight:.2%}"
        ),
        f"- 海外暴露：{result.overseas_exposure:.2%}；"
        f"未覆盖基金权重：{result.uncovered_fund_weight:.2%}",
        f"- 账户本金：{result.notional:,.0f} 元"
        f"（来源 {result.notional_source or '未记录，按 10 万计'}）",
        "",
    ]
    if result.source_execution_run_id:
        lines.insert(
            4,
            f"- 股票袖套来自执行版 `{result.source_execution_run_id}`："
            f"执行版权重已剔除现金并归一化，再按 {result.stock_sleeve_target:.0%} 缩放",
        )
    if result.source_selection_run_id:
        lines.insert(
            4,
            f"- 股票袖套来自选股运行 `{result.source_selection_run_id}`："
            f"已按组合权重归一化，再按 {result.stock_sleeve_target:.0%} 缩放",
        )
    for sleeve in (SLEEVE_OVERSEAS,):
        rows = [row for row in result.fund_rows if row["sleeve"] == sleeve and row["weight"] > TOL]
        if not rows:
            continue
        lines.extend(
            [
                f"## {sleeve}",
                "",
                "| 代码 | 名称 | 权重 | 评分 | 底层吸引力 | 置信度 | 覆盖 | 折溢价 | 溢价p90 | 系数 | 跟踪误差 |",
                "|---|---|---:|---:|---:|---|---:|---:|---:|---:|---:|",
            ]
        )
        for row in rows:
            lines.append(
                "| {code} | {name} | {weight} | {score} | {attraction} | {confidence} | "
                "{coverage} | {premium} | {premium_p90} | {premium_factor} | {te} |".format(
                    code=row["fund_code"],
                    name=row["name"],
                    weight=_pct(row["weight"]),
                    score=_num(row["score"]),
                    attraction=_num(row["attraction"]),
                    confidence=row["confidence"],
                    coverage=_pct(row["coverage"]),
                    premium=_pct(row["premium"]),
                    premium_p90=_pct(row.get("premium_p90")),
                    premium_factor=_num(row.get("premium_factor")),
                    te=_pct(row["tracking_error"]),
                )
            )
        lines.append("")
    lines.extend(
        [
            "## 赛道暴露（股票袖套直接暴露）",
            "",
            "| 赛道 | 直接 | 合计 |",
            "|---|---:|---:|",
        ]
    )
    for track_id, exposure in result.track_exposure.items():
        lines.append(
            f"| {exposure.get('name', track_id)} | {_pct(exposure['direct'])} | "
            f"{_pct(exposure['total'])} |"
        )
    if result.overseas_lookthrough:
        lines.extend(
            ["", "## 最大海外穿透暴露", "", "| 代码 | 名称 | 穿透权重 | 来源基金 |", "|---|---|---:|---|"]
        )
        for row in result.overseas_lookthrough[:15]:
            lines.append(
                f"| {row['instrument_id']} | {row['name']} | {_pct(row['weight'])} | "
                f"{'、'.join(row['funds'])} |"
            )
    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in result.caveats)
    if result.warnings:
        lines.extend(["", "## 运行提示", ""])
        lines.extend(f"- {item}" for item in result.warnings)
    return "\n".join(lines) + "\n"


def _write_funds(path: Path, rows: list[dict[str, Any]]) -> None:
    header = [
        "sleeve",
        "fund_code",
        "name",
        "market",
        "weight",
        "score",
        "attraction",
        "coverage",
        "confidence",
        "tradability",
        "premium",
        "premium_p90",
        "premium_factor",
        "score_base",
        "tracking_error",
        "amount_avg_20d",
        "momentum_60d",
        "available_date",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        for row in rows:
            writer.writerow(["" if row.get(key) is None else row.get(key) for key in header])


def _write_overseas(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["instrument_id", "name", "weight", "funds"])
        for row in rows:
            writer.writerow(
                [
                    row["instrument_id"],
                    row["name"],
                    f"{row['weight']:.6f}",
                    ",".join(row["funds"]),
                ]
            )


def _write_targets(path: Path, result: HybridPortfolioResult) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["asset_type", "code", "name", "weight"])
        for code, weight in result.stock_weights.items():
            writer.writerow(["stock", code, "", f"{weight:.6f}"])
        fund_names = {row["fund_code"]: row["name"] for row in result.fund_rows}
        for code, weight in result.a_fund_weights.items():
            writer.writerow(["a_fund", code, fund_names.get(code, ""), f"{weight:.6f}"])
        for code, weight in result.overseas_fund_weights.items():
            writer.writerow(
                ["overseas_fund", code, fund_names.get(code, ""), f"{weight:.6f}"]
            )
        writer.writerow(["cash", "CASH", "现金", f"{result.cash_weight:.6f}"])


def _append(path: Path, message: str) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(message + "\n")


def _pct(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value):.2%}"


def _num(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value):.2f}"


__all__ = [
    "CAVEATS",
    "DEFAULT_NOTIONAL",
    "ExecutionPortfolioSource",
    "HybridPortfolioResult",
    "SLEEVE_OVERSEAS",
    "SelectionPortfolioSource",
    "assemble_hybrid",
    "apply_board_substitutes",
    "build_hybrid_portfolio",
    "load_execution_source",
    "load_execution_sources",
    "load_execution_strategy",
    "load_hybrid_notional",
    "load_run_strategy",
    "resolve_source_notional",
    "load_selection_source",
    "load_selection_sources",
    "load_selection_strategy",
    "load_source_strategy",
    "render_hybrid_report",
    "run_hybrid_and_archive",
]
