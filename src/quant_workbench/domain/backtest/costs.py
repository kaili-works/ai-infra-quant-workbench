"""交易成本模型（FR-BT-006）。

费用与滑点全部来自配置，不写死市场规则；印花税仅卖出收取。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .ledger import Side

# A 股卖出印花税历史：2023-08-28 起由 0.1% 下调为 0.05%。
A_SHARE_STAMP_DUTY_SCHEDULE: tuple[tuple[date, float], ...] = (
    (date(2008, 9, 19), 0.001),
    (date(2023, 8, 28), 0.0005),
)


@dataclass(frozen=True)
class CostModel:
    commission_rate: float = 0.0003
    min_commission: float = 5.0
    slippage_rate: float = 0.002
    stamp_duty_rate: float = 0.0005
    stamp_duty_schedule: tuple[tuple[date, float], ...] = ()

    def buy_price(self, open_price: float) -> float:
        return open_price * (1.0 + self.slippage_rate)

    def sell_price(self, open_price: float) -> float:
        return open_price * (1.0 - self.slippage_rate)

    def stamp_duty_on(self, trade_date: date | None = None) -> float:
        if self.stamp_duty_schedule and trade_date is not None:
            applicable = [
                rate
                for day, rate in sorted(self.stamp_duty_schedule)
                if day <= trade_date
            ]
            if applicable:
                return applicable[-1]
        return self.stamp_duty_rate

    def fee(self, side: Side, notional: float, trade_date: date | None = None) -> float:
        commission = max(self.min_commission, notional * self.commission_rate)
        if side is Side.SELL:
            commission += notional * self.stamp_duty_on(trade_date)
        return commission


def default_a_share_cost() -> CostModel:
    """默认 A 股成本模型，含按日期生效的印花税调整。"""
    return CostModel(stamp_duty_schedule=A_SHARE_STAMP_DUTY_SCHEDULE)
