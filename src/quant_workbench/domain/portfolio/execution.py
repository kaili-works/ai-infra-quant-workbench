"""把理想目标权重转成可下单的执行版权重（本金约束层）。

选股与混合组合给出的是“如果资金无约束”的目标权重；真实账户还要过一关：
不足 1 手买不到、单只权重太小凑不齐整手、买不到的部分要有去处。本模块只做
这一层换算，不改选股结论，也不涉及行情与时点判断。
"""

from __future__ import annotations

from collections.abc import Container, Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ExecutionPlan:
    """一次调仓日的执行版计划。"""

    weights: dict[str, float] = field(default_factory=dict)
    downgraded: dict[str, float] = field(default_factory=dict)
    moved: dict[str, str] = field(default_factory=dict)
    dropped: dict[str, float] = field(default_factory=dict)

    @property
    def cash(self) -> float:
        """买不到而留在现金里的权重。"""
        return max(0.0, 1.0 - sum(self.weights.values()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "weights": {key: round(value, 6) for key, value in self.weights.items()},
            "downgraded": {key: round(value, 6) for key, value in self.downgraded.items()},
            "moved": dict(self.moved),
            "dropped": {key: round(value, 6) for key, value in self.dropped.items()},
            "cash": round(self.cash, 6),
        }


def apply_capital_constraints(
    weights: Mapping[str, float],
    *,
    prices: Mapping[str, float],
    stock_codes: Container[str],
    tracks: Mapping[str, str],
    etf_map: Mapping[str, str],
    notional: float,
    lot_size: int = 100,
) -> ExecutionPlan:
    """按执行本金把个股目标权重整手化，买不到的按赛道改配 ETF 或转现金。

    - 基金（`stock_codes` 之外）原样保留；
    - 个股换算手数不足半手（与调仓专项的四舍五入口径一致）时：有赛道 ETF
      映射则并入该 ETF，没有则转现金；
    - 缺价格的个股无法估算手数，直接转现金。
    """
    if notional <= 0:
        raise ValueError("执行本金必须大于 0")
    kept: dict[str, float] = {}
    downgraded: dict[str, float] = {}
    moved: dict[str, str] = {}
    dropped: dict[str, float] = {}
    for code, weight in weights.items():
        if weight <= 0:
            continue
        if code not in stock_codes:
            kept[code] = kept.get(code, 0.0) + weight
            continue
        price = prices.get(code)
        if price is None or price <= 0:
            dropped[code] = weight
            continue
        if weight * notional / price > lot_size * 0.5:
            kept[code] = weight
            continue
        fund_code = etf_map.get(tracks.get(code, ""))
        if fund_code:
            downgraded[fund_code] = downgraded.get(fund_code, 0.0) + weight
            moved[code] = fund_code
        else:
            dropped[code] = weight
    for fund_code, weight in downgraded.items():
        kept[fund_code] = kept.get(fund_code, 0.0) + weight
    return ExecutionPlan(
        weights=kept,
        downgraded=downgraded,
        moved=moved,
        dropped=dropped,
    )


def apply_etf_first(
    weights: Mapping[str, float],
    *,
    prices: Mapping[str, float],
    stock_codes: Container[str],
    tracks: Mapping[str, str],
    etf_map: Mapping[str, str],
    notional: float,
    cash_floor: float = 0.05,
    lot_size: int = 100,
) -> ExecutionPlan:
    """ETF 优先：整条赛道直接换成赛道 ETF，再对剩余个股做整手约束。

    小资金下逐只个股整手会把大部分权重打成现金；先按赛道聚合成 ETF，
    只对没有 ETF 映射的赛道保留个股，可显著降低现金拖累。
    """
    if notional <= 0:
        raise ValueError("执行本金必须大于 0")
    if not 0.0 <= cash_floor < 1.0:
        raise ValueError("现金下限必须在 [0, 1) 之间")
    pool: dict[str, float] = {}
    moved: dict[str, str] = {}
    for code, weight in weights.items():
        if weight <= 0:
            continue
        if code not in stock_codes:
            pool[code] = pool.get(code, 0.0) + weight
            continue
        fund_code = etf_map.get(tracks.get(code, ""))
        if fund_code:
            pool[fund_code] = pool.get(fund_code, 0.0) + weight
            moved[code] = fund_code
        else:
            pool[code] = pool.get(code, 0.0) + weight
    total = sum(pool.values())
    if total <= 0:
        return ExecutionPlan()
    reserve = 1.0 - cash_floor
    scaled = {code: weight / total * reserve for code, weight in pool.items()}
    plan = apply_capital_constraints(
        scaled,
        prices=prices,
        stock_codes=stock_codes,
        tracks=tracks,
        etf_map=etf_map,
        notional=notional,
        lot_size=lot_size,
    )
    merged_moved = dict(moved)
    merged_moved.update(plan.moved)
    downgraded = {
        code: weight
        for code, weight in plan.weights.items()
        if code not in stock_codes
    }
    return ExecutionPlan(
        weights=plan.weights,
        downgraded=downgraded,
        moved=merged_moved,
        dropped=plan.dropped,
    )


__all__ = ["ExecutionPlan", "apply_capital_constraints", "apply_etf_first"]
