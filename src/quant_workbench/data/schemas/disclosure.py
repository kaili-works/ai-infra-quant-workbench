"""披露日期模型与标准化（ADR-001）。

公告日唯一来源为巨潮披露接口；可用时点按“披露日次日零点”保守处理，
避免盘中信号读取当日尚未收盘后披露的数据。
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import Any

import pandas as pd
from pydantic import BaseModel, ConfigDict, model_validator

from .instruments import infer_exchange, is_b_share, to_instrument_id

_PERIOD_PATTERN = re.compile(r"^(?P<year>\d{4})(?P<kind>一季|半年|三季|年报)$")
_PERIOD_END: dict[str, tuple[int, int]] = {
    "一季": (3, 31),
    "半年": (6, 30),
    "三季": (9, 30),
    "年报": (12, 31),
}


def parse_report_period(label: str) -> date:
    """把 “2024三季” 解析成 2024-09-30。"""
    match = _PERIOD_PATTERN.match(label.strip())
    if match is None:
        raise ValueError(f"无法识别的报告期：{label!r}，应形如 2024年报 / 2024一季 / 2024半年 / 2024三季")
    month, day = _PERIOD_END[match.group("kind")]
    return date(int(match.group("year")), month, day)


class DisclosureRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_id: str
    report_period: date
    actual_disclosure: date | None = None
    first_scheduled: date | None = None
    schedule_changes: int = 0
    available_datetime: datetime | None = None
    source: str = "cninfo_disclosure"

    @model_validator(mode="after")
    def _check(self) -> DisclosureRecord:
        if self.actual_disclosure and self.actual_disclosure < self.report_period:
            raise ValueError("实际披露日早于报告期结束日")
        expected = (
            datetime.combine(self.actual_disclosure + timedelta(days=1), time.min)
            if self.actual_disclosure
            else None
        )
        if expected != self.available_datetime:
            raise ValueError("available_datetime 必须等于实际披露日的次日零点")
        return self


def _to_date(value: Any) -> date | None:
    if value is None:
        return None
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.date()


def normalize_disclosure(
    frame: pd.DataFrame, period_label: str, source: str = "cninfo_disclosure"
) -> list[DisclosureRecord]:
    report_period = parse_report_period(period_label)
    records: list[DisclosureRecord] = []
    for row in frame.to_dict("records"):
        code = row.get("股票代码")
        if code is None:
            continue
        digits = re.sub(r"\D", "", str(int(code)) if isinstance(code, float) else str(code))
        if len(digits) != 6:
            continue
        # B 股（沪 900、深 200）不进入 A 股研究池
        if is_b_share(digits):
            continue
        actual = _to_date(row.get("实际披露"))
        changes = sum(1 for key in ("初次变更", "二次变更", "三次变更") if _to_date(row.get(key)))
        available = (
            datetime.combine(actual + timedelta(days=1), time.min)
            if actual is not None
            else None
        )
        records.append(
            DisclosureRecord(
                instrument_id=to_instrument_id(digits, infer_exchange(digits)),
                report_period=report_period,
                actual_disclosure=actual,
                first_scheduled=_to_date(row.get("首次预约")),
                schedule_changes=changes,
                available_datetime=available,
                source=source,
            )
        )
    return records
