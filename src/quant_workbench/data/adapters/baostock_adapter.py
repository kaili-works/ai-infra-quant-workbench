"""Baostock 适配器：日线行情、历史 ST 状态与生命周期（ADR-001）。

baostock 基于长连接，每次查询都是独立 RPC；批量同步应在同一 session 内循环，
并在调用方控制请求间隔与失败熔断。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import pandas as pd

from ..schemas.actions import AdjustFactor, normalize_adjust_factors
from ..schemas.prices import PriceBar, normalize_daily_bars
from .base import AdapterError, RawStore

_FIELDS = "date,code,open,high,low,close,preclose,volume,amount,tradestatus,isST"
_COLUMNS = [
    "trade_date",
    "code",
    "open",
    "high",
    "low",
    "close",
    "preclose",
    "volume",
    "amount",
    "trade_status",
    "is_st",
]


def to_baostock_code(instrument_id: str) -> str:
    code, _, exchange = instrument_id.partition(".")
    prefix = {"SH": "sh", "SZ": "sz", "BJ": "bj"}.get(exchange.upper())
    if prefix is None:
        raise ValueError(f"不支持的交易所：{exchange}")
    return f"{prefix}.{code}"


@dataclass(frozen=True)
class DailyBarBatch:
    instrument_id: str
    bars: list[PriceBar] = field(default_factory=list)
    skipped: int = 0
    raw_rows: int = 0
    error: str | None = None


@dataclass(frozen=True)
class AdjustFactorBatch:
    instrument_id: str
    factors: list[AdjustFactor] = field(default_factory=list)
    skipped: int = 0
    raw_rows: int = 0
    error: str | None = None


class BaostockAdapter:
    def __init__(
        self,
        raw_store: RawStore | None = None,
        sleep: Callable[[float], None] = time.sleep,
        min_interval: float = 0.05,
    ) -> None:
        self._raw_store = raw_store
        self._sleep = sleep
        self._min_interval = min_interval

    @contextmanager
    def session(self) -> Iterator[Any]:
        import baostock as bs

        login = bs.login()
        if login.error_code != "0":
            raise AdapterError(f"baostock 登录失败：{login.error_msg}")
        try:
            yield bs
        finally:
            bs.logout()

    def fetch_daily_bars(
        self, instrument_id: str, start: date, end: date
    ) -> tuple[list[PriceBar], int, int]:
        """返回 (有效行情, 无收盘价跳过行数, 原始行数)。"""
        with self.session() as bs:
            frame = self._query(bs, instrument_id, start, end)
        return self._finish(instrument_id, frame)

    def iter_daily_bars(
        self, instrument_ids: list[str], start: date, end: date
    ) -> Iterator[DailyBarBatch]:
        """在同一 session 内批量拉取；单只失败不中断整批。"""
        with self.session() as bs:
            for instrument_id in instrument_ids:
                try:
                    frame = self._query(bs, instrument_id, start, end)
                    bars, skipped, raw_rows = self._finish(instrument_id, frame)
                except AdapterError as exc:
                    yield DailyBarBatch(instrument_id=instrument_id, error=str(exc))
                    continue
                yield DailyBarBatch(
                    instrument_id=instrument_id,
                    bars=bars,
                    skipped=skipped,
                    raw_rows=raw_rows,
                )

    def _query(self, bs: Any, instrument_id: str, start: date, end: date) -> pd.DataFrame:
        result = bs.query_history_k_data_plus(
            to_baostock_code(instrument_id),
            _FIELDS,
            start_date=start.isoformat(),
            end_date=end.isoformat(),
            frequency="d",
            adjustflag="3",
        )
        if result.error_code != "0":
            raise AdapterError(f"baostock 查询失败 {instrument_id}：{result.error_msg}")
        rows: list[list[str]] = []
        while result.next():
            rows.append(result.get_row_data())
        return pd.DataFrame(rows, columns=_COLUMNS)

    def _finish(
        self, instrument_id: str, frame: pd.DataFrame
    ) -> tuple[list[PriceBar], int, int]:
        if self._raw_store is not None:
            self._raw_store.save_frame(f"baostock.daily_{instrument_id}", frame)
        bars, skipped = normalize_daily_bars(frame, instrument_id)
        self._sleep(self._min_interval)
        return bars, skipped, len(frame)

    def fetch_adjust_factors(
        self, instrument_id: str, start: date, end: date
    ) -> tuple[list[AdjustFactor], int, int]:
        with self.session() as bs:
            frame = self._query_adjust(bs, instrument_id, start, end)
        return self._finish_adjust(instrument_id, frame)

    def iter_adjust_factors(
        self, instrument_ids: list[str], start: date, end: date
    ) -> Iterator[AdjustFactorBatch]:
        with self.session() as bs:
            for instrument_id in instrument_ids:
                try:
                    frame = self._query_adjust(bs, instrument_id, start, end)
                    factors, skipped, raw_rows = self._finish_adjust(instrument_id, frame)
                except AdapterError as exc:
                    yield AdjustFactorBatch(instrument_id=instrument_id, error=str(exc))
                    continue
                yield AdjustFactorBatch(
                    instrument_id=instrument_id,
                    factors=factors,
                    skipped=skipped,
                    raw_rows=raw_rows,
                )

    def _query_adjust(self, bs: Any, instrument_id: str, start: date, end: date) -> pd.DataFrame:
        result = bs.query_adjust_factor(
            code=to_baostock_code(instrument_id),
            start_date=start.isoformat(),
            end_date=end.isoformat(),
        )
        if result.error_code != "0":
            raise AdapterError(f"baostock 复权因子查询失败 {instrument_id}：{result.error_msg}")
        rows: list[list[str]] = []
        while result.next():
            rows.append(result.get_row_data())
        return pd.DataFrame(
            rows,
            columns=[
                "code",
                "dividOperateDate",
                "foreAdjustFactor",
                "backAdjustFactor",
                "adjustFactor",
            ],
        )

    def _finish_adjust(
        self, instrument_id: str, frame: pd.DataFrame
    ) -> tuple[list[AdjustFactor], int, int]:
        if self._raw_store is not None:
            self._raw_store.save_frame(f"baostock.adjust_{instrument_id}", frame)
        factors, skipped = normalize_adjust_factors(frame, instrument_id)
        self._sleep(self._min_interval)
        return factors, skipped, len(frame)

    def fetch_benchmark_bars(self, index_code: str, start: date, end: date) -> list[tuple[date, float]]:
        """拉取指数日线收盘价（如 sh.000300），返回 (交易日, 收盘价)。"""
        with self.session() as bs:
            result = bs.query_history_k_data_plus(
                index_code,
                "date,code,open,high,low,close,preclose,volume,amount",
                start_date=start.isoformat(),
                end_date=end.isoformat(),
                frequency="d",
            )
            if result.error_code != "0":
                raise AdapterError(f"baostock 指数查询失败 {index_code}：{result.error_msg}")
            rows: list[list[str]] = []
            while result.next():
                rows.append(result.get_row_data())

        frame = pd.DataFrame(
            rows,
            columns=["date", "code", "open", "high", "low", "close", "preclose", "volume", "amount"],
        )
        if self._raw_store is not None:
            self._raw_store.save_frame(f"baostock.index_{index_code}", frame)
        bars: list[tuple[date, float]] = []
        for row in frame.to_dict("records"):
            close = pd.to_numeric(row.get("close"), errors="coerce")
            day = pd.to_datetime(row.get("date"), errors="coerce")
            if pd.isna(close) or pd.isna(day) or float(close) <= 0:
                continue
            bars.append((day.date(), float(close)))
        return bars

    def fetch_stock_industry(self) -> pd.DataFrame:
        """返回 code、industry、industryClassification（申万行业）。"""
        with self.session() as bs:
            result = bs.query_stock_industry()
            if result.error_code != "0":
                raise AdapterError(f"baostock query_stock_industry 失败：{result.error_msg}")
            rows: list[list[str]] = []
            while result.next():
                rows.append(result.get_row_data())

        return pd.DataFrame(rows, columns=["updateDate", "code", "name", "industry", "industryClassification"])

    def fetch_stock_basic(self) -> pd.DataFrame:
        """返回 code、name、ipo_date、out_date、type、status。"""
        with self.session() as bs:
            result = bs.query_stock_basic()
            if result.error_code != "0":
                raise AdapterError(f"baostock query_stock_basic 失败：{result.error_msg}")
            rows: list[list[str]] = []
            while result.next():
                rows.append(result.get_row_data())

        return pd.DataFrame(
            rows, columns=["code", "name", "ipo_date", "out_date", "type", "status"]
        )
