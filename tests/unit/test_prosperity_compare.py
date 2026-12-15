"""赛道景气度跨期对比：差值、名次与信号分级。"""

from __future__ import annotations

import pytest

from quant_workbench.application.prosperity_compare import (
    board_history_series,
    compare_prosperity_boards,
)


def _track(track_id: str, **overrides) -> dict:
    base = {
        "track_id": track_id,
        "name": track_id,
        "tier": "core",
        "members": 5,
        "revenue_yoy": 10.0,
        "net_profit_yoy": 10.0,
        "gross_margin": 30.0,
        "valuation_percentile": 0.5,
        "momentum_20d": 0.02,
        "momentum_60d": 0.03,
        "crowding": 0.5,
        "notes": [],
    }
    base.update(overrides)
    return base


def _board(*tracks: dict, as_of: str = "2026-06-30") -> dict:
    return {"as_of": as_of, "tracks": list(tracks)}


def test_signal_improves_when_growth_jumps():
    baseline = _board(_track("optical_module", revenue_yoy=10.0))
    current = _board(_track("optical_module", revenue_yoy=18.0))
    comparison = compare_prosperity_boards(current, baseline)
    change = comparison.changes[0]
    assert change.signal == "改善"
    assert change.deltas["revenue_yoy"] == pytest.approx(8.0)


def test_signal_degrades_when_profit_falls():
    baseline = _board(_track("idc_compute", net_profit_yoy=20.0))
    current = _board(_track("idc_compute", net_profit_yoy=12.0))
    change = compare_prosperity_boards(current, baseline).changes[0]
    assert change.signal == "恶化"


def test_hot_signal_wins_over_growth():
    baseline = _board(
        _track("power_cooling", revenue_yoy=10.0, crowding=0.5, momentum_60d=0.10)
    )
    current = _board(
        _track("power_cooling", revenue_yoy=30.0, crowding=0.86, momentum_60d=0.04)
    )
    change = compare_prosperity_boards(current, baseline).changes[0]
    assert change.signal == "过热"


def test_stable_when_changes_are_small():
    baseline = _board(_track("semiconductor_equipment", revenue_yoy=10.0))
    current = _board(_track("semiconductor_equipment", revenue_yoy=12.0))
    change = compare_prosperity_boards(current, baseline).changes[0]
    assert change.signal == "平稳"


def test_rank_shift_and_track_changes():
    baseline = _board(
        _track("a", revenue_yoy=10.0),
        _track("b", revenue_yoy=20.0),
    )
    current = _board(
        _track("a", revenue_yoy=30.0),
        _track("c", revenue_yoy=5.0),
    )
    comparison = compare_prosperity_boards(current, baseline)
    changes = {item.track_id: item for item in comparison.changes}
    assert changes["a"].rank_before == 2
    assert changes["a"].rank_after == 1
    assert changes["a"].rank_shift == 1
    assert comparison.added == ["c"]
    assert comparison.removed == ["b"]


def test_missing_metric_yields_no_delta():
    baseline = _board(_track("a", revenue_yoy=None))
    current = _board(_track("a", revenue_yoy=15.0))
    change = compare_prosperity_boards(current, baseline).changes[0]
    assert change.deltas["revenue_yoy"] is None
    assert change.rank_before is None
    assert change.signal == "平稳"


def test_board_history_series_orders_points_and_keeps_values():
    boards = [
        _board(_track("optical_module", revenue_yoy=20.0), as_of="2026-09-30"),
        _board(_track("optical_module", revenue_yoy=10.0), as_of="2026-06-30"),
        _board(
            _track("power_cooling", revenue_yoy=None),
            as_of="2026-06-30",
        ),
    ]
    series = board_history_series(boards)
    assert [item["track_id"] for item in series] == [
        "optical_module",
        "power_cooling",
    ]
    optical = series[0]
    assert [point["as_of"] for point in optical["points"]] == [
        "2026-06-30",
        "2026-09-30",
    ]
    assert optical["points"][1]["values"]["revenue_yoy"] == pytest.approx(20.0)
    assert series[1]["points"][0]["values"]["revenue_yoy"] is None


def test_board_history_series_skips_track_without_id():
    boards = [{"as_of": "2026-09-30", "tracks": [{"name": "无 id"}]}]
    assert board_history_series(boards) == []
