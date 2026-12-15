"""赛道归属的历史重建（FR-UNIV-013）。

原来的归属是“当前名单回溯历史”，等于让 2024 年才进入赛道的公司在 2021 年
就被买入。这里改成时点归属：只用在当时已经披露的主营构成判断赛道，
并把每条归属的生效区间写进 `track_membership_history`。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any

from ..data.repositories.sqlite_repo import SqliteRepository
from ..domain.selection.candidates import MatchRules, Segment, suggest_membership
from ..domain.selection.membership import TrackMembership

PIT_SOURCE = "auto_zygc_pit"
MANUAL_SOURCE = "manual_review"
FALLBACK_DAYS = 120


def build_membership_history(
    segments: Mapping[str, Sequence[Segment]],
    available: Mapping[tuple[str, str], date],
    rules: MatchRules,
    *,
    start: date,
    fallback_days: int = FALLBACK_DAYS,
    manual: Sequence[TrackMembership] = (),
) -> list[TrackMembership]:
    """按报告期生成时点归属，返回带生效区间的归属行。

    每个报告期只用“报告期不晚于该期”的主营构成，披露日取公告表，
    缺失时按报告期 + `fallback_days` 估算；相邻两次判断之间形成区间。
    """
    rows: list[TrackMembership] = []
    for instrument_id, items in segments.items():
        periods = sorted({date.fromisoformat(item.report_date[:10]) for item in items})
        if not periods:
            continue
        timeline: list[tuple[date, TrackMembership | None]] = []
        for period in periods:
            history = [
                item for item in items if date.fromisoformat(item.report_date[:10]) <= period
            ]
            suggestion = suggest_membership(instrument_id, history, "", rules)
            ready = available.get((instrument_id, period.isoformat())) or (
                period + timedelta(days=fallback_days)
            )
            membership = (
                None
                if suggestion is None
                else TrackMembership(
                    instrument_id=instrument_id,
                    track_id=suggestion.track_id,
                    tier=suggestion.tier,
                    business_exposure=suggestion.business_exposure,
                    confidence=suggestion.confidence,
                    source=PIT_SOURCE,
                    valid_from=ready,
                    evidence=suggestion.evidence,
                    evidence_date=suggestion.evidence_date,
                )
            )
            timeline.append((ready, membership))
        timeline.sort(key=lambda item: item[0])
        for index, (ready, membership) in enumerate(timeline):
            if membership is None:
                continue
            end = (
                timeline[index + 1][0] - timedelta(days=1)
                if index + 1 < len(timeline)
                else None
            )
            if end is not None and end < start:
                continue
            rows.append(
                membership.model_copy(
                    update={
                        "valid_from": max(ready, start),
                        "valid_to": end,
                    }
                )
            )
    for item in manual:
        rows.append(
            item.model_copy(
                update={"valid_from": date(2000, 1, 1), "valid_to": None}
            )
        )
    return rows


def sync_business_segments(
    repository: SqliteRepository,
    adapter: Any,
    instrument_ids: Sequence[str],
    *,
    progress: Any = None,
) -> dict[str, Any]:
    """抓取并落库主营构成（按报告期），供时点归属复用。"""
    failures: list[str] = []
    total = 0
    for index, instrument_id in enumerate(instrument_ids, start=1):
        try:
            segments = adapter.fetch_business_composition(instrument_id)
        except Exception as exc:  # noqa: BLE001 - 单只失败不阻断整体
            failures.append(f"{instrument_id}: {exc}")
            continue
        total += repository.replace_business_segments(instrument_id, segments)
        if progress is not None:
            progress(index, len(instrument_ids), instrument_id, len(segments))
    return {
        "instruments": len(instrument_ids),
        "rows": total,
        "failures": failures,
    }


def rebuild_membership_history(
    repository: SqliteRepository,
    rules: MatchRules,
    *,
    start: date,
) -> dict[str, Any]:
    """用已落库的主营构成重建时点归属，并保留人工复核的常驻归属。"""
    frame = repository.load_business_segments()
    if frame.empty:
        raise ValueError("没有主营构成数据，请先同步 business_segment")
    segments: dict[str, list[Segment]] = {}
    for row in frame.to_dict("records"):
        segments.setdefault(str(row["instrument_id"]), []).append(
            Segment(
                report_date=str(row["report_date"])[:10],
                category=str(row["category"]),
                name=str(row["segment_name"]),
                revenue_ratio=float(row["revenue_ratio"]),
            )
        )
    disclosure = repository.load_disclosure()
    available: dict[tuple[str, str], date] = {}
    for row in disclosure.to_dict("records"):
        stamp = row.get("available_datetime")
        if not stamp:
            continue
        parsed = datetime.fromisoformat(str(stamp)).date()
        available[(str(row["instrument_id"]), str(row["report_period"])[:10])] = parsed
    manual = [
        item
        for item in repository.load_current_memberships()
        if item.source == MANUAL_SOURCE
    ]
    rows = build_membership_history(
        segments, available, rules, start=start, manual=manual
    )
    written = repository.replace_membership_history(rows)
    tracks = sorted({item.track_id for item in rows})
    return {
        "instruments": len(segments),
        "rows": written,
        "tracks": tracks,
        "first_valid_from": min(
            (item.valid_from for item in rows if item.valid_from), default=None
        ),
    }
