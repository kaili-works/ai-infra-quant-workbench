"""在线备份：SQLite 数据库 + output + snapshots。

用法：
    python scripts/db_backup.py
    python scripts/db_backup.py --keep 3 --no-artifacts

默认输出到 backups/quant_workbench_YYYYMMDD_HHMMSS/，包含：
    quant_workbench.db  （sqlite3 在线备份，服务运行中也可执行）
    output/             （历史运行产物）
    snapshots/          （数据快照）
    manifest.json       （完整性检查、行数、sha256）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def table_counts(connection: sqlite3.Connection) -> dict[str, int]:
    names = [
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    return {
        name: int(connection.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
        for name in names
    }


def backup_database(source: Path, target: Path) -> None:
    source_conn = sqlite3.connect(source, timeout=30)
    target_conn = sqlite3.connect(target)
    source_conn.execute("PRAGMA busy_timeout=30000")
    try:
        with target_conn:
            source_conn.backup(target_conn)
    finally:
        target_conn.close()
        source_conn.close()


def copy_artifacts(source: Path, target: Path) -> dict[str, int]:
    if not source.exists():
        return {}
    shutil.copytree(source, target, dirs_exist_ok=True)
    files = [item for item in target.rglob("*") if item.is_file()]
    return {"files": len(files), "bytes": sum(item.stat().st_size for item in files)}


def prune_backups(out_dir: Path, keep: int) -> list[str]:
    if keep <= 0:
        return []
    folders = sorted(
        [item for item in out_dir.iterdir() if item.is_dir() and item.name.startswith("quant_workbench_")],
        key=lambda item: item.name,
        reverse=True,
    )
    removed: list[str] = []
    for folder in folders[keep:]:
        shutil.rmtree(folder)
        removed.append(folder.name)
    return removed


def main() -> int:
    parser = argparse.ArgumentParser(description="备份数据库与运行产物")
    parser.add_argument("--db", default=str(ROOT / "data" / "quant_workbench.db"))
    parser.add_argument("--out", default=str(ROOT / "backups"))
    parser.add_argument("--keep", type=int, default=5, help="保留最近 N 份；0 表示不清理")
    parser.add_argument("--no-artifacts", action="store_true", help="只备份数据库")
    args = parser.parse_args()

    source_db = Path(args.db)
    if not source_db.is_file():
        print(f"[FAIL] 数据库不存在：{source_db}")
        return 1

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out) / f"quant_workbench_{stamp}"
    out_dir.mkdir(parents=True, exist_ok=False)
    target_db = out_dir / "quant_workbench.db"

    print(f"备份数据库：{source_db}")
    backup_database(source_db, target_db)

    connection = sqlite3.connect(target_db)
    try:
        integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        counts = table_counts(connection)
        try:
            schema_version = connection.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()
        except sqlite3.Error:
            schema_version = None
    finally:
        connection.close()

    if integrity != "ok":
        print(f"[FAIL] 备份完整性检查失败：{integrity}")
        shutil.rmtree(out_dir, ignore_errors=True)
        return 1

    artifacts: dict[str, dict[str, int]] = {}
    if not args.no_artifacts:
        artifacts["output"] = copy_artifacts(ROOT / "output", out_dir / "output")
        artifacts["snapshots"] = copy_artifacts(
            ROOT / "data" / "snapshots", out_dir / "snapshots"
        )

    manifest = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "source_db": str(source_db),
        "db_file": target_db.name,
        "db_bytes": target_db.stat().st_size,
        "db_sha256": sha256_file(target_db),
        "integrity_check": integrity,
        "schema_version": None if schema_version is None else schema_version[0],
        "tables": counts,
        "artifacts": artifacts,
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    removed = prune_backups(Path(args.out), args.keep)
    print(f"[OK] 备份目录：{out_dir}")
    print(f"     完整性：{integrity}　表：{len(counts)}　行数合计：{sum(counts.values()):,}")
    print(f"     大小：{target_db.stat().st_size / 1024 / 1024:.1f} MB")
    if artifacts:
        for name, stats in artifacts.items():
            print(f"     {name}：{stats.get('files', 0)} 个文件，{stats.get('bytes', 0) / 1024 / 1024:.1f} MB")
    if removed:
        print(f"     清理旧备份：{', '.join(removed)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
