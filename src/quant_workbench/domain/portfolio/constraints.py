"""组合约束与目标权重（FR-PORT-002、010、011）。

顺序固定：失败赛道先回退 → 槽位分配 → 赛道内按评分×纯度分配 → 单票上限 →
现金缓冲。任何一步的回退都写入 warnings，便于复盘中解释。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass

from ..selection.membership import TrackMembership
from ..strategy import TOL, StrategyConfig, TrackTier
from .weights import purity_adjusted_weights, resolve_track_weights


@dataclass(frozen=True)
class PortfolioResult:
    weights: dict[str, float]
    cash_weight: float
    track_weights: dict[str, float]
    track_holdings: dict[str, int]
    warnings: tuple[str, ...]


def allocate_slots(
    track_weights: Mapping[str, float],
    top_n: int,
    min_holdings: int,
    available: Mapping[str, int] | None = None,
    max_holdings: int | None = None,
) -> dict[str, int]:
    """按权重比例分配持仓名额，名额可让渡给其他赛道。

    先保证每赛道最小持仓，再按权重缺口补足；某赛道合格标的不足或达到
    单赛道上限时，剩余名额让给其他赛道，不会硬凑低分标的。名额分不完时
    总持仓可以少于 ``top_n``，由调用方按实际持仓计算现金。
    """
    active = {track: weight for track, weight in track_weights.items() if weight > TOL}
    if not active:
        return {}
    if len(active) * min_holdings > top_n:
        raise ValueError(
            f"top_n={top_n} 不足以满足 {len(active)} 条赛道各 {min_holdings} 只的最小持仓"
        )

    capacity: dict[str, int] = {}
    for track in active:
        limit = top_n if available is None else int(available.get(track, 0))
        if max_holdings is not None:
            limit = min(limit, max_holdings)
        capacity[track] = max(0, limit)

    slots = {track: min(min_holdings, capacity[track]) for track in active}
    remaining = top_n - sum(slots.values())
    ideal = {track: weight * top_n for track, weight in active.items()}
    while remaining > 0:
        eligible = [track for track in active if slots[track] < capacity[track]]
        if not eligible:
            break
        eligible.sort(key=lambda track: (slots[track] - ideal[track], track))
        slots[eligible[0]] += 1
        remaining -= 1
    return slots


def _cap_stock_weights(
    weights: Mapping[str, float], cap: float
) -> tuple[dict[str, float], float]:
    """单票超限部分在赛道内再分配；全部触顶时余额转现金。"""
    result = dict(weights)
    leftover = 0.0
    for _ in range(10):
        over = {key: value for key, value in result.items() if value > cap + TOL}
        if not over:
            break
        freed = 0.0
        for key in over:
            freed += result[key] - cap
            result[key] = cap
        under = {key: value for key, value in result.items() if value < cap - TOL}
        total_under = sum(under.values())
        if total_under <= TOL:
            leftover += freed
            break
        for key, value in under.items():
            result[key] += freed * value / total_under
    return result, leftover


def build_target_portfolio(
    strategy: StrategyConfig,
    scores: Mapping[str, float],
    memberships: Mapping[str, TrackMembership],
    *,
    weight_multipliers: Mapping[str, float] | None = None,
) -> PortfolioResult:
    """构建目标权重；``weight_multipliers`` 用于风险叠加试验的权重调制。

    乘数在赛道内归一化，保持赛道总权重不变；默认 None 时行为与原先完全一致。
    """
    resolved = resolve_track_weights(strategy.tracks)
    track_config = {track.track_id: track for track in strategy.tracks.items}
    min_holdings = strategy.tracks.constraints.min_holdings_per_track
    single_track_max = strategy.tracks.constraints.single_track_max
    core_total_min = strategy.tracks.constraints.core_total_min
    warnings = list(resolved.warnings)

    by_track: dict[str, list[str]] = defaultdict(list)
    for instrument_id, membership in memberships.items():
        if instrument_id in scores and membership.purity > TOL:
            by_track[membership.track_id].append(instrument_id)
    for track_id in by_track:
        by_track[track_id].sort(key=lambda item: (-scores[item], item))

    base = dict(resolved.weights)
    failed = {
        track_id
        for track_id in base
        if len(by_track.get(track_id, [])) < min_holdings
    }
    effective = dict(base)
    core_tracks = [
        track_id for track_id in base if track_config[track_id].tier is TrackTier.CORE
    ]

    for track_id in failed:
        weight = effective.pop(track_id, 0.0)
        if track_config[track_id].tier is TrackTier.CORE:
            receivers = [
                core for core in core_tracks if core not in failed and core != track_id
            ]
            if receivers:
                share = weight / len(receivers)
                for core in receivers:
                    effective[core] += share
                warnings.append(f"核心赛道 {track_id} 标的不足，权重并入其他核心赛道")
            else:
                warnings.append(f"核心赛道 {track_id} 标的不足，权重转现金，核心暴露不足")
        else:
            warnings.append(f"赛道 {track_id} 标的不足，权重转现金")

    active: dict[str, float] = {}
    for track_id, weight in effective.items():
        if weight <= TOL:
            continue
        if weight > single_track_max + TOL:
            warnings.append(f"赛道 {track_id} 权重 {weight:.2%} 超过上限，按上限执行")
            weight = single_track_max
        active[track_id] = weight

    slots = allocate_slots(
        active,
        strategy.portfolio.top_n,
        min_holdings,
        available={track: len(by_track.get(track, [])) for track in active},
        max_holdings=strategy.tracks.constraints.max_holdings_per_track,
    )
    held = sum(slots.values())
    if held < strategy.portfolio.top_n:
        warnings.append(
            f"合格标的或单赛道上限不足，本次持有 {held} 只"
            f"（上限 {strategy.portfolio.top_n} 只），未硬凑低分标的"
        )
    investable = 1.0 - strategy.portfolio.cash_buffer
    cap = strategy.portfolio.max_stock_weight
    weights: dict[str, float] = {}
    track_weights: dict[str, float] = {}
    track_holdings: dict[str, int] = {}

    for track_id, track_weight in active.items():
        selected = by_track.get(track_id, [])[: slots.get(track_id, 0)]
        if not selected:
            continue
        part = purity_adjusted_weights(
            track_weight * investable,
            {item: scores[item] for item in selected},
            {item: memberships[item].purity for item in selected},
            score_exponent=strategy.portfolio.score_exponent,
            purity_exponent=strategy.portfolio.purity_exponent,
        )
        if weight_multipliers:
            target_total = sum(part.values())
            adjusted = {
                item: value * max(0.0, float(weight_multipliers.get(item, 1.0)))
                for item, value in part.items()
            }
            adjusted_total = sum(adjusted.values())
            if target_total > TOL and adjusted_total > TOL:
                part = {
                    item: value / adjusted_total * target_total
                    for item, value in adjusted.items()
                }
            else:
                part = adjusted
            part = {item: value for item, value in part.items() if value > TOL}
        part, leftover = _cap_stock_weights(part, cap)
        if leftover > TOL:
            warnings.append(f"赛道 {track_id} 单票触顶，{leftover:.2%} 转现金")
        weights.update(part)
        track_weights[track_id] = sum(part.values())
        track_holdings[track_id] = len(part)

    invested = sum(weights.values())
    cash_weight = max(0.0, 1.0 - invested)
    core_total = sum(
        weight
        for track_id, weight in track_weights.items()
        if track_config[track_id].tier is TrackTier.CORE
    )
    if core_total + TOL < core_total_min:
        warnings.append(
            f"核心铲子合计 {core_total:.2%} 低于下限 {core_total_min:.2%}"
        )

    return PortfolioResult(
        weights=weights,
        cash_weight=cash_weight,
        track_weights=track_weights,
        track_holdings=track_holdings,
        warnings=tuple(warnings),
    )
