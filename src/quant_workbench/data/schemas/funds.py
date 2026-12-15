"""基金主数据与持仓标准化（M4-4D）。

基金持仓没有真实公告日，`available_date` 是按报告期加保守滞后的推断值：
季度披露 +15 个工作日，半年/年报披露 +90 天。必须在展示与报告中标注推断。
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any, Literal

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .instruments import infer_exchange, six_digit_code, to_instrument_id

_QUARTER_PATTERN = re.compile(r"(?P<year>\d{4})年(?P<quarter>[1-4])季度")
_QUARTER_END = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}


class FundInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    fund_code: str = Field(min_length=1)
    name: str = Field(min_length=1)
    fund_type: str = ""
    source: str = "akshare.fund_name_em"


class FundNav(BaseModel):
    """基金净值日序列（M5-5B）。

    `daily_return` 统一存小数（0.0063 表示 0.63%），源接口返回的是百分数。
    场外基金接口没有申购/赎回状态时留空字符串。
    """

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    fund_code: str = Field(min_length=1)
    nav_date: date
    unit_nav: float = Field(gt=0.0)
    accum_nav: float | None = None
    daily_return: float | None = None
    purchase_status: str = ""
    redemption_status: str = ""
    source: str = "akshare.fund_exchange_nav_hist_em"


class FundPrice(BaseModel):
    """场内基金/ETF 日行情（M5-5B），未复权，复用 Sina 日线口径。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    fund_code: str = Field(min_length=1)
    trade_date: date
    open: float = Field(ge=0.0)
    high: float = Field(ge=0.0)
    low: float = Field(ge=0.0)
    close: float = Field(gt=0.0)
    volume: float | None = None
    amount: float | None = None
    source: str = "akshare.fund_etf_hist_sina"


class FundFee(BaseModel):
    """基金费率（M5-5D 前置）。

    `rate` 统一存小数（0.006 表示 0.6%）；`rate_text` 保留原始文本，
    便于区分“每年”“分档条件”等口径。
    """

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    fund_code: str = Field(min_length=1)
    fee_type: str = "operation"
    item: str = Field(min_length=1)
    condition: str = ""
    rate: float | None = None
    rate_text: str = ""
    source: str = "akshare.fund_fee_em"


class FundHolding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    fund_code: str = Field(min_length=1)
    report_period: date
    quarter_label: str
    instrument_id: str = Field(min_length=1)
    stock_name: str = ""
    weight: float = Field(ge=0.0, le=1.0)
    shares: float | None = None
    market_value: float | None = None
    available_date: date
    disclosure_kind: Literal["quarterly", "semiannual"]
    is_global: bool = False
    source: str = "akshare.fund_portfolio_hold_em"

    @field_validator("weight")
    @classmethod
    def _check_weight(cls, value: float) -> float:
        if value > 1.0 + 1e-9:
            raise ValueError(f"基金持仓权重不能大于 1：{value}")
        return min(value, 1.0)


def parse_quarter(label: str) -> tuple[date, int]:
    match = _QUARTER_PATTERN.search(str(label))
    if match is None:
        raise ValueError(f"无法识别基金报告期：{label!r}")
    year = int(match.group("year"))
    quarter = int(match.group("quarter"))
    month, day = _QUARTER_END[quarter]
    return date(year, month, day), quarter


def inferred_available_date(report_period: date, quarter: int) -> date:
    if quarter in (2, 4):
        return report_period + timedelta(days=90)
    business_days = pd.bdate_range(report_period, periods=16)
    return business_days[-1].date()


def _to_float(value: Any) -> float | None:
    parsed = pd.to_numeric(value, errors="coerce")
    if pd.isna(parsed):
        return None
    return float(parsed)


def normalize_fund_list(frame: pd.DataFrame) -> list[FundInfo]:
    records: list[FundInfo] = []
    for row in frame.to_dict("records"):
        code = str(row.get("基金代码") or "").strip()
        name = str(row.get("基金简称") or "").strip()
        if not code or not name:
            continue
        records.append(
            FundInfo(
                fund_code=code,
                name=name,
                fund_type=str(row.get("基金类型") or "").strip(),
            )
        )
    return records


def normalize_fund_holdings(
    frame: pd.DataFrame, fund_code: str, source: str = "akshare.fund_portfolio_hold_em"
) -> list[FundHolding]:
    records: list[FundHolding] = []
    seen: set[tuple[date, str]] = set()
    for row in frame.to_dict("records"):
        try:
            report_period, quarter = parse_quarter(str(row.get("季度") or ""))
        except ValueError:
            continue
        raw_code = str(row.get("股票代码") or "").strip().upper()
        if not raw_code:
            continue
        is_global = False
        try:
            digits = six_digit_code(raw_code)
            instrument_id = to_instrument_id(digits, infer_exchange(digits))
        except ValueError:
            instrument_id = raw_code
            is_global = True
        weight = _to_float(row.get("占净值比例"))
        if weight is None or weight < 0:
            continue
        key = (report_period, instrument_id)
        if key in seen:
            continue
        seen.add(key)
        records.append(
            FundHolding(
                fund_code=fund_code,
                report_period=report_period,
                quarter_label=str(row.get("季度") or ""),
                instrument_id=instrument_id,
                stock_name=str(row.get("股票名称") or "").strip(),
                weight=min(weight / 100.0, 1.0),
                shares=_to_float(row.get("持股数")),
                market_value=_to_float(row.get("持仓市值")),
                available_date=inferred_available_date(report_period, quarter),
                disclosure_kind="semiannual" if quarter in (2, 4) else "quarterly",
                is_global=is_global,
                source=source,
            )
        )
    return records


def normalize_fund_accum(frame: pd.DataFrame) -> dict[date, float]:
    """标准化场外“累计净值走势”：返回 日期 → 累计净值，用于分红调整。"""
    if frame is None or frame.empty:
        return {}
    result: dict[date, float] = {}
    for row in frame.to_dict("records"):
        parsed = pd.to_datetime(row.get("净值日期"), errors="coerce")
        if pd.isna(parsed):
            continue
        value = _to_float(row.get("累计净值"))
        if value is None or value <= 0:
            continue
        result[parsed.date()] = value
    return result


def normalize_fund_nav(
    frame: pd.DataFrame,
    fund_code: str,
    source: str = "akshare.fund_exchange_nav_hist_em",
) -> list[FundNav]:
    """标准化场内/场外净值序列；无法识别日期或单位净值的行直接跳过。"""
    if frame is None or frame.empty:
        return []
    records: list[FundNav] = []
    seen: set[date] = set()
    for row in frame.to_dict("records"):
        parsed = pd.to_datetime(row.get("净值日期"), errors="coerce")
        if pd.isna(parsed):
            continue
        nav_date = parsed.date()
        if nav_date in seen:
            continue
        unit_nav = _to_float(row.get("单位净值"))
        if unit_nav is None or unit_nav <= 0:
            continue
        seen.add(nav_date)
        daily = _to_float(row.get("日增长率"))
        records.append(
            FundNav(
                fund_code=fund_code,
                nav_date=nav_date,
                unit_nav=unit_nav,
                accum_nav=_to_float(row.get("累计净值")),
                daily_return=None if daily is None else daily / 100.0,
                purchase_status=str(row.get("申购状态") or "").strip(),
                redemption_status=str(row.get("赎回状态") or "").strip(),
                source=source,
            )
        )
    records.sort(key=lambda item: item.nav_date)
    return records


def normalize_fund_price(
    frame: pd.DataFrame,
    fund_code: str,
    source: str = "akshare.fund_etf_hist_sina",
) -> list[FundPrice]:
    """标准化 Sina 场内日线（date/open/high/low/close/volume/amount）。"""
    if frame is None or frame.empty:
        return []
    records: list[FundPrice] = []
    seen: set[date] = set()
    for row in frame.to_dict("records"):
        parsed = pd.to_datetime(row.get("date") or row.get("日期"), errors="coerce")
        if pd.isna(parsed):
            continue
        trade_date = parsed.date()
        if trade_date in seen:
            continue
        close = _to_float(row.get("close") or row.get("收盘"))
        if close is None or close <= 0:
            continue
        seen.add(trade_date)
        records.append(
            FundPrice(
                fund_code=fund_code,
                trade_date=trade_date,
                open=_to_float(row.get("open") or row.get("开盘")) or close,
                high=_to_float(row.get("high") or row.get("最高")) or close,
                low=_to_float(row.get("low") or row.get("最低")) or close,
                close=close,
                volume=_to_float(row.get("volume") or row.get("成交量")),
                amount=_to_float(row.get("amount") or row.get("成交额")),
                source=source,
            )
        )
    records.sort(key=lambda item: item.trade_date)
    return records


_FEE_RATE_PATTERN = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*%")


def normalize_fund_fee(
    frame: pd.DataFrame,
    fund_code: str,
    fee_type: str = "operation",
    source: str = "akshare.fund_fee_em",
) -> list[FundFee]:
    """解析 `fund_fee_em` 的两种表：宽表（运作费用）与标准三列。"""
    if frame is None or frame.empty:
        return []
    pairs: list[tuple[str, str, str]] = []
    columns = {str(column).strip() for column in frame.columns}
    if {"费用类型", "费用"} <= columns:
        for row in frame.to_dict("records"):
            pairs.append(
                (
                    str(row.get("费用类型") or "").strip(),
                    str(row.get("条件或名称") or "").strip(),
                    str(row.get("费用") or "").strip(),
                )
            )
    else:
        values = frame.iloc[0].tolist()
        for index in range(0, len(values) - 1, 2):
            pairs.append((str(values[index]).strip(), "", str(values[index + 1]).strip()))

    records: list[FundFee] = []
    for item, condition, text in pairs:
        if not item or "费率" not in item:
            continue
        match = _FEE_RATE_PATTERN.search(text)
        if match is not None:
            rate = float(match.group(1)) / 100.0
        else:
            try:
                raw = float(text.replace(",", ""))
            except ValueError:
                rate = None
            else:
                rate = raw / 100.0 if 0.0 < raw <= 100.0 else None
        records.append(
            FundFee(
                fund_code=fund_code,
                fee_type=fee_type,
                item=item,
                condition=condition,
                rate=rate,
                rate_text=text,
                source=source,
            )
        )
    return records
