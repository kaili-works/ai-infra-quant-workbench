"""回测账本（M0-T05）。

信号、订单、成交是三个不同对象；本模块只处理成交之后的现金与持仓记账，
并提供守恒校验。禁止绕过成交直接改持仓。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from enum import Enum

TOL = 1e-9


class LedgerError(ValueError):
    """账本层面的非法操作，例如超卖或现金不足。"""


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"


@dataclass(frozen=True)
class Order:
    order_id: str
    instrument_id: str
    side: Side
    quantity: float
    created_date: date
    reason: str = ""

    def __post_init__(self) -> None:
        if self.quantity <= 0:
            raise LedgerError(f"{self.order_id}: 订单数量必须为正")


@dataclass(frozen=True)
class Fill:
    fill_id: str
    order_id: str
    trade_date: date
    instrument_id: str
    side: Side
    quantity: float
    price: float
    fee: float = 0.0

    def __post_init__(self) -> None:
        if self.quantity <= 0:
            raise LedgerError(f"{self.fill_id}: 成交数量必须为正")
        if self.price < 0:
            raise LedgerError(f"{self.fill_id}: 成交价格不能为负")
        if self.fee < 0:
            raise LedgerError(f"{self.fill_id}: 费用不能为负")

    @property
    def notional(self) -> float:
        return self.quantity * self.price

    @property
    def cash_flow(self) -> float:
        """正数表示现金流入。"""
        if self.side is Side.BUY:
            return -(self.notional + self.fee)
        return self.notional - self.fee


@dataclass
class Position:
    quantity: float = 0.0
    cost_basis: float = 0.0

    @property
    def avg_cost(self) -> float:
        if self.quantity <= TOL:
            return 0.0
        return self.cost_basis / self.quantity


class PositionBook:
    def __init__(self) -> None:
        self._positions: dict[str, Position] = {}

    def get(self, instrument_id: str) -> Position:
        return self._positions.setdefault(instrument_id, Position())

    def quantity(self, instrument_id: str) -> float:
        return self.get(instrument_id).quantity

    def apply_fill(self, fill: Fill) -> None:
        position = self.get(fill.instrument_id)
        if fill.side is Side.BUY:
            position.quantity += fill.quantity
            position.cost_basis += fill.notional + fill.fee
            return

        if fill.quantity > position.quantity + TOL:
            raise LedgerError(
                f"{fill.fill_id}: 卖出 {fill.quantity} 超过持仓 {position.quantity}"
            )
        removed_cost = position.avg_cost * fill.quantity
        position.quantity -= fill.quantity
        position.cost_basis -= removed_cost
        if position.quantity <= TOL:
            position.quantity = 0.0
            position.cost_basis = 0.0

    def market_value(self, prices: Mapping[str, float]) -> float:
        total = 0.0
        for instrument_id, position in self._positions.items():
            if position.quantity <= TOL:
                continue
            if instrument_id not in prices:
                raise LedgerError(f"缺少 {instrument_id} 的估值价格")
            total += position.quantity * prices[instrument_id]
        return total

    def snapshot(self) -> dict[str, Position]:
        return {
            key: Position(quantity=pos.quantity, cost_basis=pos.cost_basis)
            for key, pos in self._positions.items()
            if pos.quantity > TOL
        }


class CashLedger:
    def __init__(self, initial_cash: float) -> None:
        if initial_cash < 0:
            raise LedgerError("初始现金不能为负")
        self._initial_cash = initial_cash
        self._cash = initial_cash
        self._dividends = 0.0
        self._fills: list[Fill] = []

    @property
    def cash(self) -> float:
        return self._cash

    @property
    def initial_cash(self) -> float:
        return self._initial_cash

    @property
    def dividends(self) -> float:
        return self._dividends

    @property
    def fills(self) -> tuple[Fill, ...]:
        return tuple(self._fills)

    def apply_fill(self, fill: Fill) -> None:
        if self._cash + fill.cash_flow < -TOL:
            raise LedgerError(
                f"{fill.fill_id}: 现金不足，需要 {-fill.cash_flow:.2f}，可用 {self._cash:.2f}"
            )
        self._cash += fill.cash_flow
        self._fills.append(fill)

    def apply_dividend(self, amount: float) -> None:
        if amount < 0:
            raise LedgerError("分红金额不能为负")
        self._cash += amount
        self._dividends += amount

    def check_conservation(self) -> bool:
        expected = self._initial_cash + self._dividends + sum(f.cash_flow for f in self._fills)
        return abs(expected - self._cash) <= 1e-6


@dataclass
class Account:
    """现金账与持仓账的组合；所有成交必须通过 ``execute``。"""

    cash: CashLedger
    positions: PositionBook = field(default_factory=PositionBook)

    @classmethod
    def open(cls, initial_cash: float) -> Account:
        return cls(cash=CashLedger(initial_cash))

    def execute(self, fill: Fill) -> None:
        self._validate(fill)
        self.cash.apply_fill(fill)
        self.positions.apply_fill(fill)

    def apply_dividend(self, amount: float) -> None:
        self.cash.apply_dividend(amount)

    def apply_split(self, instrument_id: str, share_ratio: float) -> None:
        """送转股：持仓数量按 1+share_ratio 放大，成本不变。"""
        if share_ratio <= 0:
            return
        position = self.positions.get(instrument_id)
        if position.quantity <= TOL:
            return
        position.quantity *= 1.0 + share_ratio

    def equity(self, prices: Mapping[str, float]) -> float:
        return self.cash.cash + self.positions.market_value(prices)

    def _validate(self, fill: Fill) -> None:
        if fill.side is Side.SELL:
            held = self.positions.quantity(fill.instrument_id)
            if fill.quantity > held + TOL:
                raise LedgerError(f"{fill.fill_id}: 卖出 {fill.quantity} 超过持仓 {held}")
        if self.cash.cash + fill.cash_flow < -TOL:
            raise LedgerError(
                f"{fill.fill_id}: 现金不足，需要 {-fill.cash_flow:.2f}，"
                f"可用 {self.cash.cash:.2f}"
            )
