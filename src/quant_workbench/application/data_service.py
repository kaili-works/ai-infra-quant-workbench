"""行情补齐服务：供页面和计划运行前自动更新赛道成员日线。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from ..data.adapters.baostock_adapter import BaostockAdapter
from ..data.adapters.base import RawStore
from ..data.repositories.sqlite_repo import SqliteRepository


@dataclass(frozen=True)
class PriceSyncResult:
    start: date
    end: date
    total: int
    ok: int
    rows: int
    skipped: int
    failures: list[str] = field(default_factory=list)

    @property
    def failed(self) -> int:
        return len(self.failures)


def sync_recent_prices(
    repository: SqliteRepository,
    symbols: Sequence[str],
    start: date,
    end: date,
    *,
    raw_dir: str | Path = "data/raw",
    min_interval: float = 0.05,
    progress: Callable[[int, int], None] | None = None,
) -> PriceSyncResult:
    """用 baostock 补齐指定标的在 start~end 的日线，并更新 sync_state 水位。"""
    unique = sorted({item for item in symbols if item})
    if not unique or start > end:
        return PriceSyncResult(
            start=start, end=end, total=len(unique), ok=0, rows=0, skipped=0
        )

    adapter = BaostockAdapter(
        raw_store=RawStore(Path(raw_dir)), min_interval=min_interval
    )
    ok_ids: list[str] = []
    failures: list[str] = []
    rows = 0
    skipped = 0
    for index, batch in enumerate(
        adapter.iter_daily_bars(unique, start, end), start=1
    ):
        if batch.error:
            failures.append(batch.instrument_id)
        else:
            ok_ids.append(batch.instrument_id)
            skipped += batch.skipped
            if batch.bars:
                rows += repository.upsert_prices(batch.bars)
        if progress is not None:
            progress(index, len(unique))

    if ok_ids:
        repository.mark_synced("prices", ok_ids, end.isoformat())
    return PriceSyncResult(
        start=start,
        end=end,
        total=len(unique),
        ok=len(ok_ids),
        rows=rows,
        skipped=skipped,
        failures=failures,
    )


__all__ = ["PriceSyncResult", "sync_recent_prices"]
