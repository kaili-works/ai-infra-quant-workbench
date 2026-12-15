"""日线行情标准化、质量检查与仓储。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant_workbench.data.quality import check_price_frame
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.prices import PriceBar, normalize_daily_bars

SYMBOL = "600000.SH"


def _frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "trade_date": ["2024-10-08", "2024-10-09", "2024-10-10"],
            "open": ["10", "10.5", ""],
            "high": ["10.8", "11", ""],
            "low": ["9.9", "10.2", ""],
            "close": ["10.5", "10.8", ""],
            "preclose": ["10", "10.5", ""],
            "volume": ["1000", "1200", "0"],
            "amount": ["10500", "12960", "0"],
            "trade_status": ["1", "1", "0"],
            "is_st": ["0", "1", "0"],
        }
    )


def test_normalize_skips_rows_without_close_and_keeps_st_flag():
    bars, skipped = normalize_daily_bars(_frame(), SYMBOL)

    assert len(bars) == 2
    assert skipped == 1
    assert bars[0].trade_date == date(2024, 10, 8)
    assert bars[1].is_st is True


def test_price_bar_rejects_inverted_range():
    with pytest.raises(ValueError, match="high 小于 low"):
        PriceBar(
            instrument_id=SYMBOL,
            trade_date=date(2024, 10, 8),
            open=10.0,
            high=9.0,
            low=10.0,
            close=9.5,
        )


def test_repository_upsert_and_roundtrip(tmp_path):
    repo = SqliteRepository(tmp_path / "q.db")
    repo.init_schema()

    bars, _ = normalize_daily_bars(_frame(), SYMBOL)
    assert repo.upsert_prices(bars) == 2
    assert repo.count("price_daily") == 2

    frame = repo.load_prices()
    assert list(frame["instrument_id"].unique()) == [SYMBOL]
    assert int(frame["is_st"].sum()) == 1

    coverage = repo.price_coverage()
    assert coverage.iloc[0]["rows"] == 2
    assert coverage.iloc[0]["start_date"] == "2024-10-08"


def test_quality_flags_invalid_rows():
    frame = pd.DataFrame(
        {
            "instrument_id": [SYMBOL, SYMBOL, SYMBOL],
            "trade_date": ["2024-10-08", "2024-10-08", "2024-10-09"],
            "open": [10.0, 10.0, 10.0],
            "high": [9.0, 10.5, 10.5],
            "low": [10.0, 9.8, 9.8],
            "close": [9.5, 10.2, 0.0],
            "volume": [100.0, -5.0, 100.0],
            "amount": [1000.0, 1000.0, 1000.0],
            "trade_status": ["1", "1", "9"],
        }
    )

    issues = check_price_frame(frame)
    codes = {issue.code for issue in issues}

    assert {"duplicate_key", "invalid_range", "nonpositive_close", "negative_volume"} <= codes
    assert "unknown_trade_status" in codes
