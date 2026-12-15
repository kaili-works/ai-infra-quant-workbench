"""清理历史选股及其派生运行（默认干跑，--apply 才真正删除）。

规则：
1. 选股及派生运行（执行版/混合组合/混合回测/追踪/混合基准）中，
   不是指定日期（默认今天）生成的，一律进入删除集；
2. 当天运行若引用了删除集里的 run_id，也一并删除（引用级联）；
3. 同步删除 output/ 下对应目录。

用法：
    python scripts/prune_runs.py
    python scripts/prune_runs.py --apply
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "quant_workbench.db"
DERIVED = ("execution_portfolio", "hybrid_portfolio", "hybrid_backtest", "tracking", "hybrid_benchmark")
CHAIN = ("selection",) + DERIVED
REF_KEYS = (
    "source_run_id",
    "source_selection_run_id",
    "source_execution_run_id",
    "target_run_id",
    "current_run_id",
    "previous_run_id",
)


def _iter_json(path: Path, depth: int = 0):
    if depth > 2 or not path.exists():
        return
    if path.is_dir():
        for child in path.glob("*.json"):
            yield from _iter_json(child, depth + 1)
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return
    if isinstance(payload, dict):
        yield payload


def _refs(record: dict, payloads: list[dict]) -> set[str]:
    found: set[str] = set()
    for key in REF_KEYS:
        value = record.get(key)
        if isinstance(value, str) and value.startswith(("sel_", "exe_", "hyb_", "trk_")):
            found.add(value)
    for payload in payloads:
        for key in REF_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and value.startswith(("sel_", "exe_", "hyb_", "trk_")):
                found.add(value)
    return found


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep-date", default=date.today().isoformat())
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    con = sqlite3.connect(DB)
    cur = con.cursor()
    rows = cur.execute(
        "select run_id, run_type, start_date, created_at, output_dir, config_json, summary_json"
        " from research_run order by created_at"
    ).fetchall()

    records = []
    for run_id, run_type, start_date, created_at, output_dir, config_json, summary_json in rows:
        payloads = []
        for raw in (config_json, summary_json):
            if not raw:
                continue
            try:
                payload = json.loads(raw)
            except ValueError:
                continue
            if isinstance(payload, dict):
                payloads.append(payload)
        if output_dir:
            out_path = Path(output_dir)
            if not out_path.is_absolute():
                out_path = ROOT / out_path
            payloads.extend(_iter_json(out_path))
        records.append(
            {
                "run_id": run_id,
                "run_type": run_type,
                "start_date": start_date,
                "created_at": created_at,
                "output_dir": output_dir,
                "refs": _refs({"run_id": run_id, "config_json": config_json, "summary_json": summary_json}, payloads),
            }
        )

    delete: set[str] = set()
    for item in records:
        if item["run_type"] not in CHAIN:
            continue
        if not str(item["created_at"]).startswith(args.keep_date):
            delete.add(item["run_id"])

    changed = True
    while changed:
        changed = False
        for item in records:
            if item["run_id"] in delete or item["run_type"] not in CHAIN:
                continue
            if item["refs"] & delete:
                delete.add(item["run_id"])
                changed = True

    keep = [item for item in records if item["run_id"] not in delete]
    doomed = [item for item in records if item["run_id"] in delete]
    print(f"保留 {len(keep)} 条，删除 {len(doomed)} 条（keep_date={args.keep_date}）")
    print("\n== 将删除 ==")
    for item in doomed:
        print(f"  {item['run_type']:<20} {item['run_id']}  created={item['created_at']}")
    print("\n== 保留 ==")
    for item in keep:
        print(f"  {item['run_type']:<20} {item['run_id']}  created={item['created_at']}")

    if not args.apply:
        print("\n干跑完成；加 --apply 才会真正删除。")
        return 0

    backup = ROOT / "data" / "backup" / f"quant_workbench_before_prune_{args.keep_date.replace('-', '')}.db"
    backup.parent.mkdir(parents=True, exist_ok=True)
    if not backup.exists():
        target = sqlite3.connect(backup)
        con.backup(target)
        target.close()
        print(f"[backup] {backup}")

    cur.executemany("delete from research_run where run_id = ?", [(run_id,) for run_id in delete])
    stale = cur.execute(
        "select count(*) from tracking_profile where last_run_id is not null"
        " and last_run_id not in (select run_id from research_run)"
    ).fetchone()[0]
    cur.execute(
        "update tracking_profile set last_run_id = null"
        " where last_run_id is not null"
        " and last_run_id not in (select run_id from research_run)"
    )
    stale += cur.execute(
        "select count(*) from report_schedule where last_run_id is not null"
        " and last_run_id not in (select run_id from research_run)"
    ).fetchone()[0]
    cur.execute(
        "update report_schedule set last_run_id = null"
        " where last_run_id is not null"
        " and last_run_id not in (select run_id from research_run)"
    )
    con.commit()
    removed = 0
    for item in doomed:
        out_dir = item["output_dir"]
        if not out_dir:
            continue
        path = Path(out_dir)
        if not path.is_absolute():
            path = ROOT / path
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
    con.close()
    print(f"[apply] 删除记录 {len(delete)} 条，删除目录 {removed} 个，清理失效引用 {stale} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
