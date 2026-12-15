"""景气度看板：赛道聚合、估值分位、动量成交额、人工观察与归档（M4-4H）。"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pandas as pd
import pytest

from quant_workbench.application.prosperity_service import (
    add_prosperity_note,
    compute_prosperity,
    run_prosperity_and_archive,
)
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.disclosure import DisclosureRecord
from quant_workbench.data.schemas.fundamentals import METRIC_UNITS, FundamentalRecord
from quant_workbench.data.schemas.instruments import Exchange, Instrument
from quant_workbench.data.schemas.prices import PriceBar
from quant_workbench.domain.selection.membership import TrackMembership
from quant_workbench.domain.strategy import TrackTier
from quant_workbench.infrastructure.config import load_strategy_config

AS_OF = date(2026, 12, 9)
REPORT_PERIODS = (
    date(2025, 3, 31),
    date(2025, 6, 30),
    date(2025, 9, 30),
    date(2025, 12, 31),
    date(2026, 3, 31),
    date(2026, 6, 30),
    date(2026, 9, 30),
)
TRACK_MEMBERS = {
    "semiconductor_equipment": (TrackTier.CORE, ["688001.SH", "688002.SH", "688003.SH"]),
    "optical_module": (TrackTier.CORE, ["300101.SZ", "300102.SZ", "300103.SZ"]),
    "idc_compute": (TrackTier.SUB_CORE, ["000101.SZ", "000102.SZ", "000103.SZ"]),
    "power_cooling": (TrackTier.INDIRECT, ["002101.SZ", "002102.SZ", "002103.SZ"]),
}


def _repo(tmp_path, default_config_path) -> SqliteRepository:
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()

    instruments = []
    memberships = []
    for index, (track_id, (tier, members)) in enumerate(TRACK_MEMBERS.items()):
        for member_index, instrument_id in enumerate(members):
            exchange = Exchange.SH if instrument_id.endswith("SH") else Exchange.SZ
            instruments.append(
                Instrument(
                    instrument_id=instrument_id,
                    name=f"测试{index}{member_index}",
                    exchange=exchange,
                )
            )
            memberships.append(
                TrackMembership(
                    instrument_id=instrument_id,
                    track_id=track_id,
                    tier=tier,
                    business_exposure=0.9,
                    confidence=0.9,
                )
            )
    repo.upsert_instruments(instruments)
    repo.replace_track_memberships(memberships)

    days = pd.bdate_range("2025-01-02", AS_OF)
    bars = []
    fundamentals = []
    disclosures = []
    for index, (track_id, (_, members)) in enumerate(TRACK_MEMBERS.items()):
        track_amount = 4_000_000.0 - index * 1_000_000.0
        for member_index, instrument_id in enumerate(members):
            start = 10.0 + member_index
            step = 1.0016 - index * 0.0002
            for offset, day in enumerate(days):
                close = start * (step**offset)
                bars.append(
                    PriceBar(
                        instrument_id=instrument_id,
                        trade_date=day.date(),
                        open=close,
                        high=close,
                        low=close,
                        close=close,
                        volume=1000,
                        amount=track_amount / 3,
                    )
                )
            for period_index, period in enumerate(REPORT_PERIODS):
                for metric, value in (
                    ("revenue_yoy", 30.0 + index),
                    ("net_profit_yoy", 20.0 + index),
                    ("gross_margin", 40.0 + period_index * 0.2),
                    ("roe", 15.0),
                    ("eps", 1.0 + period_index * 0.1),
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


def test_compute_prosperity_aggregates_each_track(tmp_path, default_config_path):
    repo = _repo(tmp_path, default_config_path)
    strategy = load_strategy_config(default_config_path)

    board = compute_prosperity(repo, strategy, AS_OF)
    assert board.as_of == AS_OF
    assert len(board.tracks) == 4
    assert board.price_date
    semi = board.tracks[0]
    assert semi.track_id == "semiconductor_equipment"
    assert semi.members == 3
    assert semi.revenue_yoy == pytest.approx(30.0)
    assert semi.net_profit_yoy == pytest.approx(20.0)
    assert semi.gross_margin == pytest.approx(40.0 + 6 * 0.2)
    assert semi.gross_margin_delta == pytest.approx(0.2)
    assert semi.momentum_20d is not None and semi.momentum_20d > 0
    assert semi.momentum_60d is not None and semi.momentum_60d > 0
    assert semi.turnover_share == pytest.approx(0.4, rel=0.05)
    assert semi.valuation_percentile is not None
    assert 0.0 <= semi.valuation_percentile <= 1.0
    assert semi.crowding is not None
    assert board.notes_count == 0


def test_manual_notes_appear_in_board_and_archive(tmp_path, default_config_path):
    repo = _repo(tmp_path, default_config_path)
    strategy = load_strategy_config(default_config_path)

    with pytest.raises(ValueError):
        add_prosperity_note(
            repo,
            strategy,
            track_id="unknown_track",
            item="产品价格",
            as_of=AS_OF,
            value=100,
        )
    with pytest.raises(ValueError):
        add_prosperity_note(
            repo,
            strategy,
            track_id="optical_module",
            item="未知项目",
            as_of=AS_OF,
        )

    note = add_prosperity_note(
        repo,
        strategy,
        track_id="optical_module",
        item="产品价格",
        as_of=AS_OF,
        value=125.5,
        unit="元",
        source="行业调研",
        note="环比小幅回升",
    )
    assert repo.count("prosperity_note") == 1
    board = compute_prosperity(repo, strategy, AS_OF)
    assert board.notes_count == 1
    optical = next(item for item in board.tracks if item.track_id == "optical_module")
    assert optical.notes[0]["item"] == "产品价格"
    assert optical.notes[0]["value"] == pytest.approx(125.5)

    outcome = run_prosperity_and_archive(
        repo,
        strategy,
        AS_OF,
        out_root=tmp_path / "prosperity",
    )
    assert outcome.status == "completed"
    for name in ("report.md", "prosperity.json", "tracks.csv", "notes.csv"):
        assert (outcome.out_dir / name).is_file()
    record = repo.load_research_run(outcome.run_id)
    assert record is not None
    assert record["run_type"] == "prosperity"
    report = (outcome.out_dir / "report.md").read_text(encoding="utf-8")
    assert "赛道景气度" in report
    assert "产品价格" in report
    assert note.note_id in (outcome.out_dir / "notes.csv").read_text(encoding="utf-8")
