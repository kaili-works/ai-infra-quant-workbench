"""M1 前置：数据可行性 spike。

只回答一个问题——需求文档里依赖的历史字段，数据源到底能不能稳定拿到。
每个探针独立失败，不中断整体；结果用于决定 M1 适配器的降级策略。

运行：$env:PYTHONPATH="src"; python scripts/data_feasibility_spike.py
"""

from __future__ import annotations

import sys
import traceback

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def section(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def probe(name: str, fn, *args, **kwargs):
    print(f"\n--- {name} ---")
    try:
        result = fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - spike 需要展示所有失败
        print(f"[FAIL] {type(exc).__name__}: {exc}")
        traceback.print_exc(limit=1)
        return None

    if hasattr(result, "shape"):
        print(f"[OK] shape={result.shape}")
        print(f"columns={list(result.columns)}")
        print(result.head(3).to_string())
    else:
        print(f"[OK] {result}")
    return result


def main() -> int:
    section("0. 环境")
    import akshare as ak

    print(f"akshare {ak.__version__}")

    section("1. 财务公告日（FR-DATA-004 / FR-STOCK-004）")
    latest = probe("stock_yjbb_em 2024Q3 业绩报表", ak.stock_yjbb_em, date="20240930")
    if latest is not None:
        for col in ("最新公告日期", "公告日期"):
            if col in latest.columns:
                non_null = latest[col].notna().sum()
                print(f"[判定] 字段 {col} 非空 {non_null}/{len(latest)}")
                break
        else:
            print("[判定] 未找到公告日期字段")

    probe("stock_report_disclosure 预约披露", ak.stock_report_disclosure, market="沪深京", period="2024年报")

    section("2. 历史行业分类（FR-DATA-010 / FR-UNIV-003）")
    probe(
        "stock_industry_change_cninfo 600000",
        ak.stock_industry_change_cninfo,
        symbol="600000",
        start_date="20100101",
        end_date="20261209",
    )

    section("3. 历史 ST 与名称变更（FR-UNIV-002）")
    probe("stock_info_change_name 000001", ak.stock_info_change_name, symbol="000001")
    probe("stock_zh_a_st_em 风险警示板（当前）", ak.stock_zh_a_st_em)

    section("4. 退市与上市生命周期（FR-UNIV-001/002）")
    probe("stock_info_sh_delist", ak.stock_info_sh_delist)
    probe("stock_info_sz_delist", ak.stock_info_sz_delist)
    probe("stock_individual_info_em 600000", ak.stock_individual_info_em, symbol="600000")

    section("5. Baostock：isST 与生命周期")
    try:
        import baostock as bs

        login = bs.login()
        print(f"login: {login.error_code} {login.error_msg}")

        rs = bs.query_stock_basic(code="sh.600000")
        rows = []
        while rs.error_code == "0" and rs.next():
            rows.append(rs.get_row_data())
        print(f"[stock_basic] fields={rs.fields}")
        print(f"[stock_basic] rows={rows}")

        rs = bs.query_history_k_data_plus(
            "sh.600000",
            "date,code,close,tradestatus,isST",
            start_date="2018-01-01",
            end_date="2018-12-31",
            frequency="d",
            adjustflag="3",
        )
        rows = []
        while rs.error_code == "0" and rs.next():
            rows.append(rs.get_row_data())
        print(f"[k_data] fields={rs.fields}")
        print(f"[k_data] rows={len(rows)} sample={rows[:3]}")
        bs.logout()
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] baostock: {type(exc).__name__}: {exc}")

    section("6. 基金持仓披露（FR-MAP-002，R1）")
    probe("fund_portfolio_hold_em 510300", ak.fund_portfolio_hold_em, symbol="510300", date="2025")

    section("7. 赛道基准：行业指数历史（FR-PERF-002）")
    probe(
        "stock_board_industry_hist_em 半导体",
        ak.stock_board_industry_hist_em,
        symbol="半导体",
        start_date="20200101",
        end_date="20261209",
        period="日k",
        adjust="",
    )

    return 0


if __name__ == "__main__":
    sys.exit(main())
