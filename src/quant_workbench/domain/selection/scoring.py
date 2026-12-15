"""四维横截面评分（FR-STOCK-002）。

赛道匹配不在这里参与加权：它由组合层以门控与权重调制的方式生效。
缺失维度按可用权重归一化；可用权重低于阈值时该标的不给出综合分，
避免用一两个维度拼出看似完整的分数。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from ..factors.compute import compute_panel
from ..factors.preprocess import percentile_scores, winsorize_mad
from ..factors.registry import Dimension, FactorDefinition

TOL = 1e-9


@dataclass(frozen=True)
class ScoreResult:
    composite: dict[str, float]
    dimension_scores: dict[str, dict[str, float]]
    coverage: dict[str, float]


def _normalized_weights(weights: Mapping[Dimension | str, float]) -> dict[Dimension, float]:
    normalized: dict[Dimension, float] = {}
    for key, value in weights.items():
        dimension = key if isinstance(key, Dimension) else Dimension(key)
        if value < 0:
            raise ValueError(f"维度权重不能为负：{dimension.value}")
        normalized[dimension] = normalized.get(dimension, 0.0) + value
    total = sum(normalized.values())
    if abs(total - 1.0) > TOL:
        raise ValueError(f"维度权重合计必须为 1，当前为 {total:.6f}")
    return normalized


def score_cross_section(
    definitions: Mapping[str, FactorDefinition],
    inputs_by_instrument: Mapping[str, Mapping[str, float]],
    weights: Mapping[Dimension | str, float],
    *,
    winsor_k: float = 3.0,
    min_weight_coverage: float = 0.6,
    required_dimensions: Iterable[Dimension | str] = (),
) -> ScoreResult:
    dimension_weights = _normalized_weights(weights)
    required = {
        item if isinstance(item, Dimension) else Dimension(item)
        for item in required_dimensions
    }
    instruments = list(inputs_by_instrument)
    if not instruments:
        return ScoreResult(composite={}, dimension_scores={}, coverage={})

    panel = compute_panel(definitions, inputs_by_instrument)

    factor_scores: dict[str, dict[str, float]] = {}
    for factor_id, definition in definitions.items():
        values = panel.get(factor_id, {})
        factor_scores[factor_id] = percentile_scores(
            winsorize_mad(values, winsor_k), definition.direction
        )

    factors_by_dimension: dict[Dimension, list[str]] = {
        dimension: [] for dimension in Dimension
    }
    for factor_id, definition in definitions.items():
        factors_by_dimension[definition.dimension].append(factor_id)

    dimension_scores: dict[str, dict[str, float]] = {}
    coverage: dict[str, float] = {}
    composite: dict[str, float] = {}

    for instrument in instruments:
        per_dimension: dict[str, float] = {}
        available_weight = 0.0
        weighted_sum = 0.0

        for dimension, dimension_weight in dimension_weights.items():
            scores = [
                factor_scores[factor_id][instrument]
                for factor_id in factors_by_dimension[dimension]
                if instrument in factor_scores.get(factor_id, {})
            ]
            if not scores:
                continue
            dimension_value = sum(scores) / len(scores)
            per_dimension[dimension.value] = dimension_value
            available_weight += dimension_weight
            weighted_sum += dimension_weight * dimension_value

        coverage[instrument] = available_weight
        if per_dimension:
            dimension_scores[instrument] = per_dimension
        if required and not set(per_dimension).issuperset(
            {dimension.value for dimension in required}
        ):
            continue
        if available_weight + TOL >= min_weight_coverage:
            composite[instrument] = weighted_sum / available_weight

    return ScoreResult(composite=composite, dimension_scores=dimension_scores, coverage=coverage)


def rank_instruments(composite: Mapping[str, float]) -> list[tuple[str, float]]:
    return sorted(composite.items(), key=lambda item: (-item[1], item[0]))
