"""绩效指标与涨跌停判定。"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from quant_workbench.domain.backtest.limits import limit_state, price_limit_ratio
from quant_workbench.domain.performance import (
    annualized_return,
    benchmark_comparison,
    daily_returns,
    max_drawdown,
    summarize,
    total_return,
)


def _nav(values: list[float]) -> dict[date, float]:
    start = date(2024, 1, 1)
    return {start + timedelta(days=index): value for index, value in enumerate(values)}


def test_total_return_and_drawdown():
    nav = _nav([100.0, 110.0, 99.0, 105.0])

    assert total_return(nav) == pytest.approx(0.05)
    assert max_drawdown(nav) == pytest.approx(-0.10)


def test_annualized_return_uses_calendar_days():
    nav = {date(2024, 1, 1): 100.0, date(2025, 1, 1): 110.0}

    assert annualized_return(nav) == pytest.approx(0.10, abs=1e-3)


def test_daily_returns_skip_zero_base():
    nav = _nav([100.0, 101.0])

    assert list(daily_returns(nav).values()) == [pytest.approx(0.01)]


def test_benchmark_comparison_identical_is_zero():
    nav = _nav([100.0, 101.0, 102.0, 101.5])

    comparison = benchmark_comparison(nav, nav)

    assert comparison["excess_annualized"] == pytest.approx(0.0, abs=1e-9)
    assert comparison["tracking_error"] == pytest.approx(0.0, abs=1e-9)
    assert comparison["information_ratio"] is None


def test_summarize_includes_trade_and_cost_metrics():
    nav = _nav([100.0, 105.0, 103.0])
    summary = summarize(nav, [(50_000.0, 25.0), (20_000.0, 15.0)])

    assert summary["trade_count"] == 2.0
    assert summary["annualized_turnover"] is not None
    average_equity = (100.0 + 105.0 + 103.0) / 3
    assert summary["cost_ratio"] == pytest.approx(40.0 / average_equity)
    days = (date(2024, 1, 3) - date(2024, 1, 1)).days
    assert summary["annualized_turnover"] == pytest.approx(
        0.5 * 70_000.0 / average_equity * 365.0 / days
    )


def test_price_limit_ratio_by_board():
    assert price_limit_ratio("600000.SH", False) == 0.10
    assert price_limit_ratio("300001.SZ", False) == 0.20
    assert price_limit_ratio("688001.SH", False) == 0.20
    assert price_limit_ratio("600000.SH", True) == 0.05


def test_limit_state_detects_one_word_board():
    assert limit_state("600000.SH", False, 11.0, 11.0, 11.0, 10.0) == 1
    assert limit_state("600000.SH", False, 9.0, 9.0, 9.0, 10.0) == -1
    assert limit_state("600000.SH", False, 10.5, 11.0, 10.2, 10.0) == 0
    assert limit_state("300001.SZ", False, 11.0, 11.0, 11.0, 10.0) == 0


def test_limit_state_uses_open_price_when_board_opens_later():
    # 开盘即涨停、盘中打开：仍视为无法按开盘价买入
    assert limit_state("600000.SH", False, 11.0, 11.0, 10.5, 10.0) == 1
    # 开盘即跌停、盘中有反弹：仍视为无法按开盘价卖出
    assert limit_state("600000.SH", False, 9.0, 9.4, 9.0, 10.0) == -1
    # 涨跌停价按分取整：10.03 × 1.1 = 11.033 → 11.03
    assert limit_state("600000.SH", False, 11.03, 11.2, 11.0, 10.03) == 1
    # 开盘未触板不做推断
    assert limit_state("600000.SH", False, 10.8, 11.0, 10.6, 10.0) == 0


def test_index_benchmark_nav_forward_fills_missing_days(tmp_path):
    from quant_workbench.application.backtest_service import _index_benchmark_nav
    from quant_workbench.data.repositories.sqlite_repo import SqliteRepository

    repo = SqliteRepository(tmp_path / "benchmark.db")
    repo.init_schema()
    repo.upsert_benchmark_daily(
        "sh.000300",
        [(date(2024, 1, 2), 3000.0), (date(2024, 1, 4), 3300.0)],
        "test",
    )

    days = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
    nav = _index_benchmark_nav(
        repo, "sh.000300", days, date(2024, 1, 1), date(2024, 1, 5), 100.0
    )

    assert nav == {
        date(2024, 1, 2): pytest.approx(100.0),
        date(2024, 1, 3): pytest.approx(100.0),
        date(2024, 1, 4): pytest.approx(110.0),
    }
    assert _index_benchmark_nav(
        repo, "sh.000905", days, date(2024, 1, 1), date(2024, 1, 5), 100.0
    ) == {}
