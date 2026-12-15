"""汇率同步与人民币收益换算（M5-5B 汇率与跨市场对齐）。

汇率取新浪·中国银行人民币牌价历史的“中行折算价”，按 100 外币单位换算成
每 1 单位外币的人民币价格。换算只用于把外币指数收益折成人民币收益，
不改变场内 ETF 的人民币成交价。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

import pandas as pd

from ..data.repositories.sqlite_repo import SqliteRepository
from ..data.schemas.fx import FxRate

PAIR_SYMBOLS: dict[str, str] = {"USDCNY": "美元", "HKDCNY": "港币", "EURCNY": "欧元"}
MARKET_PAIRS: dict[str, str] = {"us": "USDCNY", "hk": "HKDCNY"}


def normalize_fx_frame(frame: pd.DataFrame, pair: str) -> list[FxRate]:
    """把中行牌价表转成汇率序列；折算价按 100 外币单位计价，需除以 100。"""
    if frame is None or frame.empty:
        return []
    records: list[FxRate] = []
    seen: set[date] = set()
    for row in frame.to_dict("records"):
        parsed = pd.to_datetime(row.get("日期"), errors="coerce")
        if pd.isna(parsed):
            continue
        value = pd.to_numeric(row.get("中行折算价"), errors="coerce")
        if pd.isna(value) or float(value) <= 0:
            continue
        trade_date = parsed.date()
        if trade_date in seen:
            continue
        seen.add(trade_date)
        records.append(FxRate(pair=pair, trade_date=trade_date, rate=float(value) / 100.0))
    records.sort(key=lambda item: item.trade_date)
    return records


def sync_fx_rates(
    repository: SqliteRepository,
    adapter: Any,
    *,
    pairs: Sequence[str],
    start: date,
    end: date,
) -> dict[str, Any]:
    failures: list[str] = []
    rows = 0
    for pair in pairs:
        symbol = PAIR_SYMBOLS.get(pair)
        if symbol is None:
            failures.append(f"{pair}: 未配置中文币种名")
            continue
        try:
            frame = adapter.fetch_fx_boc(
                symbol, start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
            )
        except Exception as exc:  # noqa: BLE001 - 单币种失败不阻断整体
            failures.append(f"{pair}: {exc}")
            continue
        records = [
            item
            for item in normalize_fx_frame(frame, pair)
            if start <= item.trade_date <= end
        ]
        rows += repository.upsert_fx_rates(records)
    return {
        "pairs": list(pairs),
        "rows": rows,
        "failures": failures,
        "start": start.isoformat(),
        "end": end.isoformat(),
    }


def load_fx_series(
    repository: SqliteRepository, pair: str, start: date, end: date
) -> dict[date, float]:
    frame = repository.load_fx_rates(pair, start, end)
    if frame.empty:
        return {}
    return {
        date.fromisoformat(str(row["trade_date"])[:10]): float(row["rate"])
        for row in frame.to_dict("records")
    }


def to_cny_returns(
    foreign_returns: Mapping[date, float],
    fx_series: Mapping[date, float],
) -> dict[date, float]:
    """外币收益折人民币：先按外币涨跌，再叠汇率变动，缺汇率的日子沿用前值。"""
    result: dict[date, float] = {}
    previous: float | None = None
    for day in sorted(foreign_returns):
        rate = fx_series.get(day)
        if rate is None:
            if previous is None:
                continue
            result[day] = foreign_returns[day]
            continue
        if previous is None or previous <= 0:
            result[day] = foreign_returns[day]
        else:
            result[day] = (1.0 + foreign_returns[day]) * (rate / previous) - 1.0
        previous = rate
    return result
