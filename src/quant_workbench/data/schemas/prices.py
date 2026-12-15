"""日线行情模型与标准化（FR-DATA-003、FR-BT-004）。

只保存未复权价格；复权因子与公司行动由后续模块单独处理。
停牌日保留 `trade_status=0` 的记录，但无有效收盘价的行会被跳过并计入问题数。
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd
from pydantic import BaseModel, ConfigDict, model_validator

TOL = 1e-9


class PriceBar(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_id: str
    trade_date: date
    open: float
    high: float
    low: float
    close: float
    preclose: float | None = None
    volume: float = 0.0
    amount: float = 0.0
    is_st: bool = False
    trade_status: str = "1"
    source: str = "baostock"

    @model_validator(mode="after")
    def _check(self) -> PriceBar:
        if self.high + TOL < self.low:
            raise ValueError("high 小于 low")
        if min(self.open, self.high, self.low, self.close) < 0:
            raise ValueError("价格不能为负")
        if self.volume < 0 or self.amount < 0:
            raise ValueError("成交量与成交额不能为负")
        return self


def _num(value: Any) -> float | None:
    if value is None:
        return None
    parsed = pd.to_numeric(value, errors="coerce")
    if pd.isna(parsed):
        return None
    return float(parsed)


def normalize_daily_bars(
    frame: pd.DataFrame, instrument_id: str, source: str = "baostock"
) -> tuple[list[PriceBar], int]:
    """返回 (有效行情, 被跳过的无收盘价行数)。"""
    if frame.empty:
        return [], 0

    bars: list[PriceBar] = []
    skipped = 0
    for row in frame.to_dict("records"):
        close = _num(row.get("close"))
        if close is None or close <= 0:
            skipped += 1
            continue
        open_ = _num(row.get("open"))
        high = _num(row.get("high"))
        low = _num(row.get("low"))
        preclose = _num(row.get("preclose"))
        if open_ is None or high is None or low is None:
            skipped += 1
            continue

        trade_date = pd.to_datetime(row.get("trade_date"), errors="coerce")
        if pd.isna(trade_date):
            skipped += 1
            continue

        bars.append(
            PriceBar(
                instrument_id=instrument_id,
                trade_date=trade_date.date(),
                open=open_,
                high=high,
                low=low,
                close=close,
                preclose=preclose,
                volume=_num(row.get("volume")) or 0.0,
                amount=_num(row.get("amount")) or 0.0,
                is_st=str(row.get("is_st", "0")) in {"1", "True", "true"},
                trade_status=str(row.get("trade_status", "1")),
                source=source,
            )
        )
    return bars, skipped
