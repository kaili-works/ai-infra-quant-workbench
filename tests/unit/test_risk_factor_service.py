"""风险因子诊断：盈利稳定性、下行波动与 IC 计算。"""

from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta

import pandas as pd

from quant_workbench.application.risk_factor_service import run_risk_factor_diagnostics
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.disclosure import DisclosureRecord
from quant_workbench.data.schemas.fundamentals import METRIC_UNITS, FundamentalRecord
from quant_workbench.data.schemas.instruments import Exchange, Instrument
from quant_workbench.data.schemas.prices import PriceBar
from quant_workbench.domain.selection.membership import TrackMembership
from quant_workbench.domain.strategy import TrackTier
from quant_workbench.infrastructure.config import load_strategy_config

PERIODS = (
    date(2020, 3, 31),
    date(2020, 6, 30),
    date(2020, 9, 30),
    date(2020, 12, 31),
    date(2021, 3, 31),
    date(2021, 6, 30),
    date(2021, 9, 30),
    date(2021, 12, 31),
    date(2022, 3, 31),
    date(2022, 6, 30),
    date(2022, 9, 30),
    date(2022, 12, 31),
)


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
                tier=TrackTier.CORE,
                business_exposure=0.9,
                confidence=0.9,
            )
            for instrument_id in ids
        ]
    )
    days = pd.bdate_range("2020-06-01", "2023-12-29")
    bars = []
    fundamentals = []
    disclosures = []
    for index, instrument_id in enumerate(ids):
        for offset, day in enumerate(days):
            close = 10.0 * (
                1.0
                + 0.0003 * offset
                + (0.03 + index * 0.005)
                * math.sin(offset / (18.0 + index * 2.0) + index)
            )
            bars.append(
                PriceBar(
                    instrument_id=instrument_id,
                    trade_date=day.date(),
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    volume=1000,
                    amount=close * 1000,
                )
            )
        for period_index, period in enumerate(PERIODS):
            base = 10.0 + index * 2.0
            swing = (period_index % 3 - 1) * (1.0 + index * 0.5)
            for metric, value in (
                ("revenue_yoy", base + swing),
                ("net_profit_yoy", base * 1.2 + swing),
                ("gross_margin", 30.0),
                ("roe", 12.0),
                ("eps", 1.0),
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


def test_risk_factor_diagnostics(tmp_path, default_config_path):
    repo = _repo(tmp_path)
    strategy = load_strategy_config(default_config_path)
    result = run_risk_factor_diagnostics(
        repo,
        strategy,
        date(2022, 1, 1),
        date(2023, 12, 31),
        frequency="quarterly",
    )
    assert len(result.signal_dates) >= 4
    assert {item.factor_id for item in result.factors} == {
        "earnings_stability",
        "downside_volatility",
    }
    for item in result.factors:
        assert item.coverage > 0
        assert item.observations >= 1
        assert item.ic_mean is not None
        assert item.q1_return is not None
        assert item.q5_return is not None
