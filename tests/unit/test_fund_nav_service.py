from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant_workbench.application.fund_nav_service import is_exchange_fund, sync_fund_nav
from quant_workbench.data.adapters.base import AdapterError
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.funds import FundInfo, normalize_fund_nav


def _exchange_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "净值日期": ["2025-12-09", "2025-12-10"],
            "单位净值": [1.7939, 1.8052],
            "累计净值": [8.9695, 9.0260],
            "日增长率": [0.63, 0.63],
            "申购状态": ["暂停申购", "暂停申购"],
            "赎回状态": ["场内卖出", "场内卖出"],
        }
    )


def test_is_exchange_fund_prefers_name_then_prefix():
    assert is_exchange_fund("513100", "华夏纳斯达克100ETF(QDII)")
    assert is_exchange_fund("161725", "招商中证白酒LOF")
    assert is_exchange_fund("510300", "沪深300ETF")
    assert not is_exchange_fund("008888", "易方达全球成长混合(QDII)")
    assert not is_exchange_fund("008888", "华夏国证半导体芯片ETF联接C")
    assert is_exchange_fund("159915", "")


def test_normalize_fund_nav_exchange_fields():
    records = normalize_fund_nav(_exchange_frame(), "513100")
    assert [item.nav_date for item in records] == [
        date(2025, 12, 9),
        date(2025, 12, 10),
    ]
    latest = records[-1]
    assert latest.unit_nav == pytest.approx(1.8052)
    assert latest.accum_nav == pytest.approx(9.0260)
    assert latest.daily_return == pytest.approx(0.0063)
    assert latest.purchase_status == "暂停申购"
    assert latest.redemption_status == "场内卖出"


def test_normalize_fund_nav_open_without_optional_columns():
    frame = pd.DataFrame(
        {
            "净值日期": ["2026-12-09", "2026-12-10"],
            "单位净值": [1.5599, 1.5760],
            "日增长率": [0.30, 1.03],
        }
    )
    records = normalize_fund_nav(frame, "008888", source="akshare.fund_open_fund_info_em")
    assert len(records) == 2
    assert records[-1].accum_nav is None
    assert records[-1].purchase_status == ""
    assert records[-1].daily_return == pytest.approx(0.0103)


class _FakeAdapter:
    def fetch_fund_nav_exchange(self, fund_code: str, start: str, end: str) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "净值日期": ["2020-12-31", "2021-01-04", "2021-01-05"],
                "单位净值": [1.0, 1.02, 1.03],
                "累计净值": [1.0, 1.02, 1.03],
                "日增长率": [0.0, 2.0, 0.98],
                "申购状态": ["开放申购", "开放申购", "开放申购"],
                "赎回状态": ["开放赎回", "开放赎回", "开放赎回"],
            }
        )

    def fetch_fund_nav_open(self, fund_code: str) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "净值日期": ["2021-01-05", "2026-12-10"],
                "单位净值": [1.50, 1.5760],
                "日增长率": [0.5, 1.03],
            }
        )

    def fetch_fund_nav_accum(self, fund_code: str) -> pd.DataFrame:
        return pd.DataFrame(
            {"净值日期": ["2021-01-05", "2026-12-10"], "累计净值": [1.62, 1.7032]}
        )


def _repo(tmp_path) -> SqliteRepository:
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    repo.upsert_funds(
        [
            FundInfo(fund_code="513100", name="华夏纳斯达克100ETF(QDII)", fund_type="QDII"),
            FundInfo(fund_code="008888", name="易方达全球成长混合(QDII)", fund_type="混合型"),
        ]
    )
    return repo


def test_sync_fund_nav_filters_and_roundtrips(tmp_path):
    repo = _repo(tmp_path)
    stats = sync_fund_nav(
        repo,
        _FakeAdapter(),
        start=date(2021, 1, 1),
        end=date(2026, 12, 10),
    )
    assert stats["funds"] == 2
    assert stats["rows"] == 4
    assert stats["latest_nav_date"] == "2026-12-10"
    assert stats["failures"] == []
    frame = repo.load_fund_nav("513100")
    assert frame["nav_date"].tolist() == ["2021-01-04", "2021-01-05"]
    assert frame["daily_return"].iloc[-1] == pytest.approx(0.0098)
    otc = repo.load_fund_nav("008888")
    assert otc["accum_nav"].iloc[-1] == pytest.approx(1.7032)


class _FailingAdapter(_FakeAdapter):
    def fetch_fund_nav_open(self, fund_code: str) -> pd.DataFrame:
        raise AdapterError("接口限流")


def test_sync_fund_nav_records_failures(tmp_path):
    repo = _repo(tmp_path)
    stats = sync_fund_nav(
        repo,
        _FailingAdapter(),
        start=date(2021, 1, 1),
        end=date(2026, 12, 10),
    )
    assert stats["funds"] == 2
    assert stats["rows"] == 2
    assert len(stats["failures"]) == 1
    assert "008888" in stats["failures"][0]


class _AccumFailingAdapter(_FakeAdapter):
    def fetch_fund_nav_accum(self, fund_code: str) -> pd.DataFrame:
        raise AdapterError("累计净值接口限流")


def test_sync_fund_nav_keeps_unit_nav_when_accum_fails(tmp_path):
    repo = _repo(tmp_path)
    stats = sync_fund_nav(
        repo,
        _AccumFailingAdapter(),
        fund_codes=["8888"],
        start=date(2021, 1, 1),
        end=date(2026, 12, 10),
    )
    assert stats["rows"] == 2
    assert len(stats["failures"]) == 1
    assert "累计净值" in stats["failures"][0]
    assert repo.load_fund_nav("008888")["accum_nav"].isna().all()


def test_sync_fund_nav_pads_short_code(tmp_path):
    repo = _repo(tmp_path)
    seen: list[str] = []

    class _Capture(_FakeAdapter):
        def fetch_fund_nav_open(self, fund_code: str) -> pd.DataFrame:
            seen.append(fund_code)
            return super().fetch_fund_nav_open(fund_code)

    sync_fund_nav(
        repo,
        _Capture(),
        fund_codes=["8888"],
        start=date(2021, 1, 1),
        end=date(2026, 12, 10),
    )
    assert seen == ["008888"]
