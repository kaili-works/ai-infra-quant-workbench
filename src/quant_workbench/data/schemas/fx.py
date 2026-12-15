"""汇率日序列（M5-5B 汇率与跨市场对齐）。"""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, ConfigDict, Field


class FxRate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    pair: str = Field(min_length=6)
    trade_date: date
    rate: float = Field(gt=0.0)
    source: str = "akshare.fx_boc_rate_sina"
