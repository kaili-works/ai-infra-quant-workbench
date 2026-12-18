"""涨跌停与停牌判定（FR-BT-004）。

开盘价达到涨跌停价即视为无法按 T+1 开盘价成交：一字板与开盘封板后盘中
打开的日线无法区分排队与部分成交，统一按“开盘涨停不能买、开盘跌停不能卖”
处理，不做盘中触板的过度推断。
"""

from __future__ import annotations

TOL = 0.001


def price_limit_ratio(instrument_id: str, is_st: bool) -> float:
    code = instrument_id.partition(".")[0]
    if is_st:
        return 0.05
    if code.startswith(("300", "301", "688")):
        return 0.20
    return 0.10


def limit_price(price: float, ratio: float, *, upper: bool) -> float:
    """按交易所口径把涨跌停价取整到分。"""
    raw = price * (1.0 + ratio) if upper else price * (1.0 - ratio)
    return round(raw + 1e-9, 2)


def limit_state(
    instrument_id: str,
    is_st: bool,
    open_price: float,
    high: float,
    low: float,
    preclose: float | None,
) -> int:
    """返回 1=开盘涨停（不能买）、-1=开盘跌停（不能卖）、0=正常。

    `high` / `low` 保留在签名中以兼容日线数据接口，判断只使用开盘价与昨收。
    """
    if preclose is None or preclose <= 0:
        return 0
    ratio = price_limit_ratio(instrument_id, is_st)
    upper = limit_price(preclose, ratio, upper=True)
    lower = limit_price(preclose, ratio, upper=False)
    if open_price >= upper - TOL:
        return 1
    if open_price <= lower + TOL:
        return -1
    return 0
