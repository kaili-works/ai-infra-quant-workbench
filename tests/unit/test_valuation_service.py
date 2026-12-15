"""估值风险诊断：PE/PB 历史分位与组合暴露。"""

from __future__ import annotations

import csv
import math
from datetime import date, datetime, time, timedelta

import pandas as pd
import pytest

from quant_workbench.application.valuation_service import compute_valuation_risk
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.disclosure import DisclosureRecord
from quant_workbench.data.schemas.fundamentals import METRIC_UNITS, FundamentalRecord
from quant_workbench.data.schemas.instruments import Exchange, Instrument
from quant_workbench.data.schemas.prices import PriceBar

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
    date(2023, 3, 31),
    date(2023, 6, 30),
    date(2023, 9, 30),
    date(2023, 12, 31),
)
QUARTER_FRACTION = {3: 0.25, 6: 0.50, 9: 0.75, 12: 1.0}


def _repo(tmp_path) -> tuple[SqliteRepository, str]:
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    ids = [f"68800{index}.SH" for index in range(1, 5)]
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

    days = pd.bdate_range("2020-06-01", "2024-01-31")
    bars: list[PriceBar] = []
    fundamentals: list[FundamentalRecord] = []
    disclosures: list[DisclosureRecord] = []
    for index, instrument_id in enumerate(ids):
        for offset, day in enumerate(days):
            if index == 0:
                close = 8.0 * (1.0 + 0.0015 * offset)
            elif index == 1:
                close = 12.0 * (1.0 - 0.0005 * offset)
            elif index == 2:
                close = 10.0 + 3.0 * math.sin(2.0 * math.pi * offset / len(days))
            else:
                close = 10.0 + 2.0 * math.cos(2.0 * math.pi * offset / len(days))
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
        for period in PERIODS:
            eps = QUARTER_FRACTION[period.month]
            for metric, value in (("eps", eps), ("bps", 5.0)):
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

    out_dir = tmp_path / "selection"
    out_dir.mkdir()
    with (out_dir / "candidates.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "instrument_id",
                "name",
                "track_id",
                "tier",
                "purity",
                "score",
                "coverage",
                "weight",
            ]
        )
        for index, instrument_id in enumerate(ids):
            writer.writerow(
                [
                    instrument_id,
                    f"测试{index}",
                    "semiconductor_equipment",
                    "core",
                    "0.9",
                    "0.8",
                    "0.9",
                    f"{0.25:.6f}",
                ]
            )
    repo.save_research_run(
        run_id="sel_test",
        run_type="selection",
        status="completed",
        strategy_id="test",
        strategy_version="1",
        start_date="2023-12-29",
        end_date="2023-12-29",
        config_json="{}",
        summary_json="{}",
        output_dir=str(out_dir),
    )
    return repo, str(out_dir)


def test_valuation_risk_percentiles(tmp_path):
    repo, _ = _repo(tmp_path)
    result = compute_valuation_risk(
        repo,
        selection_run_id="sel_test",
        as_of=date(2023, 12, 29),
        min_observations=8,
    )

    assert len(result.rows) == 4
    assert result.total_weight == pytest.approx(1.0)
    assert result.covered_weight == pytest.approx(1.0)
    for item in result.rows:
        assert item.pe_observations >= 8
        assert item.pb_observations >= 8
        assert item.pe_percentile is not None
        assert item.pb_percentile is not None

    rising = next(item for item in result.rows if item.instrument_id == "688001.SH")
    falling = next(item for item in result.rows if item.instrument_id == "688002.SH")
    assert rising.flag == "extreme"
    assert rising.pe_percentile >= 0.9
    assert falling.flag == "normal"
    assert falling.pe_percentile <= 0.1
    assert result.high_valuation_weight is not None
    assert 0.25 <= result.high_valuation_weight <= 0.50
    assert result.extreme_valuation_weight >= 0.25
    assert result.pe_weighted_percentile is not None
    assert 0.0 < result.pe_weighted_percentile < 1.0
    assert result.alerts


def test_valuation_risk_rejects_bad_runs(tmp_path):
    repo, _ = _repo(tmp_path)
    with pytest.raises(ValueError, match="选股运行不存在"):
        compute_valuation_risk(repo, selection_run_id="missing")
