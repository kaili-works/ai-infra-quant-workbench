"""基金净值同步（M5-5B 第一步）。

场内 ETF/LOF 用 `fund_exchange_nav_hist_em`，场外基金用 `fund_open_fund_info_em`。
净值只入库，不在同步阶段计算折溢价或跟踪误差；QDII 净值通常比境内交易日滞后。
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from ..data.adapters.base import AdapterError
from ..data.repositories.sqlite_repo import SqliteRepository
from ..data.schemas.funds import FundInfo, FundNav, normalize_fund_accum, normalize_fund_nav

_EXCHANGE_PATTERN = re.compile(r"^(15|16|50|51|52|56|58)\d{4}$")
_EXCHANGE_KEYWORDS = ("ETF", "LOF")


def is_exchange_fund(fund_code: str, name: str = "", fund_type: str = "") -> bool:
    """场内基金判断：优先看名称/类型，缺失时按代码前缀兜底。

    联接基金名称里也带“ETF”，但它是场外申购的联接份额，必须排除。
    """
    if "联接" in str(name):
        return False
    label = f"{name} {fund_type}".upper()
    if any(keyword in label for keyword in _EXCHANGE_KEYWORDS):
        return True
    return bool(_EXCHANGE_PATTERN.match(str(fund_code)))


def sync_fund_nav(
    repository: SqliteRepository,
    adapter: Any,
    *,
    fund_codes: list[str] | None = None,
    start: date | None = None,
    end: date | None = None,
    progress: Any = None,
) -> dict[str, Any]:
    start = start or date(2021, 1, 1)
    end = end or date.today()
    if end < start:
        raise ValueError("结束日期早于开始日期")

    funds = _target_funds(repository, fund_codes)
    failures: list[str] = []
    total_rows = 0
    latest: date | None = None
    for index, fund in enumerate(funds, start=1):
        exchange = is_exchange_fund(fund.fund_code, fund.name, fund.fund_type)
        try:
            if exchange:
                frame = adapter.fetch_fund_nav_exchange(
                    fund.fund_code, start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
                )
                source = "akshare.fund_exchange_nav_hist_em"
            else:
                frame = adapter.fetch_fund_nav_open(fund.fund_code)
                source = "akshare.fund_open_fund_info_em"
        except AdapterError as exc:
            failures.append(f"{fund.fund_code}: {exc}")
            continue
        records = normalize_fund_nav(frame, fund.fund_code, source=source)
        if not exchange:
            records = _merge_accum_nav(adapter, fund.fund_code, records, failures)
        records = [item for item in records if start <= item.nav_date <= end]
        if records:
            total_rows += repository.upsert_fund_nav(records)
            last = records[-1].nav_date
            latest = last if latest is None or last > latest else latest
        if progress is not None:
            progress(index, len(funds), fund.fund_code, len(records))

    return {
        "funds": len(funds),
        "rows": total_rows,
        "failures": failures,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "latest_nav_date": None if latest is None else latest.isoformat(),
    }


def _merge_accum_nav(
    adapter: Any, fund_code: str, records: list[FundNav], failures: list[str]
) -> list[FundNav]:
    """场外累计净值是独立接口，补进记录后回测才能做分红调整。"""
    try:
        frame = adapter.fetch_fund_nav_accum(fund_code)
    except AdapterError as exc:
        failures.append(f"{fund_code}: 累计净值 {exc}")
        return records
    accum = normalize_fund_accum(frame)
    if not accum:
        return records
    return [
        item.model_copy(update={"accum_nav": accum.get(item.nav_date, item.accum_nav)})
        for item in records
    ]


def _target_funds(
    repository: SqliteRepository, fund_codes: list[str] | None
) -> list[FundInfo]:
    known = repository.load_funds()
    meta = {
        str(row["fund_code"]): FundInfo(
            fund_code=str(row["fund_code"]),
            name=str(row["name"]),
            fund_type=str(row.get("fund_type") or ""),
            source=str(row.get("source") or "fund"),
        )
        for row in known.to_dict("records")
    }
    if not fund_codes:
        return list(meta.values())
    funds: list[FundInfo] = []
    for code in fund_codes:
        code = str(code).strip()
        if not code:
            continue
        # 命令行或外部输入可能丢失前导零（008888 → 8888），补齐到 6 位。
        if code.isdigit() and len(code) < 6:
            code = code.zfill(6)
        funds.append(meta.get(code) or FundInfo(fund_code=code, name=code, fund_type=""))
    return funds


__all__ = ["is_exchange_fund", "sync_fund_nav"]
