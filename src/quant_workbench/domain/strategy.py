"""策略配置模型（M0-T04）。

页面、CLI 与 YAML 最终进入同一套配置模型；非法字段必须在保存前定位到具体路径。
本模块只做结构与取值校验，赛道权重解析见 ``domain.portfolio.weights``。
"""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

TOL = 1e-9


class ConfigError(ValueError):
    """配置非法。异常消息必须指出出错字段路径。"""


class TrackTier(str, Enum):
    CORE = "core"
    SUB_CORE = "sub_core"
    INDIRECT = "indirect"


TIER_LABELS: dict[TrackTier, str] = {
    TrackTier.CORE: "核心",
    TrackTier.SUB_CORE: "次核心",
    TrackTier.INDIRECT: "间接配套",
}


class Track(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    track_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    tier: TrackTier
    base_weight: float | None = Field(default=None, ge=0.0, le=1.0)
    min_weight: float = Field(default=0.0, ge=0.0, le=1.0)
    max_weight: float = Field(default=1.0, ge=0.0, le=1.0)
    notes: str = ""

    @model_validator(mode="after")
    def _check_bounds(self) -> Track:
        if self.min_weight > self.max_weight:
            raise ValueError("min_weight 不得大于 max_weight")
        if self.base_weight is not None and not (
            self.min_weight - TOL <= self.base_weight <= self.max_weight + TOL
        ):
            raise ValueError("base_weight 必须落在 [min_weight, max_weight] 内")
        return self


class TrackLayerWeights(BaseModel):
    """分层基线权重：核心 60% / 次核心 25% / 间接 15%。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    core: float = Field(default=0.60, ge=0.0, le=1.0)
    sub_core: float = Field(default=0.25, ge=0.0, le=1.0)
    indirect: float = Field(default=0.15, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _sum_to_one(self) -> TrackLayerWeights:
        total = self.core + self.sub_core + self.indirect
        if abs(total - 1.0) > TOL:
            raise ValueError(f"赛道分层权重合计必须为 1，当前为 {total:.6f}")
        return self


class TrackConstraints(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    core_total_min: float = Field(default=0.60, ge=0.0, le=1.0)
    core_total_max: float = Field(default=0.75, ge=0.0, le=1.0)
    single_track_max: float = Field(default=0.30, gt=0.0, le=1.0)
    min_holdings_per_track: int = Field(default=2, ge=1)
    max_holdings_per_track: int = Field(default=4, ge=1)
    allow_non_track_assets: bool = False

    @model_validator(mode="after")
    def _check_order(self) -> TrackConstraints:
        if self.core_total_min > self.core_total_max:
            raise ValueError("core_total_min 不得大于 core_total_max")
        if self.max_holdings_per_track < self.min_holdings_per_track:
            raise ValueError(
                "max_holdings_per_track 不得小于 min_holdings_per_track"
            )
        return self


class TrackConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    layers: TrackLayerWeights = Field(default_factory=TrackLayerWeights)
    constraints: TrackConstraints = Field(default_factory=TrackConstraints)
    items: tuple[Track, ...] = Field(min_length=1)


DEFAULT_DIMENSIONS: dict[str, float] = {
    "profit_quality": 0.25,
    "growth": 0.25,
    "valuation": 0.25,
    "risk_resilience": 0.25,
}


class ScoringConfig(BaseModel):
    """四维横截面评分；赛道匹配是门控，不是第五维。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    dimensions: dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_DIMENSIONS))

    @model_validator(mode="after")
    def _check_dimensions(self) -> ScoringConfig:
        if not self.dimensions:
            raise ValueError("dimensions 不能为空")
        if "track_match" in self.dimensions:
            raise ValueError("赛道匹配是门控与权重调制，不能作为横截面维度")
        negative = [k for k, v in self.dimensions.items() if v < 0]
        if negative:
            raise ValueError(f"维度权重不能为负：{', '.join(sorted(negative))}")
        total = sum(self.dimensions.values())
        if abs(total - 1.0) > TOL:
            raise ValueError(f"维度权重合计必须为 1，当前为 {total:.6f}")
        return self


class PortfolioConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    method: Literal["equal"] = "equal"
    top_n: int = Field(default=10, ge=1)
    score_exponent: float = Field(default=1.0, gt=0.0)
    purity_exponent: float = Field(default=1.0, gt=0.0)
    cash_buffer: float = Field(default=0.0, ge=0.0, lt=1.0)
    max_stock_weight: float = Field(default=0.15, gt=0.0, le=1.0)


class BoardSubstitute(BaseModel):
    """用基金替代买不了的个股（板块规则，或“板块 + 赛道”的窄口径规则）。

    `tracks` 为空时只看板块；填写后要求个股同时命中板块与赛道，
    用于“同一批买不了的个股，按赛道换成更贴合的 ETF”。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    boards: tuple[Literal["chinext", "star", "bse"], ...] = ("chinext",)
    tracks: tuple[str, ...] = ()
    fund_code: str = Field(min_length=1)
    name: str = Field(min_length=1)
    market: Literal["etf", "otc"] = "etf"


class HybridConfig(BaseModel):
    """个股—海外基金混合组合（M5-5D）。

    三段权重按总资产计，合计必须为 1；任一段允许为 0。
    股票袖套用 A 股选股结果，海外基金袖套用场内跨境 ETF 映射海外科技。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    stock_sleeve: float = Field(default=0.30, ge=0.0, le=1.0)
    overseas_fund_sleeve: float = Field(default=0.60, ge=0.0, le=1.0)
    cash: float = Field(default=0.10, ge=0.0, le=1.0)
    max_overseas_funds: int = Field(default=5, ge=1)
    overseas_fund_max_weight: float = Field(default=0.40, gt=0.0, le=1.0)
    lookthrough_stock_max: float = Field(default=0.15, gt=0.0, le=1.0)
    overseas_exchange_only: bool = True
    overseas_us_only: bool = True
    min_mapping_coverage: float = Field(default=0.10, ge=0.0, le=1.0)
    premium_warn: float = Field(default=0.05, ge=0.0, le=1.0)
    # 溢价规则：超过 max(premium_exclude, premium_p90 * premium_p90_multiple) 剔除，
    # 位于 premium_warn 与阈值之间的按比例降权，最低压到 premium_weight_floor。
    premium_exclude: float = Field(default=0.20, ge=0.0, le=1.0)
    premium_p90_multiple: float = Field(default=2.0, ge=0.0, le=10.0)
    premium_weight_floor: float = Field(default=0.30, ge=0.0, le=1.0)
    board_substitutes: tuple[BoardSubstitute, ...] = ()
    # 赛道级可买范围：列出的板块不进选股池，权重让渡给同赛道其余个股。
    board_excludes: dict[str, tuple[Literal["chinext", "star", "bse"], ...]] = {}

    @model_validator(mode="after")
    def _check_hybrid(self) -> HybridConfig:
        total = self.stock_sleeve + self.overseas_fund_sleeve + self.cash
        if abs(total - 1.0) > TOL:
            raise ValueError(
                "股票袖套、海外基金袖套与现金合计必须为 1，"
                f"当前为 {total:.6f}"
            )
        if self.premium_warn >= self.premium_exclude:
            raise ValueError(
                "premium_warn 必须小于 premium_exclude，"
                f"当前为 {self.premium_warn:.4f} / {self.premium_exclude:.4f}"
            )
        covered: set[tuple[str, frozenset[str]]] = set()
        codes: set[str] = set()
        for item in self.board_substitutes:
            if not item.boards:
                raise ValueError("board_substitutes.boards 不能为空")
            if item.fund_code in codes:
                raise ValueError(f"board_substitutes 基金代码重复：{item.fund_code}")
            codes.add(item.fund_code)
            for board in item.boards:
                key = (board, frozenset(item.tracks))
                if key in covered:
                    raise ValueError(f"board_substitutes 板块重复：{board}")
                covered.add(key)
        return self


class StrategyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    name: str = Field(min_length=1)
    tracks: TrackConfig
    scoring: ScoringConfig = Field(default_factory=ScoringConfig)
    portfolio: PortfolioConfig = Field(default_factory=PortfolioConfig)
    hybrid: HybridConfig = Field(default_factory=HybridConfig)

    @model_validator(mode="after")
    def _check_board_excludes(self) -> StrategyConfig:
        known = {item.track_id for item in self.tracks.items}
        unknown = sorted(set(self.hybrid.board_excludes) - known)
        if unknown:
            raise ValueError(f"board_excludes 含未知赛道：{'、'.join(unknown)}")
        return self


def format_validation_error(exc: ValidationError) -> str:
    lines: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err["loc"]) or "<root>"
        lines.append(f"  {loc}: {err['msg']}")
    return "配置校验失败：\n" + "\n".join(lines)


def parse_strategy_config(payload: object) -> StrategyConfig:
    """从已解析的 YAML/JSON 载荷构造配置，把 pydantic 错误转成配置错误。"""
    try:
        return StrategyConfig.model_validate(payload)
    except ValidationError as exc:
        raise ConfigError(format_validation_error(exc)) from exc
