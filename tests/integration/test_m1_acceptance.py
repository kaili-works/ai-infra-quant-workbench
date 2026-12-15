"""M1 数据层验收测试（不依赖网络）。

覆盖：离线重建、退市保留、时点公告、失败不破坏既有快照。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from quant_workbench.data.repositories.sqlite_repo import (
    SqliteRepository,
    disclosure_models,
    instrument_models,
)
from quant_workbench.data.schemas.disclosure import DisclosureRecord
from quant_workbench.data.schemas.instruments import Exchange, Instrument, SecurityStatus
from quant_workbench.data.snapshots import create_snapshot, load_manifest


def _instrument(instrument_id: str, name: str, **overrides) -> Instrument:
    code, _, exchange = instrument_id.partition(".")
    payload = {
        "instrument_id": instrument_id,
        "name": name,
        "exchange": Exchange(exchange),
        "list_date": date(2000, 1, 1),
        "source": "test",
    }
    payload.update(overrides)
    return Instrument(**payload)


def _disclosure(instrument_id: str, actual: date) -> DisclosureRecord:
    available = datetime(actual.year, actual.month, actual.day) + timedelta(days=1)
    return DisclosureRecord(
        instrument_id=instrument_id,
        report_period=date(2024, 9, 30),
        actual_disclosure=actual,
        available_datetime=available,
        source="test",
    )


def test_snapshot_can_rebuild_database_offline(tmp_path):
    source = SqliteRepository(tmp_path / "source.db")
    source.init_schema()
    source.upsert_instruments(
        [_instrument("600000.SH", "浦发银行"), _instrument("000001.SZ", "平安银行")]
    )
    source.upsert_disclosure([_disclosure("600000.SH", date(2024, 10, 31))])

    manifest = create_snapshot(
        tmp_path / "snapshots",
        "data",
        {
            "instrument": source.load_instruments(),
            "disclosure_date": source.load_disclosure(),
        },
        [],
    )

    snapshot_dir = tmp_path / "snapshots" / manifest.snapshot_id
    rebuilt = SqliteRepository(tmp_path / "rebuilt.db")
    rebuilt.init_schema()

    rebuilt.upsert_instruments(
        instrument_models(pd.read_parquet(snapshot_dir / "instrument.parquet"))
    )
    rebuilt.upsert_disclosure(
        disclosure_models(pd.read_parquet(snapshot_dir / "disclosure_date.parquet"))
    )

    assert rebuilt.count("instrument") == source.count("instrument") == 2
    assert rebuilt.count("disclosure_date") == source.count("disclosure_date") == 1
    assert rebuilt.load_instruments()["name"].tolist() == ["平安银行", "浦发银行"]


def test_current_listing_does_not_remove_delisted(tmp_path):
    repo = SqliteRepository(tmp_path / "q.db")
    repo.init_schema()
    repo.upsert_instruments(
        [
            _instrument("600000.SH", "浦发银行"),
            _instrument(
                "600001.SH",
                "邯郸钢铁",
                delist_date=date(2009, 12, 29),
                status=SecurityStatus.DELISTED,
            ),
        ]
    )

    # 第二轮只同步当前上市名单
    repo.upsert_instruments([_instrument("600000.SH", "浦发银行更新")])

    frame = repo.load_instruments()
    assert set(frame["instrument_id"]) == {"600000.SH", "600001.SH"}
    assert frame.loc[frame["instrument_id"] == "600000.SH", "name"].iloc[0] == "浦发银行更新"


def test_disclosure_as_of_excludes_future_announcements(tmp_path):
    repo = SqliteRepository(tmp_path / "q.db")
    repo.init_schema()
    repo.upsert_disclosure(
        [
            _disclosure("600000.SH", date(2024, 10, 31)),
            _disclosure("000001.SZ", date(2024, 11, 5)),
        ]
    )

    early = repo.load_available_disclosure(datetime(2024, 11, 3))
    late = repo.load_available_disclosure(datetime(2024, 11, 6))

    assert early["instrument_id"].tolist() == ["600000.SH"]
    assert set(late["instrument_id"]) == {"600000.SH", "000001.SZ"}


def test_failed_snapshot_keeps_previous_snapshot(tmp_path):
    root = tmp_path / "snapshots"
    first = create_snapshot(
        root,
        "data",
        {"instrument": pd.DataFrame({"instrument_id": ["600000.SH"]})},
        [],
    )

    with pytest.raises(ValueError, match="至少需要一个数据集"):
        create_snapshot(root, "data", {}, [])

    reloaded = load_manifest(root, first.snapshot_id)
    assert reloaded.snapshot_id == first.snapshot_id
    assert (root / first.snapshot_id / "instrument.parquet").is_file()
