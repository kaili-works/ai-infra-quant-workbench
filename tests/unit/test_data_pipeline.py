"""仓储、质量检查与快照。"""

from __future__ import annotations

from datetime import date, datetime

import pandas as pd

from quant_workbench.data.quality import check_disclosure, check_instruments, summarize
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.disclosure import DisclosureRecord
from quant_workbench.data.schemas.instruments import Exchange, Instrument
from quant_workbench.data.snapshots import create_snapshot, list_snapshots, load_manifest


def _instrument(**overrides) -> Instrument:
    payload = {
        "instrument_id": "600000.SH",
        "name": "浦发银行",
        "exchange": Exchange.SH,
        "list_date": date(1999, 11, 10),
        "source": "test",
    }
    payload.update(overrides)
    return Instrument(**payload)


def _record(**overrides) -> DisclosureRecord:
    payload = {
        "instrument_id": "600000.SH",
        "report_period": date(2024, 9, 30),
        "actual_disclosure": date(2024, 10, 31),
        "available_datetime": datetime(2024, 11, 1, 0, 0),
        "source": "test",
    }
    payload.update(overrides)
    return DisclosureRecord(**payload)


def test_repository_roundtrip_and_upsert(tmp_path):
    repo = SqliteRepository(tmp_path / "q.db")
    repo.init_schema()

    assert repo.upsert_instruments([_instrument()]) == 1
    assert repo.count("instrument") == 1

    repo.upsert_instruments([_instrument(name="浦发银行更新")])
    frame = repo.load_instruments()

    assert repo.count("instrument") == 1
    assert frame.iloc[0]["name"] == "浦发银行更新"


def test_repository_disclosure_roundtrip(tmp_path):
    repo = SqliteRepository(tmp_path / "q.db")
    repo.init_schema()
    repo.upsert_instruments([_instrument()])
    repo.upsert_disclosure([_record()])

    frame = repo.load_disclosure()
    assert len(frame) == 1
    assert frame.iloc[0]["report_period"] == "2024-09-30"
    assert frame.iloc[0]["available_datetime"] == "2024-11-01T00:00:00"


def test_quality_detects_duplicates_and_missing_dates():
    issues = check_instruments(
        [
            _instrument(),
            _instrument(name="重复"),
            _instrument(instrument_id="000001.SZ", exchange=Exchange.SZ, list_date=None),
        ]
    )
    summary = summarize(issues)

    assert summary["error"] >= 1
    assert summary["warning"] >= 1
    assert {issue.code for issue in issues} >= {"duplicate_id", "missing_list_date"}


def test_quality_flags_low_disclosure_coverage():
    ids = {f"{i:06d}.SH" for i in range(600000, 600010)}
    issues = check_disclosure([_record()], ids)

    assert any(issue.code == "low_coverage" for issue in issues)


def test_sync_watermark_roundtrip_allows_resume(tmp_path):
    repo = SqliteRepository(tmp_path / "q.db")
    repo.init_schema()

    repo.mark_synced("prices", ["600000.SH", "000001.SZ"], "2024-12-31")
    marks = repo.sync_watermarks("prices")

    assert marks == {"600000.SH": "2024-12-31", "000001.SZ": "2024-12-31"}

    repo.mark_synced("prices", ["600000.SH"], "2025-12-31")
    assert repo.sync_watermarks("prices")["600000.SH"] == "2025-12-31"


def test_snapshot_writes_parquet_and_manifest(tmp_path):
    datasets = {
        "instrument": pd.DataFrame(
            {
                "instrument_id": ["600000.SH"],
                "name": ["浦发银行"],
                "list_date": ["1999-11-10"],
            }
        )
    }

    manifest = create_snapshot(tmp_path, "data", datasets, [])

    snapshot_dir = tmp_path / manifest.snapshot_id
    assert (snapshot_dir / "instrument.parquet").is_file()
    assert (snapshot_dir / "manifest.json").is_file()
    assert manifest.quality == {"error": 0, "warning": 0}

    reloaded = load_manifest(tmp_path, manifest.snapshot_id)
    assert reloaded.datasets["instrument"]["rows"] == 1
    assert list_snapshots(tmp_path)[0].snapshot_id == manifest.snapshot_id
