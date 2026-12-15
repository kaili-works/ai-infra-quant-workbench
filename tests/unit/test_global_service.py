from __future__ import annotations

from datetime import date

import pandas as pd

from quant_workbench.application.fund_service import select_global_funds
from quant_workbench.application.global_service import (
    build_global_mapping,
    build_global_pool,
    run_global_mapping_and_archive,
)
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.funds import FundHolding, FundInfo

AS_OF = date(2026, 12, 10)


def _holding(
    fund_code: str,
    instrument_id: str,
    name: str,
    weight: float,
) -> FundHolding:
    return FundHolding(
        fund_code=fund_code,
        report_period=date(2026, 6, 30),
        quarter_label="2026年2季度股票投资明细",
        instrument_id=instrument_id,
        stock_name=name,
        weight=weight,
        available_date=date(2026, 9, 28),
        disclosure_kind="semiannual",
        is_global=True,
    )


def _repo(tmp_path) -> SqliteRepository:
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    repo.replace_fund_holdings(
        "513100",
        2026,
        [
            _holding("513100", "AAPL", "苹果", 0.10),
            _holding("513100", "MSFT", "微软", 0.08),
            _holding("513100", "00700", "腾讯控股", 0.05),
        ],
    )
    repo.replace_fund_holdings(
        "513180",
        2026,
        [
            _holding("513180", "00700", "腾讯控股", 0.10),
            _holding("513180", "AAPL", "苹果", 0.06),
        ],
    )
    return repo


class _FakeAdapter:
    def _daily(self, start: float, step: float) -> pd.DataFrame:
        dates = pd.date_range("2025-01-01", periods=300, freq="D")
        return pd.DataFrame(
            {"date": dates, "close": [start + step * i for i in range(300)]}
        )

    def fetch_us_daily(self, symbol: str) -> pd.DataFrame:
        return self._daily(100.0, 0.5 if symbol == "AAPL" else 0.05)

    def fetch_hk_daily(self, symbol: str) -> pd.DataFrame:
        return self._daily(300.0, 0.4)

    def fetch_us_financial(self, symbol: str) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "REPORT_DATE": "2026-09-26",
                    "NOTICE_DATE": "2026-11-03",
                    "BASIC_EPS": 9.0,
                    "ROE_AVG": 30.0,
                    "GROSS_PROFIT_RATIO": 45.0,
                    "NET_PROFIT_RATIO": 25.0,
                    "OPERATE_INCOME_YOY": 15.0,
                    "PARENT_HOLDER_NETPROFIT_YOY": 18.0,
                    "CURRENCY_ABBR": "USD",
                }
            ]
        )

    def fetch_hk_financial(self, symbol: str) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "市盈率": 20.0,
                    "市净率": 3.0,
                    "股东权益回报率(%)": 15.0,
                    "销售净利率(%)": 25.0,
                    "营业总收入滚动环比增长(%)": 5.0,
                    "净利润滚动环比增长(%)": 6.0,
                }
            ]
        )


def test_select_global_funds_keeps_qdii_and_excludes_bonds():
    funds = [
        FundInfo(fund_code="513100", name="华夏纳斯达克100ETF(QDII)", fund_type="指数型-海外股票"),
        FundInfo(fund_code="008888", name="易方达全球成长混合(QDII)", fund_type="混合型-偏股"),
        FundInfo(fund_code="000001", name="科技债券", fund_type="债券型-长债"),
        FundInfo(fund_code="510300", name="沪深300ETF", fund_type="指数型-股票"),
    ]
    selected = select_global_funds(funds, max_funds=10)
    assert [item.fund_code for item in selected] == ["008888", "513100"]


def test_build_global_pool_aggregates_funds(tmp_path):
    pool = build_global_pool(_repo(tmp_path), as_of=AS_OF)
    by_id = {item["instrument_id"]: item for item in pool}
    assert set(by_id) == {"AAPL", "MSFT", "00700"}
    assert by_id["AAPL"]["market"] == "US"
    assert by_id["AAPL"]["fund_count"] == 2
    assert by_id["00700"]["market"] == "HK"
    assert by_id["00700"]["fund_count"] == 2
    assert by_id["MSFT"]["fund_count"] == 1


def test_build_global_mapping_scores_current_snapshot(tmp_path):
    report = build_global_mapping(
        _repo(tmp_path), _FakeAdapter(), as_of=AS_OF, max_stocks=10
    )
    assert report.pool_rows == 3
    assert len(report.rows) == 3
    assert report.scored == 3
    by_id = {row["instrument_id"]: row for row in report.rows}
    assert by_id["AAPL"]["pe"] is not None
    assert by_id["AAPL"]["coverage"] == 1.0
    assert by_id["00700"]["currency"] == "HKD"
    assert by_id["00700"]["pe"] == 20.0
    assert by_id["AAPL"]["max_drawdown_252d"] >= 0


def test_run_global_mapping_archives_run(tmp_path):
    repo = _repo(tmp_path)
    outcome = run_global_mapping_and_archive(
        repo,
        _FakeAdapter(),
        as_of=AS_OF,
        max_stocks=10,
        out_root=tmp_path / "out",
        snapshot_dir=tmp_path / "snapshots",
    )
    assert outcome.status == "completed"
    assert (outcome.out_dir / "global_mapping.json").is_file()
    assert (outcome.out_dir / "global_snapshot.csv").is_file()
    assert (outcome.out_dir / "report.md").is_file()
    record = repo.load_research_run(outcome.run_id)
    assert record is not None
    assert record["run_type"] == "global_mapping"
    assert record["status"] == "completed"
