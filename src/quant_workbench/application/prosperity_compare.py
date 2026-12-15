"""赛道景气度跨期对比（季度简报）。

看板本身是单期横截面快照；本模块只做两期归档之间的差值与信号分级，
不改写赛道权重，也不重新计算指标。所有输入都是 `prosperity.json` 的结构。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# 增速、毛利率等财务指标以百分点计（25.0 表示 25%），阈值同为百分点
TREND_THRESHOLD = 5.0
MARGIN_THRESHOLD = 2.0
# 拥挤度、动量、估值分位是 0—1 的比例
HOT_CROWDING = 0.80

COMPARE_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("revenue_yoy", "营收增速", "pp"),
    ("net_profit_yoy", "净利增速", "pp"),
    ("gross_margin", "毛利率", "pp"),
    ("roe", "ROE", "pp"),
    ("earnings_yield", "盈利收益率", "pct"),
    ("valuation_percentile", "估值分位", "pct"),
    ("momentum_20d", "20日动量", "pct"),
    ("momentum_60d", "60日动量", "pct"),
    ("crowding", "拥挤度", "pct"),
)

SIGNALS = ("改善", "恶化", "过热", "平稳")

# 多期趋势可绘制的指标；与看板 tracks 的字段一一对应
TREND_KEYS: tuple[str, ...] = (
    "revenue_yoy",
    "net_profit_yoy",
    "gross_margin",
    "roe",
    "earnings_yield",
    "valuation_percentile",
    "momentum_20d",
    "momentum_60d",
    "turnover_share",
    "crowding",
)

COMPARE_CAVEATS = [
    "季度对比只比较两次已归档看板，间隔由实际运行日期决定，不是严格自然季度。",
    "信号阈值：营收或净利增速变化 ≥5pp、毛利率变化 ≥2pp 记为改善/恶化；"
    "拥挤度 ≥0.80 且 60 日动量回落记为过热。",
    "拥挤度与动量是横截面/滚动分位，赛道只有 4 条时跳变较大，不宜单独作为信号。",
    "对比只做描述，不改写赛道权重，也不构成调仓指令。",
]


@dataclass
class TrackChange:
    track_id: str
    name: str
    tier: str
    before: dict[str, float | None] = field(default_factory=dict)
    after: dict[str, float | None] = field(default_factory=dict)
    deltas: dict[str, float | None] = field(default_factory=dict)
    rank_before: int | None = None
    rank_after: int | None = None
    signal: str = "平稳"
    summary: str = ""

    @property
    def rank_shift(self) -> int | None:
        if self.rank_before is None or self.rank_after is None:
            return None
        return self.rank_before - self.rank_after

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "track_id": self.track_id,
            "name": self.name,
            "tier": self.tier,
            "signal": self.signal,
            "summary": self.summary,
            "rank_before": self.rank_before,
            "rank_after": self.rank_after,
            "rank_shift": self.rank_shift,
        }
        for key, _label, _unit in COMPARE_FIELDS:
            payload[key] = self.after.get(key)
            payload[f"{key}_before"] = self.before.get(key)
            payload[f"{key}_delta"] = self.deltas.get(key)
        return payload


@dataclass
class ProsperityComparison:
    baseline_run_id: str
    current_run_id: str
    baseline_as_of: str
    current_as_of: str
    changes: list[TrackChange] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    notes: list[dict[str, Any]] = field(default_factory=list)
    caveats: list[str] = field(default_factory=lambda: list(COMPARE_CAVEATS))

    def counts(self) -> dict[str, int]:
        result = {signal: 0 for signal in SIGNALS}
        for item in self.changes:
            result[item.signal] = result.get(item.signal, 0) + 1
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_run_id": self.baseline_run_id,
            "current_run_id": self.current_run_id,
            "baseline_as_of": self.baseline_as_of,
            "current_as_of": self.current_as_of,
            "counts": self.counts(),
            "changes": [item.to_dict() for item in self.changes],
            "added": self.added,
            "removed": self.removed,
            "notes": self.notes,
            "caveats": self.caveats,
        }


def compare_prosperity_boards(
    current: Mapping[str, Any],
    baseline: Mapping[str, Any],
    *,
    current_run_id: str = "",
    baseline_run_id: str = "",
) -> ProsperityComparison:
    """把两期看板转成逐赛道差值、名次变化与信号。"""
    current_tracks = {str(item["track_id"]): item for item in current.get("tracks") or []}
    baseline_tracks = {
        str(item["track_id"]): item for item in baseline.get("tracks") or []
    }
    rank_before = _ranks(baseline_tracks)
    rank_after = _ranks(current_tracks)
    common = sorted(set(current_tracks) & set(baseline_tracks))
    changes: list[TrackChange] = []
    for track_id in common:
        after = current_tracks[track_id]
        before = baseline_tracks[track_id]
        deltas: dict[str, float | None] = {}
        for key, _label, _unit in COMPARE_FIELDS:
            after_value = _number(after.get(key))
            before_value = _number(before.get(key))
            deltas[key] = (
                None
                if after_value is None or before_value is None
                else after_value - before_value
            )
        change = TrackChange(
            track_id=track_id,
            name=str(after.get("name") or track_id),
            tier=str(after.get("tier") or ""),
            before={key: _number(before.get(key)) for key, _l, _u in COMPARE_FIELDS},
            after={key: _number(after.get(key)) for key, _l, _u in COMPARE_FIELDS},
            deltas=deltas,
            rank_before=rank_before.get(track_id),
            rank_after=rank_after.get(track_id),
        )
        change.signal = _signal(change)
        change.summary = _summary(change)
        changes.append(change)
    changes.sort(key=lambda item: _sort_key(item))
    notes = [
        dict(item)
        for track in current.get("tracks") or []
        for item in (track.get("notes") or [])
    ]
    return ProsperityComparison(
        baseline_run_id=baseline_run_id,
        current_run_id=current_run_id,
        baseline_as_of=str(baseline.get("as_of") or ""),
        current_as_of=str(current.get("as_of") or ""),
        changes=changes,
        added=sorted(set(current_tracks) - set(baseline_tracks)),
        removed=sorted(set(baseline_tracks) - set(current_tracks)),
        notes=notes,
    )


def load_board_history(repository, *, limit: int = 12) -> list[dict[str, Any]]:
    """读取最近若干期已归档看板；同一数据时点只保留最新一次，按数据时点升序。"""
    runs = repository.load_research_runs(
        limit=limit, run_type="prosperity", status="completed"
    )
    if runs is None or runs.empty:
        return []
    boards: list[dict[str, Any]] = []
    seen: set[str] = set()
    for run_id in runs["run_id"].tolist():
        record = repository.load_research_run(str(run_id))
        if not record or not record.get("output_dir"):
            continue
        path = Path(str(record["output_dir"])) / "prosperity.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        as_of = str(payload.get("as_of") or "")
        if not as_of or as_of in seen:
            continue
        seen.add(as_of)
        payload["run_id"] = str(run_id)
        boards.append(payload)
    boards.sort(key=lambda item: str(item.get("as_of") or ""))
    return boards


def board_history_series(
    boards: Sequence[Mapping[str, Any]], *, keys: Sequence[str] = TREND_KEYS
) -> list[dict[str, Any]]:
    """把多期看板整理成逐赛道序列，供折线图使用；只做数据搬运，不改写任何指标。"""
    series: dict[str, dict[str, Any]] = {}
    for board in boards:
        as_of = str(board.get("as_of") or "")
        run_id = str(board.get("run_id") or "")
        for track in board.get("tracks") or []:
            track_id = str(track.get("track_id") or "")
            if not track_id:
                continue
            entry = series.setdefault(
                track_id,
                {
                    "track_id": track_id,
                    "name": str(track.get("name") or track_id),
                    "tier": str(track.get("tier") or ""),
                    "points": [],
                },
            )
            entry["points"].append(
                {
                    "as_of": as_of,
                    "run_id": run_id,
                    "values": {key: _number(track.get(key)) for key in keys},
                }
            )
    for entry in series.values():
        entry["points"].sort(key=lambda point: point["as_of"])
    return [series[track_id] for track_id in sorted(series)]


def _number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _ranks(tracks: Mapping[str, Mapping[str, Any]]) -> dict[str, int]:
    scored = [
        (track_id, _number(track.get("revenue_yoy")))
        for track_id, track in tracks.items()
    ]
    valued = sorted(
        ((track_id, value) for track_id, value in scored if value is not None),
        key=lambda item: (-item[1], item[0]),
    )
    return {track_id: index + 1 for index, (track_id, _value) in enumerate(valued)}


def _signal(change: TrackChange) -> str:
    delta_growth = [
        value
        for value in (
            change.deltas.get("revenue_yoy"),
            change.deltas.get("net_profit_yoy"),
        )
        if value is not None
    ]
    margin = change.deltas.get("gross_margin")
    crowding = change.after.get("crowding")
    momentum = change.deltas.get("momentum_60d")
    if crowding is not None and crowding >= HOT_CROWDING and (momentum or 0.0) < 0:
        return "过热"
    if any(value >= TREND_THRESHOLD for value in delta_growth) or (
        margin is not None and margin >= MARGIN_THRESHOLD
    ):
        return "改善"
    if any(value <= -TREND_THRESHOLD for value in delta_growth) or (
        margin is not None and margin <= -MARGIN_THRESHOLD
    ):
        return "恶化"
    return "平稳"


def _summary(change: TrackChange) -> str:
    parts: list[str] = []
    revenue = change.deltas.get("revenue_yoy")
    profit = change.deltas.get("net_profit_yoy")
    margin = change.deltas.get("gross_margin")
    crowding = change.deltas.get("crowding")
    if revenue is not None:
        parts.append(f"营收增速 {revenue:+.1f}pp")
    if profit is not None:
        parts.append(f"净利增速 {profit:+.1f}pp")
    if margin is not None:
        parts.append(f"毛利率 {margin:+.1f}pp")
    if crowding is not None:
        parts.append(f"拥挤度 {crowding:+.2f}")
    return "，".join(parts)


def _sort_key(item: TrackChange) -> tuple[int, float]:
    order = {"过热": 0, "恶化": 1, "改善": 2, "平稳": 3}
    magnitude = max(
        (abs(value) for value in item.deltas.values() if value is not None),
        default=0.0,
    )
    return (order.get(item.signal, 9), -magnitude)


__all__ = [
    "COMPARE_CAVEATS",
    "COMPARE_FIELDS",
    "SIGNALS",
    "TREND_KEYS",
    "ProsperityComparison",
    "TrackChange",
    "board_history_series",
    "compare_prosperity_boards",
    "load_board_history",
]
