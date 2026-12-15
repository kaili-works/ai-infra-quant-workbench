"""公司行动与复权因子标准化、仓储与质量检查。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant_workbench.data.quality import check_adjust_factors, check_corporate_actions
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.actions import (
    AdjustFactor,
    CorporateAction,
    normalize_adjust_factors,
    normalize_corporate_actions,
)


def _actions_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "代码": ["600000", "300803", 900929, "000001"],
            "方案进度": ["实施分配", "实施分配", "实施分配", "取消分配"],
            "现金分红-现金分红比例": [4.1, None, 2.0, 1.0],
            "送转股份-送转总比例": [None, 4.5, None, None],
            "股权登记日": ["2025-07-15", "2025-03-14", "2025-06-01", "2025-05-01"],
            "除权除息日": ["2025-07-16", "2025-03-17", "2025-06-02", "2025-05-02"],
            "预案公告日": ["2025-03-29", "2025-01-25", "2025-03-01", "2025-04-01"],
        }
    )


def _adjust_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "code": ["sh.600000", "sh.600000"],
            "dividOperateDate": ["2024-07-18", "2025-07-16"],
            "foreAdjustFactor": ["0.926782", "0.954887"],
            "backAdjustFactor": ["12.388310", "12.763991"],
            "adjustFactor": ["12.388310", "0.954887"],
        }
    )


def test_normalize_actions_converts_per_ten_shares_and_filters():
    actions, skipped = normalize_corporate_actions(_actions_frame(), "2024年报")

    assert len(actions) == 2
    assert skipped == 1  # 取消分配
    by_id = {action.instrument_id: action for action in actions}
    assert by_id["600000.SH"].cash_per_share == pytest.approx(0.41)
    assert by_id["300803.SZ"].share_ratio == pytest.approx(0.45)
    assert all(action.report_period == date(2024, 12, 31) for action in actions)


def test_action_rejects_invalid_dates_and_zero_amounts():
    with pytest.raises(ValueError, match="同时为零"):
        CorporateAction(instrument_id="600000.SH", ex_date=date(2025, 7, 16))

    with pytest.raises(ValueError, match="早于股权登记日"):
        CorporateAction(
            instrument_id="600000.SH",
            ex_date=date(2025, 7, 15),
            record_date=date(2025, 7, 16),
            cash_per_share=0.4,
        )


def test_normalize_adjust_factors():
    factors, skipped = normalize_adjust_factors(_adjust_frame(), "600000.SH")

    assert skipped == 0
    assert len(factors) == 2
    assert factors[0].action_date == date(2024, 7, 18)
    assert factors[0].back_factor == pytest.approx(12.388310)


def test_repository_roundtrip(tmp_path):
    repo = SqliteRepository(tmp_path / "q.db")
    repo.init_schema()

    actions, _ = normalize_corporate_actions(_actions_frame(), "2024年报")
    assert repo.replace_corporate_actions("2024-12-31", actions) == 2
    assert repo.count("corporate_action") == 2

    factors, _ = normalize_adjust_factors(_adjust_frame(), "600000.SH")
    assert repo.upsert_adjust_factors(factors) == 2
    assert repo.count("adjust_factor") == 2

    # 同一报告期整体替换，不会残留旧记录
    repo.replace_corporate_actions("2024-12-31", actions[:1])
    assert repo.count("corporate_action") == 1

    frame = repo.load_adjust_factors()
    assert frame.iloc[0]["instrument_id"] == "600000.SH"


def test_quality_flags_duplicates_and_nonpositive_factor():
    action = CorporateAction(
        instrument_id="600000.SH", ex_date=date(2025, 7, 16), cash_per_share=0.41
    )
    action_issues = check_corporate_actions([action, action])
    assert any(issue.code == "duplicate_key" for issue in action_issues)

    with pytest.raises(ValueError):
        AdjustFactor(
            instrument_id="600000.SH", action_date=date(2025, 7, 16), back_factor=-1.0
        )

    good = AdjustFactor(
        instrument_id="600000.SH", action_date=date(2025, 7, 16), back_factor=12.0
    )
    assert not check_adjust_factors([good])
