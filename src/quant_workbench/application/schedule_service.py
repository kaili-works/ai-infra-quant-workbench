"""定期运行计划（M4-4G 运行闭环）。

只负责计划状态、交易日判断和编排；不内置常驻进程，定时由 Windows 任务计划
或手动调用 CLI 触发。数据未更新时拒绝生成新报告，避免旧数据冒充新结论。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from ..data.repositories.sqlite_repo import SqliteRepository
from ..domain.strategy import ConfigError
from ..infrastructure.config import load_strategy_config
from .risk_service import run_risk_and_archive
from .run_service import execute_selection_run
from .tracking_service import run_tracking_and_archive


@dataclass(frozen=True)
class PlanDefinition:
    plan_id: str
    label: str
    report_type: str


PLANS: tuple[PlanDefinition, ...] = (
    PlanDefinition("daily", "每日简报", "daily"),
    PlanDefinition("weekly", "周度复盘", "weekly"),
    PlanDefinition("rebalance", "调仓专项", "rebalance"),
)


@dataclass
class PlanStatus:
    plan_id: str
    label: str
    report_type: str
    due: bool
    reason: str
    trade_date: str
    next_due: str
    last_success: str
    last_status: str
    last_run_id: str
    data_cutoff: str
    error_message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "label": self.label,
            "report_type": self.report_type,
            "due": self.due,
            "reason": self.reason,
            "trade_date": self.trade_date,
            "next_due": self.next_due,
            "last_success": self.last_success,
            "last_status": self.last_status,
            "last_run_id": self.last_run_id,
            "data_cutoff": self.data_cutoff,
            "error_message": self.error_message,
        }


def plan_statuses(
    repository: SqliteRepository, as_of: date | None = None
) -> list[PlanStatus]:
    as_of = as_of or date.today()
    for plan in PLANS:
        repository.upsert_schedule_plan(plan.plan_id, plan.report_type)
    plans = {
        str(row["plan_id"]): row for row in repository.load_schedule_plans().to_dict("records")
    }
    trade_dates = repository.load_trade_dates()
    dates = (
        [str(item) for item in trade_dates["trade_date"].tolist()]
        if not trade_dates.empty
        else []
    )
    eligible = [item for item in dates if item <= as_of.isoformat()]
    latest_trade = eligible[-1] if eligible else ""
    is_trade_day = latest_trade == as_of.isoformat()

    statuses: list[PlanStatus] = []
    for plan in PLANS:
        row = plans.get(plan.plan_id, {})
        last_success = str(row.get("last_success") or "")[:10]
        last_status = str(row.get("last_status") or "")
        last_run_id = str(row.get("last_run_id") or "")
        data_cutoff = str(row.get("data_cutoff") or "")
        error_message = str(row.get("error_message") or "")

        if not is_trade_day:
            due, reason = False, "数据时点不是交易日或行情尚未更新"
        elif plan.plan_id == "daily":
            due = last_success != as_of.isoformat()
            reason = "今日未运行" if due else "今日已运行"
        elif plan.plan_id == "weekly":
            due = _iso_week(last_success) != _iso_week(as_of.isoformat())
            reason = "本周未运行" if due else "本周已运行"
        else:
            quarter_end = pd.Timestamp(as_of).to_period("Q").end_time.date()
            same_quarter = _quarter_key(last_success) == _quarter_key(as_of.isoformat())
            within_window = as_of >= quarter_end - timedelta(days=7) or as_of > quarter_end
            due = not same_quarter and within_window
            if due:
                reason = "季度末未运行"
            elif same_quarter:
                reason = "本季度已运行"
            else:
                reason = "未到季度末"

        next_due = _next_due_text(plan.plan_id, as_of)
        statuses.append(
            PlanStatus(
                plan_id=plan.plan_id,
                label=plan.label,
                report_type=plan.report_type,
                due=due,
                reason=reason,
                trade_date=latest_trade,
                next_due=next_due,
                last_success=last_success,
                last_status=last_status,
                last_run_id=last_run_id,
                data_cutoff=data_cutoff,
                error_message=error_message,
            )
        )
    return statuses


def run_plan(
    repository: SqliteRepository,
    plan_id: str,
    *,
    as_of: date | None = None,
    config_path: str | Path = "configs/default.yaml",
    if_due: bool = False,
    allow_stale: bool = False,
    include_risk: bool = True,
    selections_root: str | Path = "output/selections",
    tracking_root: str | Path = "output/tracking",
    risk_root: str | Path = "output/risk",
    snapshot_dir: str | Path = "data/snapshots",
) -> dict[str, Any]:
    as_of = as_of or date.today()
    definition = next((plan for plan in PLANS if plan.plan_id == plan_id), None)
    if definition is None:
        raise ValueError(f"未知计划：{plan_id}")
    status = next(
        item for item in plan_statuses(repository, as_of) if item.plan_id == plan_id
    )
    if if_due and not status.due:
        repository.record_schedule_attempt(
            plan_id,
            status="skipped",
            data_cutoff=status.data_cutoff,
            as_of=as_of,
        )
        return {"plan_id": plan_id, "status": "skipped", "reason": status.reason}

    price_date = status.trade_date
    if not price_date or (price_date < as_of.isoformat() and not allow_stale):
        message = (
            f"行情未更新：最新 {price_date or '无'}，数据时点 {as_of}；"
            "请先补行情或使用 --allow-stale 明确接受旧数据。"
        )
        repository.record_schedule_attempt(
            plan_id,
            status="failed",
            error=message,
            data_cutoff=price_date,
            as_of=as_of,
        )
        return {"plan_id": plan_id, "status": "failed", "error": message}

    profile = repository.load_tracking_profile("default")
    if profile is None:
        repository.upsert_tracking_profile(
            "default",
            name="默认跟踪",
            start_date=as_of,
            mode="hybrid",
            notional=1_000_000.0,
        )
        profile = repository.load_tracking_profile("default")
    if (
        profile is not None
        and str(profile.get("mode")) == "actual"
        and not repository.load_holding_events()
    ):
        message = "跟踪档案为真实持仓模式，但还没有录入持仓事件。"
        repository.record_schedule_attempt(
            plan_id,
            status="failed",
            error=message,
            data_cutoff=price_date,
            as_of=as_of,
        )
        return {"plan_id": plan_id, "status": "failed", "error": message}

    try:
        strategy = load_strategy_config(config_path)
    except ConfigError as exc:
        repository.record_schedule_attempt(
            plan_id,
            status="failed",
            error=str(exc),
            data_cutoff=price_date,
            as_of=as_of,
        )
        return {"plan_id": plan_id, "status": "failed", "error": str(exc)}

    selection = execute_selection_run(
        repository,
        strategy,
        as_of,
        selections_root,
        snapshot_dir=snapshot_dir,
        strategy_source=str(config_path),
    )
    if selection.status != "completed":
        message = selection.error or "选股失败"
        repository.record_schedule_attempt(
            plan_id,
            status="failed",
            error=message,
            data_cutoff=price_date,
            as_of=as_of,
        )
        return {"plan_id": plan_id, "status": "failed", "error": message}

    tracking = run_tracking_and_archive(
        repository,
        as_of=as_of,
        current_run_id=selection.run_id,
        report_type=definition.report_type,
        profile_id="default",
        apply_virtual=True,
        out_root=tracking_root,
        snapshot_dir=snapshot_dir,
    )
    if tracking.status != "completed":
        message = tracking.error or "调仓报告失败"
        repository.record_schedule_attempt(
            plan_id,
            status="failed",
            error=message,
            data_cutoff=price_date,
            as_of=as_of,
        )
        return {"plan_id": plan_id, "status": "failed", "error": message}

    risk_id = None
    if include_risk and definition.report_type in {"daily", "weekly"}:
        risk = run_risk_and_archive(
            repository, as_of=as_of, out_root=risk_root, snapshot_dir=snapshot_dir
        )
        if risk.status == "completed":
            risk_id = risk.run_id

    repository.record_schedule_attempt(
        plan_id,
        status="success",
        run_id=tracking.run_id,
        data_cutoff=price_date,
        success=True,
        as_of=as_of,
    )
    return {
        "plan_id": plan_id,
        "status": "success",
        "selection_run_id": selection.run_id,
        "tracking_run_id": tracking.run_id,
        "risk_run_id": risk_id,
        "data_cutoff": price_date,
    }


def _iso_week(value: str) -> tuple[int, int] | None:
    if not value:
        return None
    try:
        day = date.fromisoformat(value[:10])
    except ValueError:
        return None
    iso = day.isocalendar()
    return iso.year, iso.week


def _quarter_key(value: str) -> tuple[int, int] | None:
    if not value:
        return None
    try:
        day = date.fromisoformat(value[:10])
    except ValueError:
        return None
    return day.year, (day.month - 1) // 3 + 1


def _next_due_text(plan_id: str, as_of: date) -> str:
    if plan_id == "daily":
        return "下一交易日收盘后"
    if plan_id == "weekly":
        return "本周最后一个交易日"
    quarter_end = pd.Timestamp(as_of).to_period("Q").end_time.date()
    return quarter_end.isoformat()


__all__ = ["PLANS", "PlanDefinition", "PlanStatus", "plan_statuses", "run_plan"]
