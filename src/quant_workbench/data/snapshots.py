"""不可变数据快照（FR-DATA-004）。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from .quality import QualityIssue, summarize

MANIFEST_NAME = "manifest.json"
ISSUES_NAME = "quality_issues.csv"
SCHEMA_VERSION = "1"


@dataclass(frozen=True)
class SnapshotManifest:
    snapshot_id: str
    name: str
    created_at: datetime
    datasets: dict[str, dict[str, Any]]
    quality: dict[str, int]
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "name": self.name,
            "created_at": self.created_at.isoformat(),
            "datasets": self.datasets,
            "quality": self.quality,
            "schema_version": self.schema_version,
        }


def _frame_digest(datasets: dict[str, pd.DataFrame]) -> str:
    digest = hashlib.sha256()
    for name in sorted(datasets):
        frame = datasets[name]
        digest.update(name.encode("utf-8"))
        digest.update(str(frame.shape).encode("utf-8"))
        digest.update(pd.util.hash_pandas_object(frame, index=True).to_numpy().tobytes())
    return digest.hexdigest()[:8]


def create_snapshot(
    root: str | Path,
    name: str,
    datasets: dict[str, pd.DataFrame],
    issues: list[QualityIssue],
) -> SnapshotManifest:
    if not datasets:
        raise ValueError("快照至少需要一个数据集")

    created = datetime.now(UTC).replace(microsecond=0)
    snapshot_id = f"{name}_{created:%Y%m%dT%H%M%S}_{_frame_digest(datasets)}"
    directory = Path(root) / snapshot_id
    directory.mkdir(parents=True, exist_ok=True)

    dataset_meta: dict[str, dict[str, Any]] = {}
    for key, frame in datasets.items():
        path = directory / f"{key}.parquet"
        frame.to_parquet(path, index=False)
        dataset_meta[key] = {
            "path": path.name,
            "rows": int(len(frame)),
            "columns": list(frame.columns),
        }

    issue_rows = [issue.__dict__ for issue in issues]
    if issue_rows:
        pd.DataFrame(issue_rows).to_csv(directory / ISSUES_NAME, index=False, encoding="utf-8-sig")
    else:
        pd.DataFrame(columns=["dataset", "code", "severity", "message", "count"]).to_csv(
            directory / ISSUES_NAME, index=False, encoding="utf-8-sig"
        )

    manifest = SnapshotManifest(
        snapshot_id=snapshot_id,
        name=name,
        created_at=created,
        datasets=dataset_meta,
        quality=summarize(issues),
    )
    (directory / MANIFEST_NAME).write_text(
        json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


def load_manifest(root: str | Path, snapshot_id: str) -> SnapshotManifest:
    path = Path(root) / snapshot_id / MANIFEST_NAME
    if not path.is_file():
        raise FileNotFoundError(f"快照不存在：{path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    return SnapshotManifest(
        snapshot_id=payload["snapshot_id"],
        name=payload["name"],
        created_at=datetime.fromisoformat(payload["created_at"]),
        datasets=payload["datasets"],
        quality=payload["quality"],
        schema_version=payload["schema_version"],
    )


def list_snapshots(root: str | Path) -> list[SnapshotManifest]:
    base = Path(root)
    if not base.is_dir():
        return []
    manifests: list[SnapshotManifest] = []
    for directory in base.iterdir():
        if (directory / MANIFEST_NAME).is_file():
            manifests.append(load_manifest(base, directory.name))
    return sorted(manifests, key=lambda item: item.created_at)
