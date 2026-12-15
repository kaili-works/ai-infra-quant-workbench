"""长期风险抗性因子：派生计算、方向与四维覆盖率。"""

from __future__ import annotations

import statistics

import pytest

from quant_workbench.domain.factors.registry import (
    Dimension,
    FactorDirection,
    default_registry,
)
from quant_workbench.domain.factors.risk import (
    adjust_closes_for_actions,
    price_risk_inputs,
    roe_stability_inputs,
)
from quant_workbench.domain.factors.ttm import ttm_eps_from_history
from quant_workbench.domain.selection.scoring import score_cross_section

WEIGHTS = {
    Dimension.PROFIT_QUALITY: 0.25,
    Dimension.GROWTH: 0.25,
    Dimension.VALUATION: 0.25,
    Dimension.RISK_RESILIENCE: 0.25,
}


def test_default_registry_includes_risk_resilience_factors():
    registry = default_registry()
    risk = {
        factor_id: definition
        for factor_id, definition in registry.items()
        if definition.dimension is Dimension.RISK_RESILIENCE
    }

    assert set(risk) == {"volatility_252d", "max_drawdown_252d", "roe_stability_8q"}
    assert all(
        definition.direction is FactorDirection.NEGATIVE for definition in risk.values()
    )


def test_price_risk_inputs_require_minimum_history():
    assert price_risk_inputs([100.0 + index for index in range(30)]) == {}


def test_price_risk_inputs_compute_volatility_and_drawdown():
    closes = [100.0 + index for index in range(60)] + [80.0]
    result = price_risk_inputs(closes)

    assert result["volatility_252d"] > 0
    assert result["max_drawdown_252d"] == pytest.approx(1.0 - 80.0 / 159.0)


def test_roe_stability_uses_year_over_year_changes():
    points = [
        (f"{year}-{month:02d}-30", value)
        for year in (2022, 2023, 2024)
        for month, value in ((3, 10.0), (6, 20.0), (9, 30.0), (12, 40.0))
    ]

    assert roe_stability_inputs(points)["roe_stability_8q"] == pytest.approx(0.0)

    volatile = points + [("2025-03-31", 15.0), ("2025-06-30", 22.0)]
    deltas = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 5.0, 2.0]
    # 2022 无上年基期；2023/2024 各 4 个零变化；2025Q1/Q2 同比变化 +5、+2。
    expected = statistics.stdev(deltas[-8:])
    assert roe_stability_inputs(volatile)["roe_stability_8q"] == pytest.approx(expected)


def test_roe_stability_requires_enough_yoy_changes():
    points = [("2024-03-31", 10.0), ("2024-06-30", 20.0), ("2024-09-30", 30.0)]

    assert roe_stability_inputs(points) == {}


def test_adjust_closes_for_split_and_dividend():
    from datetime import date

    dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
    split_adjusted = adjust_closes_for_actions(
        dates, [10.0, 10.0, 5.0], [(date(2024, 1, 4), 0.0, 1.0)]
    )
    assert split_adjusted == pytest.approx([5.0, 5.0, 5.0])

    dividend_adjusted = adjust_closes_for_actions(
        dates, [10.0, 10.0, 9.0], [(date(2024, 1, 4), 1.0, 0.0)]
    )
    assert dividend_adjusted == pytest.approx([9.0, 9.0, 9.0])


def test_ttm_eps_from_cumulative_history():
    points = [
        ("2023-12-31", 1.0),
        ("2024-09-30", 0.9),
        ("2024-12-31", 1.2),
    ]
    assert ttm_eps_from_history(points) == pytest.approx(1.2)
    assert ttm_eps_from_history(
        [("2023-09-30", 0.8), ("2024-09-30", 0.9), ("2023-12-31", 1.0)]
    ) == pytest.approx(1.1)

    assert ttm_eps_from_history([("2024-09-30", 0.9)]) is None


def test_scoring_uses_full_four_dimension_coverage_with_risk_inputs():
    base = {
        "roe": 15,
        "gross_margin": 40,
        "revenue_yoy": 20,
        "net_profit_yoy": 20,
        "ocfps": 1.5,
        "eps": 1.5,
        "eps_ttm": 1.5,
        "close": 20,
    }
    inputs = {
        "A": {
            **base,
            "volatility_252d": 0.20,
            "max_drawdown_252d": 0.10,
            "roe_stability_8q": 1.0,
        },
        "B": {
            **base,
            "volatility_252d": 0.50,
            "max_drawdown_252d": 0.35,
            "roe_stability_8q": 6.0,
        },
    }

    result = score_cross_section(default_registry(), inputs, WEIGHTS)

    assert result.coverage["A"] == pytest.approx(1.0)
    assert result.coverage["B"] == pytest.approx(1.0)
    assert result.dimension_scores["A"]["risk_resilience"] > result.dimension_scores[
        "B"
    ]["risk_resilience"]


def test_required_risk_dimension_excludes_incomplete_risk_data():
    base = {
        "roe": 15,
        "gross_margin": 40,
        "revenue_yoy": 20,
        "net_profit_yoy": 20,
        "ocfps": 1.5,
        "eps": 1.5,
        "eps_ttm": 1.5,
        "close": 20,
    }
    inputs = {
        "A": {
            **base,
            "volatility_252d": 0.20,
            "max_drawdown_252d": 0.10,
            "roe_stability_8q": 1.0,
        },
        "B": {**base, "roe": 40, "gross_margin": 80},
    }

    result = score_cross_section(
        default_registry(),
        inputs,
        WEIGHTS,
        required_dimensions=("risk_resilience",),
    )

    assert set(result.composite) == {"A"}
    assert "risk_resilience" not in result.dimension_scores["B"]
