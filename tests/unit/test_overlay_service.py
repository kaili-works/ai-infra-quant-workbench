"""风险叠加 what-if：极端估值与下行波动门槛。"""

from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta

import pandas as pd

from quant_workbench.application.overlay_service import run_overlay_whatif
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.disclosure import DisclosureRecord
from quant_workbench.data.schemas.fundamentals import METRIC_UNITS, FundamentalRecord
from quant_workbench.data.schemas.instruments import Exchange, Instrument
from quant_workbench.data.schemas.prices import PriceBar
from quant_workbench.domain.selection.membership import TrackMembership
from quant_workbench.domain.strategy import parse_strategy_config

PERIODS = tuple(
    date(year, month, day)
    for year in range(2020, 2024)
    for month, day in ((3, 31), (6, 30), (9, 30), (12, 31))
)
QUARTER_FRACTION = {3: 0.25, 6: 0.50, 9: 0.75, 12: 1.0}

STRATEGY = parse_strategy_config(
    {
        "strategy_id": "overlay_test",
        "version": "1",
        "name": "overlay test",
        "tracks": {
            "layers": {"core": 1.0, "sub_core": 0.0, "indirect": 0.0},
            "constraints": {
                "core_total_min": 0.6,
                "core_total_max": 1.0,
                "single_track_max": 1.0,
                "min_holdings_per_track": 3,
                "allow_non_track_assets": False,
            },
            "items": [
                {
                    "track_id": "semiconductor_equipment",
                    "name": "半导体设备与材料",
                    "tier": "core",
                }
            ],
        },
        "scoring": {
            "dimensions": {
                "profit_quality": 0.25,
                "growth": 0.25,
                "valuation": 0.25,
                "risk_resilience": 0.25,
            }
        },
        "portfolio": {
            "method": "equal",
            "top_n": 8,
            "score_exponent": 1.0,
            "purity_exponent": 1.0,
            "cash_buffer": 0.0,
            "max_stock_weight": 0.50,
        },
    }
)


def _price(index: int, offset: int) -> float:
    if index == 0:
        return 10.0 * (1.0 + 0.004 * offset)
    if index == 1:
        return 10.0 * (1.0 + 0.003 * offset)
    if index == 2:
        return 10.0 + 4.0 * math.sin(offset / 10.0)
    if index == 3:
        return 10.0 + 3.0 * math.sin(offset / 8.0 + 1.0)
    if index == 4:
        return 10.0 + 0.0005 * offset
    if index == 5:
        return 10.0 - 0.0002 * offset
    if index == 6:
        return 8.0 + 0.0003 * offset
    return 8.0 - 0.0002 * offset


def _repo(tmp_path) -> SqliteRepository:
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    ids = [f"68800{index}.SH" for index in range(1, 9)]
    repo.upsert_instruments(
        [
            Instrument(
                instrument_id=instrument_id,
                name=f"测试{index}",
                exchange=Exchange.SH,
            )
            for index, instrument_id in enumerate(ids)
        ]
    )
    repo.replace_track_memberships(
        [
            TrackMembership(
                instrument_id=instrument_id,
                track_id="semiconductor_equipment",
                tier="core",
                business_exposure=1.0,
                confidence=1.0,
            )
            for instrument_id in ids
        ]
    )

    days = pd.bdate_range("2020-01-01", "2024-01-31")
    bars: list[PriceBar] = []
    fundamentals: list[FundamentalRecord] = []
    disclosures: list[DisclosureRecord] = []
    for index, instrument_id in enumerate(ids):
        for offset, day in enumerate(days):
            close = _price(index, offset)
            bars.append(
                PriceBar(
                    instrument_id=instrument_id,
                    trade_date=day.date(),
                    open=close,
                    high=close * 1.02,
                    low=close * 0.98,
                    close=close,
                    preclose=close,
                    volume=1000,
                    amount=close * 1000,
                    source="test",
                )
            )
        for period in PERIODS:
            eps = QUARTER_FRACTION[period.month]
            for metric, value in (
                ("eps", eps),
                ("bps", 5.0),
                ("roe", 15.0),
                ("gross_margin", 35.0),
                ("revenue_yoy", 20.0),
                ("net_profit_yoy", 18.0),
                ("ocfps", 1.2),
            ):
                fundamentals.append(
                    FundamentalRecord(
                        instrument_id=instrument_id,
                        report_period=period,
                        metric=metric,
                        value=value,
                        unit=METRIC_UNITS[metric],
                    )
                )
            actual = period + timedelta(days=30)
            disclosures.append(
                DisclosureRecord(
                    instrument_id=instrument_id,
                    report_period=period,
                    actual_disclosure=actual,
                    available_datetime=datetime.combine(
                        actual + timedelta(days=1), time.min
                    ),
                )
            )
    repo.upsert_prices(bars)
    repo.upsert_fundamentals(fundamentals)
    repo.upsert_disclosure(disclosures)
    return repo


def test_overlay_whatif_runs_variants_and_counts_exclusions(tmp_path):
    repo = _repo(tmp_path)
    result = run_overlay_whatif(
        repo,
        STRATEGY,
        date(2022, 1, 1),
        date(2023, 12, 31),
        benchmark_code=None,
    )

    labels = [row.label for row in result.rows]
    assert labels == [
        "基线",
        "极端估值剔除",
        "极端估值减半",
        "下行波动门槛",
        "估值+波动叠加",
    ]
    baseline = result.rows[0]
    assert baseline.affected_events == 0
    assert baseline.annualized_return is not None
    assert result.rebalances >= 4
    assert result.rows[1].affected_events > 0
    assert result.rows[2].affected_events > 0
    assert result.rows[3].affected_events > 0
    assert result.rows[4].affected_events >= max(
        result.rows[1].affected_events, result.rows[3].affected_events
    )
    for row in result.rows:
        assert row.max_drawdown is not None
        assert row.annualized_turnover is not None
    assert result.takeaway


def test_downside_validation_has_rolling_and_split_rows(tmp_path):
    repo = _repo(tmp_path)
    result = run_overlay_whatif(
        repo,
        STRATEGY,
        date(2022, 1, 1),
        date(2023, 12, 31),
        benchmark_code=None,
        variant_labels=("下行波动门槛",),
        include_slices=True,
    )

    assert [row.label for row in result.rows] == ["基线", "下行波动门槛"]
    assert len(result.rolling_rows) >= 2
    assert len(result.split_rows) == 3
    assert result.verdict
    for row in result.rolling_rows + result.split_rows:
        assert row["delta_annualized"] is not None
        assert row["delta_max_drawdown"] is not None
        assert row["baseline_annualized"] is not None
        assert row["gate_annualized"] is not None
