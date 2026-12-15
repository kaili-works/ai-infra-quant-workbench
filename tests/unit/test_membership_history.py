from __future__ import annotations

from datetime import date

import pytest

from quant_workbench.application.membership_history_service import (
    PIT_SOURCE,
    build_membership_history,
)
from quant_workbench.domain.selection.candidates import MatchRules, Segment
from quant_workbench.domain.selection.membership import TrackMembership
from quant_workbench.domain.strategy import TrackTier

RULES = MatchRules.model_validate(
    {
        "thresholds": {"core": 0.3, "sub_core": 0.15, "indirect": 0.01},
        "tracks": [
            {
                "track_id": "chip",
                "keywords": ["半导体设备"],
                "strong": ["半导体设备"],
            }
        ],
    }
)


def _segment(report_date: str, name: str, ratio: float) -> Segment:
    return Segment(
        report_date=report_date, category="按产品分类", name=name, revenue_ratio=ratio
    )


def test_history_interval_closes_when_track_no_longer_matches():
    segments = {
        "300001.SZ": [
            _segment("2021-06-30", "半导体设备", 0.6),
            _segment("2022-06-30", "光伏组件", 0.9),
        ]
    }
    available = {
        ("300001.SZ", "2021-06-30"): date(2021, 8, 30),
        ("300001.SZ", "2022-06-30"): date(2022, 8, 30),
    }

    rows = build_membership_history(
        segments, available, RULES, start=date(2021, 1, 1)
    )

    assert len(rows) == 1
    row = rows[0]
    assert row.track_id == "chip"
    assert row.tier is TrackTier.CORE
    assert row.source == PIT_SOURCE
    assert row.valid_from == date(2021, 8, 30)
    assert row.valid_to == date(2022, 8, 29)


def test_history_uses_fallback_when_disclosure_missing():
    segments = {"600001.SH": [_segment("2021-06-30", "半导体设备", 0.5)]}

    rows = build_membership_history(
        segments, {}, RULES, start=date(2021, 1, 1)
    )

    assert len(rows) == 1
    assert rows[0].valid_from == date(2021, 10, 28)


def test_history_trims_to_start_and_keeps_manual_rows():
    segments = {
        "600002.SH": [
            _segment("2020-06-30", "半导体设备", 0.5),
            _segment("2021-06-30", "半导体设备", 0.55),
        ]
    }
    available = {
        ("600002.SH", "2020-06-30"): date(2020, 8, 30),
        ("600002.SH", "2021-06-30"): date(2021, 8, 30),
    }
    manual = TrackMembership(
        instrument_id="600003.SH",
        track_id="chip",
        tier=TrackTier.CORE,
        business_exposure=0.8,
        confidence=0.9,
        source="manual_review",
    )

    rows = build_membership_history(
        segments, available, RULES, start=date(2021, 1, 1), manual=[manual]
    )

    auto = [row for row in rows if row.source == PIT_SOURCE]
    assert [row.valid_from for row in auto] == [date(2021, 1, 1), date(2021, 8, 30)]
    assert auto[0].valid_to == date(2021, 8, 29)
    kept = [row for row in rows if row.source == "manual_review"]
    assert kept[0].valid_from == date(2000, 1, 1)
    assert kept[0].valid_to is None


def test_history_skips_instruments_without_segments():
    rows = build_membership_history(
        {"600004.SH": []}, {}, RULES, start=date(2021, 1, 1)
    )

    assert rows == []


def test_history_rejects_invalid_interval_order():
    with pytest.raises(ValueError):
        TrackMembership(
            instrument_id="600001.SH",
            track_id="chip",
            tier=TrackTier.CORE,
            business_exposure=0.5,
            confidence=0.5,
            valid_from=date(2022, 1, 1),
            valid_to=date(2021, 1, 1),
        )
