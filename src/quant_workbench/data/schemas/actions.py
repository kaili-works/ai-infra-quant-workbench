"""公司行动与复权因子模型（FR-BT-005、ADR-004）。

- 公司行动只记录分红送转事件，账本按除权除息日处理；
- 复权因子保存 baostock 原始的前复权/后复权/复权因子，不在入库阶段计算复权价；
- 现金分红与送转比例在源数据中均为“每 10 股”，入库时统一换算为每股。
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd
from pydantic import BaseModel, ConfigDict, model_validator

from .instruments import infer_exchange, is_b_share, six_digit_code, to_instrument_id

TOL = 1e-12


class CorporateAction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_id: str
    ex_date: date
    record_date: date | None = None
    announce_date: date | None = None
    report_period: date | None = None
    cash_per_share: float = 0.0
    share_ratio: float = 0.0
    plan_status: str = "实施分配"
    source: str = "akshare.stock_fhps_em"

    @model_validator(mode="after")
    def _check(self) -> CorporateAction:
        if self.cash_per_share < 0 or self.share_ratio < 0:
            raise ValueError("分红与送转比例不能为负")
        if self.cash_per_share <= TOL and self.share_ratio <= TOL:
            raise ValueError("分红与送转同时为零")
        if self.record_date and self.ex_date < self.record_date:
            raise ValueError("除权除息日早于股权登记日")
        return self


class AdjustFactor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_id: str
    action_date: date
    fore_factor: float | None = None
    back_factor: float | None = None
    adjust_factor: float | None = None
    source: str = "baostock.query_adjust_factor"

    @model_validator(mode="after")
    def _check(self) -> AdjustFactor:
        factors = [self.fore_factor, self.back_factor, self.adjust_factor]
        if all(item is None for item in factors):
            raise ValueError("复权因子不能全为空")
        if any(item is not None and item <= 0 for item in factors):
            raise ValueError("复权因子必须为正")
        return self


def _to_date(value: Any) -> date | None:
    if value is None:
        return None
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.date()


def _num(value: Any) -> float | None:
    if value is None:
        return None
    parsed = pd.to_numeric(value, errors="coerce")
    if pd.isna(parsed):
        return None
    return float(parsed)


def normalize_corporate_actions(
    frame: pd.DataFrame, period_label: str, source: str = "akshare.stock_fhps_em"
) -> tuple[list[CorporateAction], int]:
    """返回 (公司行动, 跳过行数)。只保留已实施且有除权日的方案。"""
    from .disclosure import parse_report_period

    report_period = parse_report_period(period_label)
    records: list[CorporateAction] = []
    skipped = 0

    for row in frame.to_dict("records"):
        raw_code = row.get("代码")
        if raw_code is None:
            skipped += 1
            continue
        try:
            digits = six_digit_code(raw_code)
        except ValueError:
            skipped += 1
            continue
        if is_b_share(digits):
            continue

        status = str(row.get("方案进度", "") or "").strip()
        if status and status != "实施分配":
            skipped += 1
            continue

        ex_date = _to_date(row.get("除权除息日"))
        if ex_date is None:
            skipped += 1
            continue

        cash_per_share = (_num(row.get("现金分红-现金分红比例")) or 0.0) / 10.0
        share_ratio = (_num(row.get("送转股份-送转总比例")) or 0.0) / 10.0
        if cash_per_share <= TOL and share_ratio <= TOL:
            skipped += 1
            continue

        records.append(
            CorporateAction(
                instrument_id=to_instrument_id(digits, infer_exchange(digits)),
                ex_date=ex_date,
                record_date=_to_date(row.get("股权登记日")),
                announce_date=_to_date(row.get("预案公告日")),
                report_period=report_period,
                cash_per_share=cash_per_share,
                share_ratio=share_ratio,
                plan_status=status or "实施分配",
                source=source,
            )
        )

    return records, skipped


def normalize_adjust_factors(
    frame: pd.DataFrame, instrument_id: str, source: str = "baostock.query_adjust_factor"
) -> tuple[list[AdjustFactor], int]:
    records: list[AdjustFactor] = []
    skipped = 0
    for row in frame.to_dict("records"):
        action_date = _to_date(row.get("dividOperateDate"))
        fore = _num(row.get("foreAdjustFactor"))
        back = _num(row.get("backAdjustFactor"))
        adjust = _num(row.get("adjustFactor"))
        if action_date is None or (fore is None and back is None and adjust is None):
            skipped += 1
            continue
        records.append(
            AdjustFactor(
                instrument_id=instrument_id,
                action_date=action_date,
                fore_factor=fore,
                back_factor=back,
                adjust_factor=adjust,
                source=source,
            )
        )
    return records, skipped
