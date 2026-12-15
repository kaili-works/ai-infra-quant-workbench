"""导出服务：只读已保存产物（M3）。"""

from __future__ import annotations

import json

from openpyxl import load_workbook

from quant_workbench.application.export_service import export_run_excel, read_report


def test_export_contains_saved_sheets_and_metrics(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "candidates.csv").write_text(
        "instrument_id,name,weight\n600000.SH,浦发银行,0.1\n", encoding="utf-8-sig"
    )
    (run_dir / "trades.csv").write_text(
        "date,instrument_id,side,quantity\n2026-12-01,600000.SH,buy,100\n",
        encoding="utf-8-sig",
    )
    (run_dir / "metrics.json").write_text(
        json.dumps({"total_return": 0.1, "benchmark_label": "指数 sh.000300"}),
        encoding="utf-8",
    )
    (run_dir / "report.md").write_text("# 回测报告\n", encoding="utf-8")

    out = export_run_excel(
        run_dir,
        tmp_path / "out.xlsx",
        record={"run_id": "bt_test", "run_type": "backtest", "status": "completed"},
    )

    book = load_workbook(out)
    assert {"概览", "候选池", "交易"} <= set(book.sheetnames)
    overview_values = [
        row[1] for row in book["概览"].iter_rows(min_row=2, values_only=True)
    ]
    assert "bt_test" in overview_values
    assert 0.1 in overview_values
    assert "指数 sh.000300" in overview_values
    assert book["候选池"]["B2"].value == "浦发银行"
    assert read_report(run_dir) == "# 回测报告\n"
