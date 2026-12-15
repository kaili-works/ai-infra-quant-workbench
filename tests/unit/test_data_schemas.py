"""证券主数据与披露日期的标准化。"""

from __future__ import annotations

from datetime import date, datetime

import pandas as pd
import pytest

from quant_workbench.data.schemas.disclosure import normalize_disclosure, parse_report_period
from quant_workbench.data.schemas.instruments import (
    Exchange,
    SecurityStatus,
    merge_instruments,
    normalize_delisted_sh,
    normalize_sh_instruments,
    normalize_sz_instruments,
    six_digit_code,
    to_instrument_id,
)


def test_six_digit_code_handles_float_and_prefix():
    assert six_digit_code(600000.0) == "600000"
    assert six_digit_code("sh.600000") == "600000"
    assert to_instrument_id("000001", Exchange.SZ) == "000001.SZ"

    with pytest.raises(ValueError):
        six_digit_code("60000")


def test_normalize_sh_instruments():
    frame = pd.DataFrame(
        {
            "证券代码": ["600000", "688001"],
            "证券简称": ["浦发银行", "华兴源创"],
            "上市日期": ["1999-11-10", "2019-07-22"],
        }
    )

    items = normalize_sh_instruments(frame)

    assert [item.instrument_id for item in items] == ["600000.SH", "688001.SH"]
    assert items[0].list_date == date(1999, 11, 10)
    assert items[0].status is SecurityStatus.LISTED


def test_normalize_sz_instruments_cleans_internal_spaces():
    frame = pd.DataFrame(
        {
            "A股代码": ["000002"],
            "A股简称": ["万  科Ａ"],
            "A股上市日期": ["1991-01-29"],
        }
    )

    items = normalize_sz_instruments(frame)

    assert items[0].name == "万科Ａ"
    assert items[0].exchange is Exchange.SZ


def test_delisted_overrides_listed_but_keeps_list_date():
    listed = normalize_sh_instruments(
        pd.DataFrame({"证券代码": ["600001"], "证券简称": ["邯郸钢铁"], "上市日期": ["1998-01-22"]})
    )
    delisted = normalize_delisted_sh(
        pd.DataFrame(
            {
                "公司代码": ["600001"],
                "公司简称": ["邯郸钢铁退"],
                "上市日期": ["1998-01-22"],
                "暂停上市日期": ["2009-12-29"],
            }
        )
    )

    merged = merge_instruments(listed, delisted)

    assert len(merged) == 1
    item = merged[0]
    assert item.status is SecurityStatus.DELISTED
    assert item.delist_date == date(2009, 12, 29)
    assert item.list_date == date(1998, 1, 22)


def test_parse_report_period():
    assert parse_report_period("2024三季") == date(2024, 9, 30)
    assert parse_report_period("2024年报") == date(2024, 12, 31)

    with pytest.raises(ValueError):
        parse_report_period("2024三季报")


def test_normalize_disclosure_sets_conservative_available_time():
    frame = pd.DataFrame(
        {
            "股票代码": ["600000", "000001"],
            "首次预约": ["2024-10-31", "2024-10-31"],
            "初次变更": [None, "2024-10-25"],
            "二次变更": [None, None],
            "三次变更": [None, None],
            "实际披露": ["2024-10-31", None],
        }
    )

    records = normalize_disclosure(frame, "2024三季")

    first, second = records
    assert first.report_period == date(2024, 9, 30)
    assert first.actual_disclosure == date(2024, 10, 31)
    assert first.available_datetime == datetime(2024, 11, 1, 0, 0)
    assert first.schedule_changes == 0
    assert second.available_datetime is None
    assert second.schedule_changes == 1
