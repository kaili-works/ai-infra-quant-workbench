"""方案版本与权重编辑（M3）。"""

from __future__ import annotations

import pytest

from quant_workbench.application.config_service import (
    apply_weight_edits,
    next_version,
    preview_weight_changes,
    save_strategy_version,
)
from quant_workbench.domain.portfolio.weights import resolve_track_weights
from quant_workbench.domain.strategy import ConfigError
from quant_workbench.infrastructure.config import load_strategy_config


def _strategy(default_config_path):
    return load_strategy_config(default_config_path)


def test_apply_same_weights_keeps_resolved_weights(default_config_path):
    strategy = _strategy(default_config_path)
    current = resolve_track_weights(strategy.tracks)

    updated, result = apply_weight_edits(strategy, current.weights)

    assert result.weights == pytest.approx(current.weights)
    assert updated.version == strategy.version


def test_weight_edit_breaking_tier_budget_is_rejected(default_config_path):
    strategy = _strategy(default_config_path)
    weights = dict(resolve_track_weights(strategy.tracks).weights)
    weights["semiconductor_equipment"] = 0.50

    with pytest.raises(ConfigError):
        apply_weight_edits(strategy, weights)


def test_preview_reports_delta(default_config_path):
    strategy = _strategy(default_config_path)
    weights = dict(resolve_track_weights(strategy.tracks).weights)
    weights["semiconductor_equipment"] = 0.25

    changes = {item.track_id: item for item in preview_weight_changes(strategy, weights)}

    assert changes["semiconductor_equipment"].delta == pytest.approx(-0.05)
    assert changes["optical_module"].delta == pytest.approx(0.0)


def test_save_version_roundtrip_and_duplicate_rejected(
    tmp_path, default_config_path
):
    strategy = _strategy(default_config_path)
    path = save_strategy_version(strategy, config_dir=tmp_path, note="测试")

    assert path.is_file()
    assert load_strategy_config(path) == strategy
    with pytest.raises(ConfigError):
        save_strategy_version(strategy, config_dir=tmp_path)


def test_next_version_bumps_patch():
    assert next_version("0.1.0") == "0.1.1"
    assert next_version("custom") == "custom-1"
