"""持仓复盘：导入校验、事件重放、估值暴露与模型差异（M4-4E）。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant_workbench.application.holdings_service import (
    add_holding_event,
    build_holdings_report,
    import_holdings,
    normalize_instrument_id,
    parse_holding_file,
    run_holdings_review_and_archive,
)
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.instruments import Exchange, Instrument
from quant_workbench.data.schemas.prices import PriceBar
from quant_workbench.domain.holdings import HoldingError
from quant_workbench.domain.selection.membership import TrackMembership
from quant_workbench.domain.strategy import TrackTier

AS_OF = date(2026, 12, 31)


def _repo(tmp_path) -> SqliteRepository:
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    repo.upsert_instruments(
        [
            Instrument(instrument_id="600000.SH", name="测试甲", exchange=Exchange.SH),
            Instrument(instrument_id="300001.SZ", name="测试乙", exchange=Exchange.SZ),
        ]
    )
    repo.upsert_prices(
        [
            PriceBar(
                instrument_id="600000.SH",
                trade_date=date(2026, 12, 30),
                open=12.0,
                high=12.5,
                low=11.8,
                close=12.0,
                volume=1000,
                amount=12000,
            ),
            PriceBar(
                instrument_id="300001.SZ",
                trade_date=date(2026, 12, 30),
                open=19.5,
                high=20.5,
                low=19.0,
                close=20.0,
                volume=1000,
                amount=20000,
            ),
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
    return repo


def _csv(tmp_path, text: str):
    path = tmp_path / "holdings.csv"
    path.write_text(text, encoding="utf-8")
    return path


def _seed_selection(repo, tmp_path, weights: dict[str, float]) -> str:
    out_dir = tmp_path / "selection_out"
    out_dir.mkdir()
    pd.DataFrame(
        [
            {"instrument_id": key, "name": key, "track_id": "", "weight": value}
            for key, value in weights.items()
        ]
    ).to_csv(out_dir / "candidates.csv", index=False, encoding="utf-8-sig")
    run_id = "sel_holdings_test"
    repo.save_research_run(
        run_id=run_id,
        run_type="selection",
        status="completed",
        strategy_id="tech_wave",
        strategy_version="1.0.0",
        start_date="2026-12-01",
        end_date="2026-12-01",
        config_json="{}",
        summary_json="{}",
        output_dir=str(out_dir),
    )
    return run_id


def test_normalize_instrument_id_accepts_common_formats():
    assert normalize_instrument_id("600000") == "600000.SH"
    assert normalize_instrument_id("sh.600000") == "600000.SH"
    assert normalize_instrument_id("000001.SZ") == "000001.SZ"
    with pytest.raises(ValueError):
        normalize_instrument_id("abc")


def test_import_preview_then_apply_is_idempotent(tmp_path):
    repo = _repo(tmp_path)
    path = _csv(
        tmp_path,
        "event_date,instrument_id,event_type,quantity,price,fee\n"
        "2026-01-05,600000.SH,buy,1000,10,5\n"
        "2026-01-06,300001.SZ,init,500,18,0\n",
    )

    preview = import_holdings(repo, path, apply=False)
    assert not preview.errors
    assert len(preview.events) == 2
    assert repo.count("holding_event") == 0

    applied = import_holdings(repo, path, apply=True)
    assert applied.appended == 2
    assert repo.count("holding_event") == 2

    again = import_holdings(repo, path, apply=True)
    assert again.appended == 0
    assert len(again.skipped) == 2
    assert repo.count("holding_event") == 2


def test_import_reports_row_errors(tmp_path):
    repo = _repo(tmp_path)
    path = _csv(
        tmp_path,
        "event_date,instrument_id,event_type,quantity,price\n"
        "2026-01-05,600000.SH,hold,1000,10\n"
        "2026-01-06,600000.SH,buy,-5,10\n"
        "bad-date,600000.SH,buy,10,10\n",
    )
    result = import_holdings(repo, path, apply=True)
    assert len(result.errors) == 3
    assert result.appended == 0
    assert repo.count("holding_event") == 0


def test_import_rejects_oversell(tmp_path):
    repo = _repo(tmp_path)
    path = _csv(
        tmp_path,
        "event_date,instrument_id,event_type,quantity,price\n"
        "2026-01-05,600000.SH,init,1000,10\n"
        "2026-02-05,600000.SH,sell,1200,12\n",
    )
    result = import_holdings(repo, path, apply=True)
    assert result.errors
    assert "超过持仓" in result.errors[0]
    assert repo.count("holding_event") == 0


def test_parse_xlsx(tmp_path):
    repo = _repo(tmp_path)
    path = tmp_path / "holdings.xlsx"
    pd.DataFrame(
        [
            {
                "event_date": "2026-01-05",
                "instrument_id": "600000.SH",
                "event_type": "init",
                "quantity": 1000,
                "price": 10,
            }
        ]
    ).to_excel(path, index=False)
    result = parse_holding_file(path)
    assert not result.errors
    assert len(result.events) == 1


def test_add_event_validates_duplicate_init_and_oversell(tmp_path):
    repo = _repo(tmp_path)
    event = add_holding_event(
        repo,
        instrument_id="sh.600000",
        event_type="init",
        event_date=date(2026, 1, 5),
        quantity=1000,
        price=10,
    )
    assert event.instrument_id == "600000.SH"
    with pytest.raises(HoldingError):
        add_holding_event(
            repo,
            instrument_id="600000.SH",
            event_type="init",
            event_date=date(2026, 1, 6),
            quantity=100,
            price=10,
        )
    with pytest.raises(HoldingError):
        add_holding_event(
            repo,
            instrument_id="600000.SH",
            event_type="sell",
            event_date=date(2026, 2, 6),
            quantity=2000,
            price=12,
        )


def test_report_valuation_exposure_and_alerts(tmp_path):
    repo = _repo(tmp_path)
    add_holding_event(
        repo,
        instrument_id="600000.SH",
        event_type="init",
        event_date=date(2026, 1, 5),
        quantity=1000,
        price=10,
    )
    report = build_holdings_report(repo, as_of=AS_OF)
    assert len(report.positions) == 1
    position = report.positions[0]
    assert position.market_value == pytest.approx(12000.0)
    assert position.unrealized_pnl == pytest.approx(2000.0)
    assert position.weight == pytest.approx(1.0)
    assert position.track_id == "optical_module"
    assert report.track_exposure["optical_module"] == pytest.approx(1.0)
    assert report.board_exposure["沪市主板"] == pytest.approx(1.0)
    assert any("超过单票参考上限" in item.message for item in report.alerts)

    add_holding_event(
        repo,
        instrument_id="300001.SZ",
        event_type="init",
        event_date=date(2026, 1, 6),
        quantity=500,
        price=18,
    )
    report = build_holdings_report(repo, as_of=AS_OF)
    values = {item.instrument_id: item for item in report.positions}
    assert report.market_value == pytest.approx(22000.0)
    assert values["600000.SH"].weight == pytest.approx(12000 / 22000)
    assert values["300001.SZ"].weight == pytest.approx(10000 / 22000)
    assert report.track_exposure["optical_module"] == pytest.approx(12000 / 22000)


def test_model_diff_and_archive(tmp_path):
    repo = _repo(tmp_path)
    add_holding_event(
        repo,
        instrument_id="600000.SH",
        event_type="init",
        event_date=date(2026, 1, 5),
        quantity=1000,
        price=10,
    )
    selection_id = _seed_selection(repo, tmp_path, {"600000.SH": 0.6, "300001.SZ": 0.4})

    report = build_holdings_report(repo, as_of=AS_OF, selection_run_id=selection_id)
    assert report.diff is not None
    assert report.diff.selection_run_id == selection_id
    assert report.diff.overlap_weight == pytest.approx(0.6)
    assert report.diff.tracking_diff == pytest.approx(0.4)
    statuses = {row.instrument_id: row.status for row in report.diff.rows}
    assert statuses["600000.SH"] == "一致"
    assert statuses["300001.SZ"] == "仅模型"

    outcome = run_holdings_review_and_archive(
        repo,
        as_of=AS_OF,
        out_root=tmp_path / "holdings",
        selection_run_id=selection_id,
    )
    assert outcome.status == "completed"
    for name in ("report.md", "review.json", "positions.csv", "exposures.csv", "model_diff.csv"):
        assert (outcome.out_dir / name).is_file()
    record = repo.load_research_run(outcome.run_id)
    assert record is not None
    assert record["run_type"] == "holdings_review"
    assert "持仓" in (outcome.out_dir / "report.md").read_text(encoding="utf-8")
    assert outcome.summary["overlap_weight"] == pytest.approx(0.6)
