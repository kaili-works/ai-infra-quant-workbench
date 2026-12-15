"""基金映射：持仓标准化、覆盖率、置信度与归档（M4-4D 一期）。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant_workbench.application.fund_service import (
    build_fund_mapping,
    run_fund_mapping_and_archive,
    select_tech_funds,
)
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.funds import (
    FundInfo,
    normalize_fund_holdings,
    normalize_fund_list,
)
from quant_workbench.data.schemas.instruments import Exchange, Instrument
from quant_workbench.domain.selection.membership import TrackMembership
from quant_workbench.domain.strategy import TrackTier

AS_OF = date(2026, 12, 9)


def _holdings_frame() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "股票代码": "600000",
                "股票名称": "测试甲",
                "占净值比例": 20.0,
                "持股数": 100,
                "持仓市值": 1000,
                "季度": "2026年2季度股票投资明细",
            },
            {
                "股票代码": "300001",
                "股票名称": "测试乙",
                "占净值比例": 30.0,
                "持股数": 100,
                "持仓市值": 2000,
                "季度": "2026年2季度股票投资明细",
            },
            {
                "股票代码": "AAPL",
                "股票名称": "苹果",
                "占净值比例": 10.0,
                "持股数": 10,
                "持仓市值": 500,
                "季度": "2026年2季度股票投资明细",
            },
            {
                "股票代码": "600000",
                "股票名称": "测试甲",
                "占净值比例": 8.0,
                "持股数": 100,
                "持仓市值": 400,
                "季度": "2026年3季度股票投资明细",
            },
        ]
    )


def test_normalize_fund_holdings_and_quarter_dates():
    records = normalize_fund_holdings(_holdings_frame(), "512480")
    by_period = {(item.report_period, item.instrument_id): item for item in records}
    semi = by_period[(date(2026, 6, 30), "600000.SH")]
    assert semi.weight == pytest.approx(0.20)
    assert semi.disclosure_kind == "semiannual"
    assert semi.available_date == date(2026, 9, 28)
    assert not semi.is_global
    global_row = by_period[(date(2026, 6, 30), "AAPL")]
    assert global_row.is_global
    quarterly = by_period[(date(2026, 9, 30), "600000.SH")]
    assert quarterly.disclosure_kind == "quarterly"
    assert quarterly.available_date > date(2026, 9, 30)
    assert len(records) == 4


def test_select_tech_funds_filters_names_and_types():
    funds = normalize_fund_list(
        pd.DataFrame(
            [
                {"基金代码": "512480", "基金简称": "半导体ETF", "基金类型": "指数型-股票"},
                {"基金代码": "008888", "基金简称": "科技成长混合", "基金类型": "混合型-偏股"},
                {"基金代码": "000001", "基金简称": "科技债券", "基金类型": "债券型-长债"},
                {"基金代码": "510300", "基金简称": "沪深300ETF", "基金类型": "指数型-股票"},
            ]
        )
    )
    selected = select_tech_funds(funds, max_funds=10)
    assert [item.fund_code for item in selected] == ["512480", "008888"]


def _repo(tmp_path) -> SqliteRepository:
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    repo.upsert_instruments(
        [
            Instrument(instrument_id="600000.SH", name="测试甲", exchange=Exchange.SH),
            Instrument(instrument_id="300001.SZ", name="测试乙", exchange=Exchange.SZ),
        ]
    )
    repo.replace_track_memberships(
        [
            TrackMembership(
                instrument_id="600000.SH",
                track_id="optical_module",
                tier=TrackTier.CORE,
                business_exposure=0.9,
                confidence=0.9,
            ),
            TrackMembership(
                instrument_id="300001.SZ",
                track_id="idc_compute",
                tier=TrackTier.SUB_CORE,
                business_exposure=0.8,
                confidence=0.8,
            ),
        ]
    )
    repo.upsert_funds(
        [
            FundInfo(fund_code="512480", name="半导体ETF", fund_type="指数型-股票"),
            FundInfo(fund_code="008888", name="科技成长混合", fund_type="混合型-偏股"),
        ]
    )
    holdings = [
        item
        for item in normalize_fund_holdings(_holdings_frame(), "512480")
        if item.report_period == date(2026, 6, 30)
    ]
    repo.replace_fund_holdings("512480", 2026, holdings)
    quarterly = [
        item
        for item in normalize_fund_holdings(
            pd.DataFrame(
                [
                    {
                        "股票代码": "600000",
                        "股票名称": "测试甲",
                        "占净值比例": 8.0,
                        "持股数": 10,
                        "持仓市值": 100,
                        "季度": "2026年3季度股票投资明细",
                    }
                ]
            ),
            "008888",
        )
    ]
    repo.replace_fund_holdings("008888", 2026, quarterly)

    out_dir = tmp_path / "selection"
    out_dir.mkdir()
    pd.DataFrame(
        [
            {"instrument_id": "600000.SH", "name": "测试甲", "track_id": "", "weight": 0.5},
            {"instrument_id": "300001.SZ", "name": "测试乙", "track_id": "", "weight": 0.5},
        ]
    ).to_csv(out_dir / "candidates.csv", index=False, encoding="utf-8-sig")
    repo.save_research_run(
        run_id="sel_fund",
        run_type="selection",
        status="completed",
        strategy_id="tech_wave",
        strategy_version="1.0.0",
        start_date="2026-12-09",
        end_date="2026-12-09",
        config_json="{}",
        summary_json="{}",
        output_dir=str(out_dir),
    )
    return repo


def test_mapping_dedups_share_classes(tmp_path):
    repo = _repo(tmp_path)
    repo.upsert_funds(
        [
            FundInfo(fund_code="000001", name="测试科技增强A", fund_type="指数型-股票"),
            FundInfo(fund_code="000002", name="测试科技增强C", fund_type="指数型-股票"),
        ]
    )
    holdings_a = [
        item
        for item in normalize_fund_holdings(_holdings_frame(), "000001")
        if item.report_period == date(2026, 6, 30)
    ]
    holdings_c = [
        item
        for item in normalize_fund_holdings(_holdings_frame(), "000002")
        if item.report_period == date(2026, 6, 30)
    ]
    repo.replace_fund_holdings("000001", 2026, holdings_a)
    repo.replace_fund_holdings("000002", 2026, holdings_c)

    report = build_fund_mapping(repo, as_of=AS_OF)
    codes = {item.fund_code for item in report.rows}
    assert "000001" in codes
    assert "000002" not in codes


def test_mapping_coverage_and_archive(tmp_path):
    repo = _repo(tmp_path)
    report = build_fund_mapping(repo, as_of=AS_OF)
    assert len(report.rows) == 2
    semi = next(item for item in report.rows if item.fund_code == "512480")
    assert semi.disclosed_weight == pytest.approx(0.60)
    assert semi.a_share_weight == pytest.approx(0.50)
    assert semi.track_weight == pytest.approx(0.50)
    assert semi.model_overlap == pytest.approx(0.50)
    assert semi.confidence == "中"
    assert semi.tracks["optical_module"] == pytest.approx(0.20)
    assert any(item["is_global"] for item in semi.top_holdings)
    quarterly = next(item for item in report.rows if item.fund_code == "008888")
    assert quarterly.confidence == "低"

    outcome = run_fund_mapping_and_archive(
        repo, as_of=AS_OF, out_root=tmp_path / "fund_mapping"
    )
    assert outcome.status == "completed"
    for name in ("report.md", "fund_mapping.json", "funds.csv", "holdings.csv"):
        assert (outcome.out_dir / name).is_file()
    record = repo.load_research_run(outcome.run_id)
    assert record is not None
    assert record["run_type"] == "fund_mapping"
    assert "基金映射" in (outcome.out_dir / "report.md").read_text(encoding="utf-8")
    assert outcome.summary["low_confidence"] == 1
