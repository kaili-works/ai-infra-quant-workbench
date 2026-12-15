"""从备份恢复数据库（可选恢复 output 与 snapshots）。

用法：
    python scripts/db_restore.py --backup backups/quant_workbench_20261211_190000 --force
    python scripts/db_restore.py --backup ... --target data/restore_check.db --force

安全规则：
- 目标数据库已存在时必须加 --force；
- 覆盖前先做一份 .before_restore_* 安全副本；
- 恢复前校验备份的 integrity_check 与 manifest sha256；
- 默认只恢复数据库，加 --restore-artifacts 才覆盖 output/snapshots。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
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


def integrity(path: Path) -> str:
    connection = sqlite3.connect(path)
    try:
        return str(connection.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        connection.close()


def table_counts(path: Path) -> dict[str, int]:
    connection = sqlite3.connect(path)
    try:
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
    finally:
        connection.close()


def copy_database(source: Path, target: Path) -> None:
    source_conn = sqlite3.connect(source, timeout=30)
    target_conn = sqlite3.connect(target)
    try:
        with target_conn:
            source_conn.backup(target_conn)
    finally:
        target_conn.close()
        source_conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="从备份恢复数据库")
    parser.add_argument("--backup", required=True, help="备份目录")
    parser.add_argument(
        "--target", default=str(ROOT / "data" / "quant_workbench.db")
    )
    parser.add_argument("--force", action="store_true", help="允许覆盖已存在的目标数据库")
    parser.add_argument(
        "--restore-artifacts",
        action="store_true",
        help="同时恢复 output/ 与 data/snapshots/",
    )
    args = parser.parse_args()

    backup_dir = Path(args.backup)
    source_db = backup_dir / "quant_workbench.db"
    if not source_db.is_file():
        print(f"[FAIL] 备份数据库不存在：{source_db}")
        return 1

    manifest = {}
    manifest_path = backup_dir / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        expected = manifest.get("db_sha256")
        if expected and sha256_file(source_db) != expected:
            print("[FAIL] 备份 sha256 与 manifest 不一致，拒绝恢复")
            return 1

    check = integrity(source_db)
    if check != "ok":
        print(f"[FAIL] 备份完整性检查失败：{check}")
        return 1

    target = Path(args.target)
    if target.exists() and not args.force:
        print(f"[FAIL] 目标已存在：{target}；确认服务已停止后加 --force")
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    temp = target.with_name(f"{target.name}.restore_tmp")
    if temp.exists():
        temp.unlink()
    copy_database(source_db, temp)
    if integrity(temp) != "ok":
        temp.unlink(missing_ok=True)
        print("[FAIL] 恢复副本完整性检查失败")
        return 1

    if target.exists():
        safety = target.with_name(f"{target.stem}.before_restore_{stamp}{target.suffix}")
        copy_database(target, safety)
        print(f"     安全副本：{safety}")
        target.unlink()
    for suffix in ("-wal", "-shm"):
        stale = Path(str(target) + suffix)
        if stale.exists():
            stale.unlink()
    os.replace(temp, target)

    counts = table_counts(target)
    expected_counts = manifest.get("tables") or {}
    mismatched = {
        name: (expected_counts[name], counts.get(name))
        for name in expected_counts
        if counts.get(name) != expected_counts[name]
    }
    if mismatched:
        print(f"[FAIL] 行数与 manifest 不一致：{mismatched}")
        return 1

    if args.restore_artifacts:
        for name, source in (
            ("output", backup_dir / "output"),
            ("snapshots", backup_dir / "snapshots"),
        ):
            if not source.is_dir():
                continue
            destination = (
                ROOT / "output" if name == "output" else ROOT / "data" / "snapshots"
            )
            shutil.copytree(source, destination, dirs_exist_ok=True)
            print(f"     恢复 {name} -> {destination}")

    print(f"[OK] 已恢复到：{target}")
    print(f"     完整性：ok　表：{len(counts)}　行数合计：{sum(counts.values()):,}")
    if expected_counts:
        print("     行数与 manifest 一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
