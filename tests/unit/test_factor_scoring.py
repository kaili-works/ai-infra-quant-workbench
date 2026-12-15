"""因子注册、计算、预处理、评分与纯度权重。"""

from __future__ import annotations

import pytest

from quant_workbench.domain.factors.compute import compute_factor
from quant_workbench.domain.factors.preprocess import percentile_scores, winsorize_mad
from quant_workbench.domain.factors.registry import (
    DEFAULT_FACTORS,
    Dimension,
    FactorDefinition,
    FactorDirection,
    default_registry,
    register,
)
from quant_workbench.domain.portfolio.weights import purity_adjusted_weights
from quant_workbench.domain.selection.scoring import rank_instruments, score_cross_section


def test_default_registry_has_no_dimension_for_track_match():
    registry = default_registry()
    assert len(registry) == len(DEFAULT_FACTORS)
    assert all(definition.dimension is not None for definition in registry.values())
    assert "track_match" not in registry


def test_duplicate_factor_registration_rejected():
    registry = default_registry()
    with pytest.raises(ValueError, match="重复注册"):
        register(registry, registry["roe"])


def test_ratio_factor_skips_zero_denominator():
    definition = registry_lookup("earnings_yield")

    assert compute_factor(definition, {"eps_ttm": 1.0, "close": 20.0}) == pytest.approx(0.05)
    assert compute_factor(definition, {"eps_ttm": 1.0, "close": 0.0}) is None
    assert compute_factor(definition, {"eps_ttm": 1.0}) is None


def registry_lookup(factor_id: str) -> FactorDefinition:
    return default_registry()[factor_id]


def test_winsorize_clips_extremes():
    values = {"a": 1.0, "b": 2.0, "c": 3.0, "d": 1000.0}
    clipped = winsorize_mad(values, k=3.0)

    assert clipped["d"] < 1000.0
    assert clipped["a"] == pytest.approx(1.0)


def test_percentile_scores_respect_direction():
    values = {"a": 1.0, "b": 2.0, "c": 3.0}

    positive = percentile_scores(values, FactorDirection.POSITIVE)
    negative = percentile_scores(values, FactorDirection.NEGATIVE)

    assert positive == {"a": 0.0, "b": 0.5, "c": 1.0}
    assert negative == {"a": 1.0, "b": 0.5, "c": 0.0}


def test_scoring_ranks_and_renormalizes_missing_dimension():
    inputs = {
        "A": {
            "roe": 20,
            "gross_margin": 50,
            "revenue_yoy": 30,
            "net_profit_yoy": 40,
            "ocfps": 2,
            "eps": 1,
            "eps_ttm": 1,
            "close": 100,
        },
        "B": {
            "roe": 10,
            "gross_margin": 30,
            "revenue_yoy": 10,
            "net_profit_yoy": 10,
            "ocfps": 1,
            "eps": 1,
            "eps_ttm": 1,
            "close": 10,
        },
        "C": {
            "roe": 15,
            "gross_margin": 40,
            "revenue_yoy": 20,
            "net_profit_yoy": 20,
            "ocfps": 1.5,
            "eps": 2,
            "eps_ttm": 2,
            "close": 20,
        },
    }
    weights = {
        Dimension.PROFIT_QUALITY: 0.25,
        Dimension.GROWTH: 0.25,
        Dimension.VALUATION: 0.25,
        Dimension.RISK_RESILIENCE: 0.25,
    }

    result = score_cross_section(default_registry(), inputs, weights)

    assert result.coverage["A"] == pytest.approx(0.75)
    assert result.composite["A"] > result.composite["C"] > result.composite["B"]
    assert [item[0] for item in rank_instruments(result.composite)] == ["A", "C", "B"]


def test_scoring_skips_instrument_with_too_little_coverage():
    inputs = {
        "A": {"revenue_yoy": 10},
        "B": {"revenue_yoy": 20, "net_profit_yoy": 30},
    }
    weights = {
        Dimension.PROFIT_QUALITY: 0.25,
        Dimension.GROWTH: 0.25,
        Dimension.VALUATION: 0.25,
        Dimension.RISK_RESILIENCE: 0.25,
    }

    result = score_cross_section(default_registry(), inputs, weights)

    assert result.composite == {}
    assert result.coverage["A"] == pytest.approx(0.25)


def test_purity_suppresses_high_score_but_low_exposure_stock():
    weights = purity_adjusted_weights(
        0.30,
        scores={"high_score_low_purity": 1.0, "low_score_high_purity": 0.8},
        purities={"high_score_low_purity": 0.1, "low_score_high_purity": 1.0},
    )

    assert weights["high_score_low_purity"] < weights["low_score_high_purity"]
    assert sum(weights.values()) == pytest.approx(0.30)


def test_purity_zero_or_missing_gets_no_weight():
    weights = purity_adjusted_weights(
        0.3,
        scores={"a": 1.0, "b": 1.0},
        purities={"a": 0.0},
    )

    assert weights == {}
