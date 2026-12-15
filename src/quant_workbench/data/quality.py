"""数据质量检查（FR-DATA-006）。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

import pandas as pd

from .schemas.actions import AdjustFactor, CorporateAction
from .schemas.disclosure import DisclosureRecord
from .schemas.fundamentals import METRIC_UNITS, FundamentalRecord
from .schemas.instruments import Instrument, SecurityStatus


@dataclass(frozen=True)
class QualityIssue:
    dataset: str
    code: str
    severity: str
    message: str
    count: int = 1


def check_instruments(instruments: Sequence[Instrument]) -> list[QualityIssue]:
    issues: list[QualityIssue] = []

    duplicates = [code for code, n in Counter(i.instrument_id for i in instruments).items() if n > 1]
    if duplicates:
        issues.append(
            QualityIssue("instrument", "duplicate_id", "error", "证券代码重复", len(duplicates))
        )

    missing_list_date = [i.instrument_id for i in instruments if i.list_date is None]
    if missing_list_date:
        issues.append(
            QualityIssue(
                "instrument", "missing_list_date", "warning", "缺少上市日期", len(missing_list_date)
            )
        )

    delisted_without_date = [
        i.instrument_id
        for i in instruments
        if i.status is SecurityStatus.DELISTED and i.delist_date is None
    ]
    if delisted_without_date:
        issues.append(
            QualityIssue(
                "instrument",
                "delisted_without_date",
                "error",
                "退市证券缺少退市日期",
                len(delisted_without_date),
            )
        )

    return issues


def check_disclosure(
    records: Sequence[DisclosureRecord], instrument_ids: set[str] | None = None
) -> list[QualityIssue]:
    issues: list[QualityIssue] = []

    duplicates = [
        key for key, n in Counter((r.instrument_id, r.report_period) for r in records).items() if n > 1
    ]
    if duplicates:
        issues.append(
            QualityIssue(
                "disclosure_date", "duplicate_key", "error", "同一标的同一报告期重复", len(duplicates)
            )
        )

    missing_actual = [r.instrument_id for r in records if r.actual_disclosure is None]
    if missing_actual:
        issues.append(
            QualityIssue(
                "disclosure_date",
                "missing_actual_disclosure",
                "warning",
                "缺少实际披露日，不可用于时点计算",
                len(missing_actual),
            )
        )

    if instrument_ids is not None and records:
        unknown = {r.instrument_id for r in records} - instrument_ids
        if unknown:
            issues.append(
                QualityIssue(
                    "disclosure_date", "unknown_instrument", "warning", "披露记录含未知证券", len(unknown)
                )
            )
        covered = {r.instrument_id for r in records if r.actual_disclosure is not None}
        ratio = len(covered & instrument_ids) / max(len(instrument_ids), 1)
        if ratio < 0.8:
            issues.append(
                QualityIssue(
                    "disclosure_date",
                    "low_coverage",
                    "warning",
                    f"公告日覆盖率偏低：{ratio:.1%}",
                    1,
                )
            )

    return issues


def check_price_frame(
    frame: pd.DataFrame,
    stale_after_days: int | None = None,
    as_of: str | date | None = None,
) -> list[QualityIssue]:
    """行情表检查；输入应为 price_daily 的标准化字段。

    ``as_of`` 用于历史回补场景：陈旧度应相对请求区间终点判断，而不是今天。
    """
    issues: list[QualityIssue] = []
    if frame.empty:
        return [QualityIssue("price_daily", "empty", "warning", "行情表为空", 1)]

    duplicates = int(frame.duplicated(subset=["instrument_id", "trade_date"]).sum())
    if duplicates:
        issues.append(
            QualityIssue("price_daily", "duplicate_key", "error", "同一标的同一交易日重复", duplicates)
        )

    invalid_range = int((frame["high"] < frame["low"]).sum())
    if invalid_range:
        issues.append(
            QualityIssue("price_daily", "invalid_range", "error", "最高价低于最低价", invalid_range)
        )

    nonpositive_close = int((frame["close"] <= 0).sum())
    if nonpositive_close:
        issues.append(
            QualityIssue("price_daily", "nonpositive_close", "error", "收盘价非正", nonpositive_close)
        )

    negative = int(((frame["volume"] < 0) | (frame["amount"] < 0)).sum())
    if negative:
        issues.append(
            QualityIssue("price_daily", "negative_volume", "error", "成交量或成交额为负", negative)
        )

    unknown_status = int((~frame["trade_status"].isin(["0", "1"])).sum())
    if unknown_status:
        issues.append(
            QualityIssue(
                "price_daily", "unknown_trade_status", "warning", "未知交易状态", unknown_status
            )
        )

    if stale_after_days is not None:
        latest = pd.to_datetime(frame["trade_date"]).max()
        if pd.notna(latest):
            reference = (
                pd.Timestamp(as_of).normalize()
                if as_of is not None
                else pd.Timestamp.now().normalize()
            )
            lag = (reference - latest.normalize()).days
            if lag > stale_after_days:
                issues.append(
                    QualityIssue(
                        "price_daily", "stale", "warning", f"行情已 {lag} 天未更新", 1
                    )
                )

    return issues


def check_fundamentals(
    records: Sequence[FundamentalRecord],
    instrument_ids: set[str] | None = None,
    announced_ids: set[str] | None = None,
) -> list[QualityIssue]:
    """财务长表检查；重点是“有数值但没有公告日”的时点风险。"""
    issues: list[QualityIssue] = []
    if not records:
        return [QualityIssue("fundamental_record", "empty", "warning", "财务表为空", 1)]

    duplicates = [
        key
        for key, n in Counter((r.instrument_id, r.report_period, r.metric) for r in records).items()
        if n > 1
    ]
    if duplicates:
        issues.append(
            QualityIssue(
                "fundamental_record", "duplicate_key", "error", "同一标的同一指标重复", len(duplicates)
            )
        )

    covered = {r.instrument_id for r in records}
    if instrument_ids is not None:
        ratio = len(covered & instrument_ids) / max(len(instrument_ids), 1)
        if ratio < 0.8:
            issues.append(
                QualityIssue(
                    "fundamental_record",
                    "low_coverage",
                    "warning",
                    f"财务覆盖率偏低：{ratio:.1%}",
                    1,
                )
            )

    if announced_ids is not None:
        missing_announcement = covered - announced_ids
        if missing_announcement:
            issues.append(
                QualityIssue(
                    "fundamental_record",
                    "missing_announcement",
                    "warning",
                    "有财务数值但缺少公告日，无法用于时点计算",
                    len(missing_announcement),
                )
            )

    weak_metrics = 0
    for metric in METRIC_UNITS:
        metric_ids = {r.instrument_id for r in records if r.metric == metric}
        if len(metric_ids) / max(len(covered), 1) < 0.8:
            weak_metrics += 1
    if weak_metrics:
        issues.append(
            QualityIssue(
                "fundamental_record",
                "incomplete_metric",
                "warning",
                "部分指标覆盖不足 80%",
                weak_metrics,
            )
        )

    return issues


def check_corporate_actions(
    actions: Sequence[CorporateAction], instrument_ids: set[str] | None = None
) -> list[QualityIssue]:
    issues: list[QualityIssue] = []
    if not actions:
        return [QualityIssue("corporate_action", "empty", "warning", "公司行动表为空", 1)]

    duplicates = [
        key for key, n in Counter((a.instrument_id, a.ex_date) for a in actions).items() if n > 1
    ]
    if duplicates:
        issues.append(
            QualityIssue("corporate_action", "duplicate_key", "error", "同一标的同一除权日重复", len(duplicates))
        )

    bad_order = sum(1 for a in actions if a.record_date and a.ex_date < a.record_date)
    if bad_order:
        issues.append(
            QualityIssue("corporate_action", "bad_date_order", "error", "除权日早于股权登记日", bad_order)
        )

    if instrument_ids is not None:
        unknown = {a.instrument_id for a in actions} - instrument_ids
        if unknown:
            issues.append(
                QualityIssue("corporate_action", "unknown_instrument", "warning", "含未知证券", len(unknown))
            )

    return issues


def check_adjust_factors(factors: Sequence[AdjustFactor]) -> list[QualityIssue]:
    issues: list[QualityIssue] = []
    if not factors:
        return [QualityIssue("adjust_factor", "empty", "warning", "复权因子表为空", 1)]

    duplicates = [
        key for key, n in Counter((f.instrument_id, f.action_date) for f in factors).items() if n > 1
    ]
    if duplicates:
        issues.append(
            QualityIssue("adjust_factor", "duplicate_key", "error", "同一标的同一除权日重复", len(duplicates))
        )

    nonpositive = sum(
        1
        for f in factors
        if any(value is not None and value <= 0 for value in (f.fore_factor, f.back_factor, f.adjust_factor))
    )
    if nonpositive:
        issues.append(
            QualityIssue("adjust_factor", "nonpositive_factor", "error", "复权因子非正", nonpositive)
        )

    return issues


def summarize(issues: Sequence[QualityIssue]) -> dict[str, int]:
    return {
        "error": sum(i.count for i in issues if i.severity == "error"),
        "warning": sum(i.count for i in issues if i.severity == "warning"),
    }
