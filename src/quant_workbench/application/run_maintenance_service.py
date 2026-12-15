"""历史运行维护：归档、恢复与批量清理。

默认只做归档（archived_at），页面下拉不再展示；物理删除需要显式选择
delete 模式并加 --apply，且会跳过被跟踪档案或报告计划引用的运行。
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Iterable

from ..data.repositories.sqlite_repo import SqliteRepository


@dataclass(frozen=True)
class PruneCandidate:
    run_id: str
    run_type: str
    status: str
    created_at: str
    output_dir: str


@dataclass(frozen=True)
class PrunePlan:
    mode: str
    candidates: tuple[PruneCandidate, ...]
    skipped: tuple[dict[str, str], ...]


def build_prune_plan(
    repository: SqliteRepository,
    *,
    keep: int = 20,
    run_types: Iterable[str] = (),
    before: date | None = None,
    status: str | None = None,
    mode: str = "archive",
) -> PrunePlan:
    """按类型保留最近 N 条，其余进入候选；被引用的运行跳过。"""
    if mode not in {"archive", "delete"}:
        raise ValueError("mode 只能是 archive 或 delete")
    wanted = {item for item in run_types if item}
    frame = repository.load_research_runs(limit=1_000_000, include_archived=True)
    referenced = repository.load_referenced_run_ids()
    rows = frame.to_dict("records")
    if mode == "archive":
        rows = [row for row in rows if not row.get("archived_at")]
    if wanted:
        rows = [row for row in rows if row["run_type"] in wanted]
    if status:
        rows = [row for row in rows if row["status"] == status]
    if before is not None:
        cutoff = before.isoformat()
        rows = [row for row in rows if str(row["created_at"])[:10] < cutoff]

    by_type: dict[str, list[dict]] = {}
    for row in rows:
        by_type.setdefault(str(row["run_type"]), []).append(row)

    candidates: list[PruneCandidate] = []
    skipped: list[dict[str, str]] = []
    for run_type, group in by_type.items():
        group.sort(key=lambda row: str(row["created_at"]), reverse=True)
        for row in group[max(0, keep) :]:
            run_id = str(row["run_id"])
            if run_id in referenced:
                skipped.append(
                    {
                        "run_id": run_id,
                        "run_type": run_type,
                        "reason": "被跟踪档案或报告计划引用，不能归档或删除",
                    }
                )
                continue
            candidates.append(
                PruneCandidate(
                    run_id=run_id,
                    run_type=run_type,
                    status=str(row["status"]),
                    created_at=str(row["created_at"]),
                    output_dir=str(row["output_dir"] or ""),
                )
            )
    candidates.sort(key=lambda item: (item.run_type, item.created_at), reverse=True)
    return PrunePlan(mode=mode, candidates=tuple(candidates), skipped=tuple(skipped))


def apply_prune_plan(
    repository: SqliteRepository,
    plan: PrunePlan,
    *,
    apply: bool = False,
    keep_output: bool = False,
) -> list[str]:
    """执行归档或删除；apply=False 时只返回计划动作。"""
    actions: list[str] = []
    for item in plan.candidates:
        if not apply:
            actions.append(f"PLAN {plan.mode} {item.run_id} {item.run_type}")
            continue
        if plan.mode == "archive":
            repository.set_run_archived(item.run_id, True)
            actions.append(f"ARCHIVED {item.run_id} {item.run_type}")
            continue
        repository.delete_research_run(item.run_id)
        if not keep_output:
            _remove_output(item.output_dir)
        actions.append(f"DELETED {item.run_id} {item.run_type}")
    return actions


def set_run_archived(
    repository: SqliteRepository, run_id: str, archived: bool
) -> bool:
    """归档或恢复单次运行；运行不存在时返回 False。"""
    if repository.load_research_run(run_id) is None:
        return False
    repository.set_run_archived(run_id, archived)
    return True


def _remove_output(output_dir: str) -> None:
    if not output_dir:
        return
    path = Path(output_dir).resolve()
    if "output" not in {part.lower() for part in path.parts}:
        return
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
