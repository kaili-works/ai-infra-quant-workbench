"""定期追踪：上期/本期差异、不交易带、成本与归档（M4-4G）。"""

from __future__ import annotations

import json
from datetime import date

import pandas as pd
import pytest

from quant_workbench.application.quality_report import render_tracking_report
from quant_workbench.application.tracking_service import (
    apply_virtual_target,
    build_tracking_report,
    run_tracking_and_archive,
)
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.funds import FundInfo, FundNav, FundPrice
from quant_workbench.data.schemas.instruments import Exchange, Instrument
from quant_workbench.data.schemas.prices import PriceBar

AS_OF = date(2026, 12, 9)


def _repo(tmp_path) -> SqliteRepository:
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    repo.upsert_instruments(
        [
            Instrument(instrument_id="600000.SH", name="测试甲", exchange=Exchange.SH),
            Instrument(instrument_id="300001.SZ", name="测试乙", exchange=Exchange.SZ),
            Instrument(instrument_id="000002.SZ", name="测试丙", exchange=Exchange.SZ),
        ]
    )
    repo.upsert_prices(
        [
            PriceBar(
                instrument_id="600000.SH",
                trade_date=date(2026, 12, 8),
                open=10,
                high=10,
                low=10,
                close=10,
                volume=1,
                amount=10,
            ),
            PriceBar(
                instrument_id="300001.SZ",
                trade_date=date(2026, 12, 8),
                open=20,
                high=20,
                low=20,
                close=20,
                volume=1,
                amount=20,
            ),
            PriceBar(
                instrument_id="000002.SZ",
                trade_date=date(2026, 12, 8),
                open=30,
                high=30,
                low=30,
                close=30,
                volume=1,
                amount=30,
            ),
        ]
    )
    return repo


def _selection(repo, tmp_path, run_id: str, start: str, weights: dict[str, float], snapshot: str):
    out_dir = tmp_path / run_id
    out_dir.mkdir()
    pd.DataFrame(
        [
            {
                "instrument_id": key,
                "name": key,
                "track_id": "optical_module",
                "tier": "核心",
                "purity": 1.0,
                "score": 0.5,
                "coverage": 1.0,
                "weight": value,
            }
            for key, value in weights.items()
        ]
    ).to_csv(out_dir / "candidates.csv", index=False, encoding="utf-8-sig")
    repo.save_research_run(
        run_id=run_id,
        run_type="selection",
        status="completed",
        strategy_id="tech_wave",
        strategy_version="1.0.0",
        start_date=start,
        end_date=start,
        config_json="{}",
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=snapshot,
    )


def test_rebalance_diff_actions_and_band(tmp_path):
    repo = _repo(tmp_path)
    _selection(
        repo,
        tmp_path,
        "sel_base",
        "2026-12-01",
        {"600000.SH": 0.6, "300001.SZ": 0.4},
        "snap_a",
    )
    _selection(
        repo,
        tmp_path,
        "sel_curr",
        "2026-12-09",
        {"600000.SH": 0.55, "300001.SZ": 0.35, "000002.SZ": 0.10},
        "snap_b",
    )

    report = build_tracking_report(
        repo,
        as_of=AS_OF,
        baseline_run_id="sel_base",
        current_run_id="sel_curr",
        band=0.02,
        notional=1_000_000,
    )
    actions = {row.instrument_id: row.action for row in report.rows}
    assert actions["600000.SH"] == "减仓"
    assert actions["300001.SZ"] == "减仓"
    assert actions["000002.SZ"] == "建仓"
    assert report.turnover_strict == pytest.approx(0.10)
    assert report.turnover_banded == pytest.approx(0.10)
    assert report.cost_estimate == pytest.approx(300.0)
    assert any("行情截至" in item.message for item in report.alerts)
    assert any("数据快照不同" in item.message for item in report.alerts)

    wide = build_tracking_report(
        repo,
        as_of=AS_OF,
        baseline_run_id="sel_base",
        current_run_id="sel_curr",
        band=0.10,
        notional=1_000_000,
    )
    actions = {row.instrument_id: row.action for row in wide.rows}
    assert actions["600000.SH"] == "保留"
    assert actions["300001.SZ"] == "保留"
    assert wide.turnover_banded == pytest.approx(0.05)
    assert wide.cash_banded < 0
    assert any("超过 100%" in item.message for item in wide.alerts)


def test_virtual_profile_build_and_apply(tmp_path):
    repo = _repo(tmp_path)
    _selection(
        repo,
        tmp_path,
        "sel_curr",
        "2026-12-09",
        {"600000.SH": 0.55, "300001.SZ": 0.35, "000002.SZ": 0.10},
        "snap_b",
    )
    repo.upsert_tracking_profile(
        "default",
        name="默认跟踪",
        start_date=AS_OF,
        mode="virtual",
        notional=1_000_000,
    )
    report = build_tracking_report(repo, as_of=AS_OF, profile_id="default")
    assert report.baseline_source == "空仓（首次建仓）"
    assert all(row.action == "建仓" for row in report.rows)
    assert report.turnover_banded == pytest.approx(1.0)

    assert apply_virtual_target(repo, "default", report)
    positions = repo.load_tracking_positions("default")
    assert positions["600000.SH"] == pytest.approx(0.55)
    assert sum(positions.values()) == pytest.approx(1.0)

    again = build_tracking_report(repo, as_of=AS_OF, profile_id="default")
    assert again.baseline_source == "虚拟持仓"
    assert all(row.action == "保留" for row in again.rows)
    assert again.turnover_banded == pytest.approx(0.0)


def test_virtual_profile_drifts_baseline_weights(tmp_path):
    repo = _repo(tmp_path)
    _selection(repo, tmp_path, "sel_prev", "2026-12-08", {"600000.SH": 0.5}, "snap_a")
    _selection(repo, tmp_path, "sel_curr", "2026-12-15", {"600000.SH": 0.5}, "snap_b")
    repo.upsert_tracking_profile(
        "default",
        name="默认跟踪",
        start_date=AS_OF,
        mode="virtual",
        notional=1_000_000,
    )
    repo.save_tracking_positions("default", {"600000.SH": 0.5})
    repo.mark_tracking_profile_run("default", "sel_prev")
    repo.upsert_prices(
        [
            PriceBar(
                instrument_id="600000.SH",
                trade_date=date(2026, 12, 15),
                open=12,
                high=12,
                low=12,
                close=12,
                volume=1,
                amount=12,
            )
        ]
    )

    report = build_tracking_report(
        repo, as_of=date(2026, 12, 15), profile_id="default"
    )

    row = next(item for item in report.rows if item.instrument_id == "600000.SH")
    # 0.5 × 12 / 10 = 0.6，现金 0.5 不变，归一后 0.6 / 1.1
    assert row.baseline_weight == pytest.approx(0.6 / 1.1)
    assert report.baseline_source == "虚拟持仓"
    assert report.baseline_date == "2026-12-08"
    assert any("漂移" in item for item in report.caveats)


def test_profile_uses_actual_holdings_when_present(tmp_path):
    repo = _repo(tmp_path)
    _selection(
        repo,
        tmp_path,
        "sel_curr",
        "2026-12-09",
        {"600000.SH": 0.55, "300001.SZ": 0.35, "000002.SZ": 0.10},
        "snap_b",
    )
    repo.upsert_tracking_profile(
        "default",
        name="默认跟踪",
        start_date=AS_OF,
        mode="hybrid",
        notional=1_000_000,
    )
    from quant_workbench.application.holdings_service import add_holding_event

    add_holding_event(
        repo,
        instrument_id="600000.SH",
        event_type="init",
        event_date=date(2026, 1, 5),
        quantity=1000,
        price=10,
    )
    report = build_tracking_report(repo, as_of=AS_OF, profile_id="default")
    assert report.baseline_source == "真实持仓"
    first = next(row for row in report.rows if row.instrument_id == "600000.SH")
    assert first.baseline_weight == pytest.approx(1.0)
    assert first.action == "减仓"


def test_same_run_and_archive(tmp_path):
    repo = _repo(tmp_path)
    _selection(
        repo,
        tmp_path,
        "sel_base",
        "2026-12-01",
        {"600000.SH": 0.6, "300001.SZ": 0.4},
        "snap_a",
    )
    _selection(
        repo,
        tmp_path,
        "sel_curr",
        "2026-12-09",
        {"600000.SH": 0.55, "300001.SZ": 0.35, "000002.SZ": 0.10},
        "snap_b",
    )
    with pytest.raises(ValueError):
        build_tracking_report(
            repo,
            as_of=AS_OF,
            baseline_run_id="sel_curr",
            current_run_id="sel_curr",
        )

    outcome = run_tracking_and_archive(
        repo,
        as_of=AS_OF,
        baseline_run_id="sel_base",
        current_run_id="sel_curr",
        out_root=tmp_path / "tracking",
    )
    assert outcome.status == "completed"
    for name in ("report.md", "tracking.json", "rebalance.csv"):
        assert (outcome.out_dir / name).is_file()
    record = repo.load_research_run(outcome.run_id)
    assert record is not None
    assert record["run_type"] == "tracking"
    assert "调仓专项" in (outcome.out_dir / "report.md").read_text(encoding="utf-8")
    assert outcome.summary["turnover_banded"] == pytest.approx(0.10)


def _hybrid_run(
    repo,
    tmp_path,
    run_id: str,
    start: str,
    stock_weights: dict[str, float],
    overseas: dict[str, float],
):
    out_dir = tmp_path / run_id
    out_dir.mkdir()
    cash = 1.0 - sum(stock_weights.values()) - sum(overseas.values())
    payload = {
        "as_of": start,
        "sleeves": {
            "stock_target": 0.3,
            "overseas_fund_target": 0.6,
            "cash_target": 0.1,
        },
        "stock_weights": stock_weights,
        "overseas_fund_weights": overseas,
        "cash_weight": cash,
    }
    (out_dir / "hybrid_portfolio.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    repo.save_research_run(
        run_id=run_id,
        run_type="hybrid_portfolio",
        status="completed",
        strategy_id="tech_wave",
        strategy_version="1.0.0",
        start_date=start,
        end_date=start,
        config_json="{}",
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id="snap_c",
    )


def test_hybrid_target_uses_stock_and_overseas_fund(tmp_path):
    repo = _repo(tmp_path)
    repo.upsert_fund_prices(
        [
            FundPrice(
                fund_code="513100",
                trade_date=date(2026, 12, 8),
                open=2.0,
                high=2.0,
                low=2.0,
                close=2.0,
            )
        ]
    )
    _selection(
        repo,
        tmp_path,
        "sel_base",
        "2026-12-01",
        {"600000.SH": 0.6, "300001.SZ": 0.4},
        "snap_a",
    )
    _hybrid_run(
        repo,
        tmp_path,
        "hyb_curr",
        "2026-12-09",
        {"600000.SH": 0.30},
        {"513100": 0.60},
    )

    report = build_tracking_report(
        repo,
        as_of=AS_OF,
        baseline_run_id="sel_base",
        current_run_id="hyb_curr",
        band=0.02,
        notional=1_000_000,
    )
    rows = {row.instrument_id: row for row in report.rows}
    assert rows["600000.SH"].action == "减仓"
    assert rows["300001.SZ"].action == "清仓"
    assert rows["513100"].action == "建仓"
    assert rows["513100"].asset_type == "基金"
    assert rows["600000.SH"].asset_type == "股票"
    assert report.rows[0].instrument_id == "513100"
    assert rows["513100"].price == pytest.approx(2.0)
    assert rows["513100"].quantity == 300_000
    assert report.turnover_strict == pytest.approx(0.65)
    assert report.cash_banded == pytest.approx(0.10)


def test_otc_fund_uses_unit_nav_when_no_market_price(tmp_path):
    repo = _repo(tmp_path)
    repo.upsert_funds(
        [
            FundInfo(
                fund_code="008888",
                name="华夏国证半导体芯片ETF联接C",
                fund_type="指数型-股票",
            )
        ]
    )
    repo.upsert_fund_nav(
        [
            FundNav(
                fund_code="008888",
                nav_date=date(2026, 12, 8),
                unit_nav=1.5,
                accum_nav=1.5,
            )
        ]
    )
    _selection(
        repo,
        tmp_path,
        "sel_base",
        "2026-12-01",
        {"600000.SH": 1.0},
        "snap_a",
    )
    _hybrid_run(
        repo,
        tmp_path,
        "hyb_curr",
        "2026-12-09",
        {"600000.SH": 0.4},
        {"008888": 0.5},
    )

    report = build_tracking_report(
        repo,
        as_of=AS_OF,
        baseline_run_id="sel_base",
        current_run_id="hyb_curr",
        notional=1_000_000,
    )
    row = {item.instrument_id: item for item in report.rows}["008888"]
    assert row.asset_type == "基金"
    assert row.price == pytest.approx(1.5)
    assert row.quantity == 333_300
    assert row.amount == pytest.approx(499_950)


def test_hybrid_current_run_is_accepted(tmp_path):
    repo = _repo(tmp_path)
    _hybrid_run(
        repo,
        tmp_path,
        "hyb_only",
        "2026-12-09",
        {"600000.SH": 0.30},
        {"513100": 0.60},
    )
    repo.upsert_tracking_profile(
        "default",
        name="默认跟踪",
        start_date=AS_OF,
        mode="virtual",
        notional=1_000_000,
    )
    report = build_tracking_report(
        repo, as_of=AS_OF, profile_id="default", current_run_id="hyb_only"
    )
    actions = {row.instrument_id: row.action for row in report.rows}
    assert actions["600000.SH"] == "建仓"
    assert actions["513100"] == "建仓"


def test_target_below_one_lot_is_reported_as_such(tmp_path):
    repo = _repo(tmp_path)
    repo.upsert_instruments(
        [Instrument(instrument_id="301689.SH", name="联芸科技", exchange=Exchange.SH)]
    )
    repo.upsert_prices(
        [
            PriceBar(
                instrument_id="301689.SH",
                trade_date=date(2026, 12, 8),
                open=250,
                high=250,
                low=250,
                close=250,
                volume=1,
                amount=250,
            )
        ]
    )
    _selection(
        repo,
        tmp_path,
        "sel_base",
        "2026-12-01",
        {"600000.SH": 1.0},
        "snap_a",
    )
    _selection(
        repo,
        tmp_path,
        "sel_curr",
        "2026-12-09",
        {"600000.SH": 0.996, "301689.SH": 0.004},
        "snap_b",
    )

    report = build_tracking_report(
        repo,
        as_of=AS_OF,
        baseline_run_id="sel_base",
        current_run_id="sel_curr",
        notional=1_000_000,
    )
    row = {item.instrument_id: item for item in report.rows}["301689.SH"]
    assert row.price == pytest.approx(250)
    assert row.quantity is None
    assert row.amount is None
    assert row.executability == "不足1手"
    assert row.lot_ratio == pytest.approx(0.025)
    assert report.lot_cash_amount == pytest.approx(4_000)
    assert report.lot_cash_ratio == pytest.approx(0.004)
    large = {item.instrument_id: item for item in report.rows}["600000.SH"]
    # 600000.SH 的差异落在不交易带内，按上期权重保留，因此无需下单
    assert large.executability == "无需调仓"
    text = render_tracking_report("trk_test", report)
    assert "不足1手" in text
    assert "整手约束转现金" in text


def test_one_lot_granularity_is_flagged(tmp_path):
    repo = _repo(tmp_path)
    _selection(repo, tmp_path, "sel_base", "2026-12-01", {"600000.SH": 1.0}, "snap_a")
    _selection(repo, tmp_path, "sel_curr", "2026-12-09", {"600000.SH": 0.5}, "snap_b")

    report = build_tracking_report(
        repo,
        as_of=AS_OF,
        baseline_run_id="sel_base",
        current_run_id="sel_curr",
        notional=10_000,
    )
    row = {item.instrument_id: item for item in report.rows}["600000.SH"]
    # 1 手 100 股 × 10 元 = 1,000 元，占 1 万本金的 10%，整手粒度已经过粗
    assert row.quantity == -500
    assert row.executability == "整手占比高"
    assert row.lot_ratio == pytest.approx(0.10)


def test_rows_sorted_executable_first(tmp_path):
    repo = _repo(tmp_path)
    _selection(repo, tmp_path, "sel_base", "2026-12-01", {"600000.SH": 1.0}, "snap_a")
    _selection(
        repo,
        tmp_path,
        "sel_curr",
        "2026-12-09",
        {"600000.SH": 0.499, "300001.SZ": 0.001},
        "snap_b",
    )
    report = build_tracking_report(
        repo,
        as_of=AS_OF,
        baseline_run_id="sel_base",
        current_run_id="sel_curr",
        band=0.0005,
        notional=10_000,
    )
    # 600000.SH 减仓 501 股，但 1 手占本金 10%（整手占比高）；
    # 300001.SZ 只有 10 元，买不到 1 手，可下单的排在前面
    assert [row.instrument_id for row in report.rows] == ["600000.SH", "300001.SZ"]
    assert [row.executability for row in report.rows] == ["整手占比高", "不足1手"]


def test_insufficient_capital_downgrades_to_track_etf(tmp_path):
    repo = _repo(tmp_path)
    repo.upsert_funds(
        [FundInfo(fund_code="515880", name="通信ETF国泰", fund_type="ETF")]
    )
    repo.upsert_fund_prices(
        [
            FundPrice(
                fund_code="515880",
                trade_date=date(2026, 12, 8),
                open=3.0,
                high=3.0,
                low=3.0,
                close=3.0,
            )
        ]
    )
    _selection(repo, tmp_path, "sel_base", "2026-12-01", {"600000.SH": 1.0}, "snap_a")
    _selection(
        repo,
        tmp_path,
        "sel_curr",
        "2026-12-09",
        {"600000.SH": 0.991, "300001.SZ": 0.009},
        "snap_b",
    )

    report = build_tracking_report(
        repo,
        as_of=AS_OF,
        baseline_run_id="sel_base",
        current_run_id="sel_curr",
        band=0.001,
        notional=100_000,
        downgrade_etf={"optical_module": "515880"},
    )
    rows = {item.instrument_id: item for item in report.rows}
    # 900 元 ÷ 20 元 = 45 股，不足 1 手 → 改配同赛道 ETF
    assert rows["300001.SZ"].executability == "降级为ETF"
    assert rows["300001.SZ"].target_weight == pytest.approx(0.0)
    assert rows["300001.SZ"].action == "降级"
    assert rows["300001.SZ"].quantity is None
    assert rows["515880"].asset_type == "基金"
    assert rows["515880"].target_weight == pytest.approx(0.009)
    assert rows["515880"].price == pytest.approx(3.0)
    assert rows["515880"].quantity == 300
    assert rows["515880"].executability == "可下单"
    assert report.lot_cash_amount == pytest.approx(0.0)
    assert any("本金不足降级" in item.message for item in report.alerts)
    assert any("本金不足降级" in item for item in report.caveats)
    assert report.turnover_banded == pytest.approx(0.009)

    # 没有 ETF 映射的赛道保持原样，仍计入整手转现金
    plain = build_tracking_report(
        repo,
        as_of=AS_OF,
        baseline_run_id="sel_base",
        current_run_id="sel_curr",
        band=0.001,
        notional=100_000,
    )
    kept = {item.instrument_id: item for item in plain.rows}
    assert kept["300001.SZ"].executability == "不足1手"
    assert plain.lot_cash_amount == pytest.approx(900.0)


def _execution_run(repo, tmp_path, run_id: str, start: str) -> None:
    out_dir = tmp_path / run_id
    out_dir.mkdir()
    payload = {
        "as_of": start,
        "notional": 30_000.0,
        "source_run_id": "sel_base",
        "weights": {"600000.SH": 0.95},
        "cash": 0.05,
        "names": {"600000.SH": "测试甲"},
        "asset_types": {"600000.SH": "股票"},
        "tracks": {"600000.SH": "optical_module"},
    }
    (out_dir / "execution_portfolio.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    repo.save_research_run(
        run_id=run_id,
        run_type="execution_portfolio",
        status="completed",
        strategy_id="tech_wave",
        strategy_version="1.0.0",
        start_date=start,
        end_date=start,
        config_json="{}",
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id="snap_c",
    )


def test_default_target_prefers_hybrid_portfolio(tmp_path):
    repo = _repo(tmp_path)
    _selection(repo, tmp_path, "sel_base", "2026-12-01", {"600000.SH": 1.0}, "snap_a")
    _execution_run(repo, tmp_path, "exe_newer", "2026-12-10")
    _hybrid_run(
        repo,
        tmp_path,
        "hyb_target",
        "2026-12-09",
        {"600000.SH": 0.30},
        {"513100": 0.60},
    )
    repo.upsert_tracking_profile(
        "default",
        name="默认跟踪",
        start_date=AS_OF,
        mode="virtual",
        notional=1_000_000,
    )

    report = build_tracking_report(repo, as_of=AS_OF, profile_id="default")

    # 未指定本期目标时默认取混合组合，而不是执行版。
    assert report.current_run_id == "hyb_target"
    rows = {row.instrument_id: row for row in report.rows}
    assert set(rows) == {"600000.SH", "513100"}
    assert rows["600000.SH"].action == "建仓"


def test_hybrid_target_missing_sleeve_fields_raises(tmp_path):
    repo = _repo(tmp_path)
    out_dir = tmp_path / "hyb_broken"
    out_dir.mkdir()
    (out_dir / "hybrid_portfolio.json").write_text(
        json.dumps({"as_of": "2026-12-09", "cash_weight": 1.0}), encoding="utf-8"
    )
    repo.save_research_run(
        run_id="hyb_broken",
        run_type="hybrid_portfolio",
        status="completed",
        strategy_id="tech_wave",
        strategy_version="1.0.0",
        start_date="2026-12-09",
        end_date="2026-12-09",
        config_json="{}",
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id="snap_c",
    )
    repo.upsert_tracking_profile(
        "default",
        name="默认跟踪",
        start_date=AS_OF,
        mode="virtual",
        notional=1_000_000,
    )

    with pytest.raises(ValueError) as excinfo:
        build_tracking_report(repo, as_of=AS_OF, profile_id="default")
    assert "缺少目标权重字段" in str(excinfo.value)
