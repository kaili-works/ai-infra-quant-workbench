"""执行版组合：把理想目标权重按真实本金整手化后归档，供定期追踪选用。

理想权重来自已保存的选股或混合组合；执行版按本金做整手化（ETF 优先模式把
整条赛道聚合为赛道 ETF，降级模式只把不足 1 手个股改配赛道 ETF），不改选股
结论，也不生成交易指令。归档后的 `execution_portfolio` 可作为混合组合的股票袖套来源。
"""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

from .. import __version__
from ..data.repositories.sqlite_repo import SqliteRepository
from ..domain.portfolio.execution import (
    ExecutionPlan,
    apply_capital_constraints,
    apply_etf_first,
)
from .run_service import RunOutcome, latest_snapshot_id

TARGET_RUN_TYPES = ("hybrid_portfolio", "selection")
DEFAULT_OUT_ROOT = "output/executions"

CAVEATS = [
    "执行版按本金做整手化：ETF 优先模式把整条赛道聚合为赛道 ETF，"
    "降级模式只把不足 1 手的个股改配赛道 ETF，无映射的转现金；不改选股结论。",
    "整手按 100 股/份估算，未建模最低佣金、涨跌停、停牌与冲击成本；"
    "ETF 与个股存在跟踪误差与折溢价，替换后不再等价于原选股目标。",
    "执行版按生成时点的行情估算；行情更新或本金变化后应重新生成，再用于混合组合或追踪。",
]

ETF_FIRST_CAVEAT = (
    "ETF 优先模式：整条赛道先聚合为赛道 ETF，只对无 ETF 映射的赛道保留个股；"
    "小资金下现金拖累更低，但会放弃赛道内的个股选择。"
)

EXECUTION_MODES = ("etf_first", "downgrade")


@dataclass
class ExecutedPortfolio:
    as_of: date
    notional: float
    source_run_id: str
    weights: dict[str, float] = field(default_factory=dict)
    asset_types: dict[str, str] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)
    tracks: dict[str, str] = field(default_factory=dict)
    plan: ExecutionPlan = field(default_factory=ExecutionPlan)
    caveats: list[str] = field(default_factory=lambda: list(CAVEATS))

    @property
    def cash(self) -> float:
        return self.plan.cash

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "notional": self.notional,
            "source_run_id": self.source_run_id,
            "weights": {key: round(value, 6) for key, value in self.weights.items()},
            "cash": round(self.cash, 6),
            "asset_types": self.asset_types,
            "names": self.names,
            "tracks": self.tracks,
            "downgraded": {key: round(value, 6) for key, value in self.plan.downgraded.items()},
            "moved": dict(self.plan.moved),
            "dropped": {key: round(value, 6) for key, value in self.plan.dropped.items()},
            "caveats": self.caveats,
        }


def build_executed_portfolio(
    repository: SqliteRepository,
    source_run_id: str,
    *,
    as_of: date | None = None,
    notional: float = 1_000_000.0,
    etf_map: Mapping[str, str] | None = None,
    mode: str = "etf_first",
) -> ExecutedPortfolio:
    if notional <= 0:
        raise ValueError("执行本金必须大于 0")
    if mode not in EXECUTION_MODES:
        raise ValueError(f"未知执行模式：{mode}")
    as_of = as_of or date.today()
    record = repository.load_research_run(source_run_id)
    if record is None:
        raise ValueError(f"目标运行不存在：{source_run_id}")
    if record.get("run_type") not in TARGET_RUN_TYPES:
        raise ValueError(
            f"只支持从选股或混合组合生成执行版，当前为 {record.get('run_type')}"
        )
    weights = _source_weights(record)
    if not weights:
        raise ValueError("目标运行没有可用的目标权重")

    names, tracks, funds = _metadata(repository, set(weights))
    asset_types = {
        code: ("基金" if code in funds else "股票") for code in weights
    }
    stock_codes = {code for code, kind in asset_types.items() if kind == "股票"}
    prices = _price_map(repository, as_of, set(weights))
    if mode == "etf_first":
        plan = apply_etf_first(
            weights,
            prices=prices,
            stock_codes=stock_codes,
            tracks=tracks,
            etf_map=etf_map or {},
            notional=notional,
        )
    else:
        plan = apply_capital_constraints(
            weights,
            prices=prices,
            stock_codes=stock_codes,
            tracks=tracks,
            etf_map=etf_map or {},
            notional=notional,
        )
    final_weights = dict(plan.weights)
    for code in plan.downgraded:
        names.setdefault(code, _fund_name(repository, code))
        asset_types[code] = "基金"
        tracks.setdefault(code, "ETF 承接" if mode == "etf_first" else "降级承接")
    caveats = list(CAVEATS)
    if mode == "etf_first":
        caveats.append(ETF_FIRST_CAVEAT)
    return ExecutedPortfolio(
        as_of=as_of,
        notional=notional,
        source_run_id=source_run_id,
        weights=final_weights,
        asset_types=asset_types,
        names=names,
        tracks=tracks,
        plan=plan,
        caveats=caveats,
    )


def run_execution_and_archive(
    repository: SqliteRepository,
    source_run_id: str,
    *,
    as_of: date | None = None,
    notional: float = 1_000_000.0,
    etf_map: Mapping[str, str] | None = None,
    mode: str = "etf_first",
    out_root: str | Path = DEFAULT_OUT_ROOT,
    snapshot_dir: str | Path = "data/snapshots",
) -> RunOutcome:
    as_of = as_of or date.today()
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(
        f"{source_run_id}{as_of}{notional}{mode}{sorted((etf_map or {}).items())}".encode()
    ).hexdigest()[:8]
    run_id = f"exe_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(
        f"执行版组合 {run_id}\n目标运行：{source_run_id}\n数据时点：{as_of}\n"
        f"执行本金：{notional:,.0f}\n",
        encoding="utf-8",
    )
    repository.save_research_run(
        run_id=run_id,
        run_type="execution_portfolio",
        status="running",
        strategy_id="execution",
        strategy_version=__version__,
        start_date=as_of.isoformat(),
        end_date=as_of.isoformat(),
        config_json=json.dumps(
            {
                "source_run_id": source_run_id,
                "notional": notional,
                "mode": mode,
                "etf_map": dict(etf_map or {}),
            },
            ensure_ascii=False,
        ),
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=latest_snapshot_id(snapshot_dir),
        code_version=__version__,
        log_path=str(log_path),
        started_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    try:
        portfolio = build_executed_portfolio(
            repository,
            source_run_id,
            as_of=as_of,
            notional=notional,
            etf_map=etf_map,
            mode=mode,
        )
        (out_dir / "execution_portfolio.json").write_text(
            json.dumps(portfolio.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        _write_weights(out_dir / "weights.csv", portfolio)
        (out_dir / "report.md").write_text(
            _render_report(run_id, portfolio), encoding="utf-8"
        )
        summary = {
            "source_run_id": source_run_id,
            "notional": notional,
            "mode": mode,
            "positions": len(portfolio.weights),
            "cash": portfolio.cash,
            "downgraded": len(portfolio.plan.moved),
            "dropped": len(portfolio.plan.dropped),
        }
        repository.update_research_run(
            run_id,
            status="completed",
            summary_json=json.dumps(summary, ensure_ascii=False),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(
                f"[OK] 执行版 {len(portfolio.weights)} 只，现金 {portfolio.cash:.2%}\n"
            )
        return RunOutcome(
            run_id=run_id,
            run_type="execution_portfolio",
            status="completed",
            out_dir=out_dir,
            summary=summary,
        )
    except Exception as exc:  # noqa: BLE001 - 失败必须落库并保留日志
        message = str(exc) or exc.__class__.__name__
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[FAIL] {message}\n")
        repository.update_research_run(
            run_id,
            status="failed",
            error_message=message,
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        return RunOutcome(
            run_id=run_id,
            run_type="execution_portfolio",
            status="failed",
            out_dir=out_dir,
            error=message,
        )


def _source_weights(record: Mapping[str, Any]) -> dict[str, float]:
    out_dir = Path(str(record["output_dir"]))
    if record.get("run_type") == "hybrid_portfolio":
        payload = json.loads((out_dir / "hybrid_portfolio.json").read_text(encoding="utf-8"))
        weights: dict[str, float] = {}
        for key in ("stock_weights", "a_fund_weights", "overseas_fund_weights"):
            for code, weight in (payload.get(key) or {}).items():
                value = float(weight or 0.0)
                if value > 0:
                    weights[str(code)] = value
        return weights
    frame = pd.read_csv(out_dir / "candidates.csv", encoding="utf-8-sig")
    if frame.empty or "weight" not in frame.columns:
        return {}
    return {
        str(row["instrument_id"]): float(row["weight"])
        for row in frame.to_dict("records")
        if float(row.get("weight") or 0.0) > 0
    }


def _metadata(
    repository: SqliteRepository, codes: set[str]
) -> tuple[dict[str, str], dict[str, str], set[str]]:
    names: dict[str, str] = {}
    instruments = repository.load_instruments()
    if not instruments.empty:
        names.update(
            {
                str(row["instrument_id"]): str(row["name"])
                for row in instruments.to_dict("records")
            }
        )
    funds_frame = repository.load_funds()
    funds: set[str] = set()
    if not funds_frame.empty:
        for row in funds_frame.to_dict("records"):
            code = str(row["fund_code"])
            funds.add(code)
            names.setdefault(code, str(row["name"]))
    tracks = {
        item.instrument_id: item.track_id
        for item in repository.load_track_memberships()
    }
    return (
        {code: names.get(code, code) for code in codes},
        {code: tracks.get(code, "") for code in codes},
        funds,
    )


def _fund_name(repository: SqliteRepository, code: str) -> str:
    funds = repository.load_funds()
    if funds.empty:
        return code
    for row in funds.to_dict("records"):
        if str(row["fund_code"]) == code:
            return str(row["name"])
    return code


def _price_map(
    repository: SqliteRepository, as_of: date, codes: set[str]
) -> dict[str, float]:
    prices = repository.load_latest_prices(as_of)
    mapping: dict[str, float] = {}
    if not prices.empty:
        for row in prices.to_dict("records"):
            close = row["close"]
            if close is not None and not pd.isna(close):
                mapping[str(row["instrument_id"])] = float(close)
    for code in sorted(codes - set(mapping)):
        frame = repository.load_fund_prices(fund_code=code, end=as_of)
        if not frame.empty:
            close = frame.iloc[-1]["close"]
            if close is not None and not pd.isna(close):
                mapping[code] = float(close)
                continue
        nav = repository.load_fund_nav(fund_code=code, end=as_of)
        if nav.empty:
            continue
        row = nav.iloc[-1]
        value = row.get("unit_nav")
        if value is None or pd.isna(value):
            value = row.get("accum_nav")
        if value is None or pd.isna(value):
            continue
        mapping[code] = float(value)
    return mapping


def _write_weights(path: Path, portfolio: ExecutedPortfolio) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["instrument_id", "name", "asset_type", "track_id", "weight"])
        for code in sorted(portfolio.weights, key=lambda item: -portfolio.weights[item]):
            writer.writerow(
                [
                    code,
                    portfolio.names.get(code, code),
                    portfolio.asset_types.get(code, "股票"),
                    portfolio.tracks.get(code, ""),
                    f"{portfolio.weights[code]:.6f}",
                ]
            )


def _render_report(run_id: str, portfolio: ExecutedPortfolio) -> str:
    lines = [
        f"# 执行版组合（{run_id}）",
        "",
        f"- 目标运行：`{portfolio.source_run_id}`",
        f"- 数据时点：{portfolio.as_of}　执行本金：{portfolio.notional:,.0f}",
        f"- 持仓 {len(portfolio.weights)} 只，现金 {portfolio.cash:.2%}",
        f"- 降级个股 {len(portfolio.plan.moved)} 只，转现金 {len(portfolio.plan.dropped)} 只",
        "",
        "## 目标权重",
        "",
        "| 代码 | 名称 | 类型 | 赛道 | 权重 |",
        "|---|---|---|---|---:|",
    ]
    for code in sorted(portfolio.weights, key=lambda item: -portfolio.weights[item]):
        lines.append(
            f"| {code} | {portfolio.names.get(code, code)} | "
            f"{portfolio.asset_types.get(code, '股票')} | "
            f"{portfolio.tracks.get(code) or '—'} | {portfolio.weights[code]:.2%} |"
        )
    if portfolio.plan.moved:
        lines.extend(["", "## 降级承接", ""])
        for code, fund_code in sorted(portfolio.plan.moved.items()):
            lines.append(f"- {code} → {fund_code}")
    if portfolio.plan.dropped:
        lines.extend(["", "## 转现金", ""])
        for code, weight in sorted(portfolio.plan.dropped.items()):
            lines.append(f"- {code}：{weight:.2%}")
    lines.extend(["", "## 口径与局限", ""])
    lines.extend(f"- {item}" for item in portfolio.caveats)
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "CAVEATS",
    "DEFAULT_OUT_ROOT",
    "ETF_FIRST_CAVEAT",
    "EXECUTION_MODES",
    "ExecutedPortfolio",
    "TARGET_RUN_TYPES",
    "build_executed_portfolio",
    "run_execution_and_archive",
]
