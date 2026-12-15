"""场外 QDII 订单状态机（M5-5C）。

场外申赎与场内交易是两套规则：申请日提交时净值未知，按当日净值确认份额；
赎回确认后现金还要等 T+N 到账。这里只做状态机与账本，不接入组合回测。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from typing import Literal

TOL = 1e-9

Side = Literal["purchase", "redemption"]
Status = Literal["submitted", "confirmed", "settled", "rejected"]


class QdiiError(ValueError):
    """场外订单状态非法时抛出。"""


@dataclass(frozen=True)
class QdiiRules:
    purchase_fee_rate: float = 0.0015
    redeem_fee_rate: float = 0.005
    daily_purchase_limit: float | None = None
    suspended: bool = False


@dataclass(frozen=True)
class QdiiOrder:
    order_id: str
    fund_code: str
    side: Side
    submit_date: date
    amount: float = 0.0
    shares: float = 0.0
    nav_date: date | None = None
    nav: float | None = None
    status: Status = "submitted"
    confirmed_date: date | None = None
    settle_date: date | None = None
    confirmed_amount: float = 0.0
    confirmed_shares: float = 0.0
    fee_rate: float = 0.0
    fee: float = 0.0
    cash_delta: float = 0.0
    reason: str = ""


@dataclass
class QdiiBook:
    cash: float
    units: dict[str, float] = field(default_factory=dict)
    orders: list[QdiiOrder] = field(default_factory=list)

    def submit_purchase(
        self,
        order_id: str,
        fund_code: str,
        submit_date: date,
        amount: float,
        rules: QdiiRules,
        *,
        used_today: float = 0.0,
    ) -> QdiiOrder:
        """提交申购：金额从现金划出，净额按确认日净值折份额。"""
        if rules.suspended:
            return self._reject(order_id, fund_code, "purchase", submit_date, "暂停申购")
        if amount <= TOL:
            return self._reject(order_id, fund_code, "purchase", submit_date, "金额不足")
        if amount > self.cash + TOL:
            return self._reject(order_id, fund_code, "purchase", submit_date, "现金不足")
        confirmed_amount = amount
        reason = ""
        if rules.daily_purchase_limit is not None:
            remaining = rules.daily_purchase_limit - used_today
            if remaining <= TOL:
                return self._reject(
                    order_id, fund_code, "purchase", submit_date, "超出单日申购限额"
                )
            if amount > remaining:
                confirmed_amount = remaining
                reason = "部分确认：超出单日申购限额"
        self.cash -= confirmed_amount
        order = QdiiOrder(
            order_id=order_id,
            fund_code=fund_code,
            side="purchase",
            submit_date=submit_date,
            amount=amount,
            confirmed_amount=confirmed_amount,
            fee_rate=rules.purchase_fee_rate,
            fee=confirmed_amount * rules.purchase_fee_rate,
            reason=reason,
        )
        self.orders.append(order)
        return order

    def submit_redemption(
        self,
        order_id: str,
        fund_code: str,
        submit_date: date,
        shares: float,
        rules: QdiiRules,
    ) -> QdiiOrder:
        """提交赎回：份额先冻结，确认后按净值计净额，到账日再进现金。"""
        held = self.units.get(fund_code, 0.0)
        if rules.suspended:
            return self._reject(order_id, fund_code, "redemption", submit_date, "暂停赎回")
        if shares <= TOL:
            return self._reject(order_id, fund_code, "redemption", submit_date, "份额不足")
        if shares > held + TOL:
            return self._reject(
                order_id, fund_code, "redemption", submit_date, "超过可用份额"
            )
        self.units[fund_code] = held - shares
        order = QdiiOrder(
            order_id=order_id,
            fund_code=fund_code,
            side="redemption",
            submit_date=submit_date,
            shares=shares,
            fee_rate=rules.redeem_fee_rate,
        )
        self.orders.append(order)
        return order

    def confirm(
        self, order_id: str, nav_date: date, nav: float, confirmed_date: date
    ) -> QdiiOrder:
        """确认：按净值折算份额或计算赎回净额；净值未知的问题在这里落地。"""
        order = self._get(order_id)
        if order.status != "submitted":
            raise QdiiError(f"{order_id}: 状态 {order.status} 不能确认")
        if nav <= 0:
            raise QdiiError(f"{order_id}: 净值必须为正")
        if order.side == "purchase":
            net = order.confirmed_amount - order.fee
            updated = replace(
                order,
                status="confirmed",
                nav_date=nav_date,
                nav=nav,
                confirmed_date=confirmed_date,
                confirmed_shares=net / nav,
            )
            self.units[order.fund_code] = (
                self.units.get(order.fund_code, 0.0) + updated.confirmed_shares
            )
        else:
            gross = order.shares * nav
            updated = replace(
                order,
                status="confirmed",
                nav_date=nav_date,
                nav=nav,
                confirmed_date=confirmed_date,
                fee=gross * order.fee_rate,
                cash_delta=gross * (1.0 - order.fee_rate),
            )
        self._replace(updated)
        return updated

    def settle(self, order_id: str, settle_date: date) -> QdiiOrder:
        """到账：赎回资金进现金；申购不再产生现金流。"""
        order = self._get(order_id)
        if order.status != "confirmed":
            raise QdiiError(f"{order_id}: 状态 {order.status} 不能到账")
        if order.side == "redemption":
            self.cash += order.cash_delta
        updated = replace(order, status="settled", settle_date=settle_date)
        self._replace(updated)
        return updated

    def _reject(
        self, order_id: str, fund_code: str, side: Side, submit_date: date, reason: str
    ) -> QdiiOrder:
        order = QdiiOrder(
            order_id=order_id,
            fund_code=fund_code,
            side=side,
            submit_date=submit_date,
            status="rejected",
            reason=reason,
        )
        self.orders.append(order)
        return order

    def _get(self, order_id: str) -> QdiiOrder:
        for order in self.orders:
            if order.order_id == order_id:
                return order
        raise QdiiError(f"订单不存在：{order_id}")

    def _replace(self, updated: QdiiOrder) -> None:
        for index, order in enumerate(self.orders):
            if order.order_id == updated.order_id:
                self.orders[index] = updated
                return
        raise QdiiError(f"订单不存在：{updated.order_id}")
