"""raw 去重与本地存储清理（M4 维护）。"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd

from quant_workbench.application.storage_service import (
    clean_caches,
    prune_raw,
    prune_snapshots,
    scan_storage,
)
from quant_workbench.data.adapters.base import RawStore


def test_raw_store_dedupes_identical_frames(tmp_path):
    store = RawStore(tmp_path / "raw")
    frame = pd.DataFrame({"code": ["600000"]})

    first = store.save_frame("akshare.demo", frame)
    second = store.save_frame("akshare.demo", frame)

    assert first == second
    assert len(list((tmp_path / "raw" / "akshare.demo").iterdir())) == 1


def test_raw_store_keeps_different_frames(tmp_path):
    store = RawStore(tmp_path / "raw")

    store.save_frame("akshare.demo", pd.DataFrame({"code": ["600000"]}))
    store.save_frame("akshare.demo", pd.DataFrame({"code": ["600001"]}))

    assert len(list((tmp_path / "raw" / "akshare.demo").iterdir())) == 2


def test_prune_raw_dry_run_then_apply(tmp_path):
    directory = tmp_path / "raw" / "source"
    directory.mkdir(parents=True)
    for index in range(3):
        path = directory / f"2026010{index}T000000_abcd{index}.csv"
        path.write_text("x", encoding="utf-8")
        os.utime(path, (1_700_000_000 + index, 1_700_000_000 + index))

    dry = prune_raw(tmp_path / "raw", keep_per_source=1, apply=False)
    assert dry.deleted_files == 2
    assert len(list(directory.iterdir())) == 3

    applied = prune_raw(tmp_path / "raw", keep_per_source=1, apply=True)
    assert applied.deleted_files == 2
    remaining = list(directory.iterdir())
    assert len(remaining) == 1
    assert remaining[0].name.endswith("abcd2.csv")


def _make_snapshot(root: Path, index: int) -> Path:
    snapshot_id = f"data_2026010{index}T000000_abc{index}"
    directory = root / snapshot_id
    directory.mkdir(parents=True)
    created = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=index)
    (directory / "manifest.json").write_text(
        json.dumps(
            {
                "snapshot_id": snapshot_id,
                "name": "data",
                "created_at": created.isoformat(),
                "datasets": {},
                "quality": {"error": 0, "warning": 0},
                "schema_version": "1",
            }
        ),
        encoding="utf-8",
    )
    (directory / "data.parquet").write_bytes(b"x")
    return directory


def test_prune_snapshots_keeps_latest_and_protected(tmp_path):
    root = tmp_path / "snapshots"
    oldest = _make_snapshot(root, 0)
    middle = _make_snapshot(root, 1)
    newest = _make_snapshot(root, 2)

    result = prune_snapshots(
        root, keep_per_name=1, apply=False, protected_ids={oldest.name}
    )
    assert result.deleted_files == 2
    assert middle.is_dir() and newest.is_dir()

    applied = prune_snapshots(
        root, keep_per_name=1, apply=True, protected_ids={oldest.name}
    )
    assert applied.removed_dirs == 1
    assert oldest.is_dir()
    assert newest.is_dir()
    assert not middle.is_dir()


def test_clean_caches_removes_pycache_and_pytest_cache(tmp_path):
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "a.pyc").write_bytes(b"x")
    (tmp_path / ".pytest_cache").mkdir()
    (tmp_path / ".pytest_cache" / "state").write_text("x", encoding="utf-8")

    result = clean_caches(tmp_path, apply=True)

    assert result.removed_dirs == 2
    assert not (tmp_path / "__pycache__").exists()
    assert not (tmp_path / ".pytest_cache").exists()


def test_scan_storage_counts_files(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x.txt").write_text("abc", encoding="utf-8")

    stats = scan_storage(tmp_path)

    assert stats["files"] == 1
    assert stats["bytes"] == 3
    assert stats["directories"] >= 1
