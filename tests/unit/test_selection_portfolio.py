"""选股服务与组合约束。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from quant_workbench.application.backtest_service import (
    _fund_levels,
    _fund_split_actions,
    fundized_targets,
)
from quant_workbench.application.research_service import run_selection
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.disclosure import DisclosureRecord
from quant_workbench.data.schemas.fundamentals import METRIC_UNITS, FundamentalRecord
from quant_workbench.data.schemas.instruments import Exchange, Instrument
from quant_workbench.data.schemas.prices import PriceBar
from quant_workbench.domain.portfolio.boards import (
    apply_board_substitutes,
    instrument_board,
)
from quant_workbench.domain.portfolio.constraints import allocate_slots, build_target_portfolio
from quant_workbench.domain.selection.membership import TrackMembership
from quant_workbench.domain.strategy import ConfigError, parse_strategy_config

WEIGHTS = {
    "profit_quality": 0.25,
    "growth": 0.25,
    "valuation": 0.25,
    "risk_resilience": 0.25,
}


def _strategy(
    *,
    top_n: int = 8,
    min_holdings: int = 2,
    single_track_max: float = 0.7,
    max_stock_weight: float = 0.5,
    board_excludes: dict | None = None,
) -> object:
    payload = {
        "strategy_id": "test",
        "version": "1",
        "name": "test",
        "tracks": {
            "layers": {"core": 0.6, "sub_core": 0.25, "indirect": 0.15},
            "constraints": {
                "core_total_min": 0.6,
                "core_total_max": 0.75,
                "single_track_max": single_track_max,
                "min_holdings_per_track": min_holdings,
                "allow_non_track_assets": False,
            },
            "items": [
                {"track_id": "c1", "name": "核心一", "tier": "core"},
                {"track_id": "c2", "name": "核心二", "tier": "core"},
                {"track_id": "s1", "name": "次核心", "tier": "sub_core"},
                {"track_id": "i1", "name": "间接配套", "tier": "indirect"},
            ],
        },
        "scoring": {"dimensions": dict(WEIGHTS)},
        "portfolio": {
            "method": "equal",
            "top_n": top_n,
            "score_exponent": 1.0,
            "purity_exponent": 1.0,
            "cash_buffer": 0.0,
            "max_stock_weight": max_stock_weight,
        },
        "hybrid": {"board_excludes": board_excludes or {}},
    }
    return parse_strategy_config(payload)


def _membership(
    instrument_id: str, track_id: str, exposure: float = 1.0, confidence: float = 1.0
) -> TrackMembership:
    tier = {"c1": "core", "c2": "core", "s1": "sub_core", "i1": "indirect"}[track_id]
    return TrackMembership(
        instrument_id=instrument_id,
        track_id=track_id,
        tier=tier,
        business_exposure=exposure,
        confidence=confidence,
    )


def _portfolio_fixture():
    scores = {
        "A1": 0.90,
        "A2": 0.80,
        "A3": 0.70,
        "B1": 0.95,
        "B2": 0.60,
        "B3": 0.50,
        "S1": 0.85,
        "S2": 0.55,
        "S3": 0.40,
        "I1": 0.75,
        "I2": 0.65,
        "I3": 0.45,
    }
    memberships = {}
    for item in ("A1", "A2", "A3"):
        memberships[item] = _membership(item, "c1")
    for item in ("B1", "B2", "B3"):
        memberships[item] = _membership(item, "c2")
    for item in ("S1", "S2", "S3"):
        memberships[item] = _membership(item, "s1")
    for item in ("I1", "I2", "I3"):
        memberships[item] = _membership(item, "i1")
    return scores, memberships


def test_allocate_slots_respects_min_holdings_and_total():
    slots = allocate_slots({"c1": 0.3, "c2": 0.3, "s1": 0.25, "i1": 0.15}, 9, 2)

    assert sum(slots.values()) == 9
    assert all(count >= 2 for count in slots.values())


def test_instrument_board_classification():
    assert instrument_board("688001.SH") == "star"
    assert instrument_board("300001.SZ") == "chinext"
    assert instrument_board("830001.BJ") == "bse"
    assert instrument_board("600000.SH") is None


def test_apply_board_substitutes_moves_weights_and_keeps_total():
    weights = {"688001.SH": 0.4, "300001.SZ": 0.3, "600000.SH": 0.3}
    item = SimpleNamespace(
        boards=("star",), tracks=(), fund_code="F1", name="科创替代", market="otc"
    )

    stocks, rows, notes = apply_board_substitutes(weights, [item])

    assert stocks == {
        "300001.SZ": pytest.approx(0.3),
        "600000.SH": pytest.approx(0.3),
    }
    assert rows[0]["weight"] == pytest.approx(0.4)
    assert sum(stocks.values()) + sum(row["weight"] for row in rows) == pytest.approx(1.0)
    assert "科创板" in notes[0]


def test_apply_board_substitutes_prefers_track_rule():
    weights = {"300001.SZ": 0.4, "300002.SZ": 0.3, "300003.SZ": 0.3}
    tracks = {"300001.SZ": "chip", "300002.SZ": "cloud", "300003.SZ": "cloud"}
    chip = SimpleNamespace(
        boards=("chinext",), tracks=("chip",), fund_code="CHIP", name="芯片ETF", market="etf"
    )
    broad = SimpleNamespace(
        boards=("chinext",), tracks=(), fund_code="BROAD", name="创业板ETF", market="etf"
    )

    stocks, rows, _ = apply_board_substitutes(weights, [chip, broad], tracks)

    assert stocks == {}
    assert {row["fund_code"]: row["weight"] for row in rows} == {
        "CHIP": pytest.approx(0.4),
        "BROAD": pytest.approx(0.6),
    }


def test_apply_board_substitutes_keeps_track_outside_rule():
    weights = {"300001.SZ": 0.5, "300009.SZ": 0.5}
    tracks = {"300001.SZ": "chip", "300009.SZ": "power"}
    chip = SimpleNamespace(
        boards=("chinext",), tracks=("chip",), fund_code="CHIP", name="芯片ETF", market="etf"
    )

    stocks, rows, _ = apply_board_substitutes(weights, [chip], tracks)

    assert stocks == {"300009.SZ": pytest.approx(0.5)}
    assert [row["fund_code"] for row in rows] == ["CHIP"]


def test_fundized_targets_merges_funds():
    item = SimpleNamespace(
        boards=("star",), tracks=(), fund_code="F1", name="科创替代", market="otc"
    )

    targets = fundized_targets({"688001.SH": 0.5, "600000.SH": 0.5}, [item])

    assert targets == {
        "600000.SH": pytest.approx(0.5),
        "F1": pytest.approx(0.5),
    }


def test_fund_levels_bridges_etf_price_with_nav():
    prices = pd.DataFrame(
        {"trade_date": ["2024-01-02", "2024-01-03"], "close": [2.0, 2.1]}
    )
    navs = pd.DataFrame(
        {
            "nav_date": ["2023-12-28", "2023-12-29", "2024-01-02"],
            "unit_nav": [1.5, 1.6, 1.8],
        }
    )
    repository = SimpleNamespace(
        load_fund_prices=lambda **_: prices, load_fund_nav=lambda **_: navs
    )

    levels = _fund_levels(
        repository, "159915", "etf", date(2023, 12, 1), date(2024, 1, 31)
    )

    scale = 2.0 / 1.8
    assert levels == {
        date(2023, 12, 28): pytest.approx(1.5 * scale),
        date(2023, 12, 29): pytest.approx(1.6 * scale),
        date(2024, 1, 2): pytest.approx(2.0),
        date(2024, 1, 3): pytest.approx(2.1),
    }


def test_fund_levels_prefers_accum_for_otc():
    navs = pd.DataFrame(
        {
            "nav_date": ["2024-01-02", "2024-01-03"],
            "unit_nav": [1.5, 1.4],
            "accum_nav": [1.8, 1.89],
        }
    )
    repository = SimpleNamespace(load_fund_nav=lambda **_: navs)

    levels = _fund_levels(
        repository, "011609", "otc", date(2024, 1, 1), date(2024, 1, 31)
    )

    assert levels == {
        date(2024, 1, 2): pytest.approx(1.8),
        date(2024, 1, 3): pytest.approx(1.89),
    }


def test_fund_levels_nav_mode_strips_exchange_premium():
    prices = pd.DataFrame(
        {"trade_date": ["2024-01-02", "2024-01-03"], "close": [2.0, 2.1]}
    )
    navs = pd.DataFrame(
        {
            "nav_date": ["2023-12-28", "2023-12-29", "2024-01-02"],
            "unit_nav": [1.5, 1.6, 1.8],
        }
    )
    repository = SimpleNamespace(
        load_fund_prices=lambda **_: prices, load_fund_nav=lambda **_: navs
    )

    levels = _fund_levels(
        repository,
        "159915",
        "etf",
        date(2023, 12, 1),
        date(2024, 1, 31),
        mode="nav",
    )

    assert levels == {
        date(2023, 12, 28): pytest.approx(1.5),
        date(2023, 12, 29): pytest.approx(1.6),
        date(2024, 1, 2): pytest.approx(1.8),
    }


def test_fund_split_actions_detects_share_split():
    series = {
        date(2026, 2, 2): 3.16,
        date(2026, 2, 3): 1.084,
        date(2026, 2, 4): 1.10,
    }

    actions = _fund_split_actions("515880", series)

    assert len(actions) == 1
    assert actions[0].ex_date == date(2026, 2, 3)
    assert actions[0].instrument_id == "515880"
    assert actions[0].share_ratio == pytest.approx(2.0)


def test_fund_split_actions_ignores_ordinary_drop():
    series = {
        date(2026, 2, 2): 1.10,
        date(2026, 2, 3): 0.99,
        date(2026, 2, 4): 0.95,
    }

    assert _fund_split_actions("512760", series) == []


def test_allocate_slots_rejects_impossible_top_n():
    with pytest.raises(ValueError, match="最小持仓"):
        allocate_slots({"a": 0.5, "b": 0.5}, 3, 2)


def test_allocate_slots_lets_short_track_yield_slots():
    slots = allocate_slots(
        {"a": 0.5, "b": 0.5}, 10, 2, available={"a": 1, "b": 10}, max_holdings=4
    )

    assert slots["a"] == 1
    assert slots["b"] == 4
    assert sum(slots.values()) == 5


def test_allocate_slots_respects_max_holdings():
    slots = allocate_slots(
        {"a": 0.6, "b": 0.4}, 12, 2, available={"a": 20, "b": 20}, max_holdings=4
    )

    assert slots == {"a": 4, "b": 4}


def test_portfolio_holds_fewer_when_capacity_short():
    scores, memberships = _portfolio_fixture()
    strategy = _strategy(top_n=14, min_holdings=2)

    result = build_target_portfolio(strategy, scores, memberships)

    assert len(result.weights) == 12
    assert any("未硬凑" in item for item in result.warnings)


def test_target_portfolio_allocates_each_track():
    scores, memberships = _portfolio_fixture()
    result = build_target_portfolio(_strategy(), scores, memberships)

    assert set(result.track_holdings) == {"c1", "c2", "s1", "i1"}
    assert all(count == 2 for count in result.track_holdings.values())
    assert result.track_weights["c1"] == pytest.approx(0.30)
    assert sum(result.weights.values()) + result.cash_weight == pytest.approx(1.0)
    assert result.cash_weight == pytest.approx(0.0)


def test_failed_core_track_weight_moves_to_other_core():
    scores, memberships = _portfolio_fixture()
    scores = {key: value for key, value in scores.items() if not key.startswith("B2")}
    scores = {key: value for key, value in scores.items() if not key.startswith("B3")}
    memberships = {key: value for key, value in memberships.items() if key not in {"B2", "B3"}}

    result = build_target_portfolio(_strategy(), scores, memberships)

    assert "c2" not in result.track_holdings
    assert result.track_weights["c1"] == pytest.approx(0.60)
    assert any("并入其他核心赛道" in item for item in result.warnings)


def test_stock_cap_trims_to_cash():
    scores = {"A1": 0.9, "A2": 0.8}
    memberships = {item: _membership(item, "c1") for item in scores}
    strategy = _strategy(top_n=4, min_holdings=2, max_stock_weight=0.12)

    result = build_target_portfolio(strategy, scores, memberships)

    assert max(result.weights.values()) <= 0.12 + 1e-9
    assert result.cash_weight > 0.3


def test_weight_multiplier_preserves_track_weight():
    scores, memberships = _portfolio_fixture()
    strategy = _strategy()
    baseline = build_target_portfolio(strategy, scores, memberships)
    adjusted = build_target_portfolio(
        strategy, scores, memberships, weight_multipliers={"A1": 0.5}
    )

    assert adjusted.weights["A1"] < baseline.weights["A1"]
    assert adjusted.track_weights["c1"] == pytest.approx(baseline.track_weights["c1"])
    assert sum(adjusted.weights.values()) + adjusted.cash_weight == pytest.approx(1.0)


def test_low_purity_high_score_gets_less_weight():
    scores = {"A1": 0.9, "A2": 0.6}
    memberships = {
        "A1": _membership("A1", "c1", exposure=0.1, confidence=1.0),
        "A2": _membership("A2", "c1", exposure=1.0, confidence=1.0),
    }
    strategy = _strategy(top_n=2, min_holdings=2, max_stock_weight=0.9)

    result = build_target_portfolio(strategy, scores, memberships)

    assert result.weights["A2"] > result.weights["A1"]


def _instrument(instrument_id: str, list_date: date = date(2000, 1, 1), **overrides) -> Instrument:
    _, _, exchange = instrument_id.partition(".")
    payload = {
        "instrument_id": instrument_id,
        "name": instrument_id,
        "exchange": Exchange(exchange),
        "list_date": list_date,
        "source": "test",
    }
    payload.update(overrides)
    return Instrument(**payload)


def _fundamentals(instrument_id: str) -> list[FundamentalRecord]:
    values = {
        "roe": 10.0,
        "gross_margin": 30.0,
        "revenue_yoy": 20.0,
        "net_profit_yoy": 15.0,
        "ocfps": 1.2,
        "eps": 1.0,
    }
    return [
        FundamentalRecord(
            instrument_id=instrument_id,
            report_period=date(2024, 9, 30),
            metric=metric,
            value=value,
            unit=METRIC_UNITS[metric],
        )
        for metric, value in values.items()
    ]


def _disclosure(instrument_id: str, actual: date = date(2024, 10, 31)) -> DisclosureRecord:
    available = datetime(actual.year, actual.month, actual.day) + timedelta(days=1)
    return DisclosureRecord(
        instrument_id=instrument_id,
        report_period=date(2024, 9, 30),
        actual_disclosure=actual,
        available_datetime=available,
        source="test",
    )


def _price(instrument_id: str, is_st: bool = False) -> PriceBar:
    return PriceBar(
        instrument_id=instrument_id,
        trade_date=date(2024, 11, 1),
        open=10.0,
        high=11.0,
        low=9.0,
        close=10.0,
        is_st=is_st,
        source="test",
    )


def _price_history(instrument_id: str, is_st: bool = False) -> list[PriceBar]:
    bars: list[PriceBar] = []
    day = date(2024, 11, 1)
    while len(bars) < 60:
        day -= timedelta(days=1)
        if day.weekday() >= 5:
            continue
        bars.append(
            PriceBar(
                instrument_id=instrument_id,
                trade_date=day,
                open=10.0,
                high=11.0,
                low=9.0,
                close=10.0,
                is_st=False,
                source="test",
            )
        )
    bars.reverse()
    bars.append(_price(instrument_id, is_st=is_st))
    return bars


def test_selection_excludes_unbuyable_board_for_track(tmp_path):
    repo = SqliteRepository(tmp_path / "q.db")
    repo.init_schema()
    codes = ["600001.SH", "300001.SZ", "300002.SZ"]
    repo.upsert_instruments([_instrument(code) for code in codes])
    repo.upsert_fundamentals([item for code in codes for item in _fundamentals(code)])
    repo.upsert_disclosure([_disclosure(code) for code in codes])
    repo.upsert_prices([bar for code in codes for bar in _price_history(code)])
    repo.replace_track_memberships(
        [
            _membership("600001.SH", "c1"),
            _membership("300001.SZ", "c1"),
            _membership("300002.SZ", "c2"),
        ]
    )

    result = run_selection(
        repo, _strategy(board_excludes={"c1": ["chinext"]}), date(2024, 11, 15)
    )

    assert set(result.scores) == {"600001.SH", "300002.SZ"}
    assert result.exclusions["300001.SZ"] == "board_not_buyable"


def test_board_excludes_unknown_track_rejected():
    with pytest.raises(ConfigError, match="board_excludes"):
        _strategy(board_excludes={"not_a_track": ["chinext"]})


def test_selection_applies_time_point_universe_and_exclusions(tmp_path):
    repo = SqliteRepository(tmp_path / "q.db")
    repo.init_schema()

    instruments = [
        _instrument("600001.SH"),
        _instrument("600002.SH"),
        _instrument("600003.SH"),
        _instrument("600004.SH", list_date=date(2025, 1, 1)),
        _instrument("600005.SH"),
    ]
    repo.upsert_instruments(instruments)

    fundamentals = (
        _fundamentals("600001.SH")
        + _fundamentals("600002.SH")
        + _fundamentals("600003.SH")
        + _fundamentals("600004.SH")
        + _fundamentals("600005.SH")
    )
    repo.upsert_fundamentals(fundamentals)

    repo.upsert_disclosure(
        [
            _disclosure("600001.SH"),
            _disclosure("600002.SH"),
            _disclosure("600003.SH"),
            _disclosure("600004.SH"),
            _disclosure("600005.SH", actual=date(2024, 12, 31)),
        ]
    )

    repo.upsert_prices(
        [
            bar
            for code, is_st in (
                ("600001.SH", False),
                ("600002.SH", True),
                ("600003.SH", False),
                ("600004.SH", False),
                ("600005.SH", False),
            )
            for bar in _price_history(code, is_st=is_st)
        ]
    )

    repo.replace_track_memberships(
        [
            _membership("600001.SH", "c1"),
            _membership("600002.SH", "c1"),
            _membership("600004.SH", "c1"),
            _membership("600005.SH", "c1"),
        ]
    )

    result = run_selection(repo, _strategy(), date(2024, 11, 15))

    assert set(result.scores) == {"600001.SH"}
    assert result.exclusions["600002.SH"] == "st"
    assert result.exclusions["600003.SH"] == "no_track"
    assert result.exclusions["600004.SH"] == "not_listed"
    assert result.exclusions["600005.SH"] == "no_fundamental"


def test_selection_attaches_risk_resilience_inputs(tmp_path):
    repo = SqliteRepository(tmp_path / "q.db")
    repo.init_schema()
    code = "600001.SH"
    repo.upsert_instruments([_instrument(code)])

    fundamentals = list(_fundamentals(code))
    disclosures = [_disclosure(code)]
    for year in (2022, 2023, 2024):
        for month, day in ((3, 31), (6, 30), (9, 30), (12, 31)):
            period = date(year, month, day)
            if period == date(2024, 9, 30) or period > date(2024, 9, 30):
                continue
            fundamentals.append(
                FundamentalRecord(
                    instrument_id=code,
                    report_period=period,
                    metric="roe",
                    value=10.0,
                    unit=METRIC_UNITS["roe"],
                )
            )
            actual = period + timedelta(days=30)
            disclosures.append(
                DisclosureRecord(
                    instrument_id=code,
                    report_period=period,
                    actual_disclosure=actual,
                    available_datetime=datetime(
                        actual.year, actual.month, actual.day
                    )
                    + timedelta(days=1),
                    source="test",
                )
            )
    repo.upsert_fundamentals(fundamentals)
    repo.upsert_disclosure(disclosures)

    prices = []
    day = date(2024, 3, 1)
    index = 0
    while day <= date(2024, 11, 15):
        if day.weekday() < 5:
            prices.append(
                PriceBar(
                    instrument_id=code,
                    trade_date=day,
                    open=100.0 + index,
                    high=101.0 + index,
                    low=99.0 + index,
                    close=100.0 + index,
                    is_st=False,
                    source="test",
                )
            )
            index += 1
        day += timedelta(days=1)
    repo.upsert_prices(prices)
    repo.replace_track_memberships([_membership(code, "c1")])

    result = run_selection(repo, _strategy(), date(2024, 11, 15))

    assert result.coverage[code] == pytest.approx(1.0)
    assert "risk_resilience" in result.dimension_scores[code]
