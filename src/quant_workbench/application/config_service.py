"""方案版本与赛道权重编辑（M3）。

页面上的权重修改先落到 ``Track.base_weight``，再由 ``resolve_track_weights``
做同一套约束校验；校验通过才允许保存为新版本。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from ..domain.portfolio.weights import TrackWeightResult, resolve_track_weights
from ..domain.strategy import ConfigError, StrategyConfig


@dataclass(frozen=True)
class WeightChange:
    track_id: str
    name: str
    tier: str
    current: float
    proposed: float

    @property
    def delta(self) -> float:
        return self.proposed - self.current


def apply_weight_edits(
    strategy: StrategyConfig, weights: Mapping[str, float]
) -> tuple[StrategyConfig, TrackWeightResult]:
    """把目标权重写成显式 base_weight，并用现有规则重新校验。"""
    unknown = set(weights) - {track.track_id for track in strategy.tracks.items}
    if unknown:
        raise ConfigError(f"未知赛道：{', '.join(sorted(unknown))}")

    items = []
    for track in strategy.tracks.items:
        value = weights.get(track.track_id, track.base_weight)
        if value is None:
            raise ConfigError(f"{track.track_id}: 缺少目标权重")
        items.append(track.model_copy(update={"base_weight": float(value)}))
    tracks = strategy.tracks.model_copy(update={"items": tuple(items)})
    updated = strategy.model_copy(update={"tracks": tracks})
    return updated, resolve_track_weights(updated.tracks)


def preview_weight_changes(
    strategy: StrategyConfig, weights: Mapping[str, float]
) -> list[WeightChange]:
    current = resolve_track_weights(strategy.tracks)
    changes: list[WeightChange] = []
    for track in strategy.tracks.items:
        before = current.weights[track.track_id]
        after = float(weights.get(track.track_id, before))
        changes.append(
            WeightChange(
                track_id=track.track_id,
                name=track.name,
                tier=track.tier.value,
                current=before,
                proposed=after,
            )
        )
    return changes


def next_version(version: str) -> str:
    parts = version.split(".")
    if len(parts) == 3 and all(part.isdigit() for part in parts):
        return f"{parts[0]}.{parts[1]}.{int(parts[2]) + 1}"
    return f"{version}-1"


def save_strategy_version(
    config: StrategyConfig,
    *,
    config_dir: str | Path = "configs/versions",
    note: str = "",
) -> Path:
    directory = Path(config_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{config.strategy_id}_{config.version}.yaml"
    if path.exists():
        raise ConfigError(f"方案版本已存在：{path}")
    payload = config.model_dump(mode="json", exclude_none=True)
    header = f"# 由工作台权重编辑器生成：{note}\n" if note else "# 由工作台权重编辑器生成\n"
    path.write_text(
        header + yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path
