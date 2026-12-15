"""个人持仓：追加式事件与组合聚合（M4-4E）。

持仓变动只追加事件，不覆盖历史；聚合按事件日期与入库顺序重放。
真实持仓与策略模拟组合在服务层和页面严格分开，不混算收益。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

TOL = 1e-9


class HoldingError(ValueError):
    """持仓事件非法或聚合失败。"""


class HoldingEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    event_id: str = Field(min_length=1)
    instrument_id: str = Field(min_length=1)
    event_type: Literal["init", "buy", "sell"]
    event_date: date
    quantity: float = Field(gt=0)
    price: float = Field(ge=0)
    fee: float = Field(default=0.0, ge=0.0)
    note: str = ""
    batch_id: str | None = None
    source: str = "manual"
    created_at: datetime | None = None

    @model_validator(mode="after")
    def _check_price(self) -> HoldingEvent:
        if self.event_type == "sell" and self.price <= 0:
            raise ValueError("卖出价格必须大于 0")
        if self.event_type == "init" and self.price < 0:
            raise ValueError("初始成本不能为负")
        return self


@dataclass
class Position:
    instrument_id: str
    quantity: float = 0.0
    cost_basis: float = 0.0
    realized_pnl: float = 0.0
    first_event_date: date | None = None
    last_event_date: date | None = None
    events: int = 0

    @property
    def average_cost(self) -> float:
        return self.cost_basis / self.quantity if self.quantity > TOL else 0.0


@dataclass
class HoldingSummary:
    positions: dict[str, Position] = field(default_factory=dict)
    realized_pnl: float = 0.0

    def open_positions(self) -> dict[str, Position]:
        return {
            instrument_id: position
            for instrument_id, position in self.positions.items()
            if position.quantity > TOL
        }


def build_positions(events: list[HoldingEvent]) -> HoldingSummary:
    """按日期与入库顺序重放事件；超卖、重复 init 直接报错。"""
    ordered = sorted(
        events,
        key=lambda item: (
            item.event_date,
            item.created_at or datetime.min,
            item.event_id,
        ),
    )
    positions: dict[str, Position] = {}
    initialized: set[str] = set()
    realized_total = 0.0

    for event in ordered:
        position = positions.setdefault(event.instrument_id, Position(event.instrument_id))
        if event.event_type == "init":
            if event.instrument_id in initialized:
                raise HoldingError(
                    f"{event.instrument_id}: 已存在持仓历史，不能重复使用 init"
                )
            if position.quantity > TOL:
                raise HoldingError(f"{event.instrument_id}: 已有持仓，不能重复初始化")
            initialized.add(event.instrument_id)
            position.quantity += event.quantity
            position.cost_basis += event.quantity * event.price + event.fee
        elif event.event_type == "buy":
            position.quantity += event.quantity
            position.cost_basis += event.quantity * event.price + event.fee
        else:
            if event.quantity > position.quantity + TOL:
                raise HoldingError(
                    f"{event.instrument_id}: 卖出 {event.quantity:g} 超过持仓 "
                    f"{position.quantity:g}"
                )
            cost_out = position.average_cost * event.quantity
            realized = event.quantity * event.price - cost_out - event.fee
            position.quantity -= event.quantity
            position.cost_basis -= cost_out
            if position.quantity <= TOL:
                position.quantity = 0.0
                position.cost_basis = 0.0
            position.realized_pnl += realized
            realized_total += realized

        position.first_event_date = position.first_event_date or event.event_date
        position.last_event_date = event.event_date
        position.events += 1

    return HoldingSummary(positions=positions, realized_pnl=realized_total)
