"""因子注册表（FR-CONF-004）。

每个因子必须声明方向、所属维度、输入指标与覆盖率要求。
赛道匹配不在本注册表中：它是门控与权重调制，不是横截面因子。
"""

from __future__ import annotations

from enum import Enum
from typing import Mapping

from pydantic import BaseModel, ConfigDict, Field, model_validator

TOL = 1e-9


class FactorDirection(str, Enum):
    POSITIVE = "positive"
    NEGATIVE = "negative"


class Dimension(str, Enum):
    PROFIT_QUALITY = "profit_quality"
    GROWTH = "growth"
    VALUATION = "valuation"
    RISK_RESILIENCE = "risk_resilience"


DIMENSION_LABELS: dict[Dimension, str] = {
    Dimension.PROFIT_QUALITY: "盈利质量",
    Dimension.GROWTH: "成长能力",
    Dimension.VALUATION: "估值安全边际",
    Dimension.RISK_RESILIENCE: "长期风险抗性",
}


class FactorDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    factor_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    dimension: Dimension
    direction: FactorDirection
    numerator: str = Field(min_length=1)
    denominator: str | None = None
    denominator_positive: bool = False
    unit: str = ""
    min_coverage: float = Field(default=0.8, ge=0.0, le=1.0)
    version: str = Field(default="1", min_length=1)
    notes: str = ""

    @model_validator(mode="after")
    def _check_ratio(self) -> FactorDefinition:
        if self.denominator is not None:
            if not self.denominator.strip():
                raise ValueError("denominator 不能为空字符串")
            if self.denominator == self.numerator:
                raise ValueError("分子与分母不能相同")
        return self


DEFAULT_FACTORS: tuple[FactorDefinition, ...] = (
    FactorDefinition(
        factor_id="roe",
        name="净资产收益率",
        dimension=Dimension.PROFIT_QUALITY,
        direction=FactorDirection.POSITIVE,
        numerator="roe",
        unit="%",
        notes="直接取财务长表 roe",
    ),
    FactorDefinition(
        factor_id="gross_margin",
        name="销售毛利率",
        dimension=Dimension.PROFIT_QUALITY,
        direction=FactorDirection.POSITIVE,
        numerator="gross_margin",
        unit="%",
        notes="银行等无毛利率行业自然缺失，按覆盖率处理",
    ),
    FactorDefinition(
        factor_id="revenue_yoy",
        name="营收同比增速",
        dimension=Dimension.GROWTH,
        direction=FactorDirection.POSITIVE,
        numerator="revenue_yoy",
        unit="%",
    ),
    FactorDefinition(
        factor_id="net_profit_yoy",
        name="净利润同比增速",
        dimension=Dimension.GROWTH,
        direction=FactorDirection.POSITIVE,
        numerator="net_profit_yoy",
        unit="%",
    ),
    FactorDefinition(
        factor_id="cash_conversion",
        name="现金含量",
        dimension=Dimension.PROFIT_QUALITY,
        direction=FactorDirection.POSITIVE,
        numerator="ocfps",
        denominator="eps",
        denominator_positive=True,
        unit="倍",
        notes="每股经营现金流 / 每股收益；eps 缺失或非正时为空",
    ),
    FactorDefinition(
        factor_id="earnings_yield",
        name="盈利收益率",
        dimension=Dimension.VALUATION,
        direction=FactorDirection.POSITIVE,
        numerator="eps_ttm",
        denominator="close",
        unit="倍",
        notes="TTM EPS / 收盘价，等价于 TTM PE 的倒数；缺少历史时回退最新报告期 EPS",
    ),
    FactorDefinition(
        factor_id="volatility_252d",
        name="252日年化波动率",
        dimension=Dimension.RISK_RESILIENCE,
        direction=FactorDirection.NEGATIVE,
        numerator="volatility_252d",
        unit="倍",
        notes="近252个交易日日收益标准差×sqrt(252)；至少60个收益样本；由应用层派生",
    ),
    FactorDefinition(
        factor_id="max_drawdown_252d",
        name="252日最大回撤",
        dimension=Dimension.RISK_RESILIENCE,
        direction=FactorDirection.NEGATIVE,
        numerator="max_drawdown_252d",
        unit="%",
        notes="近253个交易日收盘价最大回撤绝对值；至少60个价格样本；由应用层派生",
    ),
    FactorDefinition(
        factor_id="roe_stability_8q",
        name="ROE同比波动（8季）",
        dimension=Dimension.RISK_RESILIENCE,
        direction=FactorDirection.NEGATIVE,
        numerator="roe_stability_8q",
        unit="百分点",
        notes="近8个已公告季度ROE同比变化的标准差；至少4个同比变化；由应用层派生",
    ),
)


def default_registry() -> dict[str, FactorDefinition]:
    registry: dict[str, FactorDefinition] = {}
    for definition in DEFAULT_FACTORS:
        registry = register(registry, definition)
    return registry


def register(
    registry: Mapping[str, FactorDefinition], definition: FactorDefinition
) -> dict[str, FactorDefinition]:
    if definition.factor_id in registry:
        raise ValueError(f"因子重复注册：{definition.factor_id}")
    updated = dict(registry)
    updated[definition.factor_id] = definition
    return updated


def dimension_weights(registry: Mapping[str, FactorDefinition]) -> dict[Dimension, list[str]]:
    grouped: dict[Dimension, list[str]] = {dimension: [] for dimension in Dimension}
    for definition in registry.values():
        grouped[definition.dimension].append(definition.factor_id)
    return grouped
