"""账本记账与守恒（M0-T05 / AC-06、AC-07）。"""

from __future__ import annotations

from datetime import date

import pytest

from quant_workbench.domain.backtest.ledger import Account, Fill, LedgerError, Side

TRADE_DATE = date(2024, 1, 2)
SYMBOL = "600000.SH"


def _fill(side: Side, quantity: float, price: float, fee: float = 0.0, fill_id: str = "f1") -> Fill:
    return Fill(
        fill_id=fill_id,
        order_id="o1",
        trade_date=TRADE_DATE,
        instrument_id=SYMBOL,
        side=side,
        quantity=quantity,
        price=price,
        fee=fee,
    )


def test_buy_then_mark_to_market():
    account = Account.open(100_000)
    account.execute(_fill(Side.BUY, 100, 10.0, fee=5.0))

    assert account.cash.cash == pytest.approx(98_995)
    assert account.positions.quantity(SYMBOL) == pytest.approx(100)
    assert account.equity({SYMBOL: 12.0}) == pytest.approx(100_195)


def test_dividend_only_touches_cash():
    account = Account.open(100_000)
    account.execute(_fill(Side.BUY, 100, 10.0, fee=5.0))
    account.apply_dividend(50.0)

    assert account.cash.cash == pytest.approx(99_045)
    assert account.equity({SYMBOL: 11.0}) == pytest.approx(100_145)


def test_partial_sell_keeps_average_cost():
    account = Account.open(100_000)
    account.execute(_fill(Side.BUY, 100, 10.0, fee=5.0))
    account.execute(_fill(Side.SELL, 40, 13.0, fee=6.5, fill_id="f2"))

    position = account.positions.get(SYMBOL)
    assert position.quantity == pytest.approx(60)
    assert position.avg_cost == pytest.approx(10.05)
    assert account.cash.cash == pytest.approx(99_508.5)


def test_oversell_rejected_without_touching_ledger():
    account = Account.open(100_000)
    account.execute(_fill(Side.BUY, 100, 10.0))

    with pytest.raises(LedgerError, match="超过持仓"):
        account.execute(_fill(Side.SELL, 150, 10.0, fill_id="f2"))

    assert account.positions.quantity(SYMBOL) == pytest.approx(100)
    assert account.cash.cash == pytest.approx(99_000)


def test_insufficient_cash_rejected_without_touching_ledger():
    account = Account.open(1_000)

    with pytest.raises(LedgerError, match="现金不足"):
        account.execute(_fill(Side.BUY, 100, 11.0))

    assert account.cash.cash == pytest.approx(1_000)
    assert account.positions.quantity(SYMBOL) == pytest.approx(0)


def test_cash_conservation_holds():
    account = Account.open(100_000)
    account.execute(_fill(Side.BUY, 100, 10.0, fee=5.0))
    account.apply_dividend(50.0)
    account.execute(_fill(Side.SELL, 30, 12.0, fee=1.8, fill_id="f2"))

    assert account.cash.check_conservation()
