"""历史阶段与假设情景压力测试（M4-4C）。

历史阶段使用已保存回测净值切片；假设情景只对当前目标权重施加冲击，
两者在报告和页面中分区展示，不把假设结果伪装成真实历史。
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from .. import __version__
from ..data.repositories.sqlite_repo import SqliteRepository
from ..domain.performance import max_drawdown, total_return
from .run_service import RunOutcome, latest_snapshot_id

HISTORICAL_EPISODES: tuple[tuple[str, date, date], ...] = (
    ("核心资产回调", date(2021, 2, 18), date(2021, 3, 9)),
    ("成长股杀估值", date(2022, 1, 4), date(2022, 4, 26)),
    ("二次探底", date(2022, 8, 1), date(2022, 10, 31)),
    ("小微盘流动性冲击", date(2024, 1, 2), date(2024, 2, 5)),
    ("外部关税冲击", date(2025, 4, 1), date(2025, 4, 30)),
)

DEFAULT_SCENARIOS: tuple[tuple[str, dict[str, float]], ...] = (
    (
        "AI 主题回撤",
        {
            "semiconductor_equipment": -0.40,
            "optical_module": -0.35,
            "idc_compute": -0.30,
            "power_cooling": -0.25,
        },
    ),
    (
        "流动性冲击",
        {
            "semiconductor_equipment": -0.20,
            "optical_module": -0.20,
            "idc_compute": -0.20,
            "power_cooling": -0.20,
        },
    ),
    (
        "温和调整",
        {
            "semiconductor_equipment": -0.10,
            "optical_module": -0.10,
            "idc_compute": -0.10,
            "power_cooling": -0.10,
        },
    ),
)


@dataclass
class StressResult:
    backtest_run_id: str
    selection_run_id: str
    historical: list[dict[str, Any]] = field(default_factory=list)
    var: dict[str, Any] = field(default_factory=dict)
    exposures: dict[str, float] = field(default_factory=dict)
    scenarios: list[dict[str, Any]] = field(default_factory=list)
    caveats: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "backtest_run_id": self.backtest_run_id,
            "selection_run_id": self.selection_run_id,
            "historical": self.historical,
            "var": self.var,
            "exposures": self.exposures,
            "scenarios": self.scenarios,
            "caveats": self.caveats,
        }


def run_stress(
    nav: dict[date, float],
    benchmark_nav: dict[date, float],
    exposures: dict[str, float],
    *,
    backtest_run_id: str,
    selection_run_id: str,
    confidence: float = 0.95,
    custom_shocks: dict[str, float] | None = None,
) -> StressResult:
    if len(nav) < 3:
        raise ValueError("净值序列过短，无法做压力测试")
    historical = _historical_episodes(nav, benchmark_nav)
    var = _var_cvar(nav, confidence)
    scenarios = _scenarios(exposures, custom_shocks)
    caveats = [
        "历史阶段使用已保存回测净值的实际区间切片，与假设情景分开展示。",
        "假设情景是对当前目标权重施加一次性冲击，未建模相关性、流动性和冲击后的调仓。",
        "VaR/CVaR 基于历史日收益或正态假设，不代表最大可能损失；尾部样本有限。",
        "压力结果用于风险检查，不构成交易建议，也不改写策略权重。",
    ]
    return StressResult(
        backtest_run_id=backtest_run_id,
        selection_run_id=selection_run_id,
        historical=historical,
        var=var,
        exposures=exposures,
        scenarios=scenarios,
        caveats=caveats,
    )


def run_stress_and_archive(
    repository: SqliteRepository,
    *,
    backtest_run_id: str,
    selection_run_id: str,
    out_root: str | Path = "output/stress",
    confidence: float = 0.95,
    custom_shocks: dict[str, float] | None = None,
    snapshot_dir: str | Path = "data/snapshots",
) -> RunOutcome:
    backtest = repository.load_research_run(backtest_run_id)
    selection = repository.load_research_run(selection_run_id)
    if backtest is None:
        raise ValueError(f"回测运行不存在：{backtest_run_id}")
    if selection is None:
        raise ValueError(f"选股运行不存在：{selection_run_id}")
    backtest_dir = Path(backtest["output_dir"])
    selection_dir = Path(selection["output_dir"])
    nav = _read_nav(backtest_dir / "nav.csv")
    benchmark = _read_nav(backtest_dir / "benchmark.csv")
    exposures = _exposures(selection_dir / "candidates.csv")

    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")[:-3]
    digest = hashlib.sha256(
        f"{backtest_run_id}{selection_run_id}{confidence}{custom_shocks}".encode()
    ).hexdigest()[:8]
    run_id = f"stress_{stamp}_{digest}"
    out_dir = Path(out_root) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    log_path.write_text(
        f"压力测试 {run_id}\n回测运行 {backtest_run_id}\n选股运行 {selection_run_id}\n",
        encoding="utf-8",
    )
    snapshot_id = latest_snapshot_id(snapshot_dir)
    repository.save_research_run(
        run_id=run_id,
        run_type="stress",
        status="running",
        strategy_id=backtest.get("strategy_id") or "",
        strategy_version=backtest.get("strategy_version") or "",
        start_date=backtest.get("start_date") or "",
        end_date=backtest.get("end_date") or "",
        config_json=backtest.get("config_json") or "{}",
        summary_json="{}",
        output_dir=str(out_dir),
        data_snapshot_id=snapshot_id,
        code_version=__version__,
        log_path=str(log_path),
        started_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    try:
        result = run_stress(
            nav,
            benchmark,
            exposures,
            backtest_run_id=backtest_run_id,
            selection_run_id=selection_run_id,
            confidence=confidence,
            custom_shocks=custom_shocks,
        )
        (out_dir / "stress.json").write_text(
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        from .quality_report import render_stress_report

        (out_dir / "report.md").write_text(
            render_stress_report(result), encoding="utf-8"
        )
        worst = min(
            result.scenarios, key=lambda item: item["impact"], default=None
        )
        summary = {
            "historical_episodes": len(result.historical),
            "var": result.var.get("historical_var"),
            "cvar": result.var.get("historical_cvar"),
            "worst_scenario": worst["name"] if worst else None,
            "worst_impact": worst["impact"] if worst else None,
        }
        repository.update_research_run(
            run_id,
            status="completed",
            summary_json=json.dumps(summary, ensure_ascii=False),
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        return RunOutcome(
            run_id=run_id,
            run_type="stress",
            status="completed",
            out_dir=out_dir,
            summary=summary,
        )
    except Exception as exc:  # noqa: BLE001 - 运行失败必须落库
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
            run_type="stress",
            status="failed",
            out_dir=out_dir,
            error=message,
        )


def _read_nav(path: Path) -> dict[date, float]:
    if not path.is_file():
        raise ValueError(f"净值文件不存在：{path}")
    frame = pd.read_csv(path, encoding="utf-8-sig")
    if frame.empty:
        raise ValueError(f"净值文件为空：{path}")
    return {
        date.fromisoformat(str(row["date"])[:10]): float(row["nav"])
        for row in frame.to_dict("records")
    }


def _exposures(path: Path) -> dict[str, float]:
    if not path.is_file():
        raise ValueError(f"候选池文件不存在：{path}")
    frame = pd.read_csv(path, encoding="utf-8-sig")
    if "track_id" not in frame.columns or "weight" not in frame.columns:
        raise ValueError("候选池缺少 track_id 或 weight 列")
    exposures: dict[str, float] = {}
    for row in frame.to_dict("records"):
        track = row.get("track_id")
        if not track:
            continue
        exposures[track] = exposures.get(track, 0.0) + float(row["weight"] or 0.0)
    invested = sum(exposures.values())
    if invested < 1.0:
        exposures["cash"] = max(0.0, 1.0 - invested)
    return exposures


def _historical_episodes(
    nav: dict[date, float], benchmark_nav: dict[date, float]
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    days = sorted(nav)
    for name, start, end in HISTORICAL_EPISODES:
        window = [day for day in days if start <= day <= end]
        if len(window) < 5:
            continue
        sliced = {day: nav[day] for day in window}
        returns = [
            sliced[window[index]] / sliced[window[index - 1]] - 1.0
            for index in range(1, len(window))
            if sliced[window[index - 1]] > 0
        ]
        benchmark_window = [day for day in sorted(benchmark_nav) if start <= day <= end]
        benchmark_return = None
        if len(benchmark_window) >= 2:
            first, last = benchmark_window[0], benchmark_window[-1]
            if benchmark_nav[first] > 0:
                benchmark_return = benchmark_nav[last] / benchmark_nav[first] - 1.0
        rows.append(
            {
                "name": name,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "return": total_return(sliced),
                "max_drawdown": max_drawdown(sliced),
                "volatility": (
                    statistics.stdev(returns) * math.sqrt(252) if len(returns) > 1 else None
                ),
                "benchmark_return": benchmark_return,
                "recovery_days": _recovery_days(nav, window),
                "observations": len(window),
            }
        )
    return rows


def _recovery_days(nav: dict[date, float], window: list[date]) -> int | None:
    days = sorted(nav)
    sliced = [nav[day] for day in window]
    running_peak = sliced[0]
    trough_value = sliced[0]
    trough_index = 0
    peak_before_trough = sliced[0]
    for index, value in enumerate(sliced):
        if value > running_peak:
            running_peak = value
        if value < trough_value:
            trough_value = value
            trough_index = index
            peak_before_trough = running_peak
    if trough_index == 0:
        return 0
    after = days[days.index(window[trough_index]) :]
    for offset, day in enumerate(after):
        if nav[day] >= peak_before_trough:
            return offset
    return None


def _var_cvar(nav: dict[date, float], confidence: float) -> dict[str, Any]:
    days = sorted(nav)
    returns = [
        nav[days[index]] / nav[days[index - 1]] - 1.0
        for index in range(1, len(days))
        if nav[days[index - 1]] > 0
    ]
    if len(returns) < 20:
        raise ValueError("日收益样本不足 20 个，无法估计 VaR")
    ordered = sorted(returns)
    tail_index = max(0, int((1.0 - confidence) * len(ordered)) - 1)
    threshold = ordered[tail_index]
    tail = [value for value in ordered if value <= threshold]
    historical_var = -threshold
    historical_cvar = -statistics.mean(tail) if tail else None

    mean = statistics.mean(returns)
    std = statistics.stdev(returns)
    z_value = statistics.NormalDist().inv_cdf(confidence)
    normal_var = -(mean - z_value * std)
    phi = math.exp(-0.5 * z_value**2) / math.sqrt(2 * math.pi)
    normal_cvar = -(mean - std * phi / (1.0 - confidence))
    return {
        "confidence": confidence,
        "observations": len(returns),
        "start": days[0].isoformat(),
        "end": days[-1].isoformat(),
        "historical_var": historical_var,
        "historical_cvar": historical_cvar,
        "normal_var": normal_var,
        "normal_cvar": normal_cvar,
        "method": "历史模拟与正态假设并列展示，口径见报告",
    }


def _scenarios(
    exposures: dict[str, float], custom_shocks: dict[str, float] | None
) -> list[dict[str, Any]]:
    definitions = list(DEFAULT_SCENARIOS)
    if custom_shocks:
        definitions.append(("自定义情景", dict(custom_shocks)))
    rows: list[dict[str, Any]] = []
    for name, shocks in definitions:
        impact = sum(
            exposures.get(track, 0.0) * shock for track, shock in shocks.items()
        )
        rows.append({"name": name, "shocks": shocks, "impact": impact})
    return rows


__all__ = [
    "DEFAULT_SCENARIOS",
    "HISTORICAL_EPISODES",
    "StressResult",
    "run_stress",
    "run_stress_and_archive",
]
