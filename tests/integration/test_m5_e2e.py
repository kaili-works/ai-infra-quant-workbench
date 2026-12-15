"""M5 端到端：时点选股 → 混合组合 → 混合回测 → 逐日对账。

使用小型 fixture 库：4 只主板股票、1 只场内海外 ETF、1 期财务与公告日。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from quant_workbench.application.hybrid_backtest_service import run_hybrid_backtest
from quant_workbench.application.hybrid_service import build_hybrid_portfolio
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.disclosure import DisclosureRecord
from quant_workbench.data.schemas.fundamentals import METRIC_UNITS, FundamentalRecord
from quant_workbench.data.schemas.funds import FundHolding, FundInfo, FundNav, FundPrice
from quant_workbench.data.schemas.instruments import Exchange, Instrument
from quant_workbench.data.schemas.prices import PriceBar
from quant_workbench.domain.selection.membership import TrackMembership, TrackTier
from quant_workbench.domain.strategy import parse_strategy_config

START = date(2024, 11, 15)
END = date(2025, 7, 15)
TRACKS = {"600001.SH": "c1", "600002.SH": "c1", "600003.SH": "c2", "600004.SH": "c2"}


def _strategy():
    payload = {
        "strategy_id": "m5_e2e",
        "version": "1",
        "name": "M5 端到端",
        "tracks": {
            "layers": {"core": 1.0, "sub_core": 0.0, "indirect": 0.0},
            "constraints": {
                "core_total_min": 0.6,
                "core_total_max": 1.0,
                "single_track_max": 0.6,
                "min_holdings_per_track": 2,
                "max_holdings_per_track": 2,
            },
            "items": [
                {"track_id": "c1", "name": "核心一", "tier": "core"},
                {"track_id": "c2", "name": "核心二", "tier": "core"},
            ],
        },
        "scoring": {
            "dimensions": {
                "profit_quality": 0.25,
                "growth": 0.25,
                "valuation": 0.25,
                "risk_resilience": 0.25,
            }
        },
        "portfolio": {"top_n": 4, "max_stock_weight": 0.3},
        "hybrid": {
            "stock_sleeve": 0.5,
            "overseas_fund_sleeve": 0.4,
            "cash": 0.1,
            "max_overseas_funds": 1,
            "overseas_fund_max_weight": 0.4,
            "lookthrough_stock_max": 0.5,
            "min_mapping_coverage": 0.0,
            "premium_warn": 0.05,
        },
    }
    return parse_strategy_config(payload)


def _seed(repo: SqliteRepository) -> None:
    repo.upsert_instruments(
        [
            Instrument(
                instrument_id=code,
                name=code,
                exchange=Exchange(code.split(".")[1]),
                list_date=date(2000, 1, 1),
                source="test",
            )
            for code in TRACKS
        ]
    )
    repo.upsert_fundamentals(
        [
            FundamentalRecord(
                instrument_id=code,
                report_period=date(2024, 9, 30),
                metric=metric,
                value=value,
                unit=METRIC_UNITS[metric],
            )
            for code in TRACKS
            for metric, value in {
                "roe": 10.0,
                "gross_margin": 30.0,
                "revenue_yoy": 20.0,
                "net_profit_yoy": 15.0,
                "ocfps": 1.2,
                "eps": 1.0,
            }.items()
        ]
    )
    repo.upsert_disclosure(
        [
            DisclosureRecord(
                instrument_id=code,
                report_period=date(2024, 9, 30),
                actual_disclosure=date(2024, 10, 31),
                available_datetime=datetime(2024, 11, 1),
                source="test",
            )
            for code in TRACKS
        ]
    )
    repo.replace_track_memberships(
        [
            TrackMembership(
                instrument_id=code,
                track_id=track,
                tier=TrackTier.CORE,
                business_exposure=1.0,
                confidence=1.0,
            )
            for code, track in TRACKS.items()
        ]
    )

    days = [item.date() for item in pd.bdate_range("2024-09-02", "2025-07-15")]
    bars: list[PriceBar] = []
    for code_index, code in enumerate(TRACKS, start=1):
        previous = 10.0 + code_index
        for index, day in enumerate(days):
            close = round(10.0 + code_index + index * 0.002, 4)
            bars.append(
                PriceBar(
                    instrument_id=code,
                    trade_date=day,
                    open=close,
                    high=close * 1.01,
                    low=close * 0.99,
                    close=close,
                    preclose=previous,
                    volume=1_000_000,
                    amount=10_000_000,
                    source="test",
                )
            )
            previous = close
    repo.upsert_prices(bars)

    repo.upsert_funds(
        [FundInfo(fund_code="513100", name="美股科技ETF", fund_type="指数型-海外股票")]
    )
    navs: list[FundNav] = []
    prices: list[FundPrice] = []
    for index, day in enumerate(days):
        nav = round(1.0 + index * 0.0005, 6)
        navs.append(FundNav(fund_code="513100", nav_date=day, unit_nav=nav, accum_nav=nav))
        price = round(nav * 1.02, 6)
        prices.append(
            FundPrice(
                fund_code="513100",
                trade_date=day,
                open=price,
                high=price * 1.01,
                low=price * 0.99,
                close=price,
                volume=1_000_000,
                amount=100_000_000,
            )
        )
    repo.upsert_fund_nav(navs)
    repo.upsert_fund_prices(prices)
    repo.replace_fund_holdings(
        "513100",
        2024,
        [
            FundHolding(
                fund_code="513100",
                report_period=date(2024, 6, 30),
                quarter_label="2024年2季度股票投资明细",
                instrument_id="AAPL",
                stock_name="苹果",
                weight=0.5,
                available_date=date(2024, 10, 1),
                disclosure_kind="semiannual",
                is_global=True,
            )
        ],
    )


def test_m5_hybrid_pipeline_end_to_end(tmp_path):
    repo = SqliteRepository(tmp_path / "m5.db")
    repo.init_schema()
    _seed(repo)
    strategy = _strategy()

    portfolio = build_hybrid_portfolio(repo, strategy, as_of=date(2024, 12, 31))
    assert portfolio.stock_weight > 0
    assert portfolio.overseas_fund_weight == pytest.approx(0.4)
    assert sum(portfolio.stock_weights.values()) + portfolio.overseas_fund_weight + portfolio.cash_weight == pytest.approx(1.0)
    assert {row["instrument_id"] for row in portfolio.overseas_lookthrough} == {"AAPL"}

    report = run_hybrid_backtest(
        repo,
        strategy,
        START,
        END,
        initial_cash=1_000_000,
        frequency="quarterly",
        benchmark_code=None,
    )
    assert report.metrics["annualized_return"] is not None
    assert report.reconcile_diff < 1e-6
    traded = {trade.instrument_id for trade in report.result.trades}
    assert "513100" in traded
    assert {"600001.SH", "600002.SH"} & traded
