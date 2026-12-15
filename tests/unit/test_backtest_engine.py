"""回测引擎：T+1 执行、成本、公司行动与净值。"""

from __future__ import annotations

from datetime import date

import pytest

from quant_workbench.domain.backtest.calendar import period_end_rebalance_dates
from quant_workbench.domain.backtest.costs import (
    A_SHARE_STAMP_DUTY_SCHEDULE,
    CostModel,
)
from quant_workbench.domain.backtest.engine import ActionEvent, run_backtest
from quant_workbench.domain.backtest.ledger import Account, Fill, Side

D1 = date(2024, 3, 28)
D2 = date(2024, 3, 29)
D3 = date(2024, 4, 1)

NO_COST = CostModel(
    commission_rate=0.0, min_commission=0.0, slippage_rate=0.0, stamp_duty_rate=0.0
)


def test_basic_rebalance_and_nav():
    opens = {D2: {"A": 10.0, "B": 20.0}}
    closes = {
        D1: {"A": 10.0, "B": 20.0},
        D2: {"A": 11.0, "B": 21.0},
        D3: {"A": 12.0, "B": 22.0},
    }

    result = run_backtest(
        [D1, D2, D3],
        opens,
        closes,
        [],
        lambda signal: {"A": 0.5, "B": 0.5},
        {D1},
        initial_cash=100_000,
        cost=NO_COST,
    )

    assert result.nav[D1] == pytest.approx(100_000)
    assert result.nav[D2] == pytest.approx(107_500)
    assert result.nav[D3] == pytest.approx(115_000)
    assert len(result.trades) == 2
    assert {trade.instrument_id for trade in result.trades} == {"A", "B"}
    assert result.cash_series[D1] == pytest.approx(100_000)
    assert result.cash_series[D2] == pytest.approx(0.0)
    assert result.positions_series[D2] == pytest.approx({"A": 5_000, "B": 2_500})


def test_stamp_duty_schedule_changes_on_2023_08_28():
    cost = CostModel(
        commission_rate=0.0,
        min_commission=0.0,
        slippage_rate=0.0,
        stamp_duty_schedule=A_SHARE_STAMP_DUTY_SCHEDULE,
    )

    assert cost.fee(Side.SELL, 100_000.0, date(2023, 8, 25)) == pytest.approx(100.0)
    assert cost.fee(Side.SELL, 100_000.0, date(2023, 8, 28)) == pytest.approx(50.0)
    assert cost.fee(Side.BUY, 100_000.0, date(2023, 8, 25)) == pytest.approx(0.0)


def test_asset_costs_apply_per_instrument():
    opens = {D2: {"A": 10.0, "F": 10.0}, D3: {"A": 10.0, "F": 10.0}}
    closes = {
        D1: {"A": 10.0, "F": 10.0},
        D2: {"A": 10.0, "F": 10.0},
        D3: {"A": 10.0, "F": 10.0},
    }
    stock = CostModel(
        commission_rate=0.0, min_commission=0.0, slippage_rate=0.0, stamp_duty_rate=0.001
    )
    fund = CostModel(
        commission_rate=0.0, min_commission=0.0, slippage_rate=0.0, stamp_duty_rate=0.0
    )

    result = run_backtest(
        [D1, D2, D3],
        opens,
        closes,
        [],
        lambda signal: {"A": 0.5, "F": 0.5} if signal == D1 else {},
        {D1, D2},
        initial_cash=100_000,
        cost=stock,
        asset_types={"A": "stock", "F": "fund"},
        asset_costs={"fund": fund},
    )

    sells = {trade.instrument_id: trade.fee for trade in result.trades if trade.side is Side.SELL}
    assert sells["A"] == pytest.approx(50.0)
    assert sells["F"] == pytest.approx(0.0)


def test_cost_model_reduces_buy_quantity():
    opens = {D2: {"A": 10.0}}
    closes = {D1: {"A": 10.0}, D2: {"A": 10.0}}
    cost = CostModel(
        commission_rate=0.001, min_commission=0.0, slippage_rate=0.01, stamp_duty_rate=0.0
    )

    result = run_backtest(
        [D1, D2],
        opens,
        closes,
        [],
        lambda signal: {"A": 1.0},
        {D1},
        initial_cash=100_000,
        cost=cost,
    )

    buy = next(trade for trade in result.trades if trade.side is Side.BUY)
    assert buy.quantity == 9_800
    assert buy.price == pytest.approx(10.1)
    assert result.nav[D2] < 100_000


def test_dividend_credited_on_ex_date():
    opens = {D2: {"A": 10.0}}
    closes = {D1: {"A": 10.0}, D2: {"A": 10.0}, D3: {"A": 10.0}}
    actions = [ActionEvent(ex_date=D3, instrument_id="A", cash_per_share=0.5)]

    result = run_backtest(
        [D1, D2, D3],
        opens,
        closes,
        actions,
        lambda signal: {"A": 1.0},
        {D1},
        initial_cash=100_000,
        cost=NO_COST,
    )

    assert result.nav[D3] == pytest.approx(105_000)


def test_split_doubles_quantity_and_halves_cost():
    account = Account.open(100_000)
    account.execute(
        Fill(
            fill_id="f1",
            order_id="o1",
            trade_date=D1,
            instrument_id="A",
            side=Side.BUY,
            quantity=100,
            price=10.0,
            fee=5.0,
        )
    )
    account.apply_split("A", 1.0)

    position = account.positions.get("A")
    assert position.quantity == pytest.approx(200)
    assert position.avg_cost == pytest.approx(5.025)


def test_backtest_is_deterministic():
    opens = {D2: {"A": 10.0, "B": 20.0}}
    closes = {
        D1: {"A": 10.0, "B": 20.0},
        D2: {"A": 11.0, "B": 21.0},
        D3: {"A": 12.0, "B": 22.0},
    }
    kwargs = dict(
        dates=[D1, D2, D3],
        opens=opens,
        closes=closes,
        actions=[],
        target_provider=lambda signal: {"A": 0.5, "B": 0.5},
        rebalance_dates={D1},
        initial_cash=100_000,
        cost=NO_COST,
    )

    first = run_backtest(**kwargs)
    second = run_backtest(**kwargs)

    assert first.nav == second.nav
    assert first.trades == second.trades


def test_backtest_cash_and_positions_reconcile():
    opens = {D2: {"A": 10.0, "B": 20.0}}
    closes = {
        D1: {"A": 10.0, "B": 20.0},
        D2: {"A": 11.0, "B": 21.0},
        D3: {"A": 12.0, "B": 22.0},
    }

    result = run_backtest(
        [D1, D2, D3],
        opens,
        closes,
        [],
        lambda signal: {"A": 0.5, "B": 0.5},
        {D1},
        initial_cash=100_000,
        cost=NO_COST,
    )

    marked = result.final_cash + sum(
        quantity * closes[D3][instrument_id]
        for instrument_id, quantity in result.final_positions.items()
    )
    assert marked == pytest.approx(result.nav[D3])


def test_limit_up_blocks_buy_and_records_rejection():
    opens = {D2: {"A": 10.0}}
    closes = {D1: {"A": 10.0}, D2: {"A": 10.0}}

    result = run_backtest(
        [D1, D2],
        opens,
        closes,
        [],
        lambda signal: {"A": 1.0},
        {D1},
        initial_cash=100_000,
        cost=NO_COST,
        limit_states={D2: {"A": 1}},
    )

    assert result.trades == ()
    assert len(result.rejections) == 1
    assert result.rejections[0].reason == "limit_up"
    assert result.nav[D2] == pytest.approx(100_000)


def test_research_run_roundtrip(tmp_path):
    from quant_workbench.data.repositories.sqlite_repo import SqliteRepository

    repo = SqliteRepository(tmp_path / "q.db")
    repo.init_schema()
    repo.save_research_run(
        run_id="bt_test",
        run_type="backtest",
        status="completed",
        strategy_id="tech_shovel_v1",
        strategy_version="0.1.0",
        start_date="2024-10-01",
        end_date="2026-12-09",
        config_json="{}",
        summary_json='{"total_return": 0.1}',
        output_dir="output/backtests/bt_test",
    )

    frame = repo.load_research_runs()
    assert len(frame) == 1
    assert frame.iloc[0]["run_id"] == "bt_test"
    assert frame.iloc[0]["status"] == "completed"


def test_period_end_rebalance_dates():
    dates = [
        date(2024, 3, 28),
        date(2024, 3, 29),
        date(2024, 6, 27),
        date(2024, 6, 28),
    ]

    assert period_end_rebalance_dates(dates, "quarterly") == [
        date(2024, 3, 29),
        date(2024, 6, 28),
    ]
