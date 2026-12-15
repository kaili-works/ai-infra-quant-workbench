"""证券主数据模型与标准化（FR-UNIV-001/002）。"""

from __future__ import annotations

import re
from datetime import date
from enum import Enum
from typing import Any

import pandas as pd
from pydantic import BaseModel, ConfigDict, field_validator, model_validator


class Exchange(str, Enum):
    SH = "SH"
    SZ = "SZ"
    BJ = "BJ"


class AssetType(str, Enum):
    STOCK = "stock"
    ETF = "etf"
    FUND = "fund"


class SecurityStatus(str, Enum):
    LISTED = "listed"
    DELISTED = "delisted"
    SUSPENDED = "suspended"
    UNKNOWN = "unknown"


class Instrument(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_id: str
    name: str
    exchange: Exchange
    asset_type: AssetType = AssetType.STOCK
    currency: str = "CNY"
    list_date: date | None = None
    delist_date: date | None = None
    status: SecurityStatus = SecurityStatus.LISTED
    source: str = "unknown"

    @field_validator("instrument_id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        if not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", value):
            raise ValueError(f"证券代码格式非法：{value}")
        return value

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        cleaned = re.sub(r"\s+", "", value)
        if not cleaned:
            raise ValueError("证券简称不能为空")
        return cleaned

    @model_validator(mode="after")
    def _check_dates(self) -> Instrument:
        if self.list_date and self.delist_date and self.delist_date < self.list_date:
            raise ValueError("delist_date 早于 list_date")
        if self.delist_date and self.status is SecurityStatus.LISTED:
            raise ValueError("存在 delist_date 时状态不能是 listed")
        return self


def six_digit_code(raw: Any) -> str:
    """把 600000、600000.0、'sh.600000'、1 统一成六位数字。"""
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    if isinstance(raw, int):
        if 0 <= raw < 1_000_000:
            return f"{raw:06d}"
        raise ValueError(f"无法识别的证券代码：{raw!r}")
    digits = re.sub(r"\D", "", str(raw).strip())
    if len(digits) != 6:
        raise ValueError(f"无法识别的证券代码：{raw!r}")
    return digits


def to_instrument_id(raw: Any, exchange: Exchange) -> str:
    return f"{six_digit_code(raw)}.{exchange.value}"


def infer_exchange(code: str) -> Exchange:
    if code.startswith(("60", "68", "90")):
        return Exchange.SH
    if code.startswith(("00", "30", "20")):
        return Exchange.SZ
    return Exchange.BJ


def is_b_share(code: str) -> bool:
    """沪市 B 股 900 开头、深市 B 股 200 开头，不进入 A 股研究池。"""
    return code.startswith(("200", "900"))


def _to_date(value: Any) -> date | None:
    if value is None:
        return None
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.date()


def _record(row: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in row:
            return row[key]
    return None


def normalize_sh_instruments(
    frame: pd.DataFrame, source: str = "akshare.stock_info_sh_name_code"
) -> list[Instrument]:
    return _normalize_listing(frame, Exchange.SH, "证券代码", "证券简称", "上市日期", source)


def normalize_sz_instruments(
    frame: pd.DataFrame, source: str = "akshare.stock_info_sz_name_code"
) -> list[Instrument]:
    return _normalize_listing(frame, Exchange.SZ, "A股代码", "A股简称", "A股上市日期", source)


def normalize_bj_instruments(
    frame: pd.DataFrame, source: str = "akshare.stock_info_bj_name_code"
) -> list[Instrument]:
    return _normalize_listing(frame, Exchange.BJ, "证券代码", "证券简称", "上市日期", source)


def _normalize_listing(
    frame: pd.DataFrame,
    exchange: Exchange,
    code_key: str,
    name_key: str,
    date_key: str,
    source: str,
) -> list[Instrument]:
    instruments: list[Instrument] = []
    for row in frame.to_dict("records"):
        code = _record(row, code_key)
        name = _record(row, name_key)
        if code is None or name is None:
            continue
        instruments.append(
            Instrument(
                instrument_id=to_instrument_id(code, exchange),
                name=str(name),
                exchange=exchange,
                list_date=_to_date(_record(row, date_key)),
                status=SecurityStatus.LISTED,
                source=source,
            )
        )
    return instruments


def normalize_delisted_sh(
    frame: pd.DataFrame, source: str = "akshare.stock_info_sh_delist"
) -> list[Instrument]:
    return _normalize_delisted(frame, Exchange.SH, "公司代码", "公司简称", "暂停上市日期", source)


def normalize_delisted_sz(
    frame: pd.DataFrame, source: str = "akshare.stock_info_sz_delist"
) -> list[Instrument]:
    return _normalize_delisted(frame, Exchange.SZ, "证券代码", "证券简称", "终止上市日期", source)


def _normalize_delisted(
    frame: pd.DataFrame, exchange: Exchange, code_key: str, name_key: str, date_key: str, source: str
) -> list[Instrument]:
    instruments: list[Instrument] = []
    for row in frame.to_dict("records"):
        code = _record(row, code_key)
        name = _record(row, name_key)
        delist_date = _to_date(_record(row, date_key))
        if code is None or name is None or delist_date is None:
            continue
        instruments.append(
            Instrument(
                instrument_id=to_instrument_id(code, exchange),
                name=str(name),
                exchange=exchange,
                list_date=_to_date(_record(row, "上市日期")),
                delist_date=delist_date,
                status=SecurityStatus.DELISTED,
                source=source,
            )
        )
    return instruments


def merge_instruments(*groups: list[Instrument]) -> list[Instrument]:
    """合并上市与退市名单；同一代码以退市信息为准，保留上市日期。"""
    merged: dict[str, Instrument] = {}
    for group in groups:
        for instrument in group:
            existing = merged.get(instrument.instrument_id)
            if existing is None:
                merged[instrument.instrument_id] = instrument
                continue
            if instrument.delist_date and not existing.delist_date:
                merged[instrument.instrument_id] = instrument.model_copy(
                    update={"list_date": existing.list_date or instrument.list_date}
                )
    return sorted(merged.values(), key=lambda item: item.instrument_id)
