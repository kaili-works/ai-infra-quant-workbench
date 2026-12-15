"""本地存储维护：raw 去重后的保留策略、快照保留与缓存清理（M4）。

所有删除默认只做 dry-run；调用方必须显式 apply 才会真正删除。
快照删除会跳过仍被 research_run 引用的 snapshot_id。
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ..data.snapshots import load_manifest

_CACHE_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache"}


@dataclass
class PruneResult:
    scope: str
    dry_run: bool = True
    deleted_files: int = 0
    deleted_bytes: int = 0
    kept_files: int = 0
    kept_bytes: int = 0
    removed_dirs: int = 0
    details: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "scope": self.scope,
            "dry_run": self.dry_run,
            "deleted_files": self.deleted_files,
            "deleted_bytes": self.deleted_bytes,
            "kept_files": self.kept_files,
            "kept_bytes": self.kept_bytes,
            "removed_dirs": self.removed_dirs,
            "details": self.details,
        }


def scan_storage(root: str | Path) -> dict[str, int]:
    path = Path(root)
    if not path.exists():
        return {"files": 0, "bytes": 0, "directories": 0}
    files = 0
    total = 0
    directories = 0
    for item in path.rglob("*"):
        if item.is_dir():
            directories += 1
        elif item.is_file():
            files += 1
            total += item.stat().st_size
    return {"files": files, "bytes": total, "directories": directories}


def prune_raw(
    raw_root: str | Path, *, keep_per_source: int = 1, apply: bool = False
) -> PruneResult:
    """每个来源目录只保留最新的 N 个原始文件。"""
    if keep_per_source < 0:
        raise ValueError("keep_per_source 不能为负")
    root = Path(raw_root)
    result = PruneResult(scope="raw", dry_run=not apply)
    if not root.is_dir():
        return result

    for directory in sorted(item for item in root.iterdir() if item.is_dir()):
        files = sorted(
            (item for item in directory.iterdir() if item.is_file()),
            key=lambda item: (item.stat().st_mtime, item.name),
            reverse=True,
        )
        for index, path in enumerate(files):
            size = path.stat().st_size
            if index < keep_per_source:
                result.kept_files += 1
                result.kept_bytes += size
                continue
            result.deleted_files += 1
            result.deleted_bytes += size
            if len(result.details) < 10:
                result.details.append(str(path))
            if apply:
                path.unlink()
    return result


def prune_snapshots(
    snapshot_root: str | Path,
    *,
    keep_per_name: int = 0,
    apply: bool = False,
    protected_ids: set[str] | None = None,
) -> PruneResult:
    """按快照名称分组保留最新 N 份；keep_per_name<=0 表示不处理。"""
    result = PruneResult(scope="snapshots", dry_run=not apply)
    root = Path(snapshot_root)
    if keep_per_name <= 0 or not root.is_dir():
        return result
    protected = protected_ids or set()
    grouped: dict[str, list[tuple[datetime, str, Path]]] = {}
    for directory in root.iterdir():
        if not directory.is_dir() or not (directory / "manifest.json").is_file():
            continue
        try:
            manifest = load_manifest(root, directory.name)
        except Exception:  # noqa: BLE001 - 损坏快照跳过，不在这里删除
            continue
        grouped.setdefault(manifest.name, []).append(
            (manifest.created_at, manifest.snapshot_id, directory)
        )

    for name, items in grouped.items():
        items.sort(key=lambda item: item[0], reverse=True)
        for index, (_, snapshot_id, directory) in enumerate(items):
            stats = scan_storage(directory)
            keep = index < keep_per_name or snapshot_id in protected
            if keep:
                result.kept_files += stats["files"]
                result.kept_bytes += stats["bytes"]
                continue
            result.deleted_files += stats["files"]
            result.deleted_bytes += stats["bytes"]
            result.removed_dirs += 1
            if len(result.details) < 10:
                result.details.append(str(directory))
            if apply:
                shutil.rmtree(directory)
    return result


def clean_caches(root: str | Path, *, apply: bool = False) -> PruneResult:
    result = PruneResult(scope="caches", dry_run=not apply)
    path = Path(root)
    if not path.is_dir():
        return result
    targets: list[Path] = []
    for current, directories, _ in os.walk(path):
        keep: list[str] = []
        for name in directories:
            if name in _CACHE_DIRS:
                targets.append(Path(current) / name)
            elif name not in {".git", "node_modules"}:
                keep.append(name)
        directories[:] = keep

    for target in targets:
        stats = scan_storage(target)
        result.deleted_files += stats["files"]
        result.deleted_bytes += stats["bytes"]
        result.removed_dirs += 1
        if len(result.details) < 10:
            result.details.append(str(target))
        if apply:
            shutil.rmtree(target, ignore_errors=True)
    return result


def format_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


__all__ = [
    "PruneResult",
    "clean_caches",
    "format_bytes",
    "prune_raw",
    "prune_snapshots",
    "scan_storage",
]
