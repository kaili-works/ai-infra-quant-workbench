"""SQLite 仓储：业务元数据的唯一可写事实源（ADR-002）。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from ..schemas.actions import AdjustFactor, CorporateAction
from ..schemas.disclosure import DisclosureRecord
from ..schemas.fundamentals import FundamentalRecord
from ..schemas.funds import FundFee, FundHolding, FundInfo, FundNav, FundPrice
from ..schemas.fx import FxRate
from ..schemas.instruments import Instrument
from ..schemas.prices import PriceBar
from ..schemas.risk import EventRecord, RiskNote
from ...domain.holdings import HoldingEvent
from ...domain.prosperity import ProsperityNote
from ...domain.selection.candidates import Segment
from ...domain.selection.membership import TrackMembership

SCHEMA_VERSION = "1"

_DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS instrument (
    instrument_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    exchange TEXT NOT NULL,
    asset_type TEXT NOT NULL,
    currency TEXT NOT NULL,
    list_date TEXT,
    delist_date TEXT,
    status TEXT NOT NULL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS disclosure_date (
    instrument_id TEXT NOT NULL,
    report_period TEXT NOT NULL,
    actual_disclosure TEXT,
    first_scheduled TEXT,
    schedule_changes INTEGER NOT NULL,
    available_datetime TEXT,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (instrument_id, report_period)
);

CREATE TABLE IF NOT EXISTS price_daily (
    instrument_id TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    preclose REAL,
    volume REAL NOT NULL,
    amount REAL NOT NULL,
    is_st INTEGER NOT NULL,
    trade_status TEXT NOT NULL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (instrument_id, trade_date)
);

CREATE INDEX IF NOT EXISTS idx_price_daily_date ON price_daily(trade_date);

CREATE TABLE IF NOT EXISTS fundamental_record (
    instrument_id TEXT NOT NULL,
    report_period TEXT NOT NULL,
    metric TEXT NOT NULL,
    value REAL NOT NULL,
    unit TEXT NOT NULL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (instrument_id, report_period, metric)
);

CREATE INDEX IF NOT EXISTS idx_fundamental_period ON fundamental_record(report_period, metric);

CREATE TABLE IF NOT EXISTS corporate_action (
    instrument_id TEXT NOT NULL,
    ex_date TEXT NOT NULL,
    report_period TEXT,
    record_date TEXT,
    announce_date TEXT,
    cash_per_share REAL NOT NULL,
    share_ratio REAL NOT NULL,
    plan_status TEXT NOT NULL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (instrument_id, ex_date)
);

CREATE INDEX IF NOT EXISTS idx_corporate_action_ex ON corporate_action(ex_date);

CREATE TABLE IF NOT EXISTS adjust_factor (
    instrument_id TEXT NOT NULL,
    action_date TEXT NOT NULL,
    fore_factor REAL,
    back_factor REAL,
    adjust_factor REAL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (instrument_id, action_date)
);

CREATE TABLE IF NOT EXISTS sync_state (
    dataset TEXT NOT NULL,
    instrument_id TEXT NOT NULL,
    watermark TEXT,
    synced_at TEXT NOT NULL,
    PRIMARY KEY (dataset, instrument_id)
);

CREATE TABLE IF NOT EXISTS track_membership (
    instrument_id TEXT NOT NULL,
    track_id TEXT NOT NULL,
    tier TEXT NOT NULL,
    business_exposure REAL NOT NULL,
    confidence REAL NOT NULL,
    source TEXT NOT NULL,
    valid_from TEXT,
    valid_to TEXT,
    evidence TEXT NOT NULL DEFAULT '',
    evidence_date TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (instrument_id, track_id)
);

CREATE TABLE IF NOT EXISTS business_segment (
    instrument_id TEXT NOT NULL,
    report_date TEXT NOT NULL,
    category TEXT NOT NULL,
    segment_name TEXT NOT NULL,
    revenue_ratio REAL NOT NULL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (instrument_id, report_date, category, segment_name)
);

CREATE TABLE IF NOT EXISTS track_membership_history (
    instrument_id TEXT NOT NULL,
    track_id TEXT NOT NULL,
    tier TEXT NOT NULL,
    business_exposure REAL NOT NULL,
    confidence REAL NOT NULL,
    source TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_to TEXT,
    evidence TEXT NOT NULL DEFAULT '',
    evidence_date TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (instrument_id, track_id, valid_from)
);

CREATE TABLE IF NOT EXISTS fx_rate (
    pair TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    rate REAL NOT NULL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (pair, trade_date)
);

CREATE TABLE IF NOT EXISTS benchmark_daily (
    benchmark_code TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    close REAL NOT NULL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (benchmark_code, trade_date)
);

CREATE TABLE IF NOT EXISTS holding_event (
    event_id TEXT PRIMARY KEY,
    instrument_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    event_date TEXT NOT NULL,
    quantity REAL NOT NULL,
    price REAL NOT NULL,
    fee REAL NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    batch_id TEXT,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_holding_event_date ON holding_event(event_date);
CREATE INDEX IF NOT EXISTS idx_holding_event_instrument
    ON holding_event(instrument_id, event_date);

CREATE TABLE IF NOT EXISTS prosperity_note (
    note_id TEXT PRIMARY KEY,
    track_id TEXT NOT NULL,
    item TEXT NOT NULL,
    value REAL,
    unit TEXT NOT NULL DEFAULT '',
    as_of TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_prosperity_note_track
    ON prosperity_note(track_id, as_of);

CREATE TABLE IF NOT EXISTS fund (
    fund_code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    fund_type TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fund_holding (
    fund_code TEXT NOT NULL,
    report_period TEXT NOT NULL,
    quarter_label TEXT NOT NULL,
    instrument_id TEXT NOT NULL,
    stock_name TEXT NOT NULL DEFAULT '',
    weight REAL NOT NULL,
    shares REAL,
    market_value REAL,
    available_date TEXT NOT NULL,
    disclosure_kind TEXT NOT NULL,
    is_global INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (fund_code, report_period, instrument_id)
);

CREATE INDEX IF NOT EXISTS idx_fund_holding_date
    ON fund_holding(available_date, fund_code);

CREATE TABLE IF NOT EXISTS fund_nav (
    fund_code TEXT NOT NULL,
    nav_date TEXT NOT NULL,
    unit_nav REAL NOT NULL,
    accum_nav REAL,
    daily_return REAL,
    purchase_status TEXT NOT NULL DEFAULT '',
    redemption_status TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (fund_code, nav_date)
);

CREATE INDEX IF NOT EXISTS idx_fund_nav_date
    ON fund_nav(nav_date, fund_code);

CREATE TABLE IF NOT EXISTS fund_price (
    fund_code TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume REAL,
    amount REAL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (fund_code, trade_date)
);

CREATE INDEX IF NOT EXISTS idx_fund_price_date
    ON fund_price(trade_date, fund_code);

CREATE TABLE IF NOT EXISTS fund_fee (
    fund_code TEXT NOT NULL,
    fee_type TEXT NOT NULL,
    item TEXT NOT NULL,
    condition TEXT NOT NULL DEFAULT '',
    rate REAL,
    rate_text TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (fund_code, fee_type, item, condition)
);

CREATE TABLE IF NOT EXISTS risk_note (
    note_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    track_id TEXT NOT NULL DEFAULT '',
    theme TEXT NOT NULL,
    score REAL NOT NULL,
    direction INTEGER NOT NULL DEFAULT 0,
    as_of TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    evidence TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_record (
    event_id TEXT PRIMARY KEY,
    event_date TEXT NOT NULL,
    event_type TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    related_instruments TEXT NOT NULL DEFAULT '',
    level TEXT NOT NULL DEFAULT 'info',
    reviewed INTEGER NOT NULL DEFAULT 0,
    fetched_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_event_record_date
    ON event_record(event_date, reviewed);

CREATE TABLE IF NOT EXISTS benchmark_nav (
    benchmark_code TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    nav REAL NOT NULL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (benchmark_code, trade_date)
);

CREATE TABLE IF NOT EXISTS tracking_profile (
    profile_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    start_date TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'hybrid',
    notional REAL NOT NULL DEFAULT 1000000,
    last_run_id TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tracking_position (
    profile_id TEXT NOT NULL,
    instrument_id TEXT NOT NULL,
    weight REAL NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, instrument_id)
);

CREATE TABLE IF NOT EXISTS report_schedule (
    plan_id TEXT PRIMARY KEY,
    report_type TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_attempt TEXT,
    last_success TEXT,
    last_run_id TEXT,
    last_status TEXT,
    data_cutoff TEXT,
    error_message TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS research_run (
    run_id TEXT PRIMARY KEY,
    run_type TEXT NOT NULL,
    status TEXT NOT NULL,
    strategy_id TEXT,
    strategy_version TEXT,
    start_date TEXT,
    end_date TEXT,
    config_json TEXT,
    summary_json TEXT,
    output_dir TEXT,
    data_snapshot_id TEXT,
    code_version TEXT,
    log_path TEXT,
    error_message TEXT,
    started_at TEXT,
    finished_at TEXT,
    archived_at TEXT,
    created_at TEXT NOT NULL
);
"""

_UPSERT_INSTRUMENT = """INSERT INTO instrument (
    instrument_id, name, exchange, asset_type, currency,
    list_date, delist_date, status, source, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(instrument_id) DO UPDATE SET
    name=excluded.name,
    exchange=excluded.exchange,
    asset_type=excluded.asset_type,
    currency=excluded.currency,
    list_date=excluded.list_date,
    delist_date=excluded.delist_date,
    status=excluded.status,
    source=excluded.source,
    updated_at=excluded.updated_at
"""

_UPSERT_DISCLOSURE = """
INSERT INTO disclosure_date (
    instrument_id, report_period, actual_disclosure, first_scheduled,
    schedule_changes, available_datetime, source, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(instrument_id, report_period) DO UPDATE SET
    actual_disclosure=excluded.actual_disclosure,
    first_scheduled=excluded.first_scheduled,
    schedule_changes=excluded.schedule_changes,
    available_datetime=excluded.available_datetime,
    source=excluded.source,
    updated_at=excluded.updated_at
"""


_UPSERT_PRICE = """
INSERT INTO price_daily (
    instrument_id, trade_date, open, high, low, close, preclose,
    volume, amount, is_st, trade_status, source, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(instrument_id, trade_date) DO UPDATE SET
    open=excluded.open,
    high=excluded.high,
    low=excluded.low,
    close=excluded.close,
    preclose=excluded.preclose,
    volume=excluded.volume,
    amount=excluded.amount,
    is_st=excluded.is_st,
    trade_status=excluded.trade_status,
    source=excluded.source,
    updated_at=excluded.updated_at
"""


_UPSERT_FUNDAMENTAL = """
INSERT INTO fundamental_record (
    instrument_id, report_period, metric, value, unit, source, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(instrument_id, report_period, metric) DO UPDATE SET
    value=excluded.value,
    unit=excluded.unit,
    source=excluded.source,
    updated_at=excluded.updated_at
"""


_UPSERT_CORPORATE_ACTION = """
INSERT INTO corporate_action (
    instrument_id, ex_date, report_period, record_date, announce_date,
    cash_per_share, share_ratio, plan_status, source, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(instrument_id, ex_date) DO UPDATE SET
    report_period=excluded.report_period,
    record_date=excluded.record_date,
    announce_date=excluded.announce_date,
    cash_per_share=excluded.cash_per_share,
    share_ratio=excluded.share_ratio,
    plan_status=excluded.plan_status,
    source=excluded.source,
    updated_at=excluded.updated_at
"""

_UPSERT_ADJUST_FACTOR = """
INSERT INTO adjust_factor (
    instrument_id, action_date, fore_factor, back_factor, adjust_factor, source, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(instrument_id, action_date) DO UPDATE SET
    fore_factor=excluded.fore_factor,
    back_factor=excluded.back_factor,
    adjust_factor=excluded.adjust_factor,
    source=excluded.source,
    updated_at=excluded.updated_at
"""


_UPSERT_SYNC = """
INSERT INTO sync_state (dataset, instrument_id, watermark, synced_at)
VALUES (?, ?, ?, ?)
ON CONFLICT(dataset, instrument_id) DO UPDATE SET
    watermark=excluded.watermark,
    synced_at=excluded.synced_at
"""


_UPSERT_BENCHMARK = """
INSERT INTO benchmark_daily (benchmark_code, trade_date, close, source, updated_at)
VALUES (?, ?, ?, ?, ?)
ON CONFLICT(benchmark_code, trade_date) DO UPDATE SET
    close=excluded.close,
    source=excluded.source,
    updated_at=excluded.updated_at
"""


_UPSERT_MEMBERSHIP = """
INSERT INTO track_membership (
    instrument_id, track_id, tier, business_exposure, confidence,
    source, valid_from, valid_to, evidence, evidence_date, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(instrument_id, track_id) DO UPDATE SET
    tier=excluded.tier,
    business_exposure=excluded.business_exposure,
    confidence=excluded.confidence,
    source=excluded.source,
    valid_from=excluded.valid_from,
    valid_to=excluded.valid_to,
    evidence=excluded.evidence,
    evidence_date=excluded.evidence_date,
    updated_at=excluded.updated_at
"""


_UPSERT_MEMBERSHIP_HISTORY = """
INSERT INTO track_membership_history (
    instrument_id, track_id, tier, business_exposure, confidence,
    source, valid_from, valid_to, evidence, evidence_date, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(instrument_id, track_id, valid_from) DO UPDATE SET
    tier=excluded.tier,
    business_exposure=excluded.business_exposure,
    confidence=excluded.confidence,
    source=excluded.source,
    valid_to=excluded.valid_to,
    evidence=excluded.evidence,
    evidence_date=excluded.evidence_date,
    updated_at=excluded.updated_at
"""


_UPSERT_BUSINESS_SEGMENT = """
INSERT INTO business_segment (
    instrument_id, report_date, category, segment_name, revenue_ratio, source, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(instrument_id, report_date, category, segment_name) DO UPDATE SET
    revenue_ratio=excluded.revenue_ratio,
    source=excluded.source,
    updated_at=excluded.updated_at
"""


_UPSERT_FX_RATE = """
INSERT INTO fx_rate (pair, trade_date, rate, source, updated_at)
VALUES (?, ?, ?, ?, ?)
ON CONFLICT(pair, trade_date) DO UPDATE SET
    rate=excluded.rate,
    source=excluded.source,
    updated_at=excluded.updated_at
"""


class SqliteRepository:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA busy_timeout=10000")
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def init_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(_DDL)
            connection.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                (SCHEMA_VERSION,),
            )
            self._ensure_column(
                connection, "track_membership", "evidence", "TEXT NOT NULL DEFAULT ''"
            )
            self._ensure_column(connection, "track_membership", "evidence_date", "TEXT")
            for column, ddl in (
                ("data_snapshot_id", "TEXT"),
                ("code_version", "TEXT"),
                ("log_path", "TEXT"),
                ("error_message", "TEXT"),
                ("started_at", "TEXT"),
                ("finished_at", "TEXT"),
                ("archived_at", "TEXT"),
            ):
                self._ensure_column(connection, "research_run", column, ddl)

    @staticmethod
    def _ensure_column(
        connection: sqlite3.Connection, table: str, column: str, ddl: str
    ) -> None:
        existing = {
            row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in existing:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def upsert_instruments(self, instruments: Sequence[Instrument]) -> int:
        stamp = _now()
        rows = [
            (
                item.instrument_id,
                item.name,
                item.exchange.value,
                item.asset_type.value,
                item.currency,
                item.list_date.isoformat() if item.list_date else None,
                item.delist_date.isoformat() if item.delist_date else None,
                item.status.value,
                item.source,
                stamp,
            )
            for item in instruments
        ]
        with self._connect() as connection:
            connection.executemany(_UPSERT_INSTRUMENT, rows)
        return len(rows)

    def upsert_disclosure(self, records: Sequence[DisclosureRecord]) -> int:
        stamp = _now()
        rows = [
            (
                item.instrument_id,
                item.report_period.isoformat(),
                item.actual_disclosure.isoformat() if item.actual_disclosure else None,
                item.first_scheduled.isoformat() if item.first_scheduled else None,
                item.schedule_changes,
                item.available_datetime.isoformat() if item.available_datetime else None,
                item.source,
                stamp,
            )
            for item in records
        ]
        with self._connect() as connection:
            connection.executemany(_UPSERT_DISCLOSURE, rows)
        return len(rows)

    def load_instruments(self) -> pd.DataFrame:
        return self._read("SELECT * FROM instrument ORDER BY instrument_id")

    def load_instrument_models(self) -> list[Instrument]:
        """读回模型时剥离审计列，避免 extra=forbid 误报。"""
        return instrument_models(self.load_instruments())

    def load_disclosure(self, report_period: str | None = None) -> pd.DataFrame:
        if report_period is None:
            return self._read("SELECT * FROM disclosure_date ORDER BY report_period, instrument_id")
        return self._read(
            "SELECT * FROM disclosure_date WHERE report_period = ? ORDER BY instrument_id",
            (report_period,),
        )

    def load_available_disclosure(self, as_of: datetime) -> pd.DataFrame:
        """只返回在给定信号时点已经可用的披露记录（FR-STOCK-004）。"""
        return self._read(
            "SELECT * FROM disclosure_date "
            "WHERE available_datetime IS NOT NULL AND available_datetime <= ? "
            "ORDER BY report_period, instrument_id",
            (as_of.isoformat(timespec="seconds"),),
        )

    def load_disclosure_models(self) -> list[DisclosureRecord]:
        return disclosure_models(self.load_disclosure())

    def upsert_prices(self, bars: Sequence[PriceBar]) -> int:
        if not bars:
            return 0
        stamp = _now()
        rows = [
            (
                bar.instrument_id,
                bar.trade_date.isoformat(),
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.preclose,
                bar.volume,
                bar.amount,
                int(bar.is_st),
                bar.trade_status,
                bar.source,
                stamp,
            )
            for bar in bars
        ]
        with self._connect() as connection:
            connection.executemany(_UPSERT_PRICE, rows)
        return len(rows)

    def load_prices(self, start: str | None = None, end: str | None = None) -> pd.DataFrame:
        sql = "SELECT * FROM price_daily"
        clauses: list[str] = []
        params: list[str] = []
        if start:
            clauses.append("trade_date >= ?")
            params.append(start)
        if end:
            clauses.append("trade_date <= ?")
            params.append(end)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY instrument_id, trade_date"
        return self._read(sql, tuple(params))

    def price_coverage(self) -> pd.DataFrame:
        return self._read(
            "SELECT instrument_id, COUNT(*) AS rows, MIN(trade_date) AS start_date, "
            "MAX(trade_date) AS end_date FROM price_daily GROUP BY instrument_id "
            "ORDER BY instrument_id"
        )

    def upsert_fundamentals(self, records: Sequence[FundamentalRecord]) -> int:
        if not records:
            return 0
        with self._connect() as connection:
            connection.executemany(_UPSERT_FUNDAMENTAL, [self._fundamental_row(item) for item in records])
        return len(records)

    def replace_fundamentals(self, report_period: str, records: Sequence[FundamentalRecord]) -> int:
        """按报告期整体替换，避免旧研究池或错误记录残留。"""
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM fundamental_record WHERE report_period = ?", (report_period,)
            )
            if records:
                connection.executemany(
                    _UPSERT_FUNDAMENTAL, [self._fundamental_row(item) for item in records]
                )
        return len(records)

    @staticmethod
    def _fundamental_row(item: FundamentalRecord) -> tuple:
        return (
            item.instrument_id,
            item.report_period.isoformat(),
            item.metric,
            item.value,
            item.unit,
            item.source,
            _now(),
        )

    def load_fundamentals(self, report_period: str | None = None) -> pd.DataFrame:
        if report_period is None:
            return self._read(
                "SELECT * FROM fundamental_record ORDER BY report_period, instrument_id, metric"
            )
        return self._read(
            "SELECT * FROM fundamental_record WHERE report_period = ? "
            "ORDER BY instrument_id, metric",
            (report_period,),
        )

    def fundamental_coverage(self) -> pd.DataFrame:
        return self._read(
            "SELECT report_period, COUNT(DISTINCT instrument_id) AS instruments, "
            "COUNT(*) AS rows FROM fundamental_record GROUP BY report_period "
            "ORDER BY report_period"
        )

    def replace_corporate_actions(
        self, report_period: str, records: Sequence[CorporateAction]
    ) -> int:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM corporate_action WHERE report_period = ?", (report_period,)
            )
            if records:
                connection.executemany(
                    _UPSERT_CORPORATE_ACTION, [_corporate_action_row(item) for item in records]
                )
        return len(records)

    def load_corporate_actions(self, report_period: str | None = None) -> pd.DataFrame:
        if report_period is None:
            return self._read("SELECT * FROM corporate_action ORDER BY ex_date, instrument_id")
        return self._read(
            "SELECT * FROM corporate_action WHERE report_period = ? ORDER BY ex_date, instrument_id",
            (report_period,),
        )

    def upsert_adjust_factors(self, records: Sequence[AdjustFactor]) -> int:
        if not records:
            return 0
        stamp = _now()
        rows = [
            (
                item.instrument_id,
                item.action_date.isoformat(),
                item.fore_factor,
                item.back_factor,
                item.adjust_factor,
                item.source,
                stamp,
            )
            for item in records
        ]
        with self._connect() as connection:
            connection.executemany(_UPSERT_ADJUST_FACTOR, rows)
        return len(rows)

    def load_adjust_factors(self) -> pd.DataFrame:
        return self._read("SELECT * FROM adjust_factor ORDER BY instrument_id, action_date")

    def upsert_benchmark_daily(self, code: str, bars: Sequence[tuple[date, float]], source: str) -> int:
        if not bars:
            return 0
        stamp = _now()
        rows = [(code, day.isoformat(), close, source, stamp) for day, close in bars]
        with self._connect() as connection:
            connection.executemany(_UPSERT_BENCHMARK, rows)
        return len(rows)

    def load_benchmark_daily(
        self, code: str, start: date | None = None, end: date | None = None
    ) -> pd.DataFrame:
        sql = "SELECT * FROM benchmark_daily WHERE benchmark_code = ?"
        params: list[str] = [code]
        if start is not None:
            sql += " AND trade_date >= ?"
            params.append(start.isoformat())
        if end is not None:
            sql += " AND trade_date <= ?"
            params.append(end.isoformat())
        sql += " ORDER BY trade_date"
        return self._read(sql, tuple(params))

    def append_holding_events(self, events: Sequence[HoldingEvent]) -> int:
        if not events:
            return 0
        rows = [
            (
                item.event_id,
                item.instrument_id,
                item.event_type,
                item.event_date.isoformat(),
                item.quantity,
                item.price,
                item.fee,
                item.note,
                item.batch_id,
                item.source,
                (item.created_at or datetime.now(UTC)).isoformat(timespec="seconds"),
            )
            for item in events
        ]
        with self._connect() as connection:
            connection.executemany(
                "INSERT INTO holding_event ("
                "event_id, instrument_id, event_type, event_date, quantity, price, fee, "
                "note, batch_id, source, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        return len(rows)

    def load_holding_events(self, instrument_id: str | None = None) -> list[HoldingEvent]:
        sql = "SELECT * FROM holding_event"
        params: tuple[str, ...] = ()
        if instrument_id:
            sql += " WHERE instrument_id = ?"
            params = (instrument_id,)
        sql += " ORDER BY event_date, created_at, event_id"
        frame = self._read(sql, params)
        if frame.empty:
            return []
        return [
            HoldingEvent.model_validate(row) for row in frame.to_dict("records")
        ]

    def replace_benchmark_nav(
        self, code: str, series: Sequence[tuple[date, float]], source: str
    ) -> int:
        stamp = _now()
        rows = [(code, day.isoformat(), nav, source, stamp) for day, nav in series]
        with self._connect() as connection:
            connection.execute("DELETE FROM benchmark_nav WHERE benchmark_code = ?", (code,))
            if rows:
                connection.executemany(
                    "INSERT INTO benchmark_nav ("
                    "benchmark_code, trade_date, nav, source, updated_at"
                    ") VALUES (?, ?, ?, ?, ?)",
                    rows,
                )
        return len(rows)

    def load_benchmark_nav(
        self, code: str, start: date | None = None, end: date | None = None
    ) -> pd.DataFrame:
        sql = "SELECT * FROM benchmark_nav WHERE benchmark_code = ?"
        params: list[str] = [code]
        if start is not None:
            sql += " AND trade_date >= ?"
            params.append(start.isoformat())
        if end is not None:
            sql += " AND trade_date <= ?"
            params.append(end.isoformat())
        sql += " ORDER BY trade_date"
        return self._read(sql, tuple(params))

    def benchmark_nav_coverage(self) -> pd.DataFrame:
        return self._read(
            "SELECT benchmark_code, COUNT(*) AS rows, MIN(trade_date) AS start_date, "
            "MAX(trade_date) AS end_date FROM benchmark_nav GROUP BY benchmark_code "
            "ORDER BY benchmark_code"
        )

    def upsert_tracking_profile(
        self,
        profile_id: str,
        *,
        name: str,
        start_date: date,
        mode: str,
        notional: float,
    ) -> None:
        stamp = _now()
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO tracking_profile ("
                "profile_id, name, start_date, mode, notional, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(profile_id) DO UPDATE SET "
                "name=excluded.name, start_date=excluded.start_date, "
                "mode=excluded.mode, notional=excluded.notional, updated_at=excluded.updated_at",
                (profile_id, name, start_date.isoformat(), mode, notional, stamp),
            )

    def load_tracking_profile(self, profile_id: str) -> dict | None:
        frame = self._read(
            "SELECT * FROM tracking_profile WHERE profile_id = ?", (profile_id,)
        )
        if frame.empty:
            return None
        return frame.iloc[0].to_dict()

    def save_tracking_positions(
        self, profile_id: str, weights: dict[str, float]
    ) -> None:
        stamp = _now()
        rows = [
            (profile_id, instrument_id, weight, stamp)
            for instrument_id, weight in weights.items()
            if weight > 0
        ]
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM tracking_position WHERE profile_id = ?", (profile_id,)
            )
            if rows:
                connection.executemany(
                    "INSERT INTO tracking_position ("
                    "profile_id, instrument_id, weight, updated_at"
                    ") VALUES (?, ?, ?, ?)",
                    rows,
                )

    def load_tracking_positions(self, profile_id: str) -> dict[str, float]:
        frame = self._read(
            "SELECT instrument_id, weight FROM tracking_position WHERE profile_id = ?",
            (profile_id,),
        )
        if frame.empty:
            return {}
        return {
            str(row["instrument_id"]): float(row["weight"])
            for row in frame.to_dict("records")
        }

    def mark_tracking_profile_run(self, profile_id: str, run_id: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE tracking_profile SET last_run_id = ?, updated_at = ? "
                "WHERE profile_id = ?",
                (run_id, _now(), profile_id),
            )

    def upsert_schedule_plan(self, plan_id: str, report_type: str) -> None:
        stamp = _now()
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO report_schedule ("
                "plan_id, report_type, enabled, updated_at"
                ") VALUES (?, ?, 1, ?) "
                "ON CONFLICT(plan_id) DO UPDATE SET "
                "report_type=excluded.report_type, updated_at=excluded.updated_at",
                (plan_id, report_type, stamp),
            )

    def load_schedule_plans(self) -> pd.DataFrame:
        return self._read("SELECT * FROM report_schedule ORDER BY plan_id")

    def record_schedule_attempt(
        self,
        plan_id: str,
        *,
        status: str,
        run_id: str | None = None,
        data_cutoff: str | None = None,
        error: str | None = None,
        success: bool = False,
        as_of: date | None = None,
    ) -> None:
        stamp = _now()
        success_stamp = (
            f"{as_of.isoformat()}T00:00:00" if as_of is not None else stamp
        )
        with self._connect() as connection:
            connection.execute(
                "UPDATE report_schedule SET "
                "last_attempt=?, last_status=?, last_run_id=COALESCE(?, last_run_id), "
                "data_cutoff=COALESCE(?, data_cutoff), error_message=?, "
                "last_success=CASE WHEN ? THEN ? ELSE last_success END, updated_at=? "
                "WHERE plan_id=?",
                (
                    stamp,
                    status,
                    run_id,
                    data_cutoff,
                    error,
                    1 if success else 0,
                    success_stamp if success else None,
                    stamp,
                    plan_id,
                ),
            )

    def load_trade_dates(self) -> pd.DataFrame:
        return self._read(
            "SELECT DISTINCT trade_date FROM price_daily ORDER BY trade_date"
        )

    def upsert_funds(self, funds: Sequence[FundInfo]) -> int:
        if not funds:
            return 0
        stamp = _now()
        rows = [
            (item.fund_code, item.name, item.fund_type, item.source, stamp)
            for item in funds
        ]
        with self._connect() as connection:
            connection.executemany(
                "INSERT INTO fund (fund_code, name, fund_type, source, updated_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(fund_code) DO UPDATE SET "
                "name=excluded.name, fund_type=excluded.fund_type, "
                "source=excluded.source, updated_at=excluded.updated_at",
                rows,
            )
        return len(rows)

    def load_funds(self) -> pd.DataFrame:
        return self._read("SELECT * FROM fund ORDER BY fund_code")

    def clear_funds(self) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM fund_holding")
            connection.execute("DELETE FROM fund")

    def replace_fund_holdings(
        self, fund_code: str, year: int, holdings: Sequence[FundHolding]
    ) -> int:
        stamp = _now()
        rows = [
            (
                item.fund_code,
                item.report_period.isoformat(),
                item.quarter_label,
                item.instrument_id,
                item.stock_name,
                item.weight,
                item.shares,
                item.market_value,
                item.available_date.isoformat(),
                item.disclosure_kind,
                int(item.is_global),
                item.source,
                stamp,
            )
            for item in holdings
        ]
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM fund_holding WHERE fund_code = ? AND report_period LIKE ?",
                (fund_code, f"{year}-%"),
            )
            if rows:
                connection.executemany(
                    "INSERT INTO fund_holding ("
                    "fund_code, report_period, quarter_label, instrument_id, stock_name, "
                    "weight, shares, market_value, available_date, disclosure_kind, "
                    "is_global, source, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
        return len(rows)

    def load_fund_holdings(
        self, fund_code: str | None = None, as_of: date | None = None
    ) -> pd.DataFrame:
        clauses: list[str] = []
        params: list[str] = []
        if fund_code:
            clauses.append("fund_code = ?")
            params.append(fund_code)
        if as_of is not None:
            clauses.append("available_date <= ?")
            params.append(as_of.isoformat())
        sql = "SELECT * FROM fund_holding"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY fund_code, report_period DESC, weight DESC"
        return self._read(sql, tuple(params))

    def upsert_fund_nav(self, rows: Sequence[FundNav]) -> int:
        if not rows:
            return 0
        stamp = _now()
        values = [
            (
                item.fund_code,
                item.nav_date.isoformat(),
                item.unit_nav,
                item.accum_nav,
                item.daily_return,
                item.purchase_status,
                item.redemption_status,
                item.source,
                stamp,
            )
            for item in rows
        ]
        with self._connect() as connection:
            connection.executemany(
                "INSERT INTO fund_nav ("
                "fund_code, nav_date, unit_nav, accum_nav, daily_return, "
                "purchase_status, redemption_status, source, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(fund_code, nav_date) "
                "DO UPDATE SET unit_nav=excluded.unit_nav, accum_nav=excluded.accum_nav, "
                "daily_return=excluded.daily_return, "
                "purchase_status=excluded.purchase_status, "
                "redemption_status=excluded.redemption_status, "
                "source=excluded.source, updated_at=excluded.updated_at",
                values,
            )
        return len(values)

    def load_fund_nav(
        self,
        fund_code: str | None = None,
        start: date | None = None,
        end: date | None = None,
    ) -> pd.DataFrame:
        clauses: list[str] = []
        params: list[str] = []
        if fund_code:
            clauses.append("fund_code = ?")
            params.append(fund_code)
        if start is not None:
            clauses.append("nav_date >= ?")
            params.append(start.isoformat())
        if end is not None:
            clauses.append("nav_date <= ?")
            params.append(end.isoformat())
        sql = "SELECT * FROM fund_nav"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY fund_code, nav_date"
        return self._read(sql, tuple(params))

    def upsert_fund_prices(self, rows: Sequence[FundPrice]) -> int:
        if not rows:
            return 0
        stamp = _now()
        values = [
            (
                item.fund_code,
                item.trade_date.isoformat(),
                item.open,
                item.high,
                item.low,
                item.close,
                item.volume,
                item.amount,
                item.source,
                stamp,
            )
            for item in rows
        ]
        with self._connect() as connection:
            connection.executemany(
                "INSERT INTO fund_price ("
                "fund_code, trade_date, open, high, low, close, volume, amount, "
                "source, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(fund_code, trade_date) DO UPDATE SET "
                "open=excluded.open, high=excluded.high, low=excluded.low, "
                "close=excluded.close, volume=excluded.volume, amount=excluded.amount, "
                "source=excluded.source, updated_at=excluded.updated_at",
                values,
            )
        return len(values)

    def load_fund_prices(
        self,
        fund_code: str | None = None,
        start: date | None = None,
        end: date | None = None,
    ) -> pd.DataFrame:
        clauses: list[str] = []
        params: list[str] = []
        if fund_code:
            clauses.append("fund_code = ?")
            params.append(fund_code)
        if start is not None:
            clauses.append("trade_date >= ?")
            params.append(start.isoformat())
        if end is not None:
            clauses.append("trade_date <= ?")
            params.append(end.isoformat())
        sql = "SELECT * FROM fund_price"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY fund_code, trade_date"
        return self._read(sql, tuple(params))

    def replace_fund_fees(self, fund_code: str, rows: Sequence[FundFee]) -> int:
        stamp = _now()
        values = [
            (
                item.fund_code,
                item.fee_type,
                item.item,
                item.condition,
                item.rate,
                item.rate_text,
                item.source,
                stamp,
            )
            for item in rows
        ]
        with self._connect() as connection:
            connection.execute("DELETE FROM fund_fee WHERE fund_code = ?", (fund_code,))
            if values:
                connection.executemany(
                    "INSERT INTO fund_fee ("
                    "fund_code, fee_type, item, condition, rate, rate_text, source, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    values,
                )
        return len(values)

    def load_fund_fees(self, fund_code: str | None = None) -> pd.DataFrame:
        sql = "SELECT * FROM fund_fee"
        params: tuple[str, ...] = ()
        if fund_code:
            sql += " WHERE fund_code = ?"
            params = (fund_code,)
        sql += " ORDER BY fund_code, fee_type, item, condition"
        return self._read(sql, params)

    def append_risk_notes(self, notes: Sequence[RiskNote]) -> int:
        if not notes:
            return 0
        stamp = _now()
        rows = [
            (
                item.note_id,
                item.scope,
                item.track_id,
                item.theme,
                item.score,
                item.direction,
                item.as_of.isoformat(),
                item.source,
                item.evidence,
                item.note,
                stamp,
            )
            for item in notes
        ]
        with self._connect() as connection:
            connection.executemany(
                "INSERT INTO risk_note ("
                "note_id, scope, track_id, theme, score, direction, as_of, source, "
                "evidence, note, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        return len(rows)

    def load_risk_notes(
        self, as_of: date | None = None, scope: str | None = None
    ) -> pd.DataFrame:
        clauses: list[str] = []
        params: list[str] = []
        if as_of is not None:
            clauses.append("as_of <= ?")
            params.append(as_of.isoformat())
        if scope:
            clauses.append("scope = ?")
            params.append(scope)
        sql = "SELECT * FROM risk_note"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY as_of DESC, created_at DESC"
        return self._read(sql, tuple(params))

    def insert_events(self, events: Sequence[EventRecord]) -> int:
        if not events:
            return 0
        rows = [
            (
                item.event_id,
                item.event_date.isoformat(),
                item.event_type,
                item.title,
                item.summary,
                item.url,
                item.source,
                item.related_instruments,
                item.level,
                int(item.reviewed),
                (item.fetched_at or datetime.now(UTC)).isoformat(timespec="seconds"),
            )
            for item in events
        ]
        with self._connect() as connection:
            before = connection.total_changes
            connection.executemany(
                "INSERT OR IGNORE INTO event_record ("
                "event_id, event_date, event_type, title, summary, url, source, "
                "related_instruments, level, reviewed, fetched_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            return connection.total_changes - before

    def load_risk_events(
        self,
        *,
        start: date | None = None,
        end: date | None = None,
        reviewed: bool | None = None,
        limit: int = 500,
    ) -> pd.DataFrame:
        clauses: list[str] = []
        params: list[str | int] = []
        if start is not None:
            clauses.append("event_date >= ?")
            params.append(start.isoformat())
        if end is not None:
            clauses.append("event_date <= ?")
            params.append(end.isoformat())
        if reviewed is not None:
            clauses.append("reviewed = ?")
            params.append(int(reviewed))
        sql = "SELECT * FROM event_record"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY event_date DESC, level DESC, fetched_at DESC LIMIT ?"
        params.append(limit)
        return self._read(sql, tuple(params))

    def ack_risk_event(self, event_id: str) -> int:
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE event_record SET reviewed = 1 WHERE event_id = ?", (event_id,)
            )
            return cursor.rowcount

    def append_prosperity_notes(self, notes: Sequence[ProsperityNote]) -> int:
        if not notes:
            return 0
        rows = [
            (
                item.note_id,
                item.track_id,
                item.item,
                item.value,
                item.unit,
                item.as_of.isoformat(),
                item.source,
                item.note,
                (item.created_at or datetime.now(UTC)).isoformat(timespec="seconds"),
            )
            for item in notes
        ]
        with self._connect() as connection:
            connection.executemany(
                "INSERT INTO prosperity_note ("
                "note_id, track_id, item, value, unit, as_of, source, note, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        return len(rows)

    def load_prosperity_notes(
        self, as_of: date | None = None, track_id: str | None = None
    ) -> pd.DataFrame:
        clauses: list[str] = []
        params: list[str] = []
        if as_of is not None:
            clauses.append("as_of <= ?")
            params.append(as_of.isoformat())
        if track_id:
            clauses.append("track_id = ?")
            params.append(track_id)
        sql = "SELECT * FROM prosperity_note"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY as_of DESC, created_at DESC"
        return self._read(sql, tuple(params))

    def sync_watermarks(self, dataset: str) -> dict[str, str]:
        frame = self._read(
            "SELECT instrument_id, watermark FROM sync_state WHERE dataset = ?", (dataset,)
        )
        if frame.empty:
            return {}
        return dict(
            zip(frame["instrument_id"], frame["watermark"].fillna(""), strict=True)
        )

    def mark_synced(self, dataset: str, instrument_ids: Sequence[str], watermark: str) -> None:
        stamp = _now()
        rows = [(dataset, instrument_id, watermark, stamp) for instrument_id in instrument_ids]
        with self._connect() as connection:
            connection.executemany(_UPSERT_SYNC, rows)

    def replace_track_memberships(self, memberships: Sequence[TrackMembership]) -> int:
        stamp = _now()
        rows = [
            (
                item.instrument_id,
                item.track_id,
                item.tier.value,
                item.business_exposure,
                item.confidence,
                item.source,
                item.valid_from.isoformat() if item.valid_from else None,
                item.valid_to.isoformat() if item.valid_to else None,
                item.evidence,
                item.evidence_date.isoformat() if item.evidence_date else None,
                stamp,
            )
            for item in memberships
        ]
        with self._connect() as connection:
            connection.execute("DELETE FROM track_membership")
            if rows:
                connection.executemany(_UPSERT_MEMBERSHIP, rows)
        return len(rows)

    def replace_business_segments(
        self, instrument_id: str, segments: Sequence[Segment]
    ) -> int:
        stamp = _now()
        rows = [
            (
                instrument_id,
                item.report_date,
                item.category,
                item.name,
                item.revenue_ratio,
                "akshare.stock_zygc_em",
                stamp,
            )
            for item in segments
        ]
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM business_segment WHERE instrument_id = ?", (instrument_id,)
            )
            if rows:
                connection.executemany(_UPSERT_BUSINESS_SEGMENT, rows)
        return len(rows)

    def load_business_segments(self) -> pd.DataFrame:
        return self._read(
            "SELECT * FROM business_segment ORDER BY instrument_id, report_date"
        )

    def replace_membership_history(
        self, memberships: Sequence[TrackMembership]
    ) -> int:
        stamp = _now()
        rows = [
            (
                item.instrument_id,
                item.track_id,
                item.tier.value,
                item.business_exposure,
                item.confidence,
                item.source,
                item.valid_from.isoformat() if item.valid_from else "",
                item.valid_to.isoformat() if item.valid_to else None,
                item.evidence,
                item.evidence_date.isoformat() if item.evidence_date else None,
                stamp,
            )
            for item in memberships
            if item.valid_from is not None
        ]
        with self._connect() as connection:
            connection.execute("DELETE FROM track_membership_history")
            if rows:
                connection.executemany(_UPSERT_MEMBERSHIP_HISTORY, rows)
        return len(rows)

    def upsert_fx_rates(self, rows: Sequence[FxRate]) -> int:
        if not rows:
            return 0
        stamp = _now()
        values = [
            (item.pair, item.trade_date.isoformat(), item.rate, item.source, stamp)
            for item in rows
        ]
        with self._connect() as connection:
            connection.executemany(_UPSERT_FX_RATE, values)
        return len(values)

    def load_fx_rates(
        self, pair: str, start: date | None = None, end: date | None = None
    ) -> pd.DataFrame:
        clauses = ["pair = ?"]
        params: list[Any] = [pair]
        if start is not None:
            clauses.append("trade_date >= ?")
            params.append(start.isoformat())
        if end is not None:
            clauses.append("trade_date <= ?")
            params.append(end.isoformat())
        return self._read(
            "SELECT * FROM fx_rate WHERE " + " AND ".join(clauses)
            + " ORDER BY trade_date",
            tuple(params),
        )

    def load_current_memberships(self) -> list[TrackMembership]:
        """当前快照表（不回退到历史表），用于重建时保留人工复核归属。"""
        frame = self._read("SELECT * FROM track_membership ORDER BY instrument_id, track_id")
        if frame.empty:
            return []
        return [
            TrackMembership.model_validate(row)
            for row in _strip_audit(frame).to_dict("records")
        ]

    def load_track_memberships(self, as_of: date | None = None) -> list[TrackMembership]:
        history = self._read(
            "SELECT * FROM track_membership_history "
            "ORDER BY instrument_id, track_id, valid_from"
        )
        if not history.empty:
            if as_of is not None:
                stamp = as_of.isoformat()
                history = history[
                    (history["valid_from"] <= stamp)
                    & (history["valid_to"].isna() | (history["valid_to"] >= stamp))
                ]
            return [
                TrackMembership.model_validate(row)
                for row in _strip_audit(history).to_dict("records")
            ]
        sql = "SELECT * FROM track_membership"
        params: tuple = ()
        if as_of is not None:
            stamp = as_of.isoformat()
            sql += (
                " WHERE (valid_from IS NULL OR valid_from <= ?)"
                " AND (valid_to IS NULL OR valid_to >= ?)"
            )
            params = (stamp, stamp)
        sql += " ORDER BY instrument_id, track_id"
        frame = self._read(sql, params)
        if frame.empty:
            return []
        return [
            TrackMembership.model_validate(row)
            for row in _strip_audit(frame).to_dict("records")
        ]

    def load_available_fundamentals(self, as_of: date) -> pd.DataFrame:
        """只取信号日之前已公告的财务值（FR-STOCK-004）。"""
        stamp = f"{as_of.isoformat()}T23:59:59"
        return self._read(
            "SELECT f.instrument_id, f.report_period, f.metric, f.value "
            "FROM fundamental_record f "
            "JOIN disclosure_date d "
            "  ON d.instrument_id = f.instrument_id AND d.report_period = f.report_period "
            "WHERE d.available_datetime IS NOT NULL AND d.available_datetime <= ? "
            "ORDER BY f.instrument_id, f.metric",
            (stamp,),
        )

    def load_latest_prices(self, as_of: date) -> pd.DataFrame:
        """取每只标的在信号日或之前最近一个交易日的收盘价与 ST 状态。"""
        return self._read(
            "SELECT p.instrument_id, p.trade_date, p.close, p.is_st FROM price_daily p "
            "JOIN (SELECT instrument_id, MAX(trade_date) AS trade_date FROM price_daily "
            "      WHERE trade_date <= ? GROUP BY instrument_id) m "
            "  ON p.instrument_id = m.instrument_id AND p.trade_date = m.trade_date",
            (as_of.isoformat(),),
        )

    def load_prices_for(
        self, instrument_ids: Sequence[str], start: date, end: date
    ) -> pd.DataFrame:
        ids = sorted(set(instrument_ids))
        if not ids:
            return pd.DataFrame(
                columns=[
                    "instrument_id",
                    "trade_date",
                    "open",
                    "high",
                    "low",
                    "close",
                    "preclose",
                    "is_st",
                    "trade_status",
                ]
            )
        frames: list[pd.DataFrame] = []
        for offset in range(0, len(ids), 900):
            chunk = ids[offset : offset + 900]
            placeholders = ",".join("?" for _ in chunk)
            sql = (
                "SELECT instrument_id, trade_date, open, high, low, close, preclose, "
                "is_st, trade_status "
                f"FROM price_daily WHERE instrument_id IN ({placeholders}) "
                "AND trade_date >= ? AND trade_date <= ? "
                "ORDER BY trade_date, instrument_id"
            )
            frames.append(
                self._read(sql, tuple(chunk) + (start.isoformat(), end.isoformat()))
            )
        return frames[0] if len(frames) == 1 else pd.concat(frames, ignore_index=True)

    def load_actions_between(self, start: date, end: date) -> pd.DataFrame:
        return self._read(
            "SELECT * FROM corporate_action WHERE ex_date >= ? AND ex_date <= ? "
            "ORDER BY ex_date, instrument_id",
            (start.isoformat(), end.isoformat()),
        )

    def save_research_run(
        self,
        *,
        run_id: str,
        run_type: str,
        status: str,
        strategy_id: str,
        strategy_version: str,
        start_date: str,
        end_date: str,
        config_json: str,
        summary_json: str,
        output_dir: str,
        data_snapshot_id: str | None = None,
        code_version: str | None = None,
        log_path: str | None = None,
        error_message: str | None = None,
        started_at: str | None = None,
        finished_at: str | None = None,
    ) -> None:
        stamp = _now()
        with self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO research_run ("
                "run_id, run_type, status, strategy_id, strategy_version, "
                "start_date, end_date, config_json, summary_json, output_dir, "
                "data_snapshot_id, code_version, log_path, error_message, started_at, "
                "finished_at, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    run_type,
                    status,
                    strategy_id,
                    strategy_version,
                    start_date,
                    end_date,
                    config_json,
                    summary_json,
                    output_dir,
                    data_snapshot_id,
                    code_version,
                    log_path,
                    error_message,
                    started_at,
                    finished_at,
                    stamp,
                ),
            )

    def update_research_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        summary_json: str | None = None,
        error_message: str | None = None,
        finished_at: str | None = None,
    ) -> None:
        assignments: list[str] = []
        params: list[str] = []
        for column, value in (
            ("status", status),
            ("summary_json", summary_json),
            ("error_message", error_message),
            ("finished_at", finished_at),
        ):
            if value is not None:
                assignments.append(f"{column} = ?")
                params.append(value)
        if not assignments:
            return
        params.append(run_id)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE research_run SET {', '.join(assignments)} WHERE run_id = ?",
                tuple(params),
            )

    def load_research_run(self, run_id: str) -> dict | None:
        frame = self._read("SELECT * FROM research_run WHERE run_id = ?", (run_id,))
        if frame.empty:
            return None
        return frame.iloc[0].to_dict()

    def load_research_runs(
        self,
        limit: int = 50,
        *,
        run_type: str | None = None,
        status: str | None = None,
        include_archived: bool = False,
    ) -> pd.DataFrame:
        sql = (
            "SELECT run_id, run_type, status, strategy_id, strategy_version, "
            "start_date, end_date, output_dir, summary_json, data_snapshot_id, "
            "error_message, created_at, finished_at, archived_at "
            "FROM research_run"
        )
        clauses: list[str] = []
        params: list[str | int] = []
        if run_type:
            clauses.append("run_type = ?")
            params.append(run_type)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if not include_archived:
            clauses.append("archived_at IS NULL")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        return self._read(sql, tuple(params))

    def set_run_archived(self, run_id: str, archived: bool) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE research_run SET archived_at = ? WHERE run_id = ?",
                (_now() if archived else None, run_id),
            )

    def delete_research_run(self, run_id: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM research_run WHERE run_id = ?", (run_id,)
            )

    def load_referenced_run_ids(self) -> set[str]:
        frame = self._read(
            "SELECT last_run_id FROM tracking_profile WHERE last_run_id IS NOT NULL "
            "UNION "
            "SELECT last_run_id FROM report_schedule WHERE last_run_id IS NOT NULL",
            (),
        )
        if frame.empty:
            return set()
        return {str(value) for value in frame["last_run_id"].tolist()}

    def count(self, table: str) -> int:
        if table not in {
            "instrument",
            "disclosure_date",
            "price_daily",
            "fundamental_record",
            "corporate_action",
            "adjust_factor",
            "benchmark_daily",
            "sync_state",
            "track_membership",
            "holding_event",
            "prosperity_note",
            "fund",
            "fund_holding",
            "risk_note",
            "event_record",
            "benchmark_nav",
            "tracking_profile",
            "tracking_position",
            "report_schedule",
            "research_run",
        }:
            raise ValueError(f"未知数据表：{table}")
        with self._connect() as connection:
            row = connection.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
        return int(row["n"])

    def _read(self, sql: str, params: tuple = ()) -> pd.DataFrame:
        with self._connect() as connection:
            return pd.read_sql_query(sql, connection, params=params)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _strip_audit(frame: pd.DataFrame, columns: tuple[str, ...] = ("updated_at",)) -> pd.DataFrame:
    present = [name for name in columns if name in frame.columns]
    return frame.drop(columns=present) if present else frame


def instrument_models(frame: pd.DataFrame) -> list[Instrument]:
    """把快照或数据库导出的表格转回模型，自动剔除审计列。"""
    return [Instrument.model_validate(row) for row in _strip_audit(frame).to_dict("records")]


def disclosure_models(frame: pd.DataFrame) -> list[DisclosureRecord]:
    return [
        DisclosureRecord.model_validate(row) for row in _strip_audit(frame).to_dict("records")
    ]


def _corporate_action_row(item: CorporateAction) -> tuple:
    return (
        item.instrument_id,
        item.ex_date.isoformat(),
        item.report_period.isoformat() if item.report_period else None,
        item.record_date.isoformat() if item.record_date else None,
        item.announce_date.isoformat() if item.announce_date else None,
        item.cash_per_share,
        item.share_ratio,
        item.plan_status,
        item.source,
        _now(),
    )
