from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant_workbench.application.fx_service import normalize_fx_frame, to_cny_returns


def test_normalize_fx_frame_divides_by_100_and_skips_invalid():
    frame = pd.DataFrame(
        {
            "日期": ["2026-03-02", "2026-03-03", "2026-03-04"],
            "中行折算价": [712.5, None, 0.0],
        }
    )

    records = normalize_fx_frame(frame, "USDCNY")

    assert len(records) == 1
    assert records[0].trade_date == date(2026, 3, 2)
    assert records[0].rate == pytest.approx(7.125)


def test_to_cny_returns_compounds_fx_change():
    foreign = {date(2026, 3, 2): 0.01, date(2026, 3, 3): 0.0}
    fx = {date(2026, 3, 2): 7.0, date(2026, 3, 3): 7.07}

    converted = to_cny_returns(foreign, fx)

    assert converted[date(2026, 3, 2)] == pytest.approx(0.01)
    assert converted[date(2026, 3, 3)] == pytest.approx(0.01)


def test_to_cny_returns_carries_last_rate_when_missing():
    foreign = {date(2026, 3, 2): 0.02, date(2026, 3, 3): -0.01}
    fx = {date(2026, 3, 2): 7.0}

    converted = to_cny_returns(foreign, fx)

    assert converted[date(2026, 3, 2)] == pytest.approx(0.02)
    assert converted[date(2026, 3, 3)] == pytest.approx(-0.01)


def test_to_cny_returns_skips_when_rate_never_available():
    assert to_cny_returns({date(2026, 3, 2): 0.01}, {}) == {}
