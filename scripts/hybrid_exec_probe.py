"""混合组合（股票袖套取 ETF 优先执行口径）回测实验。

只读副本库，不在正式库写记录：
    1. 复制 data/quant_workbench.db → data/probe/hybrid_probe.db
    2. 用 configs/default.yaml + execution_mode=etf_first 跑混合回测
    3. 输出 理想 / 执行 两套指标到 output/experiments/hybrid_exec_probe/

用法：
    python scripts/hybrid_exec_probe.py --notional 10000 1000000
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_workbench.application.hybrid_backtest_service import (  # noqa: E402
    run_hybrid_backtest_and_archive,
)
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository  # noqa: E402
from quant_workbench.infrastructure.config import (  # noqa: E402
    load_strategy_config,
    track_etf_map,
)

SOURCE_DB = ROOT / "data" / "quant_workbench.db"
COPY_DB = ROOT / "data" / "probe" / "hybrid_probe.db"
OUT_ROOT = ROOT / "output" / "experiments" / "hybrid_exec_probe"
FIELDS = ("annualized_return", "annualized_volatility", "sharpe", "max_drawdown", "excess_annualized")


def _pick(payload: dict) -> dict:
    return {key: payload.get(key) for key in FIELDS if key in payload}


def run_one(notional: float, start: date, as_of: date) -> dict:
    repo = SqliteRepository(COPY_DB)
    strategy = load_strategy_config(ROOT / "configs" / "default.yaml")
    etf_map = track_etf_map(ROOT / "configs" / "fundized_tracks.yaml")
    outcome = run_hybrid_backtest_and_archive(
        repo,
        strategy,
        start,
        as_of,
        initial_cash=notional,
        frequency="quarterly",
        out_root=OUT_ROOT / "runs",
        strategy_source="configs/default.yaml",
        execution_notional=notional,
        etf_map=etf_map,
        execution_mode="etf_first",
    )
    out_dir = Path(getattr(outcome, "output_dir", "") or "")
    comparison = {}
    metrics = {}
    if out_dir.exists():
        path = out_dir / "comparison.json"
        if path.exists():
            comparison = json.loads(path.read_text(encoding="utf-8"))
        path = out_dir / "metrics.json"
        if path.exists():
            metrics = json.loads(path.read_text(encoding="utf-8"))
    return {"notional": notional, "run_id": str(getattr(outcome, "run_id", "")),
            "comparison": comparison, "metrics": metrics}


def main() -> int:
    parser = argparse.ArgumentParser(description="混合组合执行口径回测")
    parser.add_argument("--notional", type=float, nargs="+", default=[10_000, 1_000_000])
    parser.add_argument("--start", default="2021-01-01")
    parser.add_argument("--as-of", default="2026-12-12")
    args = parser.parse_args()

    COPY_DB.parent.mkdir(parents=True, exist_ok=True)
    if SOURCE_DB.exists():
        print(f"[copy] {SOURCE_DB} → {COPY_DB}")
        shutil.copyfile(SOURCE_DB, COPY_DB)

    results = []
    for notional in args.notional:
        print(f"[run] 本金 {notional:,.0f} 元")
        results.append(run_one(notional, date.fromisoformat(args.start), date.fromisoformat(args.as_of)))

    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    (OUT_ROOT / "results.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    for item in results:
        print(f"\n=== 本金 {item['notional']:,.0f} · {item['run_id']} ===")
        print("comparison keys:", list(item["comparison"].keys()))
        for key, value in item["comparison"].items():
            if isinstance(value, dict):
                picked = _pick(value)
                if picked:
                    print(f"  {key}: {picked}")
        if item["metrics"]:
            print("  metrics:", _pick(item["metrics"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
