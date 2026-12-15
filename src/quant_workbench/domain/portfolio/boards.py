"""板块识别与板块替代（把买不了板块的个股权重换成基金）。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

TOL = 1e-9
SLEEVE_BOARD = "板块替代"
BOARD_LABELS = {"chinext": "创业板", "star": "科创板", "bse": "北交所"}


class BoardSubstituteLike(Protocol):
    boards: Sequence[str]
    tracks: Sequence[str]
    fund_code: str
    name: str
    market: str


def instrument_board(instrument_id: str) -> str | None:
    digits, _, exchange = instrument_id.partition(".")
    exchange = exchange.upper()
    if exchange == "SH" and digits.startswith(("688", "689")):
        return "star"
    if exchange == "SZ" and digits.startswith(("300", "301")):
        return "chinext"
    if exchange == "BJ":
        return "bse"
    return None


def apply_board_substitutes(
    stock_weights: Mapping[str, float],
    substitutes: Sequence[BoardSubstituteLike],
    tracks: Mapping[str, str] | None = None,
) -> tuple[dict[str, float], list[dict[str, Any]], list[str]]:
    """把不可买个股的权重合计后换成对应基金，权重守恒。

    `tracks` 提供个股所属赛道；规则要求板块命中，且规则声明了 `tracks`
    时还要赛道命中。按配置顺序取第一条命中的规则，窄口径规则应排在前。
    """
    if not substitutes:
        return dict(stock_weights), [], []
    kept: dict[str, float] = {}
    moved: dict[str, float] = defaultdict(float)
    for code, weight in stock_weights.items():
        board = instrument_board(code)
        item = _match_substitute(substitutes, board, tracks.get(code) if tracks else None)
        if item is None:
            kept[code] = weight
        else:
            moved[item.fund_code] += weight
    rows: list[dict[str, Any]] = []
    notes: list[str] = []
    for item in substitutes:
        weight = moved.get(item.fund_code, 0.0)
        if weight <= TOL:
            continue
        labels = "、".join(BOARD_LABELS[board] for board in item.boards)
        if item.tracks:
            labels = f"{labels}（{'、'.join(item.tracks)}）"
        rows.append(
            {
                "sleeve": SLEEVE_BOARD,
                "fund_code": item.fund_code,
                "name": item.name,
                "market": "场内" if item.market == "etf" else "场外",
                "weight": weight,
                "score": None,
                "attraction": None,
                "coverage": None,
                "confidence": "—",
                "tradability": None,
                "premium": None,
                "tracking_error": None,
                "amount_avg_20d": None,
                "momentum_60d": None,
                "available_date": "",
                "track_breakdown": {},
                "warnings": [],
            }
        )
        notes.append(
            f"{labels}个股不买入，{weight:.2%} 权重改用 {item.fund_code} {item.name} 替代"
        )
    return kept, rows, notes


def _match_substitute(
    substitutes: Sequence[BoardSubstituteLike],
    board: str | None,
    track: str | None,
) -> BoardSubstituteLike | None:
    if board is None:
        return None
    for item in substitutes:
        if board not in item.boards:
            continue
        if item.tracks and track not in item.tracks:
            continue
        return item
    return None


__all__ = [
    "BOARD_LABELS",
    "SLEEVE_BOARD",
    "apply_board_substitutes",
    "instrument_board",
]
