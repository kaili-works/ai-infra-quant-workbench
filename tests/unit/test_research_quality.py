"""研究质量：因子诊断、样本外与压力测试（M4）。"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from quant_workbench.application.backtest_service import StrategyBacktest
from quant_workbench.application.diagnostics_service import (
    _group_summary,
    _ic_stat,
    _rank,
    _spearman,
)
from quant_workbench.application.stress_service import (
    _exposures,
    _recovery_days,
    _var_cvar,
    run_stress,
)
from quant_workbench.application.validation_service import (
    _slice_metrics,
    default_splits,
)
from quant_workbench.domain.backtest.engine import BacktestResult


def test_spearman_detects_monotonic_relation():
    x = [1.0, 2.0, 3.0, 4.0]
    y = [10.0, 20.0, 30.0, 40.0]

    assert _spearman(x, y) == pytest.approx(1.0)
    assert _spearman(x, list(reversed(y))) == pytest.approx(-1.0)


def test_rank_handles_ties():
    assert _rank([10.0, 20.0, 20.0]) == [1.0, 2.5, 2.5]


def test_ic_stat_uses_sample_std():
    stat = _ic_stat([0.1, 0.2, -0.1], [100, 100, 100])

    assert stat.mean == pytest.approx(0.0666667, rel=1e-5)
    assert stat.ir is not None and stat.ir > 0
    assert stat.positive_ratio == pytest.approx(2 / 3)
    assert stat.observations == 100


def test_group_summary_monotonicity_and_spread():
    returns = {
        "Q1": [-0.02, -0.01],
        "Q2": [0.0, 0.0],
        "Q3": [0.01, 0.01],
        "Q4": [0.02, 0.03],
        "Q5": [0.04, 0.05],
    }
    counts = {group: [10, 10] for group in returns}
    tracks = {group: [{"semiconductor_equipment": 1.0}] * 2 for group in returns}
    turnover = {group: [0.2] for group in returns}

    summary = _group_summary(returns, counts, tracks, turnover)

    assert summary["q5_q1"] == pytest.approx(0.06)
    assert summary["monotonicity"] == pytest.approx(1.0)
    assert summary["counts"]["Q1"] == 10


def test_recovery_days_from_trough():
    days = [date(2024, 1, 1) + timedelta(days=index) for index in range(5)]
    nav = dict(zip(days, [100.0, 90.0, 95.0, 100.0, 110.0], strict=True))
    never_days = days[:3]
    never = dict(zip(never_days, [100.0, 90.0, 95.0], strict=True))

    assert _recovery_days(nav, days[:4]) == 2
    assert _recovery_days(never, never_days[:2]) is None


def test_var_cvar_positive_for_loss_distribution():
    days = [date(2024, 1, 1) + timedelta(days=index) for index in range(60)]
    values = [100.0]
    for index in range(1, 60):
        values.append(values[-1] * (1.0 + (0.01 if index % 3 else -0.03)))
    result = _var_cvar(dict(zip(days, values, strict=True)), 0.95)

    assert result["historical_var"] > 0
    assert result["historical_cvar"] >= result["historical_var"]
    assert result["normal_var"] > 0


def test_stress_scenarios_apply_track_shocks():
    exposures = {"semiconductor_equipment": 0.5, "optical_module": 0.3, "cash": 0.2}
    days = [date(2024, 1, 1) + timedelta(days=index) for index in range(40)]
    nav = {day: 100.0 + index for index, day in enumerate(days)}

    result = run_stress(
        nav,
        nav,
        exposures,
        backtest_run_id="bt",
        selection_run_id="sel",
        custom_shocks={"semiconductor_equipment": -0.5},
    )

    custom = next(item for item in result.scenarios if item["name"] == "自定义情景")
    assert custom["impact"] == pytest.approx(-0.25)


def test_exposures_reads_candidates_csv(tmp_path):
    path = tmp_path / "candidates.csv"
    path.write_text(
        "instrument_id,track_id,weight\n"
        "600000.SH,semiconductor_equipment,0.2\n"
        "600001.SH,optical_module,0.3\n",
        encoding="utf-8-sig",
    )

    exposures = _exposures(path)

    assert exposures["semiconductor_equipment"] == pytest.approx(0.2)
    assert exposures["cash"] == pytest.approx(0.5)


def test_default_splits_are_ordered():
    splits = default_splits(date(2021, 1, 1), date(2026, 12, 9))

    assert [spec.role for spec in splits] == ["训练", "验证", "测试"]
    assert splits[0].end < splits[1].start
    assert splits[1].end < splits[2].start


def test_slice_metrics_rebases_nav():
    days = [date(2024, 1, 1) + timedelta(days=index) for index in range(5)]
    nav = {day: 100.0 + index * 10 for index, day in enumerate(days)}
    report = StrategyBacktest(
        result=BacktestResult(nav=nav, trades=(), warnings=(), rejections=()),
        benchmark_nav=nav,
        benchmark_label="测试",
        metrics={},
    )

    metrics = _slice_metrics(report, days[1], days[3])

    assert metrics["total_return"] == pytest.approx(20.0 / 110.0 - 0.0, abs=1e-9)
    assert metrics["max_drawdown"] == pytest.approx(0.0)
