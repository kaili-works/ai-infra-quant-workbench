"""风险监控：事件去重、复核、人工评分与归档（M4-4F）。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant_workbench.application.risk_service import (
    ack_risk_event,
    add_risk_note,
    build_risk_report,
    run_risk_and_archive,
    sync_risk_events,
)
from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.data.schemas.instruments import Exchange, Instrument
from quant_workbench.domain.selection.membership import TrackMembership
from quant_workbench.domain.strategy import TrackTier

AS_OF = date(2026, 12, 9)


class _FakeAdapter:
    def fetch_announcements(self, day):
        return pd.DataFrame(
            [
                {
                    "代码": "600000",
                    "名称": "测试甲",
                    "公告标题": "关于收到立案告知书的公告",
                    "公告类型": "风险提示",
                    "公告日期": day.isoformat(),
                    "网址": "https://example.com/notice/1",
                }
            ]
        )

    def fetch_global_news(self):
        return pd.DataFrame(
            [
                {
                    "标题": "美国出口管制升级，涉及半导体供应链",
                    "摘要": "相关规则进一步收紧。",
                    "发布时间": "2026-12-09 10:00:00",
                    "链接": "https://example.com/news/1",
                },
                {
                    "标题": "普通市场综述",
                    "摘要": "与科技无关。",
                    "发布时间": "2026-12-09 09:00:00",
                    "链接": "https://example.com/news/2",
                },
            ]
        )


def _repo(tmp_path) -> SqliteRepository:
    repo = SqliteRepository(tmp_path / "db.sqlite")
    repo.init_schema()
    repo.upsert_instruments(
        [Instrument(instrument_id="600000.SH", name="测试甲", exchange=Exchange.SH)]
    )
    repo.replace_track_memberships(
        [
            TrackMembership(
                instrument_id="600000.SH",
                track_id="optical_module",
                tier=TrackTier.CORE,
                business_exposure=0.9,
                confidence=0.9,
            )
        ]
    )
    return repo


def test_sync_dedupe_and_ack(tmp_path):
    repo = _repo(tmp_path)
    first = sync_risk_events(repo, _FakeAdapter(), as_of=AS_OF)
    assert first["candidates"] == 2
    assert first["inserted"] == 2
    assert repo.count("event_record") == 2

    second = sync_risk_events(repo, _FakeAdapter(), as_of=AS_OF)
    assert second["candidates"] == 2
    assert second["inserted"] == 0
    assert repo.count("event_record") == 2

    report = build_risk_report(repo, as_of=AS_OF, days=7)
    assert len(report.events) == 2
    assert all(not item["reviewed"] for item in report.events)
    assert any("未复核" in item.message for item in report.alerts)

    event_id = report.events[0]["event_id"]
    assert ack_risk_event(repo, event_id)
    assert not ack_risk_event(repo, "missing")
    report = build_risk_report(repo, as_of=AS_OF, days=7)
    assert sum(1 for item in report.events if item["reviewed"]) == 1


def test_risk_note_validation_and_archive(tmp_path):
    repo = _repo(tmp_path)
    sync_risk_events(repo, _FakeAdapter(), as_of=AS_OF)
    with pytest.raises(ValueError):
        add_risk_note(repo, theme="未知主题", score=50, as_of=AS_OF)
    with pytest.raises(ValueError):
        add_risk_note(
            repo, theme="地缘政治", score=50, as_of=AS_OF, scope="track", track_id=""
        )

    add_risk_note(
        repo,
        theme="地缘政治",
        score=72,
        as_of=AS_OF,
        source="政策文件",
        evidence="https://example.com/policy",
    )
    report = build_risk_report(repo, as_of=AS_OF, days=7)
    assert len(report.scorecard) == 1
    assert report.scorecard[0]["theme"] == "地缘政治"

    outcome = run_risk_and_archive(repo, as_of=AS_OF, days=7, out_root=tmp_path / "risk")
    assert outcome.status == "completed"
    for name in ("report.md", "risk.json", "events.csv", "scorecard.csv"):
        assert (outcome.out_dir / name).is_file()
    record = repo.load_research_run(outcome.run_id)
    assert record is not None
    assert record["run_type"] == "risk_monitor"
    assert "风险监控" in (outcome.out_dir / "report.md").read_text(encoding="utf-8")
