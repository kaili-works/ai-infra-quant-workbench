"""赛道层权重解析（FR-UNIV-012、8.3 口径）。

规则：
1. 基线分层等权：核心 60% / 次核心 25% / 间接 15%，层内按赛道数量等分；
2. 空层级权重并入核心层；
3. 核心层只能向上调整，核心合计必须落在 [core_total_min, core_total_max]；
4. 单赛道超限时，核心层以核心下限优先并告警，非核心层直接报错。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from ..strategy import TOL, ConfigError, TIER_LABELS, TrackConfig, TrackTier


@dataclass(frozen=True)
class TrackWeightResult:
    weights: dict[str, float]
    core_total: float
    warnings: tuple[str, ...]


def purity_adjusted_weights(
    track_weight: float,
    scores: Mapping[str, float],
    purities: Mapping[str, float],
    *,
    score_exponent: float = 1.0,
    purity_exponent: float = 1.0,
) -> dict[str, float]:
    """赛道内按 评分^α × 纯度^β 分配权重（FR-UNIV-013）。

    纯度为零或缺失的标的不会获得权重；全赛道无有效标的时返回空字典，
    由调用方将权重转入现金。
    """
    if not 0.0 <= track_weight <= 1.0:
        raise ValueError("track_weight 必须在 [0, 1] 内")
    if score_exponent <= 0 or purity_exponent <= 0:
        raise ValueError("指数必须为正")

    terms: dict[str, float] = {}
    for instrument_id, score in scores.items():
        if score < 0:
            raise ValueError(f"{instrument_id}: 评分不能为负")
        purity = purities.get(instrument_id)
        if purity is None:
            continue
        if purity < -TOL or purity > 1.0 + TOL:
            raise ValueError(f"{instrument_id}: 纯度必须在 [0, 1] 内")
        term = (max(score, 0.0) ** score_exponent) * (max(purity, 0.0) ** purity_exponent)
        if term > TOL:
            terms[instrument_id] = term

    total = sum(terms.values())
    if total <= TOL:
        return {}
    return {
        instrument_id: track_weight * term / total for instrument_id, term in terms.items()
    }


def resolve_track_weights(config: TrackConfig) -> TrackWeightResult:
    """解析每条赛道的基线权重。返回按配置顺序排列的权重与告警。"""
    _ensure_unique(config)

    grouped: dict[TrackTier, list] = {tier: [] for tier in TrackTier}
    for track in config.items:
        grouped[track.tier].append(track)

    if not grouped[TrackTier.CORE]:
        raise ConfigError("tracks.items: 核心层至少需要 1 条赛道")

    warnings: list[str] = []
    budgets = {
        TrackTier.CORE: config.layers.core,
        TrackTier.SUB_CORE: config.layers.sub_core,
        TrackTier.INDIRECT: config.layers.indirect,
    }

    for tier in (TrackTier.SUB_CORE, TrackTier.INDIRECT):
        if not grouped[tier] and budgets[tier] > TOL:
            moved = budgets[tier]
            budgets[TrackTier.CORE] += moved
            budgets[tier] = 0.0
            warnings.append(f"{TIER_LABELS[tier]}层没有赛道，{moved:.0%} 权重并入核心层")

    weights = _allocate_within_tiers(config, grouped, budgets)
    core_total = sum(
        weights[track.track_id] for track in config.items if track.tier is TrackTier.CORE
    )

    _validate_tracks(config, weights, core_total, warnings)

    total = sum(weights.values())
    if abs(total - 1.0) > TOL:
        raise ConfigError(f"赛道权重合计必须为 1，当前为 {total:.6f}")

    if len(grouped[TrackTier.CORE]) == 1:
        warnings.append("核心层仅 1 条赛道，集中度风险必须在报告中标注")

    ordered = {track.track_id: weights[track.track_id] for track in config.items}
    return TrackWeightResult(weights=ordered, core_total=core_total, warnings=tuple(warnings))


def _ensure_unique(config: TrackConfig) -> None:
    seen: set[str] = set()
    for track in config.items:
        if track.track_id in seen:
            raise ConfigError(f"tracks.items: 赛道 {track.track_id} 重复")
        seen.add(track.track_id)


def _allocate_within_tiers(config: TrackConfig, grouped: dict, budgets: dict) -> dict[str, float]:
    weights: dict[str, float] = {}
    for tier, items in grouped.items():
        if not items:
            continue
        budget = budgets[tier]
        explicit = [t for t in items if t.base_weight is not None]
        implicit = [t for t in items if t.base_weight is None]
        assigned = sum(t.base_weight for t in explicit)
        residual = budget - assigned
        if residual < -TOL:
            raise ConfigError(
                f"tracks.items: {TIER_LABELS[tier]}层显式权重 {assigned:.4f} "
                f"超过层级预算 {budget:.4f}"
            )
        for track in explicit:
            weights[track.track_id] = track.base_weight
        if implicit:
            share = residual / len(implicit)
            for track in implicit:
                weights[track.track_id] = share
        elif residual > TOL:
            raise ConfigError(
                f"tracks.items: {TIER_LABELS[tier]}层预算 {budget:.4f} "
                f"未分配完，剩余 {residual:.4f}；请补充赛道或设置 base_weight"
            )
    return weights


def _validate_tracks(
    config: TrackConfig, weights: dict[str, float], core_total: float, warnings: list[str]
) -> None:
    for track in config.items:
        weight = weights[track.track_id]
        if weight < track.min_weight - TOL or weight > track.max_weight + TOL:
            raise ConfigError(
                f"{track.track_id}: 解析权重 {weight:.4f} "
                f"超出 [{track.min_weight}, {track.max_weight}]"
            )
        if weight > config.constraints.single_track_max + TOL:
            if track.tier is TrackTier.CORE:
                warnings.append(
                    f"{track.name}: 权重 {weight:.2%} 超过单赛道上限 "
                    f"{config.constraints.single_track_max:.0%}；"
                    "核心赛道允许放行，仅在报告中标注集中度风险"
                )
            else:
                raise ConfigError(
                    f"{track.name}: 权重 {weight:.2%} 超过单赛道上限 "
                    f"{config.constraints.single_track_max:.0%}；非核心赛道不允许超过"
                )

    if core_total < config.constraints.core_total_min - TOL:
        raise ConfigError(
            f"核心铲子合计 {core_total:.4f} 低于下限 {config.constraints.core_total_min:.4f}"
        )
    if core_total > config.constraints.core_total_max + TOL:
        raise ConfigError(
            f"核心铲子合计 {core_total:.4f} 高于上限 {config.constraints.core_total_max:.4f}"
        )
