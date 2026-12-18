"""回测引擎（FR-BT-001/003/004/007）。

T 日收盘生成目标，T+1 开盘执行；先卖后买，按 100 股整手取整。
公司行动在除权日先派息、再送转，保证股息按事件前股数计算。
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date

from .costs import CostModel
from .ledger import TOL, Account, Fill, LedgerError, Side

DEFAULT_REBALANCE_BAND = 0.01


@dataclass(frozen=True)
class ActionEvent:
    ex_date: date
    instrument_id: str
    cash_per_share: float = 0.0
    share_ratio: float = 0.0


@dataclass(frozen=True)
class TradeRecord:
    trade_date: date
    instrument_id: str
    side: Side
    quantity: float
    price: float
    fee: float
    reason: str = "rebalance"


@dataclass(frozen=True)
class Rejection:
    trade_date: date
    instrument_id: str
    side: Side
    reason: str


@dataclass(frozen=True)
class BacktestResult:
    nav: dict[date, float]
    trades: tuple[TradeRecord, ...]
    warnings: tuple[str, ...]
    rejections: tuple[Rejection, ...] = ()
    final_cash: float = 0.0
    final_positions: dict[str, float] = field(default_factory=dict)
    cash_series: dict[date, float] = field(default_factory=dict)
    positions_series: dict[date, dict[str, float]] = field(default_factory=dict)


def run_backtest(
    dates: Sequence[date],
    opens: Mapping[date, Mapping[str, float]],
    closes: Mapping[date, Mapping[str, float]],
    actions: Sequence[ActionEvent],
    target_provider: Callable[[date], Mapping[str, float]],
    rebalance_dates: set[date],
    *,
    initial_cash: float = 1_000_000.0,
    cost: CostModel | None = None,
    lot_size: int = 100,
    cost_buffer: float = 0.0,
    limit_states: Mapping[date, Mapping[str, int]] | None = None,
    rebalance_band: float = 0.0,
    asset_types: Mapping[str, str] | None = None,
    asset_costs: Mapping[str, CostModel] | None = None,
) -> BacktestResult:
    if not dates:
        raise ValueError("回测区间不能为空")
    if not 0.0 <= cost_buffer < 1.0:
        raise ValueError("cost_buffer 必须在 [0, 1) 内")
    if not 0.0 <= rebalance_band < 1.0:
        raise ValueError("rebalance_band 必须在 [0, 1) 内")

    cost_model = cost or CostModel()

    def cost_for(instrument_id: str) -> CostModel:
        """按资产类型取成本模型：股票与基金分开计费（如基金免印花税）。"""
        asset = (asset_types or {}).get(instrument_id)
        if asset is None:
            return cost_model
        return (asset_costs or {}).get(asset, cost_model)

    account = Account.open(initial_cash)
    nav: dict[date, float] = {}
    trades: list[TradeRecord] = []
    warnings: list[str] = []
    rejections: list[Rejection] = []
    last_close: dict[str, float] = {}
    cash_series: dict[date, float] = {}
    positions_series: dict[date, dict[str, float]] = {}

    actions_by_date: dict[date, list[ActionEvent]] = defaultdict(list)
    for action in actions:
        actions_by_date[action.ex_date].append(action)

    execution_signal: dict[date, date] = {}
    for index in range(len(dates) - 1):
        if dates[index] in rebalance_dates:
            execution_signal[dates[index + 1]] = dates[index]

    for day in dates:
        _apply_actions(account, day, actions_by_date.get(day, []), warnings)

        if day in execution_signal:
            signal_date = execution_signal[day]
            targets = {
                key: float(value)
                for key, value in target_provider(signal_date).items()
                if value > TOL
            }
            _rebalance(
                account,
                day,
                opens.get(day, {}),
                last_close,
                targets,
                cost_for,
                lot_size,
                trades,
                warnings,
                rejections,
                cost_buffer,
                (limit_states or {}).get(day, {}),
                band=rebalance_band,
            )

        equity = account.cash.cash
        for instrument_id, position in account.positions.snapshot().items():
            price = closes.get(day, {}).get(instrument_id)
            if price is None:
                price = last_close.get(instrument_id)
                if price is None:
                    _warn(warnings, f"{day} 缺少 {instrument_id} 估值价格")
                    continue
            equity += position.quantity * price
        nav[day] = equity
        cash_series[day] = account.cash.cash
        positions_series[day] = {
            instrument_id: position.quantity
            for instrument_id, position in account.positions.snapshot().items()
        }

        for instrument_id, price in closes.get(day, {}).items():
            last_close[instrument_id] = price

    return BacktestResult(
        nav=nav,
        trades=tuple(trades),
        warnings=tuple(warnings),
        rejections=tuple(rejections),
        final_cash=account.cash.cash,
        final_positions={
            instrument_id: position.quantity
            for instrument_id, position in account.positions.snapshot().items()
        },
        cash_series=cash_series,
        positions_series=positions_series,
    )


def _apply_actions(
    account: Account, day: date, actions: Sequence[ActionEvent], warnings: list[str]
) -> None:
    for action in actions:
        held = account.positions.quantity(action.instrument_id)
        if held <= TOL:
            continue
        if action.cash_per_share > 0:
            account.apply_dividend(held * action.cash_per_share)
        if action.share_ratio > 0:
            account.apply_split(action.instrument_id, action.share_ratio)


def _rebalance(
    account: Account,
    day: date,
    opens: Mapping[str, float],
    fallback: Mapping[str, float],
    targets: Mapping[str, float],
    cost_for: Callable[[str], CostModel],
    lot_size: int,
    trades: list[TradeRecord],
    warnings: list[str],
    rejections: list[Rejection],
    cost_buffer: float = 0.0,
    states: Mapping[str, int] | None = None,
    band: float = 0.0,
) -> None:
    limit_states = states or {}
    def price_of(instrument_id: str) -> float | None:
        price = opens.get(instrument_id)
        if price is not None and price > 0:
            return price
        price = fallback.get(instrument_id)
        return price if price is not None and price > 0 else None

    equity = account.cash.cash
    for instrument_id, position in account.positions.snapshot().items():
        price = price_of(instrument_id)
        if price is None:
            _warn(warnings, f"{day} 缺少 {instrument_id} 开盘价，按成本估值")
            equity += position.cost_basis
        else:
            equity += position.quantity * price

    held = {
        instrument_id: position.quantity
        for instrument_id, position in account.positions.snapshot().items()
    }
    target_values = {
        instrument_id: weight * equity * (1.0 - cost_buffer)
        for instrument_id, weight in targets.items()
    }
    if band > 0 and equity > 0:
        for instrument_id, quantity in held.items():
            if quantity <= TOL:
                continue
            target_weight = targets.get(instrument_id, 0.0)
            if target_weight <= TOL:
                continue
            open_price = opens.get(instrument_id)
            if open_price is None or open_price <= 0:
                continue
            current_value = quantity * open_price
            if abs(target_weight - current_value / equity) < band:
                # 偏离在带宽内：目标市值对齐当前市值，不为小幅偏离支付交易成本。
                target_values[instrument_id] = current_value

    for instrument_id in sorted(set(held) | set(target_values)):
        state = limit_states.get(instrument_id, 0)
        if state == 2:
            if held.get(instrument_id, 0) > TOL:
                _reject(rejections, day, instrument_id, Side.SELL, "suspended")
            continue
        open_price = opens.get(instrument_id)
        if open_price is None or open_price <= 0:
            if held.get(instrument_id, 0) > TOL:
                _warn(warnings, f"{day} {instrument_id} 无可成交开盘价，保持原持仓")
            continue

        current_value = held.get(instrument_id, 0.0) * open_price
        target_value = target_values.get(instrument_id, 0.0)
        delta = target_value - current_value
        if delta >= -TOL:
            continue
        if state == -1:
            _reject(rejections, day, instrument_id, Side.SELL, "limit_down")
            continue

        if target_value <= TOL:
            quantity = held[instrument_id]
        else:
            quantity = math.floor((-delta) / open_price / lot_size) * lot_size
            quantity = min(quantity, held.get(instrument_id, 0.0))
        if quantity <= TOL:
            continue

        executed_price = cost_for(instrument_id).sell_price(open_price)
        fee = cost_for(instrument_id).fee(
            Side.SELL, quantity * executed_price, day
        )
        fill = Fill(
            fill_id=f"bt-{day}-{instrument_id}-s",
            order_id=f"bt-{day}-{instrument_id}",
            trade_date=day,
            instrument_id=instrument_id,
            side=Side.SELL,
            quantity=quantity,
            price=executed_price,
            fee=fee,
        )
        try:
            account.execute(fill)
        except LedgerError as exc:
            _warn(warnings, f"{day} 卖出 {instrument_id} 失败：{exc}")
            continue
        trades.append(
            TradeRecord(day, instrument_id, Side.SELL, quantity, executed_price, fee)
        )

    buy_plans: list[tuple[str, float, float]] = []
    for instrument_id in sorted(target_values):
        state = limit_states.get(instrument_id, 0)
        if state == 1:
            _reject(rejections, day, instrument_id, Side.BUY, "limit_up")
            continue
        if state == 2:
            _reject(rejections, day, instrument_id, Side.BUY, "suspended")
            continue
        open_price = opens.get(instrument_id)
        if open_price is None or open_price <= 0:
            continue

        current_value = account.positions.quantity(instrument_id) * open_price
        delta = target_values[instrument_id] - current_value
        if delta <= TOL:
            continue

        executed_price = cost_for(instrument_id).buy_price(open_price)
        quantity = math.floor(delta / executed_price / lot_size) * lot_size
        if quantity > 0:
            buy_plans.append((instrument_id, quantity, executed_price))

    available = account.cash.cash
    estimated_cost = sum(
        quantity * price * (1.0 + cost_for(instrument_id).commission_rate)
        + cost_for(instrument_id).min_commission
        for instrument_id, quantity, price in buy_plans
    )
    if estimated_cost > available + TOL:
        scale = available / estimated_cost * 0.999
        buy_plans = [
            (instrument_id, math.floor(quantity * scale / lot_size) * lot_size, price)
            for instrument_id, quantity, price in buy_plans
        ]
        buy_plans = [plan for plan in buy_plans if plan[1] > 0]

    for instrument_id, quantity, executed_price in buy_plans:
        fee = cost_for(instrument_id).fee(
            Side.BUY, quantity * executed_price, day
        )
        fill = Fill(
            fill_id=f"bt-{day}-{instrument_id}-b",
            order_id=f"bt-{day}-{instrument_id}",
            trade_date=day,
            instrument_id=instrument_id,
            side=Side.BUY,
            quantity=quantity,
            price=executed_price,
            fee=fee,
        )
        try:
            account.execute(fill)
        except LedgerError as exc:
            _warn(warnings, f"{day} 买入 {instrument_id} 失败：{exc}")
            continue
        trades.append(
            TradeRecord(day, instrument_id, Side.BUY, quantity, executed_price, fee)
        )


def _warn(warnings: list[str], message: str) -> None:
    if len(warnings) < 500:
        warnings.append(message)


def _reject(
    rejections: list[Rejection],
    day: date,
    instrument_id: str,
    side: Side,
    reason: str,
) -> None:
    if len(rejections) < 2000:
        rejections.append(Rejection(day, instrument_id, side, reason))
