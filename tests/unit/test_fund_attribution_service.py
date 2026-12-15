from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant_workbench.application.fund_attribution_service import (
    build_fund_attribution,
    run_fund_attribution_and_archive,
    sync_fund_fees,
)
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.funds import (
    FundFee,
    FundInfo,
    FundNav,
    normalize_fund_fee,
)

START = date(2024, 1, 1)
END = date(2025, 12, 31)
MONTHS = pd.date_range("2024-01-31", periods=24, freq="ME")


def test_normalize_fund_fee_wide_pairs():
    frame = pd.DataFrame([["管理费率", "0.60%（每年）", "托管费率", "0.20%（每年）"]])
    records = normalize_fund_fee(frame, "513100")
    assert [item.item for item in records] == ["管理费率", "托管费率"]
    assert records[0].rate == pytest.approx(0.006)
    assert records[1].rate == pytest.approx(0.002)
    assert records[0].rate_text == "0.60%（每年）"


def test_normalize_fund_fee_standard_table_numeric():
    frame = pd.DataFrame(
        {
            "费用类型": ["申购费率"],
            "条件或名称": ["小于100万"],
            "费用": [0.15],
        }
    )
    records = normalize_fund_fee(frame, "008888", fee_type="subscription")
    assert len(records) == 1
    assert records[0].rate == pytest.approx(0.0015)
    assert records[0].condition == "小于100万"


class _FakeFeeAdapter:
    def fetch_fund_operating_fees(self, fund_code: str) -> pd.DataFrame:
        return pd.DataFrame([["管理费率", "0.60%（每年）", "托管费率", "0.20%（每年）"]])


def _repo(tmp_path) -> SqliteRepository:
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    repo.upsert_funds(
        [FundInfo(fund_code="513100", name="纳指ETF国泰", fund_type="QDII")]
    )
    navs = []
    for index, stamp in enumerate(MONTHS):
        navs.append(
            FundNav(
                fund_code="513100",
                nav_date=stamp.date(),
                unit_nav=1.0 + 0.01 * index,
                accum_nav=1.0 + 0.01 * index,
            )
        )
    repo.upsert_fund_nav(navs)
    benchmark = [
        (stamp.date(), 1000.0 * (1.005**index))
        for index, stamp in enumerate(MONTHS)
    ]
    repo.upsert_benchmark_daily("us.NDX", benchmark, "test")
    return repo


def test_sync_fund_fees_and_repo_roundtrip(tmp_path):
    repo = _repo(tmp_path)
    stats = sync_fund_fees(repo, _FakeFeeAdapter(), fund_codes=["513100"])
    assert stats["funds"] == 1
    assert stats["rows"] == 2
    assert stats["failures"] == []
    fees = repo.load_fund_fees("513100")
    assert fees["rate"].sum() == pytest.approx(0.008)


def test_build_fund_attribution_with_benchmark(tmp_path):
    repo = _repo(tmp_path)
    repo.replace_fund_fees(
        "513100",
        [
            FundFee(fund_code="513100", item="管理费率", rate=0.006),
            FundFee(fund_code="513100", item="托管费率", rate=0.002),
        ],
    )
    payload = build_fund_attribution(repo, fund_codes=["513100"], start=START, end=END)
    assert len(payload["rows"]) == 1
    assert payload["skipped"] == []
    row = payload["rows"][0]
    assert row["nav_basis"] == "累计净值"
    assert row["benchmark_code"] == "us.NDX"
    assert row["annual_fee_rate"] == pytest.approx(0.008)
    assert row["fee_drag_period"] == pytest.approx(0.008 * row["days"] / 365.0)
    assert row["monthly_obs"] >= 12
    assert row["excess_return"] == pytest.approx(
        row["period_return"] - row["benchmark_return"]
    )
    assert len(payload["monthly"]) >= 12


def test_run_fund_attribution_archives(tmp_path):
    repo = _repo(tmp_path)
    outcome = run_fund_attribution_and_archive(
        repo,
        fund_codes=["513100"],
        start=START,
        end=END,
        out_root=tmp_path / "out",
        snapshot_dir=tmp_path / "snapshots",
    )
    assert outcome.status == "completed"
    assert (outcome.out_dir / "fund_attribution.json").is_file()
    assert (outcome.out_dir / "attribution.csv").is_file()
    assert (outcome.out_dir / "monthly.csv").is_file()
    assert (outcome.out_dir / "report.md").is_file()
    record = repo.load_research_run(outcome.run_id)
    assert record is not None
    assert record["run_type"] == "fund_attribution"
    assert record["status"] == "completed"
