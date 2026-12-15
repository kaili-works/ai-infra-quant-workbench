from __future__ import annotations

from datetime import date

import pytest

from quant_workbench.domain.orders.qdii import QdiiBook, QdiiError, QdiiRules


def test_purchase_confirm_uses_nav_and_fee():
    book = QdiiBook(cash=10_000.0)
    rules = QdiiRules(purchase_fee_rate=0.0015)

    order = book.submit_purchase("o1", "008888", date(2026, 3, 2), 1_000.0, rules)
    assert order.status == "submitted"
    assert book.cash == pytest.approx(9_000.0)

    confirmed = book.confirm("o1", date(2026, 3, 2), 2.0, date(2026, 3, 3))

    assert confirmed.status == "confirmed"
    assert confirmed.fee == pytest.approx(1.5)
    assert confirmed.confirmed_shares == pytest.approx(499.25)
    assert book.units["008888"] == pytest.approx(499.25)


def test_purchase_rejected_when_suspended_or_cash_short():
    book = QdiiBook(cash=100.0)
    suspended = book.submit_purchase(
        "o1", "008888", date(2026, 3, 2), 50.0, QdiiRules(suspended=True)
    )
    assert suspended.status == "rejected"
    assert book.cash == pytest.approx(100.0)

    too_much = book.submit_purchase("o2", "008888", date(2026, 3, 2), 500.0, QdiiRules())
    assert too_much.status == "rejected"
    assert "现金不足" in too_much.reason


def test_purchase_partially_confirmed_by_daily_limit():
    book = QdiiBook(cash=10_000.0)
    rules = QdiiRules(daily_purchase_limit=800.0)

    order = book.submit_purchase("o1", "008888", date(2026, 3, 2), 1_000.0, rules)

    assert order.status == "submitted"
    assert order.confirmed_amount == pytest.approx(800.0)
    assert "部分确认" in order.reason
    assert book.cash == pytest.approx(9_200.0)


def test_redemption_confirm_and_settle_move_cash():
    book = QdiiBook(cash=0.0, units={"008888": 1_000.0})
    rules = QdiiRules(redeem_fee_rate=0.005)

    order = book.submit_redemption("r1", "008888", date(2026, 3, 2), 400.0, rules)
    assert order.status == "submitted"
    assert book.units["008888"] == pytest.approx(600.0)

    confirmed = book.confirm("r1", date(2026, 3, 2), 1.5, date(2026, 3, 3))
    assert confirmed.fee == pytest.approx(3.0)
    assert confirmed.cash_delta == pytest.approx(597.0)
    assert book.cash == pytest.approx(0.0)

    settled = book.settle("r1", date(2026, 3, 4))
    assert settled.status == "settled"
    assert book.cash == pytest.approx(597.0)


def test_redemption_rejects_more_than_held():
    book = QdiiBook(cash=0.0, units={"008888": 100.0})

    order = book.submit_redemption(
        "r1", "008888", date(2026, 3, 2), 200.0, QdiiRules()
    )

    assert order.status == "rejected"
    assert book.units["008888"] == pytest.approx(100.0)


def test_settle_requires_confirmed_state():
    book = QdiiBook(cash=10_000.0)
    book.submit_purchase("o1", "008888", date(2026, 3, 2), 1_000.0, QdiiRules())

    with pytest.raises(QdiiError):
        book.settle("o1", date(2026, 3, 5))
