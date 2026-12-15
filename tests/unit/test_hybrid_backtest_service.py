from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import pytest

from quant_workbench.application import hybrid_backtest_service
from quant_workbench.application.hybrid_backtest_service import (
    load_plan_targets,
    run_hybrid_plan_backtest_and_archive,
)
from quant_workbench.application.hybrid_service import HybridPortfolioResult
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository

DAY = date(2026, 12, 10)


def _portfolio() -> HybridPortfolioResult:
    return HybridPortfolioResult(
        as_of=DAY,
        strategy_name="混合测试",
        stock_sleeve_target=0.40,
        overseas_fund_sleeve_target=0.50,
        cash_target=0.10,
        stock_weights={"S1": 0.40},
        overseas_fund_weights={"513100": 0.50},
        cash_weight=0.10,
    )


def _targets(monkeypatch, mode: str) -> dict[str, float]:
    monkeypatch.setattr(
        hybrid_backtest_service,
        "build_hybrid_portfolio",
        lambda *args, **kwargs: _portfolio(),
    )
    market = SimpleNamespace(closes={DAY: {"S1": 10.0}}, dates=[DAY])
    provider = hybrid_backtest_service._target_provider(
        None,
        None,
        {},
        market=market,
        universe=frozenset({"S1"}),
        track_map={"S1": "core_track"},
        execution_notional=1_000_000.0,
        execution_mode=mode,
        etf_map={"core_track": "512480.SH"},
    )
    return provider(DAY)


def test_execution_line_uses_etf_first_when_mode_is_etf_first(monkeypatch):
    weights = _targets(monkeypatch, "etf_first")
    # 整条赛道聚合成赛道 ETF，个股被替换掉，并按 etf_first 的现金下限缩放。
    assert weights["512480.SH"] == pytest.approx(0.40 / 0.90 * 0.95)
    assert "S1" not in weights
    assert sum(weights.values()) == pytest.approx(0.95)


def test_execution_line_keeps_downgrade_for_old_mode(monkeypatch):
    weights = _targets(monkeypatch, "downgrade")
    assert weights["S1"] == pytest.approx(0.40)
    assert "512480.SH" not in weights


def test_backtest_archive_rejects_unknown_execution_mode():
    with pytest.raises(ValueError):
        hybrid_backtest_service.run_hybrid_backtest_and_archive(
            None,
            None,
            date(2026, 1, 1),
            date(2026, 6, 30),
            execution_mode="unknown",
        )


def test_execution_mode_note_follows_mode():
    assert "ETF 优先" in hybrid_backtest_service.execution_mode_note("etf_first")
    assert "不足 1 手" in hybrid_backtest_service.execution_mode_note("downgrade")
    assert hybrid_backtest_service.execution_mode_note(None) == (
        hybrid_backtest_service.execution_mode_note("downgrade")
    )


_PLAN_PAYLOAD = {
    "as_of": "2026-12-09",
    "stock_weights": {"600000.SH": 0.55},
    "a_fund_weights": {"512480.SH": 0.05},
    "overseas_fund_weights": {"513100": 0.30, "159941": 0.0},
    "cash_weight": 0.10,
}


def _hybrid_run(tmp_path, payload: dict | None = None, run_id: str = "hyb_plan"):
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    out_dir = tmp_path / run_id
    out_dir.mkdir()
    (out_dir / "hybrid_portfolio.json").write_text(
        json.dumps(payload if payload is not None else _PLAN_PAYLOAD, ensure_ascii=False),
        encoding="utf-8",
    )
    repo.save_research_run(
        run_id=run_id,
        run_type="hybrid_portfolio",
        status="completed",
        strategy_id="tech",
        strategy_version="1.0.0",
        start_date="2026-12-09",
        end_date="2026-12-09",
        config_json="{}",
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id="snap",
    )
    return repo, out_dir


def test_load_plan_targets_merges_sleeves_and_keeps_cash(tmp_path):
    _, out_dir = _hybrid_run(tmp_path)

    weights, cash = load_plan_targets(out_dir / "hybrid_portfolio.json")

    assert weights["600000.SH"] == pytest.approx(0.55)
    assert weights["512480.SH"] == pytest.approx(0.05)
    assert weights["513100"] == pytest.approx(0.30)
    assert "159941" not in weights
    assert cash == pytest.approx(0.10)


def test_load_plan_targets_rejects_bad_payload(tmp_path):
    with pytest.raises(ValueError):
        load_plan_targets(tmp_path / "missing.json")

    _, empty_dir = _hybrid_run(tmp_path, {"cash_weight": 1.0}, run_id="hyb_empty")
    with pytest.raises(ValueError) as excinfo:
        load_plan_targets(empty_dir / "hybrid_portfolio.json")
    assert "缺少目标权重字段" in str(excinfo.value)

    _, bad_dir = _hybrid_run(
        tmp_path,
        {
            "stock_weights": {"600000.SH": 0.90},
            "a_fund_weights": {},
            "overseas_fund_weights": {},
            "cash_weight": 0.50,
        },
        run_id="hyb_bad_total",
    )
    with pytest.raises(ValueError) as excinfo:
        load_plan_targets(bad_dir / "hybrid_portfolio.json")
    assert "合计异常" in str(excinfo.value)


def test_plan_backtest_runs_fixed_targets(tmp_path, monkeypatch):
    repo, _ = _hybrid_run(tmp_path)
    day1, day2 = date(2026, 12, 9), date(2026, 12, 10)
    market = SimpleNamespace(
        dates=[day1, day2],
        opens={
            day1: {"600000.SH": 10.0, "512480.SH": 1.0, "513100": 2.0},
            day2: {"600000.SH": 10.5, "512480.SH": 1.1, "513100": 2.05},
        },
        closes={
            day1: {"600000.SH": 10.0, "512480.SH": 1.0, "513100": 2.0},
            day2: {"600000.SH": 10.5, "512480.SH": 1.1, "513100": 2.05},
        },
        actions=[],
        limit_states={},
        benchmark_nav={day1: 1_000_000.0, day2: 1_010_000.0},
        benchmark_label="指数 sh.000300",
        rebalance_dates={day1},
    )
    monkeypatch.setattr(
        hybrid_backtest_service, "prepare_market", lambda *args, **kw: market
    )
    monkeypatch.setattr(
        hybrid_backtest_service,
        "hybrid_fund_universe",
        lambda repository: {"512480.SH": "etf", "513100": "etf"},
    )

    def boom(*args, **kwargs):
        raise AssertionError("方案回测不应重新选股")

    monkeypatch.setattr(hybrid_backtest_service, "build_hybrid_portfolio", boom)

    outcome = run_hybrid_plan_backtest_and_archive(
        repo,
        "hyb_plan",
        day1,
        end=day2,
        initial_cash=100_000.0,
        frequency="monthly",
        out_root=tmp_path / "out",
    )

    assert outcome.status == "completed", outcome.error
    assert outcome.summary["target_run_id"] == "hyb_plan"
    for name in (
        "nav.csv",
        "benchmark.csv",
        "cash.csv",
        "trades.csv",
        "positions.csv",
        "metrics.json",
        "config.json",
        "report.md",
    ):
        assert (outcome.out_dir / name).is_file(), name
    report = (outcome.out_dir / "report.md").read_text(encoding="utf-8")
    assert "不重新选股" in report
    assert "hyb_plan" in report
    config = json.loads((outcome.out_dir / "config.json").read_text(encoding="utf-8"))
    assert config["target_run_id"] == "hyb_plan"
    assert config["initial_cash"] == pytest.approx(100_000.0)
    record = repo.load_research_run(outcome.run_id)
    assert record["run_type"] == "hybrid_backtest"
    assert record["status"] == "completed"


def test_plan_backtest_rejects_unknown_target(tmp_path):
    repo, _ = _hybrid_run(tmp_path)
    with pytest.raises(ValueError):
        run_hybrid_plan_backtest_and_archive(
            repo, "hyb_missing", date(2026, 12, 9), end=date(2026, 12, 10)
        )


def _stub_market(monkeypatch) -> None:
    day1, day2 = date(2026, 12, 9), date(2026, 12, 10)
    market = SimpleNamespace(
        dates=[day1, day2],
        opens={
            day1: {"600000.SH": 10.0, "512480.SH": 1.0, "513100": 2.0},
            day2: {"600000.SH": 10.5, "512480.SH": 1.1, "513100": 2.05},
        },
        closes={
            day1: {"600000.SH": 10.0, "512480.SH": 1.0, "513100": 2.0},
            day2: {"600000.SH": 10.5, "512480.SH": 1.1, "513100": 2.05},
        },
        actions=[],
        limit_states={},
        benchmark_nav={day1: 1_000_000.0, day2: 1_010_000.0},
        benchmark_label="指数 sh.000300",
        rebalance_dates={day1},
    )
    monkeypatch.setattr(
        hybrid_backtest_service, "prepare_market", lambda *args, **kw: market
    )
    monkeypatch.setattr(
        hybrid_backtest_service,
        "hybrid_fund_universe",
        lambda repository: {"512480.SH": "etf", "513100": "etf"},
    )


def test_plan_backtest_uses_plan_notional(tmp_path, monkeypatch):
    payload = dict(
        _PLAN_PAYLOAD, notional=250_000.0, notional_source="sel_money"
    )
    repo, _ = _hybrid_run(tmp_path, payload)
    _stub_market(monkeypatch)

    outcome = run_hybrid_plan_backtest_and_archive(
        repo,
        "hyb_plan",
        date(2026, 12, 9),
        end=date(2026, 12, 10),
        frequency="monthly",
        out_root=tmp_path / "out",
    )

    assert outcome.status == "completed", outcome.error
    assert outcome.summary["initial_cash"] == pytest.approx(250_000.0)
    assert outcome.summary["initial_cash_source"] == "sel_money"
    config = json.loads((outcome.out_dir / "config.json").read_text(encoding="utf-8"))
    assert config["initial_cash"] == pytest.approx(250_000.0)
    report = (outcome.out_dir / "report.md").read_text(encoding="utf-8")
    assert "250,000" in report
    assert "来自 sel_money" in report


def test_plan_backtest_falls_back_to_100k(tmp_path, monkeypatch):
    repo, _ = _hybrid_run(tmp_path)
    _stub_market(monkeypatch)

    outcome = run_hybrid_plan_backtest_and_archive(
        repo,
        "hyb_plan",
        date(2026, 12, 9),
        end=date(2026, 12, 10),
        frequency="monthly",
        out_root=tmp_path / "out",
    )

    assert outcome.status == "completed", outcome.error
    assert outcome.summary["initial_cash"] == pytest.approx(100_000.0)
    assert outcome.summary["initial_cash_source"] == ""
    report = (outcome.out_dir / "report.md").read_text(encoding="utf-8")
    assert "按 10 万计" in report
