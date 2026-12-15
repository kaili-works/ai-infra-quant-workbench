from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from quant_workbench.application import hybrid_benchmark_service
from quant_workbench.application.hybrid_benchmark_service import (
    assemble_hybrid_benchmark,
    run_hybrid_benchmark_and_archive,
)
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository

AS_OF = "2026-12-10"
CALENDAR = pd.bdate_range("2025-01-01", periods=80)


def _series(value: float) -> pd.Series:
    return pd.Series(value, index=CALENDAR)


def test_assemble_benchmark_compares_reference_and_benchmark():
    result = assemble_hybrid_benchmark(
        {
            "as_of": AS_OF,
            "stock_weights": {"S1": 0.30},
            "a_fund_weights": {},
            "overseas_fund_weights": {"F1": 0.60},
            "cash_weight": 0.10,
        },
        calendar=CALENDAR,
        stock_returns={"S1": _series(0.001)},
        a_fund_returns={},
        overseas_fund_returns={"F1": _series(0.0004)},
        stock_bench_returns=_series(0.0008),
        stock_benchmark_label="sh.000300",
        a_bench_returns={},
        overseas_bench_returns={"F1": _series(0.0006)},
        fund_benchmarks=[
            {
                "fund_code": "F1",
                "weight": 0.6,
                "sleeve": "海外基金",
                "benchmark_code": "us.NDX",
                "source": "指数",
            }
        ],
        fund_meta={"F1": "纳指ETF"},
        warnings=[],
    )
    assert result["weights"]["stock"] == pytest.approx(0.30)
    assert result["weights"]["a_fund"] == pytest.approx(0.0)
    assert result["weights"]["overseas_fund"] == pytest.approx(0.60)
    assert result["weights"]["cash"] == pytest.approx(0.10)
    assert len(result["daily"]) == len(CALENDAR)
    assert result["daily"][0]["reference_nav"] == pytest.approx(1.00054)
    assert result["daily"][0]["benchmark_nav"] == pytest.approx(1.0006)
    assert result["excess_annualized"] < 0
    assert result["reference"]["annualized_return"] < result["benchmark"]["annualized_return"]
    assert result["fund_benchmarks"][0]["source"] == "指数"
    assert result["fund_benchmarks"][0]["sleeve"] == "海外基金"
    assert result["tracking_error"] == pytest.approx(0.0, abs=1e-12)


def test_assemble_benchmark_supports_nav_proxy():
    result = assemble_hybrid_benchmark(
        {
            "as_of": AS_OF,
            "stock_weights": {"S1": 0.30},
            "a_fund_weights": {},
            "overseas_fund_weights": {"F1": 0.60},
            "cash_weight": 0.10,
        },
        calendar=CALENDAR,
        stock_returns={"S1": _series(0.001)},
        a_fund_returns={},
        overseas_fund_returns={"F1": _series(0.0004)},
        stock_bench_returns=_series(0.001),
        stock_benchmark_label="股票池等权",
        a_bench_returns={},
        overseas_bench_returns={"F1": _series(0.0004)},
        fund_benchmarks=[
            {
                "fund_code": "F1",
                "weight": 0.6,
                "sleeve": "海外基金",
                "benchmark_code": "",
                "source": "净值代理",
            }
        ],
        fund_meta={"F1": "海外科技基金"},
        warnings=[],
    )
    assert result["fund_benchmarks"][0]["source"] == "净值代理"
    assert result["fund_benchmarks"][0]["benchmark_code"] == ""
    assert result["excess_annualized"] == pytest.approx(0.0, abs=1e-12)


def test_assemble_benchmark_warns_missing_inputs():
    warnings: list[str] = []
    result = assemble_hybrid_benchmark(
        {
            "as_of": AS_OF,
            "stock_weights": {"S1": 0.60, "MISSING": 0.10},
            "a_fund_weights": {"F2": 0.20},
            "overseas_fund_weights": {},
            "cash_weight": 0.10,
        },
        calendar=CALENDAR,
        stock_returns={"S1": _series(0.001)},
        a_fund_returns={},
        overseas_fund_returns={},
        stock_bench_returns=_series(0.0005),
        stock_benchmark_label="sh.000300",
        a_bench_returns={},
        overseas_bench_returns={},
        fund_benchmarks=[],
        fund_meta={"F2": "基金二"},
        warnings=warnings,
    )
    assert any("MISSING" in item for item in warnings)
    assert any("F2" in item for item in warnings)
    assert result["benchmark"]["annualized_return"] is not None


def _hybrid_record(repo: SqliteRepository, tmp_path: Path) -> dict:
    out_dir = tmp_path / "hybrid_run"
    out_dir.mkdir()
    (out_dir / "hybrid_portfolio.json").write_text(
        '{"as_of": "2026-12-10", "stock_weights": {"S1": 0.30}, '
        '"a_fund_weights": {}, "overseas_fund_weights": {"F1": 0.60}, '
        '"cash_weight": 0.10}',
        encoding="utf-8",
    )
    repo.save_research_run(
        run_id="hyb_test",
        run_type="hybrid_portfolio",
        status="completed",
        strategy_id="demo",
        strategy_version="0.1",
        start_date=AS_OF,
        end_date=AS_OF,
        config_json="{}",
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=None,
        code_version="test",
        log_path=str(out_dir / "run.log"),
        started_at="2026-12-10T00:00:00+00:00",
        finished_at="2026-12-10T00:00:00+00:00",
    )
    record = repo.load_research_run("hyb_test")
    assert record is not None
    return record


def test_run_hybrid_benchmark_archives(tmp_path, monkeypatch):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    _hybrid_record(repo, tmp_path)
    synthetic = {
        "hybrid_run_id": "hyb_test",
        "as_of": AS_OF,
        "start": "2025-01-01",
        "end": "2026-12-10",
        "stock_benchmark": "sh.000300",
        "weights": {"stock": 0.3, "a_fund": 0.0, "overseas_fund": 0.6, "cash": 0.1},
        "reference": {
            "cumulative_return": 0.1,
            "annualized_return": 0.08,
            "volatility": 0.2,
            "max_drawdown": 0.1,
        },
        "benchmark": {
            "cumulative_return": 0.05,
            "annualized_return": 0.04,
            "volatility": 0.18,
            "max_drawdown": 0.12,
        },
        "excess_annualized": 0.04,
        "tracking_error": 0.05,
        "information_ratio": 0.8,
        "fund_benchmarks": [
            {
                "fund_code": "F1",
                "name": "纳指ETF",
                "weight": 0.6,
                "sleeve": "海外基金",
                "benchmark_code": "us.NDX",
                "source": "指数",
            }
        ],
        "daily": [
            {
                "date": "2025-01-02",
                "reference_nav": 1.0,
                "benchmark_nav": 1.0,
                "stock_benchmark_nav": 1.0,
                "a_fund_benchmark_nav": 1.0,
                "overseas_fund_benchmark_nav": 1.0,
            }
        ],
        "warnings": [],
        "caveats": ["示例口径"],
    }
    monkeypatch.setattr(
        hybrid_benchmark_service, "build_hybrid_benchmark", lambda *a, **k: synthetic
    )
    outcome = run_hybrid_benchmark_and_archive(
        repo,
        hybrid_run_id="hyb_test",
        out_root=tmp_path / "out",
        snapshot_dir=tmp_path / "snap",
    )
    assert outcome.status == "completed"
    assert (outcome.out_dir / "hybrid_benchmark.json").is_file()
    assert (outcome.out_dir / "benchmark_daily.csv").is_file()
    assert (outcome.out_dir / "report.md").is_file()
    record = repo.load_research_run(outcome.run_id)
    assert record is not None
    assert record["run_type"] == "hybrid_benchmark"
    assert record["status"] == "completed"
