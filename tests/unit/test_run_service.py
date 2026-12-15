"""运行编排：失败可追溯、重试生成新运行（M3）。"""

from __future__ import annotations

import json
from datetime import date

import pandas as pd
import pytest

from quant_workbench.application.run_service import (
    execute_selection_run,
    latest_snapshot_id,
    retry_run,
)
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.snapshots import create_snapshot
from quant_workbench.infrastructure.config import load_strategy_config


def _repo(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    return repo


def test_selection_run_records_notional(tmp_path, default_config_path, monkeypatch):
    from quant_workbench.application import run_service
    from quant_workbench.application.research_service import SelectionResult
    from quant_workbench.domain.selection.membership import TrackMembership

    repo = _repo(tmp_path)
    strategy = load_strategy_config(default_config_path)
    track_id = strategy.tracks.items[0].track_id
    code = "600000.SH"
    fake = SelectionResult(
        as_of=date(2026, 12, 1),
        report_periods={code: "2026Q3"},
        scores={code: 0.9},
        dimension_scores={},
        coverage={code: 1.0},
        memberships={
            code: TrackMembership(
                instrument_id=code,
                track_id=track_id,
                tier="core",
                business_exposure=0.9,
                confidence=0.9,
            )
        },
        exclusions={},
    )
    monkeypatch.setattr(run_service, "run_selection", lambda *args, **kw: fake)

    outcome = execute_selection_run(
        repo,
        strategy,
        date(2026, 12, 1),
        tmp_path / "selections",
        snapshot_dir=tmp_path / "snapshots",
        notional=250_000.0,
    )

    assert outcome.status == "completed", outcome.error
    summary = json.loads(repo.load_research_run(outcome.run_id)["summary_json"])
    assert summary["notional"] == pytest.approx(250_000.0)
    assert "250,000" in (outcome.out_dir / "run.log").read_text(encoding="utf-8")


def test_failed_selection_is_recorded_with_log(tmp_path, default_config_path):
    repo = _repo(tmp_path)
    strategy = load_strategy_config(default_config_path)

    outcome = execute_selection_run(
        repo,
        strategy,
        date(2026, 12, 1),
        tmp_path / "selections",
        snapshot_dir=tmp_path / "snapshots",
    )

    assert outcome.status == "failed"
    assert "没有可评分标的" in (outcome.error or "")
    assert (outcome.out_dir / "run.log").is_file()
    record = repo.load_research_run(outcome.run_id)
    assert record is not None
    assert record["status"] == "failed"
    assert record["error_message"]
    assert record["log_path"].endswith("run.log")
    assert record["started_at"]
    assert record["finished_at"]


def test_retry_creates_new_run_id(tmp_path, default_config_path):
    repo = _repo(tmp_path)
    strategy = load_strategy_config(default_config_path)
    first = execute_selection_run(
        repo,
        strategy,
        date(2026, 12, 1),
        tmp_path / "selections",
        snapshot_dir=tmp_path / "snapshots",
    )

    retried = retry_run(
        repo,
        first.run_id,
        out_root=tmp_path / "retry",
        snapshot_dir=tmp_path / "snapshots",
    )

    assert retried.run_id != first.run_id
    assert retried.status == "failed"
    assert repo.load_research_run(retried.run_id) is not None


def test_retry_unknown_run_raises(tmp_path):
    repo = _repo(tmp_path)
    with pytest.raises(ValueError):
        retry_run(repo, "missing")


def test_latest_snapshot_id_returns_newest(tmp_path):
    create_snapshot(tmp_path, "data", {"instrument": pd.DataFrame({"a": [1]})}, [])
    create_snapshot(tmp_path, "data", {"instrument": pd.DataFrame({"a": [1, 2]})}, [])

    snapshot_id = latest_snapshot_id(tmp_path)

    assert snapshot_id is not None
    assert (tmp_path / snapshot_id / "manifest.json").is_file()
