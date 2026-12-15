"""金样本：单标的买入持有 + 分红，净值必须与人工核算一致（AC-01、AC-06）。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant_workbench.domain.backtest.ledger import Account, Fill, Side

SYMBOL = "600000.SH"


def test_buy_and_hold_nav_matches_manual(fixture_dir):
    frame = pd.read_csv(fixture_dir / "buy_and_hold.csv", parse_dates=["date"])

    account = Account.open(100_000)
    account.execute(
        Fill(
            fill_id="f1",
            order_id="o1",
            trade_date=date(2024, 1, 2),
            instrument_id=SYMBOL,
            side=Side.BUY,
            quantity=100,
            price=10.0,
            fee=5.0,
        )
    )

    equities: list[float] = []
    for row in frame.itertuples(index=False):
        held = account.positions.quantity(SYMBOL)
        if row.dividend_per_share:
            account.apply_dividend(row.dividend_per_share * held)
        equities.append(account.equity({SYMBOL: row.close}))

    # 人工核算：98995 + 1000 = 99995；分红 50 后 99045 + 1100 = 100145；
    # 99045 + 1200 = 100245。
    assert equities == pytest.approx([99_995.0, 100_145.0, 100_245.0])
    assert account.cash.check_conservation()
