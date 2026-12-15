"""财务指标标准化、仓储与质量检查。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant_workbench.data.quality import check_fundamentals
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.fundamentals import FundamentalRecord, normalize_fundamentals


def _frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "股票代码": ["600000", "000001", 900929, "300750"],
            "每股收益": ["1.2", "0.5", None, "2.0"],
            "营业总收入-营业总收入": ["1e11", "5e10", None, None],
            "营业总收入-同比增长": ["10.5", "-5", None, None],
            "净利润-净利润": ["4e10", "2e10", None, None],
            "净利润-同比增长": ["12", "3", None, None],
            "每股净资产": ["20", "15", None, None],
            "净资产收益率": ["8", "6", None, None],
            "每股经营现金流量": ["3", "2", None, None],
            "销售毛利率": ["40", "30", None, "50"],
            # 污染字段：不应被读取
            "最新公告日期": ["2025-10-31"] * 4,
        }
    )


def test_normalize_skips_b_shares_and_unregistered_metrics():
    records, skipped = normalize_fundamentals(_frame(), "2024三季")

    ids = {record.instrument_id for record in records}
    metrics = {record.metric for record in records}

    assert "900929.SH" not in ids
    assert ids == {"600000.SH", "000001.SZ", "300750.SZ"}
    assert "disclosure_date" not in metrics
    assert skipped == 0
    # 600000 与 000001 各 9 个指标，300750 只有每股收益和毛利率
    assert len(records) == 20
    assert all(record.report_period == date(2024, 9, 30) for record in records)


def test_fundamental_record_enforces_unit():
    with pytest.raises(ValueError, match="单位"):
        FundamentalRecord(
            instrument_id="600000.SH",
            report_period=date(2024, 9, 30),
            metric="roe",
            value=8.0,
            unit="元",
        )


def test_repository_roundtrip(tmp_path):
    repo = SqliteRepository(tmp_path / "q.db")
    repo.init_schema()

    records, _ = normalize_fundamentals(_frame(), "2024三季")
    assert repo.upsert_fundamentals(records) == 20
    assert repo.count("fundamental_record") == 20

    frame = repo.load_fundamentals("2024-09-30")
    assert len(frame) == 20
    assert set(frame["metric"]) == {
        "eps",
        "revenue",
        "revenue_yoy",
        "net_profit",
        "net_profit_yoy",
        "bps",
        "roe",
        "ocfps",
        "gross_margin",
    }

    coverage = repo.fundamental_coverage()
    assert int(coverage.iloc[0]["instruments"]) == 3


def test_replace_fundamentals_clears_stale_rows(tmp_path):
    repo = SqliteRepository(tmp_path / "q.db")
    repo.init_schema()

    records, _ = normalize_fundamentals(_frame(), "2024三季")
    repo.replace_fundamentals("2024-09-30", records)
    assert repo.count("fundamental_record") == 20

    kept = [r for r in records if r.instrument_id == "600000.SH"]
    repo.replace_fundamentals("2024-09-30", kept)

    frame = repo.load_fundamentals("2024-09-30")
    assert len(frame) == 9
    assert set(frame["instrument_id"]) == {"600000.SH"}


def test_quality_flags_missing_announcement_and_incomplete_metrics():
    records, _ = normalize_fundamentals(_frame(), "2024三季")
    universe = {"600000.SH", "000001.SZ", "300750.SZ"}

    issues = check_fundamentals(records, universe, announced_ids=set())
    codes = {issue.code for issue in issues}

    assert "missing_announcement" in codes
    assert "incomplete_metric" in codes
    assert not any(issue.severity == "error" for issue in issues)
