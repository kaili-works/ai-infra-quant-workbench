from __future__ import annotations

import json
from datetime import date

import pandas as pd
import pytest

from quant_workbench.application import hybrid_service
from quant_workbench.application.hybrid_service import (
    HybridPortfolioResult,
    assemble_hybrid,
    build_hybrid_portfolio,
    load_execution_source,
    load_execution_sources,
    load_execution_strategy,
    load_hybrid_notional,
    load_selection_source,
    load_selection_sources,
    load_selection_strategy,
    load_source_strategy,
    render_hybrid_report,
    resolve_source_notional,
    run_hybrid_and_archive,
)
from quant_workbench.application.research_service import SelectionResult
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.domain.portfolio.constraints import PortfolioResult
from quant_workbench.domain.selection.membership import TrackMembership
from quant_workbench.domain.strategy import (
    ConfigError,
    TrackTier,
    parse_strategy_config,
)

AS_OF = date(2026, 12, 10)


def _strategy(
    *,
    stock: float = 0.30,
    overseas: float = 0.60,
    cash: float = 0.10,
    max_o: int = 2,
    o_cap: float = 0.20,
    cap: float = 0.15,
    exchange_only: bool = False,
    us_only: bool = False,
    premium_warn: float = 0.05,
    substitutes: list[dict] | None = None,
) -> object:
    payload = {
        "strategy_id": "hybrid_test",
        "version": "0.1.0",
        "name": "混合测试",
        "tracks": {
            "layers": {"core": 0.60, "sub_core": 0.25, "indirect": 0.15},
            "constraints": {
                "core_total_min": 0.60,
                "core_total_max": 0.75,
                "single_track_max": 0.30,
                "min_holdings_per_track": 2,
            },
            "items": [
                {"track_id": "core_track", "name": "核心赛道", "tier": "core"},
                {"track_id": "sub_track", "name": "次核心", "tier": "sub_core"},
            ],
        },
        "portfolio": {"top_n": 4, "max_stock_weight": 0.15},
        "hybrid": {
            "stock_sleeve": stock,
            "overseas_fund_sleeve": overseas,
            "cash": cash,
            "max_overseas_funds": max_o,
            "overseas_fund_max_weight": o_cap,
            "lookthrough_stock_max": cap,
            "overseas_exchange_only": exchange_only,
            "overseas_us_only": us_only,
            "min_mapping_coverage": 0.10,
            "premium_warn": premium_warn,
            "board_substitutes": substitutes or [],
        },
    }
    return parse_strategy_config(payload)


def _membership(stock: str, track: str = "core_track") -> TrackMembership:
    return TrackMembership(
        instrument_id=stock,
        track_id=track,
        tier=TrackTier.CORE,
        business_exposure=1.0,
        confidence=1.0,
    )


def _selection(scores: dict[str, float]) -> SelectionResult:
    return SelectionResult(
        as_of=AS_OF,
        report_periods={},
        scores=scores,
        dimension_scores={},
        coverage={},
        memberships={stock: _membership(stock) for stock in scores},
        exclusions={},
    )


def _mapping(code: str, name: str, confidence: str = "高"):
    from quant_workbench.application.fund_service import FundMappingRow

    return FundMappingRow(
        fund_code=code,
        name=name,
        fund_type="指数型",
        report_period="2026-06-30",
        latest_report_period="2026-06-30",
        available_date="2026-09-28",
        disclosure_kind="semiannual",
        disclosed_weight=0.9,
        a_share_weight=0.9,
        track_weight=0.9,
        model_overlap=0.5,
        confidence=confidence,
        coverage_label="半年/年报完整持仓",
    )


def _holdings(rows: list[tuple]) -> pd.DataFrame:
    records = []
    for row in rows:
        code, stock, weight, *rest = row
        is_global = bool(rest[0]) if rest else False
        records.append(
            {
                "fund_code": code,
                "report_period": date(2026, 6, 30),
                "disclosure_kind": "semiannual",
                "instrument_id": stock,
                "weight": weight,
                "is_global": 1 if is_global else 0,
                "available_date": date(2026, 9, 28),
            }
        )
    return pd.DataFrame(records)


def _stock_result(weights: dict[str, float]) -> PortfolioResult:
    return PortfolioResult(
        weights=weights,
        cash_weight=max(0.0, 1.0 - sum(weights.values())),
        track_weights={},
        track_holdings={},
        warnings=(),
    )


def _etf_rows(*codes: str) -> dict[str, dict]:
    return {
        code: {"premium": 0.01, "tracking_error": 0.02, "amount_avg_20d": 300_000_000}
        for code in codes
    }


def test_hybrid_config_requires_sleeves_sum_to_one():
    with pytest.raises(ConfigError):
        _strategy(stock=0.70, overseas=0.40, cash=0.10)


def test_assemble_hybrid_conserves_weights_and_exposures():
    strategy = _strategy(stock=0.70, overseas=0.20, cash=0.10, o_cap=0.30)
    selection = _selection({"S1": 0.8, "S2": 0.6, "S3": 0.4})
    result = assemble_hybrid(
        strategy,
        as_of=AS_OF,
        selection=selection,
        stock_result=_stock_result({"S1": 0.12, "S2": 0.08}),
        holdings=_holdings(
            [("513100", "AAPL", 0.20, True), ("513100", "MSFT", 0.10, True)]
        ),
        etf_rows=_etf_rows("513100"),
        fund_meta={"513100": {"name": "纳指ETF国泰", "fund_type": "指数型-海外股票"}},
        stock_names={"S1": "股票一", "S2": "股票二", "S3": "股票三"},
        benchmark_momentum={"513100": 0.10},
    )
    total = result.stock_weight + result.fund_weight + result.cash_weight
    assert total == pytest.approx(1.0)
    assert result.stock_weight == pytest.approx(0.14)
    assert result.overseas_fund_weight == pytest.approx(0.20)
    assert result.cash_weight == pytest.approx(0.66)
    assert result.fund_rows[0]["fund_code"] == "513100"
    assert result.fund_rows[0]["sleeve"] == "海外基金"
    # 披露持仓只覆盖基金 30%，其余记未覆盖。
    assert result.uncovered_fund_weight == pytest.approx(0.14)
    track = result.track_exposure["core_track"]
    assert track["direct"] == pytest.approx(0.14)
    assert track["total"] == pytest.approx(0.14)


def test_assemble_hybrid_overseas_sleeve():
    strategy = _strategy(
        stock=0.30, overseas=0.60, cash=0.10, max_o=2, o_cap=0.30
    )
    selection = _selection({"S1": 0.8})
    result = assemble_hybrid(
        strategy,
        as_of=AS_OF,
        selection=selection,
        stock_result=_stock_result({"S1": 0.10}),
        holdings=_holdings(
            [
                ("513100", "AAPL", 0.10, True),
                ("513100", "MSFT", 0.05, True),
                ("513180", "00700", 0.10, True),
            ]
        ),
        etf_rows={
            "513100": {"premium": 0.02, "tracking_error": 0.02, "amount_avg_20d": 3e8},
            "513180": {"premium": 0.01, "tracking_error": 0.02, "amount_avg_20d": 3e8},
        },
        fund_meta={
            "513100": {"name": "纳指ETF国泰", "fund_type": "指数型-海外股票"},
            "513180": {"name": "恒生科技ETF华夏", "fund_type": "指数型-海外股票"},
        },
        benchmark_momentum={"513100": 0.10, "513180": 0.05},
    )
    assert result.overseas_fund_weight == pytest.approx(0.60)
    assert set(result.overseas_fund_weights) == {"513100", "513180"}
    assert result.cash_weight == pytest.approx(0.37)
    assert result.track_exposure["core_track"]["direct"] == pytest.approx(0.03)
    assert result.overseas_exposure == pytest.approx(0.075)
    assert {row["instrument_id"] for row in result.overseas_lookthrough} == {
        "AAPL",
        "MSFT",
        "00700",
    }
    assert all(row["sleeve"] == "海外基金" for row in result.fund_rows)


def test_assemble_hybrid_overseas_us_only_excludes_hk_and_china():
    strategy = _strategy(
        stock=0.30,
        overseas=0.60,
        cash=0.10,
        max_o=3,
        o_cap=0.40,
        us_only=True,
    )
    result = assemble_hybrid(
        strategy,
        as_of=AS_OF,
        selection=_selection({"S1": 0.8}),
        stock_result=_stock_result({}),
        holdings=_holdings(
            [
                ("159941", "NVDA", 0.10, True),
                ("513180", "00700", 0.10, True),
                ("513050", "09988", 0.10, True),
            ]
        ),
        etf_rows=_etf_rows("159941", "513180", "513050"),
        fund_meta={
            "159941": {"name": "纳指ETF广发", "fund_type": "指数型-海外股票"},
            "513180": {"name": "恒生科技ETF华夏", "fund_type": "指数型-海外股票"},
            "513050": {"name": "中概互联网ETF易方达", "fund_type": "指数型-海外股票"},
        },
        benchmark_momentum={"159941": 0.10, "513180": 0.05, "513050": 0.04},
    )
    assert set(result.overseas_fund_weights) == {"159941"}
    assert result.overseas_fund_weight == pytest.approx(0.40)
    assert result.cash_weight == pytest.approx(0.60)


def test_assemble_hybrid_overseas_dedupes_same_benchmark():
    strategy = _strategy(
        stock=0.30,
        overseas=0.60,
        cash=0.10,
        max_o=3,
        o_cap=0.40,
        us_only=True,
    )
    result = assemble_hybrid(
        strategy,
        as_of=AS_OF,
        selection=_selection({"S1": 0.8}),
        stock_result=_stock_result({}),
        holdings=_holdings(
            [
                ("513100", "NVDA", 0.10, True),
                ("159941", "AAPL", 0.10, True),
                ("513290", "AMGN", 0.10, True),
            ]
        ),
        etf_rows=_etf_rows("513100", "159941", "513290"),
        fund_meta={
            "513100": {"name": "纳指ETF国泰", "fund_type": "指数型-海外股票"},
            "159941": {"name": "纳指ETF广发", "fund_type": "指数型-海外股票"},
            "513290": {"name": "纳指生物科技ETF汇添富", "fund_type": "指数型-海外股票"},
        },
        benchmark_momentum={"513100": 0.10, "159941": 0.10, "513290": 0.20},
    )
    assert set(result.overseas_fund_weights) == {"159941", "513290"}
    assert result.overseas_fund_weight == pytest.approx(0.60)
    assert any("同一基准" in row["reason"] for row in result.skipped)


def test_premium_factor_downweights_and_excludes():
    hybrid = _strategy().hybrid

    assert hybrid_service.premium_threshold(hybrid, 0.10) == pytest.approx(0.20)
    assert hybrid_service.premium_threshold(hybrid, 0.15) == pytest.approx(0.30)
    assert hybrid_service.premium_factor(None, hybrid, 0.20) == pytest.approx(1.0)
    assert hybrid_service.premium_factor(0.03, hybrid, 0.20) == pytest.approx(1.0)
    # 折价不惩罚
    assert hybrid_service.premium_factor(-0.08, hybrid, 0.20) == pytest.approx(1.0)
    # 5% 到阈值之间线性压缩，12.5% 正好在中点
    assert hybrid_service.premium_factor(0.125, hybrid, 0.20) == pytest.approx(0.65)
    assert hybrid_service.premium_factor(0.20, hybrid, 0.20) == pytest.approx(0.0)


def test_assemble_hybrid_excludes_fund_above_premium_threshold():
    strategy = _strategy(
        stock=0.30, overseas=0.60, cash=0.10, max_o=2, o_cap=0.40, us_only=True
    )
    result = assemble_hybrid(
        strategy,
        as_of=AS_OF,
        selection=_selection({"S1": 0.8}),
        stock_result=_stock_result({}),
        holdings=_holdings([("513100", "AAPL", 0.10, True)]),
        etf_rows={
            "513100": {
                "premium": 0.25,
                "premium_p90": 0.08,
                "tracking_error": 0.02,
                "amount_avg_20d": 3e8,
            }
        },
        fund_meta={"513100": {"name": "纳指ETF国泰", "fund_type": "指数型-海外股票"}},
        benchmark_momentum={"513100": 0.10},
    )

    assert result.overseas_fund_weights == {}
    assert result.overseas_fund_weight == pytest.approx(0.0)
    assert result.cash_weight == pytest.approx(1.0)
    assert any("折溢价" in row["reason"] for row in result.skipped)


def test_assemble_hybrid_prefers_lower_premium_same_benchmark():
    strategy = _strategy(
        stock=0.30, overseas=0.60, cash=0.10, max_o=2, o_cap=0.40, us_only=True
    )
    result = assemble_hybrid(
        strategy,
        as_of=AS_OF,
        selection=_selection({"S1": 0.8}),
        stock_result=_stock_result({}),
        holdings=_holdings(
            [("513100", "AAPL", 0.10, True), ("159941", "NVDA", 0.10, True)]
        ),
        etf_rows={
            "513100": {
                "premium": 0.15,
                "tracking_error": 0.02,
                "amount_avg_20d": 3e8,
            },
            "159941": {
                "premium": 0.03,
                "tracking_error": 0.02,
                "amount_avg_20d": 3e8,
            },
        },
        fund_meta={
            "513100": {"name": "纳指ETF国泰", "fund_type": "指数型-海外股票"},
            "159941": {"name": "纳指ETF广发", "fund_type": "指数型-海外股票"},
        },
        # 513100 动量更高，但溢价也更高；同基准应保留 159941。
        benchmark_momentum={"513100": 0.20, "159941": 0.10},
    )

    assert set(result.overseas_fund_weights) == {"159941"}
    assert any("折溢价更低者" in row["reason"] for row in result.skipped)


def test_assemble_hybrid_overseas_uses_global_scores():
    strategy = _strategy(
        stock=0.30,
        overseas=0.60,
        cash=0.10,
        max_o=1,
        o_cap=0.40,
        us_only=True,
    )
    result = assemble_hybrid(
        strategy,
        as_of=AS_OF,
        selection=_selection({"S1": 0.8}),
        stock_result=_stock_result({}),
        holdings=_holdings(
            [
                ("513100", "AAPL", 0.10, True),
                ("513100", "NVDA", 0.10, True),
                ("513100", "OTHER", 0.10, True),
            ]
        ),
        etf_rows=_etf_rows("513100"),
        fund_meta={"513100": {"name": "纳指ETF国泰", "fund_type": "指数型-海外股票"}},
        benchmark_momentum={"513100": 0.10},
        global_scores={"AAPL": 0.8, "NVDA": 0.6},
    )
    row = result.fund_rows[0]
    assert row["attraction"] == pytest.approx(0.7)
    assert row["coverage"] == pytest.approx(2.0 / 3.0)
    assert row["confidence"] == "高"
    assert row["score"] == pytest.approx(0.7 + 0.86)
    assert result.overseas_fund_weight == pytest.approx(0.40)


def test_assemble_hybrid_overseas_falls_back_to_momentum():
    strategy = _strategy(
        stock=0.30,
        overseas=0.60,
        cash=0.10,
        max_o=1,
        o_cap=0.40,
        us_only=True,
    )
    result = assemble_hybrid(
        strategy,
        as_of=AS_OF,
        selection=_selection({"S1": 0.8}),
        stock_result=_stock_result({}),
        holdings=_holdings([("513100", "AAPL", 0.10, True)]),
        etf_rows=_etf_rows("513100"),
        fund_meta={"513100": {"name": "纳指ETF国泰", "fund_type": "指数型-海外股票"}},
        benchmark_momentum={"513100": 0.10},
        global_scores={},
    )
    row = result.fund_rows[0]
    assert row["confidence"] == "低"
    assert row["attraction"] == pytest.approx(1.0)
    assert any("全球评分" in item for item in result.warnings)


def _alternating(amplitude: float, length: int = 120) -> pd.Series:
    return pd.Series(
        [amplitude if index % 2 == 0 else -amplitude for index in range(length)]
    )


def test_assemble_hybrid_replaces_board_with_fund():
    strategy = _strategy(
        stock=0.60,
        overseas=0.0,
        cash=0.40,
        cap=0.50,
        substitutes=[
            {
                "boards": ["star"],
                "fund_code": "011609",
                "name": "科创50联接A",
                "market": "otc",
            }
        ],
    )
    result = assemble_hybrid(
        strategy,
        as_of=AS_OF,
        selection=_selection({"688001.SH": 0.8, "300001.SZ": 0.6}),
        stock_result=_stock_result({"688001.SH": 0.50, "300001.SZ": 0.50}),
        holdings=_holdings([]),
        etf_rows={},
        fund_meta={},
    )
    assert result.stock_weight == pytest.approx(0.30)
    assert result.a_fund_weight == pytest.approx(0.30)
    assert result.a_fund_weights == {"011609": pytest.approx(0.30)}
    assert result.cash_weight == pytest.approx(0.40)
    assert result.fund_rows[0]["sleeve"] == "板块替代"
    assert any("科创板" in item for item in result.warnings)
    total = result.stock_weight + result.fund_weight + result.cash_weight
    assert total == pytest.approx(1.0)


def test_hybrid_config_rejects_duplicate_board_substitute():
    with pytest.raises(ConfigError):
        _strategy(
            substitutes=[
                {"boards": ["star"], "fund_code": "A1", "name": "替代一"},
                {"boards": ["star"], "fund_code": "A2", "name": "替代二"},
            ]
        )


def test_risk_budget_equal_vol_splits_evenly():
    series = _alternating(0.01)
    suggestion = hybrid_service.risk_budget_weights(series, series, cash=0.10)
    assert suggestion is not None
    assert suggestion["raw_stock_share"] == pytest.approx(0.5)
    assert suggestion["stock_weight"] == pytest.approx(0.45)
    assert suggestion["overseas_weight"] == pytest.approx(0.45)
    assert suggestion["cash_weight"] == pytest.approx(0.10)


def test_risk_budget_favors_lower_vol_sleeve():
    stock = _alternating(0.02)
    overseas = _alternating(0.01)
    suggestion = hybrid_service.risk_budget_weights(stock, overseas, cash=0.10)
    assert suggestion is not None
    assert suggestion["stock_vol"] == pytest.approx(2 * suggestion["overseas_vol"], rel=0.01)
    assert suggestion["raw_stock_share"] == pytest.approx(1 / 3, rel=0.01)
    assert suggestion["stock_weight"] == pytest.approx(0.30, rel=0.01)
    assert suggestion["overseas_weight"] == pytest.approx(0.60, rel=0.01)


def test_risk_budget_clips_single_sleeve_floor():
    stock = _alternating(0.001)
    overseas = _alternating(0.02)
    suggestion = hybrid_service.risk_budget_weights(stock, overseas, cash=0.10)
    assert suggestion is not None
    assert suggestion["raw_stock_share"] > 0.75
    assert suggestion["stock_share"] == pytest.approx(0.75)
    assert suggestion["stock_weight"] == pytest.approx(0.675)
    assert suggestion["overseas_weight"] == pytest.approx(0.225)


def test_risk_budget_requires_enough_observations():
    stock = _alternating(0.01, length=10)
    overseas = _alternating(0.01, length=10)
    assert hybrid_service.risk_budget_weights(stock, overseas, cash=0.10) is None


def test_risk_budget_rejects_zero_volatility():
    flat = pd.Series([0.0] * 120)
    assert hybrid_service.risk_budget_weights(flat, _alternating(0.01), cash=0.10) is None


def test_assemble_hybrid_applies_sleeve_override():
    strategy = _strategy(stock=0.30, overseas=0.60, cash=0.10, max_o=1)
    result = assemble_hybrid(
        strategy,
        as_of=AS_OF,
        selection=_selection({"S1": 0.8}),
        stock_result=_stock_result({"S1": 0.50}),
        holdings=_holdings([("513100", "AAPL", 0.10, True)]),
        etf_rows=_etf_rows("513100"),
        fund_meta={"513100": {"name": "纳指ETF国泰", "fund_type": "指数型-海外股票"}},
        benchmark_momentum={"513100": 0.10},
        sleeve_override={
            "stock_sleeve": 0.45,
            "overseas_fund_sleeve": 0.45,
            "cash": 0.10,
        },
    )
    assert result.stock_sleeve_target == pytest.approx(0.45)
    assert result.overseas_fund_sleeve_target == pytest.approx(0.45)
    # 覆盖后股票袖套 0.45 × 0.50 = 0.225，但单票直接暴露被 15% 上限截断。
    assert result.stock_weight == pytest.approx(0.15)
    assert result.stock_weight + result.fund_weight + result.cash_weight == pytest.approx(1.0)
    assert result.sleeve_override == {
        "stock_sleeve": 0.45,
        "overseas_fund_sleeve": 0.45,
        "cash": 0.10,
    }


def test_assemble_hybrid_rejects_override_not_summing_to_one():
    strategy = _strategy(stock=0.30, overseas=0.60, cash=0.10)
    with pytest.raises(ValueError):
        assemble_hybrid(
            strategy,
            as_of=AS_OF,
            selection=_selection({"S1": 0.8}),
            stock_result=_stock_result({"S1": 0.50}),
                holdings=_holdings([]),
            etf_rows={},
            fund_meta={},
            sleeve_override={"stock_sleeve": 0.45, "overseas_fund_sleeve": 0.40, "cash": 0.10},
        )


def test_load_global_scores_reads_latest_run(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    out_dir = tmp_path / "gmap"
    out_dir.mkdir()
    (out_dir / "global_mapping.json").write_text(
        '{"rows": [{"instrument_id": "AAPL", "score": 0.72}, '
        '{"instrument_id": "NVDA", "score": null}]}',
        encoding="utf-8",
    )
    repo.save_research_run(
        run_id="gmap_test",
        run_type="global_mapping",
        status="completed",
        strategy_id="global_mapping",
        strategy_version="",
        start_date=AS_OF.isoformat(),
        end_date=AS_OF.isoformat(),
        config_json="{}",
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=None,
        code_version="test",
        log_path=str(out_dir / "run.log"),
        started_at="2026-12-10T00:00:00+00:00",
        finished_at="2026-12-10T00:00:00+00:00",
    )
    scores, run_id = hybrid_service._load_global_scores(repo)
    assert run_id == "gmap_test"
    assert scores == {"AAPL": 0.72}


def test_run_hybrid_archives_run(tmp_path, monkeypatch):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    strategy = _strategy(stock=0.30, overseas=0.60, cash=0.10)
    synthetic = HybridPortfolioResult(
        as_of=AS_OF,
        strategy_name="混合测试",
        stock_sleeve_target=0.3,
        overseas_fund_sleeve_target=0.6,
        cash_target=0.1,
        stock_weights={"S1": 0.3},
        overseas_fund_weights={"513100": 0.6},
        cash_weight=0.1,
        fund_rows=[
            {
                "sleeve": "海外基金",
                "fund_code": "513100",
                "name": "纳指ETF国泰",
                "market": "场内",
                "weight": 0.6,
                "score": 1.2,
                "attraction": None,
                "coverage": 0.15,
                "confidence": "过渡",
                "tradability": 0.6,
                "premium": 0.01,
                "tracking_error": 0.02,
                "amount_avg_20d": 3e8,
                "momentum_60d": 0.1,
                "available_date": "2026-09-28",
                "track_breakdown": {},
                "warnings": [],
            }
        ],
        overseas_lookthrough=[
            {"instrument_id": "AAPL", "name": "苹果", "weight": 0.09, "funds": ["513100"]}
        ],
        overseas_exposure=0.09,
    )

    monkeypatch.setattr(
        hybrid_service, "build_hybrid_portfolio", lambda *args, **kwargs: synthetic
    )
    outcome = run_hybrid_and_archive(
        repo, strategy, as_of=AS_OF, out_root=tmp_path / "out", snapshot_dir=tmp_path / "snap"
    )
    assert outcome.status == "completed"
    assert (outcome.out_dir / "hybrid_portfolio.json").is_file()
    assert (outcome.out_dir / "fund_sleeve.csv").is_file()
    assert (outcome.out_dir / "overseas_lookthrough.csv").is_file()
    record = repo.load_research_run(outcome.run_id)
    assert record is not None
    assert record["run_type"] == "hybrid_portfolio"
    assert record["status"] == "completed"


def _save_execution_run(
    repo: SqliteRepository, out_dir, run_id: str, payload: dict, config: dict | None = None
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "execution_portfolio.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    (out_dir / "run.log").write_text("执行版\n", encoding="utf-8")
    repo.save_research_run(
        run_id=run_id,
        run_type="execution_portfolio",
        status="completed",
        strategy_id="execution",
        strategy_version="test",
        start_date=AS_OF.isoformat(),
        end_date=AS_OF.isoformat(),
        config_json=json.dumps(config or {}, ensure_ascii=False),
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=None,
        code_version="test",
        log_path=str(out_dir / "run.log"),
        started_at="2026-12-10T00:00:00+00:00",
        finished_at="2026-12-10T00:00:00+00:00",
    )


def test_load_execution_source_drops_cash_and_normalizes(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    _save_execution_run(
        repo,
        tmp_path / "exe",
        "exe_test",
        {
            "as_of": AS_OF.isoformat(),
            "notional": 30_000.0,
            "source_run_id": "sel_src",
            "weights": {"S1": 0.60, "512480.SH": 0.35},
            "cash": 0.05,
        },
    )

    source = load_execution_source(repo, "exe_test")
    assert source.notional == pytest.approx(30_000.0)
    assert source.source_run_id == "sel_src"
    assert source.cash == pytest.approx(0.05)
    # 5% 执行版现金被剔除，剩余权重按 0.95 归一化。
    assert source.weights["S1"] == pytest.approx(0.60 / 0.95)
    assert source.weights["512480.SH"] == pytest.approx(0.35 / 0.95)
    assert sum(source.weights.values()) == pytest.approx(1.0)
    assert [item.run_id for item in load_execution_sources(repo)] == ["exe_test"]

    with pytest.raises(ValueError):
        load_execution_source(repo, "exe_missing")


def test_assemble_hybrid_replaces_stock_sleeve_with_execution_weights():
    strategy = _strategy(stock=0.30, overseas=0.60, cash=0.10, max_o=1, o_cap=0.60)
    result = assemble_hybrid(
        strategy,
        as_of=AS_OF,
        selection=_selection({"S1": 0.8}),
        # 重算的选股结果应被丢弃。
        stock_result=_stock_result({"S1": 0.90}),
        holdings=_holdings([("513100", "AAPL", 0.10, True)]),
        etf_rows=_etf_rows("513100"),
        fund_meta={"513100": {"name": "纳指ETF国泰", "fund_type": "指数型-海外股票"}},
        benchmark_momentum={"513100": 0.10},
        # 执行版权重已剔除现金并归一化：40% / 40% / 20%。
        stock_weight_override={"S1": 0.40, "512480.SH": 0.40, "S2": 0.20},
        stock_tracks={"512480.SH": "core_track"},
        source_execution_run_id="exe_test",
    )

    assert result.source_execution_run_id == "exe_test"
    assert result.stock_weights["S1"] == pytest.approx(0.40 * 0.30)
    assert result.stock_weights["512480.SH"] == pytest.approx(0.40 * 0.30)
    assert result.stock_weights["S2"] == pytest.approx(0.20 * 0.30)
    # 股票袖套合计等于配置比例，现金只有配置的 10%，没有叠加执行版的 5%。
    assert result.stock_weight == pytest.approx(0.30)
    assert result.overseas_fund_weight == pytest.approx(0.60)
    assert result.cash_weight == pytest.approx(0.10)
    assert result.stock_weight + result.fund_weight + result.cash_weight == pytest.approx(1.0)
    # 执行版里的 ETF 用赛道映射补全赛道暴露。
    assert result.track_exposure["core_track"]["direct"] == pytest.approx(0.24)
    assert result.to_dict()["source_execution_run_id"] == "exe_test"


def test_render_hybrid_report_marks_execution_source():
    result = HybridPortfolioResult(
        as_of=AS_OF,
        strategy_name="混合测试",
        stock_sleeve_target=0.30,
        overseas_fund_sleeve_target=0.60,
        cash_target=0.10,
        stock_weights={"S1": 0.30},
        source_execution_run_id="exe_test",
    )
    report = render_hybrid_report("hyb_test", result)
    assert "股票袖套来自执行版 `exe_test`" in report
    assert render_hybrid_report(
        "hyb_test",
        HybridPortfolioResult(
            as_of=AS_OF,
            strategy_name="混合测试",
            stock_sleeve_target=0.30,
            overseas_fund_sleeve_target=0.60,
            cash_target=0.10,
        ),
    ).count("执行版") == 0


def test_run_hybrid_passes_execution_source(tmp_path, monkeypatch):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    strategy = _strategy()
    synthetic = HybridPortfolioResult(
        as_of=AS_OF,
        strategy_name="混合测试",
        stock_sleeve_target=0.3,
        overseas_fund_sleeve_target=0.6,
        cash_target=0.1,
        stock_weights={"S1": 0.3},
        source_execution_run_id="exe_test",
    )
    captured: dict = {}

    def fake_build(repository, strategy, **kwargs):
        captured.update(kwargs)
        return synthetic

    monkeypatch.setattr(hybrid_service, "build_hybrid_portfolio", fake_build)
    outcome = run_hybrid_and_archive(
        repo,
        strategy,
        as_of=AS_OF,
        out_root=tmp_path / "out",
        snapshot_dir=tmp_path / "snap",
        execution_run_id="exe_test",
    )
    assert captured["execution_run_id"] == "exe_test"
    payload = json.loads(
        (outcome.out_dir / "hybrid_portfolio.json").read_text(encoding="utf-8")
    )
    assert payload["source_execution_run_id"] == "exe_test"


_CANDIDATES_HEADER = "instrument_id,name,track_id,tier,purity,score,coverage,weight\n"


def _save_selection_run(
    repo: SqliteRepository,
    out_dir,
    run_id: str,
    rows: str,
    config: dict | None = None,
    summary: dict | None = None,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "candidates.csv").write_text(
        _CANDIDATES_HEADER + rows, encoding="utf-8"
    )
    (out_dir / "run.log").write_text("选股\n", encoding="utf-8")
    if config is not None:
        (out_dir / "config.json").write_text(
            json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    repo.save_research_run(
        run_id=run_id,
        run_type="selection",
        status="completed",
        strategy_id="selection",
        strategy_version="test",
        start_date=AS_OF.isoformat(),
        end_date=AS_OF.isoformat(),
        config_json="{}",
        summary_json=json.dumps(summary or {}, ensure_ascii=False),
        output_dir=str(out_dir),
        data_snapshot_id=None,
        code_version="test",
        log_path=str(out_dir / "run.log"),
        started_at="2026-12-10T00:00:00+00:00",
        finished_at="2026-12-10T00:00:00+00:00",
    )


def _selection_rows() -> str:
    return (
        "300308.SZ,中际旭创,core_track,core,0.89,0.89,0.75,0.48\n"
        "002885.SZ,京泉华,sub_track,sub_core,0.07,0.63,0.75,0.32\n"
        "600000.SH,浦发银行,core_track,core,0.10,0.50,0.50,0.00\n"
    )


def test_load_selection_source_normalizes_candidates(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    _save_selection_run(repo, tmp_path / "sel", "sel_test", _selection_rows())

    source = load_selection_source(repo, "sel_test")
    assert source.run_id == "sel_test"
    assert source.as_of == AS_OF.isoformat()
    # 权重合计 0.8，归一化后合计 1；0 权重的标的不进入袖套。
    assert sum(source.weights.values()) == pytest.approx(1.0)
    assert source.weights["300308.SZ"] == pytest.approx(0.48 / 0.80)
    assert source.weights["002885.SZ"] == pytest.approx(0.32 / 0.80)
    assert "600000.SH" not in source.weights
    assert source.tracks["300308.SZ"] == "core_track"
    assert source.names["002885.SZ"] == "京泉华"
    assert source.label.startswith("sel_test")
    assert [item.run_id for item in load_selection_sources(repo)] == ["sel_test"]

    with pytest.raises(ValueError):
        load_selection_source(repo, "sel_missing")


def test_load_selection_source_skips_empty_candidates(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    _save_selection_run(
        repo,
        tmp_path / "sel_empty",
        "sel_empty",
        "300308.SZ,中际旭创,core_track,core,0.89,0.89,0.75,0.00\n",
    )
    assert load_selection_sources(repo) == []


def test_build_hybrid_rejects_both_stock_sources(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    with pytest.raises(ValueError):
        build_hybrid_portfolio(
            repo,
            _strategy(),
            as_of=AS_OF,
            execution_run_id="exe_test",
            selection_run_id="sel_test",
        )


def test_build_hybrid_uses_selection_run_without_rerun(tmp_path, monkeypatch):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    _save_selection_run(
        repo,
        tmp_path / "sel",
        "sel_test",
        _selection_rows(),
        summary={"notional": 250_000.0},
    )

    def fail_run_selection(*args, **kwargs):
        raise AssertionError("选择选股来源时不应重跑选股")

    monkeypatch.setattr(hybrid_service, "run_selection", fail_run_selection)
    result = build_hybrid_portfolio(
        repo,
        _strategy(stock=0.30, overseas=0.60, cash=0.10, max_o=1, o_cap=0.60, cap=0.30),
        as_of=AS_OF,
        selection_run_id="sel_test",
    )

    assert result.source_selection_run_id == "sel_test"
    assert result.source_execution_run_id is None
    assert set(result.stock_weights) == {"300308.SZ", "002885.SZ"}
    # 股票袖套合计等于配置比例，且只按选股权重归一化后的比例分配。
    assert result.stock_weight == pytest.approx(0.30)
    assert result.stock_weights["300308.SZ"] == pytest.approx(0.30 * 0.48 / 0.80)
    assert result.stock_weights["002885.SZ"] == pytest.approx(0.30 * 0.32 / 0.80)
    assert result.cash_weight == pytest.approx(0.70)
    assert result.track_exposure["core_track"]["direct"] == pytest.approx(
        0.30 * 0.48 / 0.80
    )
    assert result.track_exposure["sub_track"]["direct"] == pytest.approx(
        0.30 * 0.32 / 0.80
    )
    # 本金随选股运行一路继承。
    assert result.notional == pytest.approx(250_000.0)
    assert result.notional_source == "sel_test"


def test_render_hybrid_report_marks_selection_source():
    result = HybridPortfolioResult(
        as_of=AS_OF,
        strategy_name="混合测试",
        stock_sleeve_target=0.30,
        overseas_fund_sleeve_target=0.60,
        cash_target=0.10,
        stock_weights={"S1": 0.30},
        source_selection_run_id="sel_test",
    )
    report = render_hybrid_report("hyb_test", result)
    assert "股票袖套来自选股运行 `sel_test`" in report
    assert result.to_dict()["source_selection_run_id"] == "sel_test"


def test_run_hybrid_passes_selection_source(tmp_path, monkeypatch):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    synthetic = HybridPortfolioResult(
        as_of=AS_OF,
        strategy_name="混合测试",
        stock_sleeve_target=0.3,
        overseas_fund_sleeve_target=0.6,
        cash_target=0.1,
        stock_weights={"S1": 0.3},
        source_selection_run_id="sel_test",
    )
    captured: dict = {}

    def fake_build(repository, strategy, **kwargs):
        captured.update(kwargs)
        return synthetic

    monkeypatch.setattr(hybrid_service, "build_hybrid_portfolio", fake_build)
    outcome = run_hybrid_and_archive(
        repo,
        _strategy(),
        as_of=AS_OF,
        out_root=tmp_path / "out",
        snapshot_dir=tmp_path / "snap",
        selection_run_id="sel_test",
    )
    assert captured["selection_run_id"] == "sel_test"
    assert captured["execution_run_id"] is None
    payload = json.loads(
        (outcome.out_dir / "hybrid_portfolio.json").read_text(encoding="utf-8")
    )
    assert payload["source_selection_run_id"] == "sel_test"
    assert "股票袖套来源选股运行：sel_test" in (
        (outcome.out_dir / "run.log").read_text(encoding="utf-8")
    )


def _archived_config(**kwargs) -> dict:
    """模拟归档里的 config.json：与策略 model_dump 一致。"""
    return json.loads(_strategy(**kwargs).model_dump_json())


def test_load_selection_strategy_reads_archived_config(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    _save_selection_run(
        repo,
        tmp_path / "sel",
        "sel_cfg",
        _selection_rows(),
        config=_archived_config(stock=0.35, overseas=0.55, cash=0.10),
    )

    strategy = load_selection_strategy(repo, "sel_cfg")
    assert strategy.strategy_id == "hybrid_test"
    assert strategy.name == "混合测试"
    assert strategy.hybrid.stock_sleeve == pytest.approx(0.35)
    assert strategy.hybrid.overseas_fund_sleeve == pytest.approx(0.55)


def test_load_selection_strategy_ignores_run_level_keys(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    config = _archived_config()
    config["as_of"] = AS_OF.isoformat()
    config["snapshot_id"] = "snap"
    _save_selection_run(
        repo, tmp_path / "sel", "sel_extra", _selection_rows(), config=config
    )

    strategy = load_selection_strategy(repo, "sel_extra")
    assert strategy.hybrid.stock_sleeve == pytest.approx(0.30)


def test_load_selection_strategy_missing_config_raises(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    _save_selection_run(repo, tmp_path / "sel", "sel_no_cfg", _selection_rows())

    with pytest.raises(ConfigError):
        load_selection_strategy(repo, "sel_no_cfg")


def test_load_execution_strategy_falls_back_to_source_run(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    _save_selection_run(
        repo,
        tmp_path / "sel",
        "sel_src",
        _selection_rows(),
        config=_archived_config(stock=0.40, overseas=0.50, cash=0.10),
    )
    _save_execution_run(
        repo,
        tmp_path / "exe",
        "exe_test",
        {
            "as_of": AS_OF.isoformat(),
            "notional": 30_000.0,
            "source_run_id": "sel_src",
            "weights": {"S1": 1.0},
            "cash": 0.0,
        },
        config={"source_run_id": "sel_src", "notional": 30_000.0, "mode": "etf_first"},
    )

    strategy = load_execution_strategy(repo, "exe_test")
    assert strategy.hybrid.stock_sleeve == pytest.approx(0.40)


def test_load_execution_strategy_prefers_own_config(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    _save_execution_run(
        repo,
        tmp_path / "exe",
        "exe_own",
        {
            "as_of": AS_OF.isoformat(),
            "notional": 30_000.0,
            "source_run_id": "sel_missing",
            "weights": {"S1": 1.0},
            "cash": 0.0,
        },
        config=_archived_config(stock=0.25, overseas=0.65, cash=0.10),
    )

    strategy = load_execution_strategy(repo, "exe_own")
    assert strategy.hybrid.stock_sleeve == pytest.approx(0.25)


def test_load_execution_strategy_without_source_config_raises(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    _save_selection_run(repo, tmp_path / "sel", "sel_no_cfg", _selection_rows())
    _save_execution_run(
        repo,
        tmp_path / "exe",
        "exe_no_cfg",
        {
            "as_of": AS_OF.isoformat(),
            "notional": 30_000.0,
            "source_run_id": "sel_no_cfg",
            "weights": {"S1": 1.0},
            "cash": 0.0,
        },
        config={"source_run_id": "sel_no_cfg", "notional": 30_000.0},
    )

    with pytest.raises(ConfigError) as excinfo:
        load_execution_strategy(repo, "exe_no_cfg")
    assert "执行版缺少来源配置" in str(excinfo.value)


def test_load_source_strategy_dispatch(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    _save_selection_run(
        repo, tmp_path / "sel", "sel_cfg", _selection_rows(), config=_archived_config()
    )

    assert load_source_strategy(repo, "selection", "sel_cfg").name == "混合测试"
    with pytest.raises(ValueError):
        load_source_strategy(repo, "unknown", "sel_cfg")


def test_resolve_source_notional_from_selection_and_execution(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    _save_selection_run(
        repo,
        tmp_path / "sel",
        "sel_money",
        _selection_rows(),
        summary={"notional": 320_000.0},
    )
    _save_execution_run(
        repo,
        tmp_path / "exe",
        "exe_money",
        {
            "as_of": AS_OF.isoformat(),
            "notional": 80_000.0,
            "source_run_id": "sel_money",
            "weights": {"300308.SZ": 1.0},
            "cash": 0.0,
        },
    )

    assert resolve_source_notional(repo, selection_run_id="sel_money") == (
        320_000.0,
        "sel_money",
    )
    assert resolve_source_notional(repo, execution_run_id="exe_money") == (
        80_000.0,
        "exe_money",
    )


def test_resolve_source_notional_falls_back_to_100k(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    _save_selection_run(repo, tmp_path / "sel", "sel_old", _selection_rows())

    notional, source = resolve_source_notional(repo, selection_run_id="sel_old")

    assert notional == pytest.approx(100_000.0)
    assert source is None


def test_run_hybrid_archive_writes_notional(tmp_path, monkeypatch):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    synthetic = HybridPortfolioResult(
        as_of=AS_OF,
        strategy_name="混合测试",
        stock_sleeve_target=0.3,
        overseas_fund_sleeve_target=0.6,
        cash_target=0.1,
        stock_weights={"S1": 0.3},
        source_selection_run_id="sel_money",
        notional=320_000.0,
        notional_source="sel_money",
    )
    monkeypatch.setattr(
        hybrid_service, "build_hybrid_portfolio", lambda *args, **kw: synthetic
    )

    outcome = run_hybrid_and_archive(
        repo,
        _strategy(),
        as_of=AS_OF,
        out_root=tmp_path / "out",
        snapshot_dir=tmp_path / "snap",
        selection_run_id="sel_money",
    )

    payload = json.loads(
        (outcome.out_dir / "hybrid_portfolio.json").read_text(encoding="utf-8")
    )
    assert payload["notional"] == pytest.approx(320_000.0)
    assert payload["notional_source"] == "sel_money"
    assert "320,000" in (outcome.out_dir / "run.log").read_text(encoding="utf-8")


def test_load_hybrid_notional_falls_back_for_old_archive(tmp_path):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    out_dir = tmp_path / "hyb"
    out_dir.mkdir()
    (out_dir / "hybrid_portfolio.json").write_text(
        json.dumps({"stock_weights": {"300308.SZ": 0.3}}), encoding="utf-8"
    )
    repo.save_research_run(
        run_id="hyb_old",
        run_type="hybrid_portfolio",
        status="completed",
        strategy_id="tech",
        strategy_version="1.0.0",
        start_date=AS_OF.isoformat(),
        end_date=AS_OF.isoformat(),
        config_json="{}",
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=None,
    )

    notional, source = load_hybrid_notional(repo, "hyb_old")
    assert notional == pytest.approx(100_000.0)
    assert source is None
