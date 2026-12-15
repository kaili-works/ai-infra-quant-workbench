from __future__ import annotations

from pathlib import Path

from quant_workbench.application.run_maintenance_service import (
    apply_prune_plan,
    build_prune_plan,
    set_run_archived,
)
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository


def _repo(tmp_path: Path) -> SqliteRepository:
    repo = SqliteRepository(tmp_path / "runs.db")
    repo.init_schema()
    return repo


def _add_run(
    repo: SqliteRepository,
    run_id: str,
    run_type: str,
    *,
    created_at: str,
    status: str = "completed",
    output_dir: Path | None = None,
) -> None:
    repo.save_research_run(
        run_id=run_id,
        run_type=run_type,
        status=status,
        strategy_id="test",
        strategy_version="0.1.0",
        start_date="2026-01-01",
        end_date="2026-02-01",
        config_json="{}",
        summary_json="{}",
        output_dir=str(output_dir or ""),
    )
    with repo._connect() as connection:
        connection.execute(
            "UPDATE research_run SET created_at = ? WHERE run_id = ?",
            (created_at, run_id),
        )


def test_archive_hides_run_from_default_list(tmp_path):
    repo = _repo(tmp_path)
    _add_run(repo, "sel_1", "selection", created_at="2026-01-01T00:00:00")
    _add_run(repo, "sel_2", "selection", created_at="2026-01-02T00:00:00")

    assert set_run_archived(repo, "sel_1", True) is True

    visible = repo.load_research_runs()
    assert visible["run_id"].tolist() == ["sel_2"]

    all_runs = repo.load_research_runs(include_archived=True)
    assert set(all_runs["run_id"]) == {"sel_1", "sel_2"}
    archived = all_runs.set_index("run_id").loc["sel_1"]
    assert archived["archived_at"]

    assert set_run_archived(repo, "sel_1", False) is True
    assert set(repo.load_research_runs()["run_id"]) == {"sel_1", "sel_2"}


def test_prune_keeps_latest_per_type_and_archives_rest(tmp_path):
    repo = _repo(tmp_path)
    for index in range(3):
        _add_run(
            repo,
            f"bt_{index}",
            "backtest",
            created_at=f"2026-01-0{index + 1}T00:00:00",
        )
    for index in range(2):
        _add_run(
            repo,
            f"sel_{index}",
            "selection",
            created_at=f"2026-02-0{index + 1}T00:00:00",
        )

    plan = build_prune_plan(repo, keep=1)
    assert {item.run_id for item in plan.candidates} == {
        "bt_0",
        "bt_1",
        "sel_0",
    }
    assert plan.skipped == ()

    actions = apply_prune_plan(repo, plan, apply=True)
    assert len(actions) == 3
    visible = repo.load_research_runs()
    assert set(visible["run_id"]) == {"bt_2", "sel_1"}


def test_archive_mode_is_idempotent(tmp_path):
    repo = _repo(tmp_path)
    for index in range(3):
        _add_run(
            repo,
            f"bt_{index}",
            "backtest",
            created_at=f"2026-01-0{index + 1}T00:00:00",
        )

    first = build_prune_plan(repo, keep=1)
    apply_prune_plan(repo, first, apply=True)

    second = build_prune_plan(repo, keep=1)
    assert second.candidates == ()


def test_prune_skips_referenced_run(tmp_path):
    repo = _repo(tmp_path)
    _add_run(repo, "sel_old", "selection", created_at="2026-01-01T00:00:00")
    _add_run(repo, "sel_new", "selection", created_at="2026-01-02T00:00:00")
    with repo._connect() as connection:
        connection.execute(
            "INSERT INTO tracking_profile "
            "(profile_id, name, start_date, mode, notional, last_run_id, updated_at) "
            "VALUES ('p1', '测试', '2026-01-01', 'hybrid', 1000000, 'sel_old', '2026-01-02')"
        )

    plan = build_prune_plan(repo, keep=0)
    assert {item.run_id for item in plan.candidates} == {"sel_new"}
    assert [item["run_id"] for item in plan.skipped] == ["sel_old"]
    assert "引用" in plan.skipped[0]["reason"]


def test_delete_mode_removes_row_and_output_dir(tmp_path):
    repo = _repo(tmp_path)
    output_dir = tmp_path / "output" / "bt_old"
    output_dir.mkdir(parents=True)
    (output_dir / "metrics.json").write_text("{}", encoding="utf-8")
    _add_run(
        repo,
        "bt_old",
        "backtest",
        created_at="2026-01-01T00:00:00",
        output_dir=output_dir,
    )

    plan = build_prune_plan(repo, keep=0, mode="delete")
    apply_prune_plan(repo, plan, apply=True)

    assert repo.load_research_run("bt_old") is None
    assert not output_dir.exists()
