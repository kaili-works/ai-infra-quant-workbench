"""慢变量风险评分卡与快变量事件（M4-4F）。

慢变量只能人工评分并保留证据；快变量（公告、快讯）只做提醒与复核，
不直接改写评分、不生成交易指令，也不把定时扫描称为实时监控。
"""

from __future__ import annotations

import csv
import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from .. import __version__
from ..data.adapters.base import AdapterError
from ..data.repositories.sqlite_repo import SqliteRepository
from ..data.schemas.instruments import infer_exchange, six_digit_code, to_instrument_id
from ..data.schemas.risk import EVENT_LEVELS, RISK_THEMES, EventRecord, RiskNote
from ..domain.selection.membership import primary_memberships
from .run_service import RunOutcome, latest_snapshot_id

NEWS_KEYWORDS: tuple[str, ...] = (
    "半导体",
    "芯片",
    "光模块",
    "算力",
    "IDC",
    "液冷",
    "电源",
    "英伟达",
    "台积电",
    "出口管制",
    "制裁",
    "关税",
    "断供",
    "地缘",
    "供应链",
    "国产替代",
    "存储",
    "服务器",
)
NEGATIVE_KEYWORDS: tuple[str, ...] = (
    "立案",
    "处罚",
    "诉讼",
    "终止",
    "减持",
    "下修",
    "亏损",
    "预警",
    "停产",
    "调查",
    "制裁",
    "出口管制",
    "断供",
    "关税",
    "风险提示",
)
CAVEATS = [
    "快变量事件只触发风险复评，不直接改写评分、目标权重或生成交易指令。",
    "公告与快讯为日批数据，不是实时监控；未运行期间存在覆盖缺口。",
    "慢变量评分由人工录入，必须保留来源与证据；缺失不得默认低风险。",
    "事件标题与摘要来自公开源，可能与原文不一致，复核时应打开原始链接。",
    "风险报告只做辅助整理，不构成投资建议。",
]


@dataclass
class RiskAlert:
    level: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"level": self.level, "message": self.message}


@dataclass
class RiskReport:
    as_of: date
    days: int
    events: list[dict[str, Any]] = field(default_factory=list)
    scorecard: list[dict[str, Any]] = field(default_factory=list)
    alerts: list[RiskAlert] = field(default_factory=list)
    caveats: list[str] = field(default_factory=lambda: list(CAVEATS))

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "days": self.days,
            "summary": {
                "events": len(self.events),
                "unreviewed": sum(1 for item in self.events if not item["reviewed"]),
                "risk_events": sum(
                    1 for item in self.events if item.get("level") in {"risk", "warn"}
                ),
                "scorecard": len(self.scorecard),
                "themes": len({item["theme"] for item in self.scorecard}),
            },
            "events": self.events,
            "scorecard": self.scorecard,
            "alerts": [item.to_dict() for item in self.alerts],
            "caveats": self.caveats,
        }


def sync_risk_events(
    repository: SqliteRepository,
    adapter: Any,
    *,
    as_of: date | None = None,
    include_news: bool = True,
    max_announcements: int = 400,
    max_news: int = 120,
) -> dict[str, Any]:
    as_of = as_of or date.today()
    memberships = primary_memberships(repository.load_track_memberships(as_of))
    member_ids = set(memberships)
    events: list[EventRecord] = []
    failures: list[str] = []
    try:
        announcements = adapter.fetch_announcements(as_of)
        events.extend(_normalize_announcements(announcements, member_ids, max_announcements))
    except AdapterError as exc:
        failures.append(f"公告：{exc}")
    if include_news:
        try:
            news = adapter.fetch_global_news()
            events.extend(_normalize_news(news, max_news))
        except AdapterError as exc:
            failures.append(f"快讯：{exc}")
    inserted = repository.insert_events(events)
    return {
        "as_of": as_of,
        "candidates": len(events),
        "inserted": inserted,
        "failures": failures,
    }


def add_risk_note(
    repository: SqliteRepository,
    *,
    theme: str,
    score: float,
    as_of: date,
    scope: str = "portfolio",
    track_id: str = "",
    direction: int = 0,
    source: str = "manual",
    evidence: str = "",
    note: str = "",
) -> RiskNote:
    if theme not in RISK_THEMES:
        raise ValueError(f"未知风险主题：{theme}")
    if scope not in {"portfolio", "track"}:
        raise ValueError(f"未知评分范围：{scope}")
    if scope == "track" and not track_id:
        raise ValueError("赛道评分必须提供 track_id")
    model = RiskNote(
        note_id=f"risk_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}",
        scope=scope,  # type: ignore[arg-type]
        track_id=track_id,
        theme=theme,
        score=float(score),
        direction=int(direction),
        as_of=as_of,
        source=source or "manual",
        evidence=evidence,
        note=note,
    )
    repository.append_risk_notes([model])
    return model


def ack_risk_event(repository: SqliteRepository, event_id: str) -> bool:
    return repository.ack_risk_event(event_id) > 0


def build_risk_report(
    repository: SqliteRepository,
    *,
    as_of: date | None = None,
    days: int = 7,
) -> RiskReport:
    as_of = as_of or date.today()
    start = as_of - timedelta(days=days)
    event_frame = repository.load_risk_events(
        start=start, end=as_of, limit=1000
    )
    notes = repository.load_risk_notes(as_of)
    report = RiskReport(as_of=as_of, days=days)
    if not event_frame.empty:
        report.events = [
            {
                "event_id": str(row["event_id"]),
                "event_date": str(row["event_date"])[:10],
                "event_type": str(row["event_type"]),
                "title": str(row["title"]),
                "summary": str(row["summary"] or ""),
                "url": str(row["url"] or ""),
                "source": str(row["source"] or ""),
                "related_instruments": str(row["related_instruments"] or ""),
                "level": str(row["level"]),
                "reviewed": bool(row["reviewed"]),
            }
            for row in event_frame.to_dict("records")
        ]
    if not notes.empty:
        latest = notes.drop_duplicates(
            ["scope", "track_id", "theme"], keep="first"
        )
        report.scorecard = latest[
            [
                "note_id",
                "scope",
                "track_id",
                "theme",
                "score",
                "direction",
                "as_of",
                "source",
                "evidence",
                "note",
            ]
        ].to_dict("records")
        for item in report.scorecard:
            item["as_of"] = str(item["as_of"])[:10]
    report.alerts = _alerts(report)
    return report


def run_risk_and_archive(
    repository: SqliteRepository,
    *,
    as_of: date | None = None,
    days: int = 7,
    out_root: str | Path = "output/risk",
    snapshot_dir: str | Path = "data/snapshots",
) -> RunOutcome:
    as_of = as_of or date.today()
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(f"{as_of}{days}".encode()).hexdigest()[:8]
    run_id = f"risk_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(f"风险监控 {run_id}\n数据时点 {as_of}\n窗口 {days} 天\n", encoding="utf-8")
    try:
        report = build_risk_report(repository, as_of=as_of, days=days)
        from .quality_report import render_risk_report

        payload = report.to_dict()
        (out_dir / "risk.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        _write_events(out_dir / "events.csv", report.events)
        _write_scorecard(out_dir / "scorecard.csv", report.scorecard)
        (out_dir / "report.md").write_text(
            render_risk_report(run_id, report), encoding="utf-8"
        )
        summary = payload["summary"]
        summary["data_date"] = as_of.isoformat()
        repository.save_research_run(
            run_id=run_id,
            run_type="risk_monitor",
            status="completed",
            strategy_id="risk_monitor",
            strategy_version="",
            start_date=(as_of - timedelta(days=days)).isoformat(),
            end_date=as_of.isoformat(),
            config_json="{}",
            summary_json=json.dumps(summary, ensure_ascii=False),
            output_dir=str(out_dir),
            data_snapshot_id=latest_snapshot_id(snapshot_dir),
            code_version=__version__,
            log_path=str(log_path),
            started_at=datetime.now(UTC).isoformat(timespec="seconds"),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(
                f"[OK] 事件 {summary['events']}，未复核 {summary['unreviewed']}\n"
            )
        return RunOutcome(
            run_id=run_id,
            run_type="risk_monitor",
            status="completed",
            out_dir=out_dir,
            summary=summary,
        )
    except Exception as exc:  # noqa: BLE001 - 失败必须落库
        message = str(exc) or exc.__class__.__name__
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[FAIL] {message}\n")
        repository.save_research_run(
            run_id=run_id,
            run_type="risk_monitor",
            status="failed",
            strategy_id="risk_monitor",
            strategy_version="",
            start_date=(as_of - timedelta(days=days)).isoformat(),
            end_date=as_of.isoformat(),
            config_json="{}",
            summary_json="{}",
            output_dir=str(out_dir),
            data_snapshot_id=latest_snapshot_id(snapshot_dir),
            code_version=__version__,
            log_path=str(log_path),
            error_message=message,
            started_at=datetime.now(UTC).isoformat(timespec="seconds"),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        return RunOutcome(
            run_id=run_id,
            run_type="risk_monitor",
            status="failed",
            out_dir=out_dir,
            error=message,
        )


def _normalize_announcements(
    frame: pd.DataFrame, member_ids: set[str], limit: int
) -> list[EventRecord]:
    records: list[EventRecord] = []
    for row in frame.to_dict("records"):
        raw_code = str(row.get("代码") or "").strip()
        try:
            digits = six_digit_code(raw_code)
            instrument_id = to_instrument_id(digits, infer_exchange(digits))
        except ValueError:
            continue
        if member_ids and instrument_id not in member_ids:
            continue
        title = str(row.get("公告标题") or "").strip()
        if not title:
            continue
        event_date = _parse_date(row.get("公告日期"))
        if event_date is None:
            continue
        url = str(row.get("网址") or "").strip()
        records.append(
            EventRecord(
                event_id=_event_id("announcement", event_date, instrument_id, title, url),
                event_date=event_date,
                event_type="announcement",
                title=title,
                summary=str(row.get("公告类型") or "").strip(),
                url=url,
                source="eastmoney_announcement",
                related_instruments=instrument_id,
                level=_level(title),
                fetched_at=datetime.now(UTC),
            )
        )
        if len(records) >= limit:
            break
    return records


def _normalize_news(frame: pd.DataFrame, limit: int) -> list[EventRecord]:
    records: list[EventRecord] = []
    for row in frame.to_dict("records"):
        title = str(row.get("标题") or "").strip()
        summary = str(row.get("摘要") or "").strip()
        text = title + " " + summary
        if not title or not any(keyword in text for keyword in NEWS_KEYWORDS):
            continue
        event_date = _parse_date(str(row.get("发布时间") or "")[:10])
        if event_date is None:
            continue
        url = str(row.get("链接") or "").strip()
        records.append(
            EventRecord(
                event_id=_event_id("news", event_date, "", title, url),
                event_date=event_date,
                event_type="news",
                title=title,
                summary=summary[:300],
                url=url,
                source="eastmoney_news",
                related_instruments="",
                level=_level(text),
                fetched_at=datetime.now(UTC),
            )
        )
        if len(records) >= limit:
            break
    return records


def _event_id(kind: str, day: date, instrument_id: str, title: str, url: str) -> str:
    digest = hashlib.sha1(
        f"{kind}|{day}|{instrument_id}|{title}|{url}".encode()
    ).hexdigest()[:20]
    return f"evt_{digest}"


def _level(text: str) -> str:
    return "warn" if any(keyword in text for keyword in NEGATIVE_KEYWORDS) else "info"


def _parse_date(value: Any) -> date | None:
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.date()


def _alerts(report: RiskReport) -> list[RiskAlert]:
    alerts: list[RiskAlert] = []
    unreviewed = [item for item in report.events if not item["reviewed"]]
    if unreviewed:
        alerts.append(RiskAlert("warn", f"{len(unreviewed)} 条事件尚未复核。"))
    risk_events = [
        item
        for item in unreviewed
        if item.get("level") in {"risk", "warn"}
    ]
    if risk_events:
        alerts.append(
            RiskAlert(
                "risk",
                f"{len(risk_events)} 条未复核事件包含风险关键词，请优先查看原始链接。",
            )
        )
    themes = {item["theme"] for item in report.scorecard}
    missing = [theme for theme in RISK_THEMES if theme not in themes]
    if missing:
        alerts.append(
            RiskAlert("info", "以下主题尚无人工评分：" + "、".join(missing))
        )
    if not report.events:
        alerts.append(RiskAlert("info", "窗口内没有同步到公告或快讯。"))
    return alerts


def _write_events(path: Path, events: list[dict[str, Any]]) -> None:
    header = [
        "event_id",
        "event_date",
        "event_type",
        "level",
        "reviewed",
        "title",
        "related_instruments",
        "source",
        "url",
    ]
    rows = [
        [
            item["event_id"],
            item["event_date"],
            item["event_type"],
            item["level"],
            str(int(item["reviewed"])),
            item["title"],
            item["related_instruments"],
            item["source"],
            item["url"],
        ]
        for item in events
    ]
    _write_csv(path, header, rows)


def _write_scorecard(path: Path, items: list[dict[str, Any]]) -> None:
    header = [
        "theme",
        "scope",
        "track_id",
        "score",
        "direction",
        "as_of",
        "source",
        "evidence",
        "note",
    ]
    rows = [
        [
            str(item["theme"]),
            str(item["scope"]),
            str(item["track_id"]),
            f"{float(item['score']):.2f}",
            str(item["direction"]),
            str(item["as_of"]),
            str(item["source"]),
            str(item["evidence"]),
            str(item["note"]),
        ]
        for item in items
    ]
    _write_csv(path, header, rows)


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


__all__ = [
    "CAVEATS",
    "EVENT_LEVELS",
    "NEWS_KEYWORDS",
    "RISK_THEMES",
    "RiskReport",
    "ack_risk_event",
    "add_risk_note",
    "build_risk_report",
    "run_risk_and_archive",
    "sync_risk_events",
]
