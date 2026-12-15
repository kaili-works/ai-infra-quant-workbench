"""定期计划：到期判断、状态记录与旧数据拒绝（M4-4G）。"""

from __future__ import annotations

from datetime import date

import pytest

from quant_workbench.application.schedule_service import (
    plan_statuses,
    run_plan,
)
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.instruments import Exchange, Instrument
from quant_workbench.data.schemas.prices import PriceBar


def _repo(tmp_path) -> SqliteRepository:
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    repo.upsert_instruments(
        [Instrument(instrument_id="600000.SH", name="测试甲", exchange=Exchange.SH)]
    )
    repo.upsert_prices(
        [
            PriceBar(
                instrument_id="600000.SH",
                trade_date=date(2026, 12, 8),
                open=10,
                high=10,
                low=10,
                close=10,
                volume=1,
                amount=10,
            ),
            PriceBar(
                instrument_id="600000.SH",
                trade_date=date(2026, 12, 9),
                open=10,
                high=10,
                low=10,
                close=10,
                volume=1,
                amount=10,
            ),
        ]
    )
    return repo


def test_plan_due_and_status_record(tmp_path):
    repo = _repo(tmp_path)
    statuses = {item.plan_id: item for item in plan_statuses(repo, date(2026, 12, 9))}
    assert statuses["daily"].due
    assert statuses["weekly"].due
    assert not statuses["rebalance"].due
    assert statuses["daily"].trade_date == "2026-12-09"

    repo.record_schedule_attempt(
        "daily",
        status="success",
        run_id="trk_test",
        data_cutoff="2026-12-09",
        success=True,
        as_of=date(2026, 12, 9),
    )
    statuses = {item.plan_id: item for item in plan_statuses(repo, date(2026, 12, 9))}
    assert not statuses["daily"].due
    assert statuses["daily"].last_success
    assert statuses["daily"].last_status == "success"


def test_run_plan_rejects_stale_data_and_skips_if_not_due(tmp_path):
    repo = _repo(tmp_path)
    stale = run_plan(repo, "daily", as_of=date(2026, 12, 10))
    assert stale["status"] == "failed"
    assert "行情未更新" in stale["error"]

    repo.record_schedule_attempt(
        "daily",
        status="success",
        run_id="trk_test",
        data_cutoff="2026-12-09",
        success=True,
        as_of=date(2026, 12, 9),
    )
    skipped = run_plan(repo, "daily", as_of=date(2026, 12, 9), if_due=True)
    assert skipped["status"] == "skipped"
    with pytest.raises(ValueError):
        run_plan(repo, "unknown", as_of=date(2026, 12, 9))
