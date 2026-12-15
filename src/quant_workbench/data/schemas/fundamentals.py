"""财务指标模型与标准化（FR-DATA-003、FR-STOCK-004）。

采用长表存储：一行一个指标，便于后续扩展不同报表口径。
公告日不在此表重复保存，统一由 ``disclosure_date`` 按（代码, 报告期）关联，
避免出现两套公告时间。
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from .instruments import infer_exchange, is_b_share, six_digit_code, to_instrument_id

METRIC_SOURCES: dict[str, str] = {
    "eps": "每股收益",
    "revenue": "营业总收入-营业总收入",
    "revenue_yoy": "营业总收入-同比增长",
    "net_profit": "净利润-净利润",
    "net_profit_yoy": "净利润-同比增长",
    "bps": "每股净资产",
    "roe": "净资产收益率",
    "ocfps": "每股经营现金流量",
    "gross_margin": "销售毛利率",
}

METRIC_UNITS: dict[str, str] = {
    "eps": "元",
    "revenue": "元",
    "revenue_yoy": "%",
    "net_profit": "元",
    "net_profit_yoy": "%",
    "bps": "元",
    "roe": "%",
    "ocfps": "元",
    "gross_margin": "%",
}


class FundamentalRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_id: str
    report_period: date
    metric: str
    value: float
    unit: str
    source: str = "akshare.stock_yjbb_em"

    @field_validator("metric")
    @classmethod
    def _known_metric(cls, value: str) -> str:
        if value not in METRIC_UNITS:
            raise ValueError(f"未注册的财务指标：{value}")
        return value

    @model_validator(mode="after")
    def _check_unit(self) -> FundamentalRecord:
        if self.unit != METRIC_UNITS[self.metric]:
            raise ValueError(f"{self.metric} 的单位应为 {METRIC_UNITS[self.metric]}")
        return self


def _num(value: Any) -> float | None:
    if value is None:
        return None
    parsed = pd.to_numeric(value, errors="coerce")
    if pd.isna(parsed):
        return None
    return float(parsed)


def normalize_fundamentals(
    frame: pd.DataFrame, period_label: str, source: str = "akshare.stock_yjbb_em"
) -> tuple[list[FundamentalRecord], int]:
    """返回 (指标记录, 无任何有效指标的标的数)。

    注意：源表的“最新公告日期”是污染字段，这里完全不读取。
    """
    from .disclosure import parse_report_period

    report_period = parse_report_period(period_label)
    records: list[FundamentalRecord] = []
    skipped = 0

    for row in frame.to_dict("records"):
        raw_code = row.get("股票代码")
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

        instrument_id = to_instrument_id(digits, infer_exchange(digits))
        has_value = False
        for metric, column in METRIC_SOURCES.items():
            value = _num(row.get(column))
            if value is None:
                continue
            has_value = True
            records.append(
                FundamentalRecord(
                    instrument_id=instrument_id,
                    report_period=report_period,
                    metric=metric,
                    value=value,
                    unit=METRIC_UNITS[metric],
                    source=source,
                )
            )
        if not has_value:
            skipped += 1

    return records, skipped
