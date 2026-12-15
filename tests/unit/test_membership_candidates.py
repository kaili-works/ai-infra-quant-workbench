"""赛道归属候选生成。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from quant_workbench.data.repositories.sqlite_repo import SqliteRepository
from quant_workbench.domain.selection.candidates import (
    MatchRules,
    Segment,
    TrackRule,
    suggest_membership,
)
from quant_workbench.domain.selection.membership import TrackMembership
from quant_workbench.domain.strategy import TrackTier

RULES = MatchRules(
    tracks=(
        TrackRule(
            track_id="optical_module",
            keywords=("光模块", "光通信", "光器件"),
            strong=("光模块", "光收发"),
        ),
        TrackRule(track_id="idc_compute", keywords=("数据中心", "IDC")),
    )
)


def _segments() -> list[Segment]:
    return [
        Segment(
            report_date="2024-12-31",
            category="按产品分类",
            name="光通信收发模块",
            revenue_ratio=0.80,
        ),
        Segment(report_date="2024-12-31", category="按产品分类", name="其他", revenue_ratio=0.20),
        Segment(report_date="2023-12-31", category="按产品分类", name="光模块", revenue_ratio=0.95),
        Segment(report_date="2024-12-31", category="按地区分类", name="境外", revenue_ratio=0.60),
        Segment(
            report_date="2024-12-31",
            category="按产品分类",
            name="分部间抵销",
            revenue_ratio=-0.05,
        ),
    ]


def test_suggest_uses_latest_product_segments_and_strong_keyword():
    suggestion = suggest_membership("300308.SZ", _segments(), "", RULES)

    assert suggestion is not None
    assert suggestion.track_id == "optical_module"
    assert suggestion.tier is TrackTier.CORE
    assert suggestion.business_exposure == 0.80
    # 命中“光通信”属宽口径关键词，置信度按 0.7 处理
    assert suggestion.confidence == 0.7
    assert suggestion.evidence_date == date(2024, 12, 31)
    assert "光通信收发模块" in suggestion.evidence


def test_suggest_returns_none_below_indirect_threshold():
    segments = [
        Segment(
            report_date="2024-12-31",
            category="按产品分类",
            name="其他业务",
            revenue_ratio=0.99,
        ),
        Segment(
            report_date="2024-12-31",
            category="按产品分类",
            name="光器件",
            revenue_ratio=0.005,
        ),
    ]

    assert suggest_membership("000001.SZ", segments, "", RULES) is None


def test_suggest_tie_prefers_first_rule():
    rules = MatchRules(
        tracks=(
            TrackRule(track_id="first", keywords=("通信",)),
            TrackRule(track_id="second", keywords=("光",)),
        )
    )
    segments = [
        Segment(
            report_date="2024-12-31",
            category="按产品分类",
            name="光通信产品",
            revenue_ratio=0.5,
        )
    ]

    suggestion = suggest_membership("000002.SZ", segments, "", rules)

    assert suggestion is not None
    assert suggestion.track_id == "first"


def test_semiconductor_rule_covers_chip_chain_and_excludes_power():
    from quant_workbench.infrastructure.config import load_payload

    rules_path = Path(__file__).resolve().parents[2] / "configs" / "track_keywords.yaml"
    rules = MatchRules.model_validate(load_payload(rules_path))
    included = [
        "半导体设备",
        "半导体硅抛光片",
        "高端处理器",
        "互连类芯片",
        "存储芯片",
        "集成电路晶圆代工",
        "芯片封测",
        "EDA软件销售",
        "半导体IP授权",
    ]
    for name in included:
        suggestion = suggest_membership(
            "688001.SH",
            [
                Segment(
                    report_date="2026-06-30",
                    category="按产品分类",
                    name=name,
                    revenue_ratio=0.80,
                )
            ],
            "",
            rules,
        )
        assert suggestion is not None, name
        assert suggestion.track_id == "semiconductor_equipment"
        assert suggestion.tier is TrackTier.CORE

    for name in ("功率半导体器件", "半导体分立器件", "PCB光刻胶", "光伏硅片"):
        suggestion = suggest_membership(
            "688002.SH",
            [
                Segment(
                    report_date="2026-06-30",
                    category="按产品分类",
                    name=name,
                    revenue_ratio=0.80,
                )
            ],
            "",
            rules,
        )
        assert suggestion is None, name


def test_membership_evidence_roundtrip(tmp_path):
    repo = SqliteRepository(tmp_path / "q.db")
    repo.init_schema()
    repo.replace_track_memberships(
        [
            TrackMembership(
                instrument_id="300308.SZ",
                track_id="optical_module",
                tier=TrackTier.CORE,
                business_exposure=0.8,
                confidence=0.9,
                source="auto_zygc",
                evidence="2024-12-31 按产品分类: 光通信收发模块 80.00%",
                evidence_date=date(2024, 12, 31),
            )
        ]
    )

    loaded = repo.load_track_memberships()
    assert len(loaded) == 1
    assert loaded[0].evidence_date == date(2024, 12, 31)
    assert "光通信收发模块" in loaded[0].evidence
