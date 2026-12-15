"""涨跌停与停牌判定（FR-BT-004）。

只处理“一字板”这种确定性无法成交的情形；盘中触板后打开的情况需要逐笔数据，
当前日线口径无法区分，不做过度推断。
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


def limit_state(
    instrument_id: str,
    is_st: bool,
    open_price: float,
    high: float,
    low: float,
    preclose: float | None,
) -> int:
    """返回 1=涨停（不能买）、-1=跌停（不能卖）、0=正常。"""
    if preclose is None or preclose <= 0:
        return 0
    if high > low + 1e-9:
        return 0
    ratio = price_limit_ratio(instrument_id, is_st)
    upper = preclose * (1.0 + ratio)
    lower = preclose * (1.0 - ratio)
    if open_price >= upper * (1.0 - TOL):
        return 1
    if open_price <= lower * (1.0 + TOL):
        return -1
    return 0
