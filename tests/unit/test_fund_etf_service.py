from __future__ import annotations

from datetime import date

import pandas as pd

from quant_workbench.application.fund_etf_service import (
    build_etf_quality,
    resolve_benchmark,
    run_etf_quality_and_archive,
    sina_symbol,
    sync_etf_prices,
)
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.funds import FundInfo, FundNav

AS_OF = date(2026, 12, 10)
MONTHS = pd.date_range("2024-01-31", periods=35, freq="ME")


def test_resolve_benchmark_and_sina_symbol():
    assert resolve_benchmark("华夏纳斯达克100ETF(QDII)")["code"] == "us.NDX"
    assert resolve_benchmark("纳指生物科技ETF汇添富")["code"] == "us.NBI"
    assert resolve_benchmark("华夏恒生科技ETF(QDII)")["code"] == "hk.HSTECH"
    assert resolve_benchmark("恒生ETF")["code"] == "hk.HSI"
    assert resolve_benchmark("易方达标普信息科技指数(QDII-LOF)A") is None
    assert resolve_benchmark("某主动混合基金") is None
    assert sina_symbol("513100") == "sh513100"
    assert sina_symbol("159915") == "sz159915"


def _repo(tmp_path) -> SqliteRepository:
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    repo.upsert_funds(
        [
            FundInfo(
                fund_code="513100",
                name="华夏纳斯达克100ETF(QDII)",
                fund_type="QDII",
            )
        ]
    )
    navs = []
    for index, stamp in enumerate(MONTHS, start=1):
        navs.append(
            FundNav(
                fund_code="513100",
                nav_date=stamp.date(),
                unit_nav=1.0 + 0.01 * index,
            )
        )
    repo.upsert_fund_nav(navs)
    return repo


def test_build_etf_quality_premium_and_tracking(tmp_path):
    repo = _repo(tmp_path)
    prices = pd.DataFrame(
        {
            "date": MONTHS,
            "open": 2.0,
            "high": 2.05,
            "low": 1.95,
            "close": [2.0 + 0.01 * i for i in range(len(MONTHS))],
            "volume": 1_000_000,
            "amount": 100_000_000,
        }
    )
    from quant_workbench.data.schemas.funds import normalize_fund_price

    repo.upsert_fund_prices(normalize_fund_price(prices, "513100"))
    benchmark = [
        (stamp.date(), 1000.0 + 5.0 * i) for i, stamp in enumerate(MONTHS)
    ]
    repo.upsert_benchmark_daily("us.NDX", benchmark, "test")

    rows = build_etf_quality(repo, days=60, as_of=AS_OF)
    assert len(rows) == 1
    row = rows[0]
    assert row["fund_code"] == "513100"
    assert row["price_date"] == "2026-11-30"
    assert row["benchmark_code"] == "us.NDX"
    assert row["premium"] is not None
    expected = (2.0 + 0.01 * (len(MONTHS) - 1)) / (1.0 + 0.01 * len(MONTHS)) - 1.0
    assert abs(row["premium"] - expected) < 1e-9
    assert row["nav_lag_days"] == 0
    assert row["tracking_error"] is not None
    assert row["tracking_obs"] >= 6


class _FakeAdapter:
    def fetch_etf_daily(self, symbol: str) -> pd.DataFrame:
        dates = pd.date_range("2024-01-01", "2026-12-10", freq="D")
        return pd.DataFrame(
            {
                "date": dates,
                "open": 2.0,
                "high": 2.1,
                "low": 1.9,
                "close": [2.0 + 0.001 * i for i in range(len(dates))],
                "volume": 1_000_000,
                "amount": 100_000_000,
            }
        )

    def fetch_index_us_daily(self, symbol: str) -> pd.DataFrame:
        dates = pd.date_range("2024-01-01", "2026-12-10", freq="D")
        return pd.DataFrame(
            {
                "date": dates,
                "close": [1000.0 + 0.5 * i for i in range(len(dates))],
            }
        )


def test_run_etf_quality_archives(tmp_path):
    repo = _repo(tmp_path)
    outcome = run_etf_quality_and_archive(
        repo,
        _FakeAdapter(),
        fund_codes=["513100"],
        days=60,
        as_of=AS_OF,
        out_root=tmp_path / "out",
        snapshot_dir=tmp_path / "snapshots",
    )
    assert outcome.status == "completed"
    assert (outcome.out_dir / "etf_quality.json").is_file()
    assert (outcome.out_dir / "etf_quality.csv").is_file()
    assert (outcome.out_dir / "report.md").is_file()
    record = repo.load_research_run(outcome.run_id)
    assert record is not None
    assert record["run_type"] == "etf_quality"
    assert record["status"] == "completed"


def test_sync_etf_prices_skips_non_exchange(tmp_path):
    repo = _repo(tmp_path)
    stats = sync_etf_prices(
        repo,
        _FakeAdapter(),
        fund_codes=["008888"],
        start=date(2024, 1, 1),
        end=AS_OF,
    )
    assert stats["funds"] == 0
    assert stats["rows"] == 0
