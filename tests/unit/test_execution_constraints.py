"""执行本金约束：整手取整、赛道 ETF 降级与转现金（M5 执行层）。"""

from __future__ import annotations

import pytest

from quant_workbench.domain.portfolio.execution import apply_capital_constraints


def test_small_weight_downgraded_to_track_etf():
    plan = apply_capital_constraints(
        {"600000.SH": 0.002, "513100": 0.5},
        prices={"600000.SH": 10.0, "513100": 2.0},
        stock_codes={"600000.SH"},
        tracks={"600000.SH": "optical_module"},
        etf_map={"optical_module": "515880"},
        notional=100_000,
    )
    # 0.002 × 10 万 = 200 元 ÷ 10 元 = 20 股，不足半手，改配赛道 ETF
    assert plan.moved == {"600000.SH": "515880"}
    assert plan.downgraded == {"515880": pytest.approx(0.002)}
    assert plan.weights["515880"] == pytest.approx(0.002)
    assert plan.weights["513100"] == pytest.approx(0.5)
    assert plan.dropped == {}
    assert plan.cash == pytest.approx(0.498)


def test_no_track_etf_falls_back_to_cash():
    plan = apply_capital_constraints(
        {"603186.SH": 0.003},
        prices={"603186.SH": 136.2},
        stock_codes={"603186.SH"},
        tracks={"603186.SH": "power_cooling"},
        etf_map={"optical_module": "515880"},
        notional=100_000,
    )
    assert plan.weights == {}
    assert plan.dropped == {"603186.SH": pytest.approx(0.003)}
    assert plan.cash == pytest.approx(1.0)


def test_buyable_stock_and_fund_are_kept():
    plan = apply_capital_constraints(
        {"600000.SH": 0.05, "012321": 0.001},
        prices={"600000.SH": 10.0, "012321": 1.34},
        stock_codes={"600000.SH"},
        tracks={"600000.SH": "optical_module"},
        etf_map={"optical_module": "515880"},
        notional=100_000,
    )
    # 5,000 元 ÷ 10 元 = 500 股，够 1 手；基金按份额申购，不做个股整手判断
    assert plan.weights["600000.SH"] == pytest.approx(0.05)
    assert plan.weights["012321"] == pytest.approx(0.001)
    assert plan.moved == {}
    assert plan.dropped == {}


def test_missing_price_goes_to_cash():
    plan = apply_capital_constraints(
        {"600000.SH": 0.2},
        prices={},
        stock_codes={"600000.SH"},
        tracks={"600000.SH": "optical_module"},
        etf_map={"optical_module": "515880"},
        notional=100_000,
    )
    assert plan.dropped == {"600000.SH": pytest.approx(0.2)}
    assert plan.weights == {}


def test_rejects_non_positive_notional():
    with pytest.raises(ValueError):
        apply_capital_constraints(
            {"600000.SH": 0.2},
            prices={"600000.SH": 10.0},
            stock_codes={"600000.SH"},
            tracks={},
            etf_map={},
            notional=0,
        )
