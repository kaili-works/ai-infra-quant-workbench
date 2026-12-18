"""因子取值计算。

输入是“每只标的的指标字典”，输出是该因子在横截面上的原始值。
比率型因子在分母缺失或为零时返回 None，不做 0 填充。
"""

from __future__ import annotations

from collections.abc import Mapping

import math

from .registry import FactorDefinition

TOL = 1e-12


def compute_factor(definition: FactorDefinition, inputs: Mapping[str, float]) -> float | None:
    numerator = inputs.get(definition.numerator)
    if numerator is None or not math.isfinite(numerator):
        return None

    if definition.denominator is None:
        return float(numerator)

    denominator = inputs.get(definition.denominator)
    if denominator is None or not math.isfinite(denominator) or abs(denominator) <= TOL:
        return None
    if definition.denominator_positive and denominator <= 0:
        return None
    return float(numerator) / float(denominator)


def compute_panel(
    definitions: Mapping[str, FactorDefinition],
    inputs_by_instrument: Mapping[str, Mapping[str, float]],
) -> dict[str, dict[str, float | None]]:
    """返回 {factor_id: {instrument_id: 原始值或 None}}。"""
    panel: dict[str, dict[str, float | None]] = {}
    for factor_id, definition in definitions.items():
        values: dict[str, float | None] = {}
        for instrument_id, inputs in inputs_by_instrument.items():
            values[instrument_id] = compute_factor(definition, inputs)
        panel[factor_id] = values
    return panel
