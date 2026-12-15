"""YAML 配置加载，是配置文件的唯一入口。

页面与 CLI 必须复用本模块，不得各自解析 YAML 后拼接业务参数。
"""

from __future__ import annotations

from pathlib import Path

import yaml

from ..domain.portfolio.weights import TrackWeightResult, resolve_track_weights
from ..domain.strategy import ConfigError, StrategyConfig, parse_strategy_config


def load_payload(path: str | Path) -> dict:
    config_path = Path(path)
    if not config_path.is_file():
        raise ConfigError(f"配置文件不存在：{config_path}")
    try:
        payload = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML 解析失败：{exc}") from exc
    if not isinstance(payload, dict):
        raise ConfigError("配置文件顶层必须是映射")
    return payload


def load_strategy_config(path: str | Path) -> StrategyConfig:
    return parse_strategy_config(load_payload(path))


def load_and_resolve(path: str | Path) -> tuple[StrategyConfig, TrackWeightResult]:
    config = load_strategy_config(path)
    return config, resolve_track_weights(config.tracks)


def track_etf_map(path: str | Path) -> dict[str, str]:
    """从 `hybrid.board_substitutes` 提取“赛道 → 替代 ETF/基金代码”映射。"""
    config = load_strategy_config(path)
    mapping: dict[str, str] = {}
    for item in config.hybrid.board_substitutes:
        for track_id in item.tracks:
            mapping.setdefault(track_id, item.fund_code)
    return mapping
