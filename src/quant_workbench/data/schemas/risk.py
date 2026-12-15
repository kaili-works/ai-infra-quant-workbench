"""慢变量评分卡与快变量事件（M4-4F）。

慢变量只支持人工评分并保留证据；快变量只做提醒与复核，不直接改写评分或仓位。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

RISK_THEMES: tuple[str, ...] = (
    "人口需求",
    "气候/双碳",
    "地缘政治",
    "海外收入",
    "进口依赖",
    "国产化",
    "供应链",
)
EVENT_LEVELS = ("info", "warn", "risk")


class RiskNote(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    note_id: str = Field(min_length=1)
    scope: Literal["portfolio", "track"] = "portfolio"
    track_id: str = ""
    theme: str = Field(min_length=1)
    score: float = Field(ge=0.0, le=100.0)
    direction: int = Field(default=0, ge=-1, le=1)
    as_of: date
    source: str = "manual"
    evidence: str = ""
    note: str = ""


class EventRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    event_id: str = Field(min_length=1)
    event_date: date
    event_type: Literal["announcement", "news"]
    title: str = Field(min_length=1)
    summary: str = ""
    url: str = ""
    source: str = ""
    related_instruments: str = ""
    level: str = "info"
    reviewed: bool = False
    fetched_at: datetime | None = None
