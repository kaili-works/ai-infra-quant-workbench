"""赛道权重与配置校验（M0-T04 / FR-UNIV-012）。"""

from __future__ import annotations

import pytest

from quant_workbench.domain.portfolio.weights import resolve_track_weights
from quant_workbench.domain.strategy import ConfigError, parse_strategy_config
from quant_workbench.infrastructure.config import load_and_resolve, load_payload


def _payload(default_config_path):
    return load_payload(default_config_path)


def test_default_config_resolves_to_tiered_equal_weight(default_config_path):
    config, result = load_and_resolve(default_config_path)

    assert result.weights == pytest.approx(
        {
            "semiconductor_equipment": 0.30,
            "optical_module": 0.30,
            "idc_compute": 0.25,
            "power_cooling": 0.15,
        }
    )
    track_names = {track.track_id: track.name for track in config.tracks.items}
    assert track_names["semiconductor_equipment"] == "半导体与芯片"
    assert result.core_total == pytest.approx(0.60)
    assert sum(result.weights.values()) == pytest.approx(1.0)
    assert result.warnings == ()


def test_duplicate_track_id_rejected(default_config_path):
    payload = _payload(default_config_path)
    payload["tracks"]["items"][1]["track_id"] = payload["tracks"]["items"][0]["track_id"]

    config = parse_strategy_config(payload)
    with pytest.raises(ConfigError, match="重复"):
        resolve_track_weights(config.tracks)


def test_layer_weights_must_sum_to_one(default_config_path):
    payload = _payload(default_config_path)
    payload["tracks"]["layers"]["sub_core"] = 0.30

    with pytest.raises(ConfigError, match="合计必须为 1"):
        parse_strategy_config(payload)


def test_core_floor_violation_rejected(default_config_path):
    payload = _payload(default_config_path)
    payload["tracks"]["layers"] = {"core": 0.50, "sub_core": 0.30, "indirect": 0.20}

    config = parse_strategy_config(payload)
    with pytest.raises(ConfigError, match="低于下限"):
        resolve_track_weights(config.tracks)


def test_board_substitute_same_board_different_tracks_allowed(default_config_path):
    payload = _payload(default_config_path)
    payload.setdefault("hybrid", {})["board_substitutes"] = [
        {
            "boards": ["chinext"],
            "tracks": ["optical_module"],
            "fund_code": "515880",
            "name": "通信ETF",
            "market": "etf",
        },
        {"boards": ["chinext"], "fund_code": "159915", "name": "创业板ETF", "market": "etf"},
    ]

    config = parse_strategy_config(payload)

    assert len(config.hybrid.board_substitutes) == 2
    assert config.hybrid.board_substitutes[0].tracks == ("optical_module",)


def test_board_substitute_duplicate_scope_rejected(default_config_path):
    payload = _payload(default_config_path)
    payload.setdefault("hybrid", {})["board_substitutes"] = [
        {"boards": ["chinext"], "fund_code": "159915", "name": "创业板ETF", "market": "etf"},
        {"boards": ["chinext"], "fund_code": "159916", "name": "另一只", "market": "etf"},
    ]

    with pytest.raises(ConfigError, match="板块重复"):
        parse_strategy_config(payload)


def test_missing_tier_moves_weight_into_core(default_config_path):
    payload = _payload(default_config_path)
    payload["tracks"]["items"] = [i for i in payload["tracks"]["items"] if i["tier"] != "indirect"]

    config = parse_strategy_config(payload)
    result = resolve_track_weights(config.tracks)

    assert result.core_total == pytest.approx(0.75)
    assert any("间接配套层没有赛道" in item for item in result.warnings)
    assert sum(result.weights.values()) == pytest.approx(1.0)


def test_track_match_cannot_be_cross_section_dimension(default_config_path):
    payload = _payload(default_config_path)
    payload["scoring"]["dimensions"] = {
        "track_match": 0.2,
        "profit_quality": 0.2,
        "growth": 0.2,
        "valuation": 0.2,
        "risk_resilience": 0.2,
    }

    with pytest.raises(ConfigError, match="门控"):
        parse_strategy_config(payload)


def test_unknown_field_rejected(default_config_path):
    payload = _payload(default_config_path)
    payload["tracks"]["constraints"]["core_total_minimum"] = 0.60

    with pytest.raises(ConfigError, match="core_total_minimum"):
        parse_strategy_config(payload)
