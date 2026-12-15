"""ETF 对照与滚动起点：累计净值、共同区间与子区间指标。"""

from __future__ import annotations

from datetime import date

import pandas as pd

from quant_workbench.application.benchmark_service import (
    build_benchmark_review,
    sync_etf_benchmarks,
)
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository


class _FakeAdapter:
    def fetch_etf_nav(self, code, start, end):
        return pd.DataFrame(
            [
                {"净值日期": "2021-01-04", "累计净值": 1.0},
                {"净值日期": "2022-01-04", "累计净值": 1.1},
                {"净值日期": "2023-01-03", "累计净值": 1.2},
                {"净值日期": "2024-01-02", "累计净值": 1.3},
                {"净值日期": "2025-01-02", "累计净值": 1.4},
            ]
        )


def _repo(tmp_path) -> SqliteRepository:
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    return repo


def test_sync_etf_nav_uses_cumulative_nav(tmp_path):
    repo = _repo(tmp_path)
    stats = sync_etf_benchmarks(
        repo,
        _FakeAdapter(),
        start=date(2021, 1, 1),
        end=date(2025, 12, 31),
        codes=["512480.SH"],
    )
    assert stats["rows"] == 5
    frame = repo.load_benchmark_nav("512480.SH")
    assert len(frame) == 5
    assert float(frame.iloc[-1]["nav"]) == 1.4


def test_build_review_etf_and_rolling_start(tmp_path):
    repo = _repo(tmp_path)
    dates = pd.bdate_range("2021-01-04", "2024-12-31")
    out_dir = tmp_path / "bt"
    out_dir.mkdir()
    nav_values = [1.0 + index * 0.0005 for index in range(len(dates))]
    benchmark_values = [1.0 + index * 0.0002 for index in range(len(dates))]
    pd.DataFrame(
        {"date": dates.strftime("%Y-%m-%d"), "nav": nav_values}
    ).to_csv(out_dir / "nav.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(
        {"date": dates.strftime("%Y-%m-%d"), "nav": benchmark_values}
    ).to_csv(out_dir / "benchmark.csv", index=False, encoding="utf-8-sig")
    repo.save_research_run(
        run_id="bt_test",
        run_type="backtest",
        status="completed",
        strategy_id="tech_wave",
        strategy_version="1.0.0",
        start_date="2021-01-04",
        end_date="2024-12-31",
        config_json="{}",
        summary_json="{}",
        output_dir=str(out_dir),
    )
    repo.replace_benchmark_nav(
        "512480.SH",
        [
            (day.date(), 1.0 + index * 0.0004)
            for index, day in enumerate(dates)
        ],
        "test",
    )
    review = build_benchmark_review(
        repo,
        "bt_test",
        codes=["512480.SH"],
        start_years=(2021, 2022, 2023, 2024),
    )
    assert review.strategy_metrics["start"] == "2021-01-04"
    assert len(review.etf_rows) == 1
    assert review.etf_rows[0]["code"] == "512480.SH"
    assert review.etf_rows[0]["etf_annualized"] is not None
    assert len(review.rolling_rows) == 4
    assert review.rolling_rows[0]["start_year"] == 2021
