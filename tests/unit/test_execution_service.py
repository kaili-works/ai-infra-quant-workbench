"""执行版组合：整手化、赛道 ETF 降级、归档与追踪接线。"""

from __future__ import annotations

import json
from datetime import date

import pytest

from quant_workbench.application.execution_service import (
    build_executed_portfolio,
    run_execution_and_archive,
)
from quant_workbench.application.tracking_service import build_tracking_report
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.funds import FundInfo, FundPrice
from quant_workbench.data.schemas.instruments import Exchange, Instrument
from quant_workbench.data.schemas.prices import PriceBar
from quant_workbench.domain.selection.membership import TrackMembership

AS_OF = date(2026, 12, 9)
ETF_MAP = {"optical_module": "515880"}


def _repo(tmp_path) -> SqliteRepository:
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    repo.upsert_instruments(
        [Instrument(instrument_id="600000.SH", name="测试甲", exchange=Exchange.SH)]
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
            )
        ]
    )
    repo.upsert_funds(
        [
            FundInfo(fund_code="513100", name="纳指ETF", fund_type="ETF"),
            FundInfo(fund_code="515880", name="通信ETF国泰", fund_type="ETF"),
        ]
    )
    repo.upsert_fund_prices(
        [
            FundPrice(
                fund_code="513100",
                trade_date=date(2026, 12, 8),
                open=2.0,
                high=2.0,
                low=2.0,
                close=2.0,
            ),
            FundPrice(
                fund_code="515880",
                trade_date=date(2026, 12, 8),
                open=3.0,
                high=3.0,
                low=3.0,
                close=3.0,
            ),
        ]
    )
    repo.replace_track_memberships(
        [
            TrackMembership(
                instrument_id="600000.SH",
                track_id="optical_module",
                tier="core",
                business_exposure=1.0,
                confidence=1.0,
            )
        ]
    )
    return repo


def _hybrid_run(repo, tmp_path, run_id: str = "hyb_src") -> None:
    out_dir = tmp_path / run_id
    out_dir.mkdir()
    payload = {
        "as_of": "2026-12-09",
        "sleeves": {
            "stock_target": 0.4,
            "overseas_fund_target": 0.6,
            "cash_target": 0.0,
        },
        "stock_weights": {"600000.SH": 0.001},
        "overseas_fund_weights": {"513100": 0.6},
        "cash_weight": 0.399,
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
        start_date="2026-12-09",
        end_date="2026-12-09",
        config_json="{}",
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id="snap",
    )


def test_build_executed_portfolio_downgrades_small_stock(tmp_path):
    repo = _repo(tmp_path)
    _hybrid_run(repo, tmp_path)

    portfolio = build_executed_portfolio(
        repo,
        "hyb_src",
        as_of=AS_OF,
        notional=100_000,
        etf_map=ETF_MAP,
        mode="downgrade",
    )
    # 0.1% × 10 万 = 100 元 ÷ 10 元 = 10 股，不足半手 → 改配赛道 ETF
    assert "600000.SH" not in portfolio.weights
    assert portfolio.weights["515880"] == pytest.approx(0.001)
    assert portfolio.asset_types["515880"] == "基金"
    assert portfolio.plan.moved == {"600000.SH": "515880"}
    assert portfolio.cash == pytest.approx(1.0 - 0.601)


def test_build_executed_portfolio_etf_first_aggregates_by_track(tmp_path):
    repo = _repo(tmp_path)
    _hybrid_run(repo, tmp_path)

    portfolio = build_executed_portfolio(
        repo, "hyb_src", as_of=AS_OF, notional=30_000, etf_map=ETF_MAP
    )
    # 默认 ETF 优先：赛道个股直接并入赛道 ETF，并预留 5% 现金
    assert "600000.SH" not in portfolio.weights
    assert portfolio.weights["515880"] == pytest.approx(0.001 * 0.95 / 0.601)
    assert portfolio.weights["513100"] == pytest.approx(0.6 * 0.95 / 0.601)
    assert portfolio.plan.moved == {"600000.SH": "515880"}
    assert portfolio.plan.dropped == {}
    assert portfolio.cash == pytest.approx(0.05)


def test_build_executed_portfolio_rejects_unknown_mode(tmp_path):
    repo = _repo(tmp_path)
    _hybrid_run(repo, tmp_path)

    with pytest.raises(ValueError, match="未知执行模式"):
        build_executed_portfolio(
            repo, "hyb_src", as_of=AS_OF, notional=30_000, etf_map=ETF_MAP, mode="x"
        )


def test_archive_then_tracking_uses_execution_target(tmp_path):
    repo = _repo(tmp_path)
    _hybrid_run(repo, tmp_path)
    outcome = run_execution_and_archive(
        repo,
        "hyb_src",
        as_of=AS_OF,
        notional=100_000,
        etf_map=ETF_MAP,
        out_root=tmp_path / "executions",
    )
    assert outcome.status == "completed"
    for name in ("execution_portfolio.json", "weights.csv", "report.md"):
        assert (outcome.out_dir / name).is_file()
    record = repo.load_research_run(outcome.run_id)
    assert record is not None
    assert record["run_type"] == "execution_portfolio"

    repo.upsert_tracking_profile(
        "default",
        name="默认跟踪",
        start_date=AS_OF,
        mode="virtual",
        notional=100_000,
    )
    report = build_tracking_report(
        repo,
        as_of=AS_OF,
        profile_id="default",
        current_run_id=outcome.run_id,
        notional=100_000,
    )
    rows = {row.instrument_id: row for row in report.rows}
    assert "600000.SH" not in rows
    assert rows["515880"].asset_type == "基金"
    assert rows["515880"].target_weight == pytest.approx(0.001 * 0.95 / 0.601, abs=1e-6)
    assert rows["513100"].asset_type == "基金"
