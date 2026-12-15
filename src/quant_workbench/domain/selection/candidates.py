"""赛道归属候选生成（关键词 + 主营构成）。

只产出可复核的建议：暴露度来自“最新报告期、按产品分类”的收入占比之和，
关键词命中只代表候选，最终仍需人工确认是否为卖铲业务。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from pydantic import BaseModel, ConfigDict, Field

from ..strategy import TrackTier

_IGNORED_SEGMENT_TOKENS = ("抵消", "合计", "分部间", "其中")


class Segment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    report_date: str
    category: str
    name: str
    revenue_ratio: float


class Thresholds(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    core: float = Field(default=0.30, ge=0.0, le=1.0)
    sub_core: float = Field(default=0.15, ge=0.0, le=1.0)
    indirect: float = Field(default=0.01, ge=0.0, le=1.0)


class TrackRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    track_id: str = Field(min_length=1)
    keywords: tuple[str, ...] = Field(min_length=1)
    strong: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


class MatchRules(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    thresholds: Thresholds = Field(default_factory=Thresholds)
    tracks: tuple[TrackRule, ...] = Field(min_length=1)


@dataclass(frozen=True)
class CandidateSuggestion:
    instrument_id: str
    track_id: str
    tier: TrackTier
    business_exposure: float
    confidence: float
    evidence: str
    evidence_date: date
    source: str = "auto_zygc"


def suggest_membership(
    instrument_id: str,
    segments: list[Segment],
    profile_text: str,
    rules: MatchRules,
) -> CandidateSuggestion | None:
    usable = [
        segment
        for segment in segments
        if segment.revenue_ratio > 0
        and not any(token in segment.name for token in _IGNORED_SEGMENT_TOKENS)
    ]
    product = [segment for segment in usable if segment.category == "按产品分类"]
    if not product:
        product = [segment for segment in usable if segment.category == "按行业分类"]
    if not product:
        return None

    latest = max(segment.report_date for segment in product)
    rows = [segment for segment in product if segment.report_date == latest]

    best_rule: TrackRule | None = None
    best_exposure = 0.0
    best_matched: list[Segment] = []
    best_strong = False

    for rule in rules.tracks:
        matched = [
            segment
            for segment in rows
            if any(keyword in segment.name for keyword in rule.keywords)
            and not any(token in segment.name for token in rule.exclude)
        ]
        exposure = min(1.0, sum(segment.revenue_ratio for segment in matched))
        if exposure <= best_exposure + 1e-12:
            continue
        best_rule = rule
        best_exposure = exposure
        best_matched = matched
        best_strong = any(
            keyword in segment.name for keyword in rule.strong for segment in matched
        )

    if best_rule is None or best_exposure < rules.thresholds.indirect:
        return None

    if best_exposure >= rules.thresholds.core:
        tier = TrackTier.CORE
    elif best_exposure >= rules.thresholds.sub_core:
        tier = TrackTier.SUB_CORE
    else:
        tier = TrackTier.INDIRECT

    if best_strong:
        confidence = 0.9
    elif best_exposure >= rules.thresholds.sub_core:
        confidence = 0.7
    else:
        confidence = 0.5

    evidence = f"{latest} {rows[0].category}: " + "; ".join(
        f"{segment.name} {segment.revenue_ratio:.2%}" for segment in best_matched
    )
    return CandidateSuggestion(
        instrument_id=instrument_id,
        track_id=best_rule.track_id,
        tier=tier,
        business_exposure=round(best_exposure, 6),
        confidence=confidence,
        evidence=evidence,
        evidence_date=date.fromisoformat(latest[:10]),
    )
