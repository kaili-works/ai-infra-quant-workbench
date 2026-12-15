"""赛道归属模型（FR-UNIV-009/013）。

一个标的可以属于多条赛道；选股时取“层级最高、纯度最高”的一条作为主归属，
避免同一标的在组合中被重复计入。
"""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..strategy import TrackTier

TIER_PURITY_COEFFICIENTS: dict[TrackTier, float] = {
    TrackTier.CORE: 1.0,
    TrackTier.SUB_CORE: 0.6,
    TrackTier.INDIRECT: 0.3,
}

_TIER_RANK: dict[TrackTier, int] = {
    TrackTier.CORE: 3,
    TrackTier.SUB_CORE: 2,
    TrackTier.INDIRECT: 1,
}


class TrackMembership(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    instrument_id: str = Field(min_length=1)
    track_id: str = Field(min_length=1)
    tier: TrackTier
    business_exposure: float = Field(ge=0.0, le=1.0)
    confidence: float = Field(ge=0.0, le=1.0)
    source: str = "manual"
    valid_from: date | None = None
    valid_to: date | None = None
    evidence: str = ""
    evidence_date: date | None = None

    @model_validator(mode="after")
    def _check_dates(self) -> TrackMembership:
        if self.valid_from and self.valid_to and self.valid_to < self.valid_from:
            raise ValueError("valid_to 早于 valid_from")
        return self

    @property
    def purity(self) -> float:
        return (
            self.business_exposure
            * self.confidence
            * TIER_PURITY_COEFFICIENTS[self.tier]
        )


def primary_memberships(
    memberships: list[TrackMembership],
) -> dict[str, TrackMembership]:
    """每只标的只保留一条主归属：层级优先，其次纯度，最后按 track_id 稳定排序。"""
    best: dict[str, TrackMembership] = {}
    for membership in memberships:
        current = best.get(membership.instrument_id)
        if current is None:
            best[membership.instrument_id] = membership
            continue
        candidate_key = (_TIER_RANK[membership.tier], membership.purity, membership.track_id)
        current_key = (_TIER_RANK[current.tier], current.purity, current.track_id)
        if candidate_key > current_key:
            best[membership.instrument_id] = membership
    return best
