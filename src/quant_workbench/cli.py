"""命令行入口。

M0：配置校验。M1：证券主数据与公告日同步、质量检查、快照列表。
所有命令复用同一应用逻辑，页面接入后也必须走这里。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from .domain.strategy import TIER_LABELS, ConfigError
from .infrastructure.config import load_and_resolve


def _cmd_config_check(config_path: str) -> int:
    try:
        config, result = load_and_resolve(config_path)
    except ConfigError as exc:
        print(f"[FAIL] {exc}")
        return 1

    print(f"方案：{config.name}（{config.strategy_id} v{config.version}）")
    print()
    print(f"{'赛道编号':<28}{'层级':<10}{'基线权重':>10}")
    print("-" * 50)
    for track in config.tracks.items:
        weight = result.weights[track.track_id]
        print(f"{track.track_id:<28}{TIER_LABELS[track.tier]:<10}{weight:>10.2%}")
    print("-" * 50)
    print(f"核心铲子合计：{result.core_total:.2%}")
    for warning in result.warnings:
        print(f"[WARN] {warning}")
    print("[OK] 配置校验通过")
    return 0


def _cmd_data_sync(args: argparse.Namespace) -> int:
    from .data.adapters.akshare_adapter import AkShareAdapter
    from .data.adapters.base import (
        AdapterError,
        CircuitBreaker,
        RateLimiter,
        RawStore,
        RetryPolicy,
    )
    from .data.quality import check_disclosure, check_instruments
    from .data.repositories.sqlite_repo import SqliteRepository
    from .data.schemas.instruments import merge_instruments
    from .data.snapshots import create_snapshot

    repo = SqliteRepository(args.db)
    repo.init_schema()
    print(f"数据库：{repo.path}")

    adapter = AkShareAdapter(
        raw_store=RawStore(args.raw_dir),
        limiter=RateLimiter(args.min_interval),
        breaker=CircuitBreaker(args.breaker_threshold, args.breaker_cooldown),
        policy=RetryPolicy(),
    )

    try:
        listed = adapter.fetch_instruments()
        delisted = adapter.fetch_delisted()
    except AdapterError as exc:
        print(f"[FAIL] 证券主数据同步失败：{exc}")
        return 1

    instruments = merge_instruments(listed, delisted)
    repo.upsert_instruments(instruments)
    print(f"[OK] 证券主数据：上市 {len(listed)}，退市 {len(delisted)}，合并 {len(instruments)}")

    exit_code = 0
    records = []
    for period in args.period:
        try:
            part = adapter.fetch_disclosure(period)
        except AdapterError as exc:
            print(f"[FAIL] 公告日同步失败（{period}）：{exc}")
            exit_code = 1
            continue
        records.extend(part)
        print(f"[OK] 公告日 {period}：{len(part)} 条")

    if records:
        repo.upsert_disclosure(records)

    issues = check_instruments(instruments)
    issues += check_disclosure(records, {item.instrument_id for item in instruments})
    for issue in issues:
        print(f"[{issue.severity.upper()}] {issue.dataset}.{issue.code}: {issue.message}（{issue.count}）")

    datasets = {"instrument": repo.load_instruments()}
    disclosure = repo.load_disclosure()
    if not disclosure.empty:
        datasets["disclosure_date"] = disclosure

    manifest = create_snapshot(args.snapshot_dir, "data", datasets, issues)
    print(f"[OK] 快照：{manifest.snapshot_id}")
    print(f"     错误 {manifest.quality['error']}，警告 {manifest.quality['warning']}")
    return 1 if manifest.quality["error"] or exit_code else 0


def _cmd_data_check(args: argparse.Namespace) -> int:
    from .data.quality import check_disclosure, check_instruments
    from .data.repositories.sqlite_repo import SqliteRepository

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1

    instruments = repo.load_instrument_models()
    records = repo.load_disclosure_models()
    issues = check_instruments(instruments)
    issues += check_disclosure(records, {item.instrument_id for item in instruments})

    if not issues:
        print("[OK] 未发现质量问题")
        return 0
    for issue in issues:
        print(f"[{issue.severity.upper()}] {issue.dataset}.{issue.code}: {issue.message}（{issue.count}）")
    return 1 if any(issue.severity == "error" for issue in issues) else 0


def _cmd_price_sync(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .data.adapters.baostock_adapter import BaostockAdapter
    from .data.adapters.base import AdapterError, RawStore
    from .data.quality import check_price_frame
    from .data.repositories.sqlite_repo import SqliteRepository
    from .data.schemas.instruments import SecurityStatus
    from .data.snapshots import create_snapshot

    try:
        start = date_cls.fromisoformat(args.start)
        end = date_cls.fromisoformat(args.end or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2
    if end < start:
        print("[FAIL] 结束日期早于开始日期")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在，请先运行 data-sync：{repo.path}")
        return 1
    repo.init_schema()

    universe = repo.load_instruments()
    listed = universe[universe["status"] == SecurityStatus.LISTED.value]
    symbols = [
        row.instrument_id
        for row in listed.itertuples(index=False)
        if row.exchange in {"SH", "SZ"}
    ]
    skipped_bj = int((listed["exchange"] == "BJ").sum())
    if skipped_bj:
        print(f"[INFO] 北交所 {skipped_bj} 只暂不支持 baostock，已跳过")

    if args.symbols:
        wanted = {item.strip().upper() for item in args.symbols.split(",") if item.strip()}
        symbols = [symbol for symbol in symbols if symbol in wanted]
        missing = sorted(wanted - set(symbols))
        if missing:
            print(f"[WARN] 未在研究池中找到：{', '.join(missing)}")

    if args.max_symbols > 0 and len(symbols) > args.max_symbols:
        print(f"[INFO] 本次仅同步前 {args.max_symbols} 只；使用 --max-symbols 0 同步全部")
        symbols = symbols[: args.max_symbols]

    if not symbols:
        print("[FAIL] 没有可同步的标的")
        return 1

    adapter = BaostockAdapter(raw_store=RawStore(args.raw_dir), min_interval=args.min_interval)
    total_bars = 0
    skipped_rows = 0
    empty: list[str] = []
    failures: list[tuple[str, str]] = []

    try:
        for index, batch in enumerate(adapter.iter_daily_bars(symbols, start, end), start=1):
            if batch.error:
                failures.append((batch.instrument_id, batch.error))
                if len(failures) >= args.max_failures:
                    print("[FAIL] 失败标的过多，停止本轮同步")
                    break
                continue
            if batch.raw_rows == 0:
                empty.append(batch.instrument_id)
            if batch.bars:
                total_bars += repo.upsert_prices(batch.bars)
            skipped_rows += batch.skipped
            if index % 20 == 0:
                print(f"... {index}/{len(symbols)}，累计 {total_bars} 行")
    except AdapterError as exc:
        print(f"[FAIL] 行情同步中断：{exc}")
        return 1

    print(
        f"[OK] 行情同步：标的 {len(symbols)}，写入 {total_bars} 行，"
        f"跳过无收盘价 {skipped_rows} 行，无数据 {len(empty)} 只，失败 {len(failures)} 只"
    )
    for symbol, reason in failures[:5]:
        print(f"     [FAIL] {symbol}: {reason}")

    price_frame = repo.load_prices(start.isoformat(), end.isoformat())
    issues = check_price_frame(price_frame, stale_after_days=args.stale_days, as_of=end)
    for issue in issues:
        print(f"[{issue.severity.upper()}] {issue.dataset}.{issue.code}: {issue.message}（{issue.count}）")

    datasets = {"instrument": universe}
    if not price_frame.empty:
        datasets["price_daily"] = price_frame
    manifest = create_snapshot(args.snapshot_dir, "price", datasets, issues)
    print(f"[OK] 快照：{manifest.snapshot_id}")
    print(f"     错误 {manifest.quality['error']}，警告 {manifest.quality['warning']}")

    has_error = any(issue.severity == "error" for issue in issues)
    return 1 if has_error or failures else 0


def _cmd_fundamental_sync(args: argparse.Namespace) -> int:
    from .data.adapters.akshare_adapter import AkShareAdapter
    from .data.adapters.base import (
        AdapterError,
        CircuitBreaker,
        RateLimiter,
        RawStore,
        RetryPolicy,
    )
    from .data.quality import check_fundamentals
    from .data.repositories.sqlite_repo import SqliteRepository
    from .data.schemas.disclosure import parse_report_period
    from .data.snapshots import create_snapshot

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在，请先运行 data-sync：{repo.path}")
        return 1
    repo.init_schema()

    universe = repo.load_instruments()
    adapter = AkShareAdapter(
        raw_store=RawStore(args.raw_dir),
        limiter=RateLimiter(args.min_interval),
        breaker=CircuitBreaker(args.breaker_threshold, args.breaker_cooldown),
        policy=RetryPolicy(),
    )

    total = 0
    issues_all = []
    failed = False

    for period in args.period:
        try:
            records, skipped = adapter.fetch_fundamentals(period)
        except AdapterError as exc:
            print(f"[FAIL] 财务拉取失败（{period}）：{exc}")
            failed = True
            continue

        period_iso = parse_report_period(period).isoformat()
        eligible = {
            row.instrument_id
            for row in universe.itertuples(index=False)
            if (not row.list_date or row.list_date <= period_iso)
            and (not row.delist_date or row.delist_date >= period_iso)
        }
        before = len(records)
        records = [record for record in records if record.instrument_id in eligible]
        dropped = before - len(records)
        if dropped:
            print(f"[INFO] 剔除 {dropped} 条非 {period} 研究池记录（新三板或报告期后上市）")

        disclosure = repo.load_disclosure(period_iso)
        if disclosure.empty:
            print(f"[INFO] 本地缺少 {period} 公告日，自动补拉")
            try:
                repo.upsert_disclosure(adapter.fetch_disclosure(period))
                disclosure = repo.load_disclosure(period_iso)
            except AdapterError as exc:
                print(f"[WARN] 公告日补拉失败：{exc}")

        total += repo.replace_fundamentals(period_iso, records)
        announced = set(disclosure["instrument_id"]) if not disclosure.empty else set()
        issues = check_fundamentals(records, eligible, announced)
        issues_all.extend(issues)
        print(
            f"[OK] 财务 {period}：{len(records)} 条指标，跳过 {skipped} 只，"
            f"公告日覆盖 {len(announced)}"
        )

    for issue in issues_all:
        print(f"[{issue.severity.upper()}] {issue.dataset}.{issue.code}: {issue.message}（{issue.count}）")

    datasets = {"instrument": universe}
    disclosure_all = repo.load_disclosure()
    if not disclosure_all.empty:
        datasets["disclosure_date"] = disclosure_all
    fundamentals = repo.load_fundamentals()
    if not fundamentals.empty:
        datasets["fundamental_record"] = fundamentals

    manifest = create_snapshot(args.snapshot_dir, "fundamental", datasets, issues_all)
    print(f"[OK] 累计写入 {total} 条指标")
    print(f"[OK] 快照：{manifest.snapshot_id}")
    print(f"     错误 {manifest.quality['error']}，警告 {manifest.quality['warning']}")

    has_error = any(issue.severity == "error" for issue in issues_all)
    return 1 if has_error or failed else 0


def _cmd_dividend_sync(args: argparse.Namespace) -> int:
    from .data.adapters.akshare_adapter import AkShareAdapter
    from .data.adapters.base import (
        AdapterError,
        CircuitBreaker,
        RateLimiter,
        RawStore,
        RetryPolicy,
    )
    from .data.quality import check_corporate_actions
    from .data.repositories.sqlite_repo import SqliteRepository
    from .data.schemas.disclosure import parse_report_period
    from .data.snapshots import create_snapshot

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在，请先运行 data-sync：{repo.path}")
        return 1
    repo.init_schema()

    universe = repo.load_instruments()
    instrument_ids = set(universe["instrument_id"])
    adapter = AkShareAdapter(
        raw_store=RawStore(args.raw_dir),
        limiter=RateLimiter(args.min_interval),
        breaker=CircuitBreaker(args.breaker_threshold, args.breaker_cooldown),
        policy=RetryPolicy(),
    )

    total = 0
    issues_all = []
    failed = False

    for period in args.period:
        try:
            actions, skipped = adapter.fetch_corporate_actions(period)
        except AdapterError as exc:
            print(f"[FAIL] 分红送转拉取失败（{period}）：{exc}")
            failed = True
            continue

        before = len(actions)
        actions = [action for action in actions if action.instrument_id in instrument_ids]
        dropped = before - len(actions)
        period_iso = parse_report_period(period).isoformat()
        total += repo.replace_corporate_actions(period_iso, actions)

        issues = check_corporate_actions(actions, instrument_ids)
        issues_all.extend(issues)
        print(
            f"[OK] 公司行动 {period}：{len(actions)} 条，跳过 {skipped} 行，"
            f"剔除 {dropped} 条非研究池记录"
        )

    for issue in issues_all:
        print(f"[{issue.severity.upper()}] {issue.dataset}.{issue.code}: {issue.message}（{issue.count}）")

    datasets = {"instrument": universe}
    actions_frame = repo.load_corporate_actions()
    if not actions_frame.empty:
        datasets["corporate_action"] = actions_frame

    manifest = create_snapshot(args.snapshot_dir, "dividend", datasets, issues_all)
    print(f"[OK] 累计写入 {total} 条公司行动")
    print(f"[OK] 快照：{manifest.snapshot_id}")
    print(f"     错误 {manifest.quality['error']}，警告 {manifest.quality['warning']}")
    return 1 if failed or any(i.severity == "error" for i in issues_all) else 0


def _cmd_adjust_sync(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .data.adapters.baostock_adapter import BaostockAdapter
    from .data.adapters.base import AdapterError, RawStore
    from .data.quality import check_adjust_factors
    from .data.repositories.sqlite_repo import SqliteRepository
    from .data.schemas.instruments import SecurityStatus
    from .data.snapshots import create_snapshot

    try:
        start = date_cls.fromisoformat(args.start)
        end = date_cls.fromisoformat(args.end or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2
    if end < start:
        print("[FAIL] 结束日期早于开始日期")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在，请先运行 data-sync：{repo.path}")
        return 1
    repo.init_schema()

    universe = repo.load_instruments()
    listed = universe[universe["status"] == SecurityStatus.LISTED.value]
    symbols = [
        row.instrument_id
        for row in listed.itertuples(index=False)
        if row.exchange in {"SH", "SZ"}
    ]
    skipped_bj = int((listed["exchange"] == "BJ").sum())
    if skipped_bj:
        print(f"[INFO] 北交所 {skipped_bj} 只暂不支持 baostock，已跳过")

    if args.symbols:
        wanted = {item.strip().upper() for item in args.symbols.split(",") if item.strip()}
        symbols = [symbol for symbol in symbols if symbol in wanted]
        missing = sorted(wanted - set(symbols))
        if missing:
            print(f"[WARN] 未在研究池中找到：{', '.join(missing)}")

    if args.max_symbols > 0 and len(symbols) > args.max_symbols:
        print(f"[INFO] 本次仅同步前 {args.max_symbols} 只；使用 --max-symbols 0 同步全部")
        symbols = symbols[: args.max_symbols]

    if not symbols:
        print("[FAIL] 没有可同步的标的")
        return 1

    adapter = BaostockAdapter(raw_store=RawStore(args.raw_dir), min_interval=args.min_interval)
    total = 0
    collected: list = []
    empty: list[str] = []
    failures: list[tuple[str, str]] = []

    try:
        for index, batch in enumerate(adapter.iter_adjust_factors(symbols, start, end), start=1):
            if batch.error:
                failures.append((batch.instrument_id, batch.error))
                if len(failures) >= args.max_failures:
                    print("[FAIL] 失败标的过多，停止本轮同步")
                    break
                continue
            if batch.raw_rows == 0:
                empty.append(batch.instrument_id)
            if batch.factors:
                collected.extend(batch.factors)
                total += repo.upsert_adjust_factors(batch.factors)
            if index % 20 == 0:
                print(f"... {index}/{len(symbols)}，累计 {total} 条")
    except AdapterError as exc:
        print(f"[FAIL] 复权因子同步中断：{exc}")
        return 1

    print(
        f"[OK] 复权因子：标的 {len(symbols)}，写入 {total} 条，"
        f"无数据 {len(empty)} 只，失败 {len(failures)} 只"
    )
    for symbol, reason in failures[:5]:
        print(f"     [FAIL] {symbol}: {reason}")

    factors_frame = repo.load_adjust_factors()
    issues = check_adjust_factors(collected)
    for issue in issues:
        print(f"[{issue.severity.upper()}] {issue.dataset}.{issue.code}: {issue.message}（{issue.count}）")

    datasets = {"instrument": universe}
    if not factors_frame.empty:
        datasets["adjust_factor"] = factors_frame
    manifest = create_snapshot(args.snapshot_dir, "adjust", datasets, issues)
    print(f"[OK] 快照：{manifest.snapshot_id}")
    print(f"     错误 {manifest.quality['error']}，警告 {manifest.quality['warning']}")
    return 1 if failures else 0


def _cmd_benchmark_sync(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .data.adapters.baostock_adapter import BaostockAdapter
    from .data.adapters.base import AdapterError, RawStore
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        start = date_cls.fromisoformat(args.start)
        end = date_cls.fromisoformat(args.end or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2
    if end <= start:
        print("[FAIL] 结束日期必须晚于开始日期")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()

    adapter = BaostockAdapter(raw_store=RawStore(args.raw_dir), min_interval=args.min_interval)
    codes = args.code or ["sh.000300"]
    failed = False
    for code in codes:
        try:
            bars = adapter.fetch_benchmark_bars(code, start, end)
        except AdapterError as exc:
            print(f"[FAIL] 指数 {code} 同步失败：{exc}")
            failed = True
            continue
        written = repo.upsert_benchmark_daily(code, bars, "baostock")
        print(f"[OK] 指数 {code}：{written} 个交易日，区间 {start} ~ {end}")
    return 1 if failed else 0


def _cmd_backfill(args: argparse.Namespace) -> int:
    import time
    from datetime import date as date_cls

    from .data.adapters.baostock_adapter import BaostockAdapter
    from .data.adapters.base import AdapterError, RawStore
    from .data.repositories.sqlite_repo import SqliteRepository
    from .data.schemas.instruments import SecurityStatus

    try:
        start = date_cls.fromisoformat(args.start)
        end = date_cls.fromisoformat(args.end or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2
    if end < start:
        print("[FAIL] 结束日期早于开始日期")
        return 2

    datasets = [item.strip() for item in args.datasets.split(",") if item.strip()]
    unknown = set(datasets) - {"prices", "adjust"}
    if unknown:
        print(f"[FAIL] 未知数据集：{', '.join(sorted(unknown))}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在，请先运行 data-sync：{repo.path}")
        return 1
    repo.init_schema()

    universe = repo.load_instruments()
    listed = universe[universe["status"] == SecurityStatus.LISTED.value]
    symbols = [
        row.instrument_id
        for row in listed.itertuples(index=False)
        if row.exchange in {"SH", "SZ"}
    ]
    skipped_bj = int((listed["exchange"] == "BJ").sum())
    if skipped_bj:
        print(f"[INFO] 北交所 {skipped_bj} 只暂不支持 baostock，已跳过", flush=True)

    if args.symbols:
        wanted = {item.strip().upper() for item in args.symbols.split(",") if item.strip()}
        symbols = [symbol for symbol in symbols if symbol in wanted]
    if args.max_symbols > 0:
        symbols = symbols[: args.max_symbols]

    if not symbols:
        print("[FAIL] 没有可同步的标的")
        return 1

    adapter = BaostockAdapter(raw_store=RawStore(args.raw_dir), min_interval=args.min_interval)
    watermark = end.isoformat()

    for dataset in datasets:
        marks = repo.sync_watermarks(dataset)
        pending = [symbol for symbol in symbols if marks.get(symbol, "") < watermark]
        print(
            f"[INFO] {dataset}: 待同步 {len(pending)}/{len(symbols)}，区间 {start} ~ {end}",
            flush=True,
        )
        if not pending:
            continue

        done = 0
        rows = 0
        failures = 0
        consecutive = 0
        started = time.monotonic()

        for offset in range(0, len(pending), args.chunk_size):
            chunk = pending[offset : offset + args.chunk_size]
            ok_ids: list[str] = []
            try:
                if dataset == "prices":
                    iterator = adapter.iter_daily_bars(chunk, start, end)
                else:
                    iterator = adapter.iter_adjust_factors(chunk, start, end)

                for batch in iterator:
                    if batch.error:
                        failures += 1
                        continue
                    if dataset == "prices":
                        if batch.bars:
                            rows += repo.upsert_prices(batch.bars)
                    elif batch.factors:
                        rows += repo.upsert_adjust_factors(batch.factors)
                    ok_ids.append(batch.instrument_id)

                repo.mark_synced(dataset, ok_ids, watermark)
                done += len(ok_ids)
                consecutive = 0
            except AdapterError as exc:
                consecutive += 1
                print(f"[WARN] {dataset} 会话中断：{exc}", flush=True)
                if consecutive >= 3:
                    print("[FAIL] 连续中断，停止该数据集", flush=True)
                    break
                continue

            elapsed = max(time.monotonic() - started, 1e-9)
            speed = done / elapsed
            remaining = len(pending) - done
            eta_minutes = remaining / speed / 60 if speed > 0 else 0.0
            print(
                f"[progress] {dataset} {done}/{len(pending)} rows={rows} "
                f"失败={failures} ETA={eta_minutes:.0f}min",
                flush=True,
            )

        print(
            f"[OK] {dataset} 结束：成功 {done}，写入 {rows}，失败 {failures}",
            flush=True,
        )

    return 0


def _cmd_membership_candidates(args: argparse.Namespace) -> int:
    import csv
    from datetime import date as date_cls

    from .data.adapters.akshare_adapter import AkShareAdapter
    from .data.adapters.base import (
        AdapterError,
        CircuitBreaker,
        RateLimiter,
        RawStore,
        RetryPolicy,
    )
    from .data.repositories.sqlite_repo import SqliteRepository
    from .domain.selection.candidates import MatchRules, suggest_membership
    from .domain.selection.membership import TrackMembership
    from .infrastructure.config import load_payload

    rules = MatchRules.model_validate(load_payload(args.rules))

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在，请先运行 data-sync：{repo.path}")
        return 1
    repo.init_schema()
    instruments = {item.instrument_id: item for item in repo.load_instrument_models()}

    seeds: list[str] = []
    if args.symbols:
        source = Path(args.symbols)
        if source.is_file():
            with source.open(encoding="utf-8-sig", newline="") as handle:
                for row in csv.DictReader(handle):
                    value = (row.get("instrument_id") or "").strip().upper()
                    if value:
                        seeds.append(value)
        else:
            seeds.extend(item.strip().upper() for item in args.symbols.split(",") if item.strip())

    adapter = AkShareAdapter(
        raw_store=RawStore(args.raw_dir),
        limiter=RateLimiter(args.min_interval),
        breaker=CircuitBreaker(args.breaker_threshold, args.breaker_cooldown),
        policy=RetryPolicy(),
    )

    for index_code in args.index:
        try:
            seeds.extend(adapter.fetch_index_constituents(index_code))
        except AdapterError as exc:
            print(f"[WARN] 指数 {index_code} 成分获取失败：{exc}")

    if args.industries:
        from .data.adapters.baostock_adapter import BaostockAdapter

        prefixes = tuple(
            item.strip() for item in args.industries.split(",") if item.strip()
        )
        try:
            industry_frame = BaostockAdapter(
                min_interval=args.min_interval
            ).fetch_stock_industry()
        except AdapterError as exc:
            print(f"[WARN] 行业分类获取失败：{exc}")
            industry_frame = None
        if industry_frame is not None:
            added = 0
            for row in industry_frame.to_dict("records"):
                industry = str(row.get("industry") or "")
                if not industry.startswith(prefixes):
                    continue
                code = str(row.get("code") or "")
                prefix, _, digits = code.partition(".")
                if len(digits) != 6 or prefix.upper() not in {"SH", "SZ"}:
                    continue
                instrument_id = f"{digits}.{prefix.upper()}"
                if instrument_id in instruments:
                    seeds.append(instrument_id)
                    added += 1
            print(f"[INFO] 行业前缀 {','.join(prefixes)} 追加种子 {added} 只")

    seeds = sorted({item for item in seeds if item in instruments})
    if not seeds:
        print("[FAIL] 没有可分析的候选标的")
        return 1

    suggestions = []
    errors: list[tuple[str, str]] = []
    unmatched = 0
    for position, instrument_id in enumerate(seeds, start=1):
        try:
            segments = adapter.fetch_business_composition(instrument_id)
        except AdapterError as exc:
            errors.append((instrument_id, str(exc)))
            continue
        suggestion = suggest_membership(instrument_id, segments, "", rules)
        if suggestion is None:
            unmatched += 1
        else:
            suggestions.append(suggestion)
        if position % 10 == 0:
            print(f"... {position}/{len(seeds)}，已生成 {len(suggestions)} 条", flush=True)

    suggestions.sort(key=lambda item: (item.track_id, -item.business_exposure, item.instrument_id))

    override_path = Path(args.overrides)
    if override_path.is_file():
        from .domain.selection.candidates import CandidateSuggestion
        from .domain.strategy import TrackTier

        overrides: dict[str, object] = {}
        with override_path.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                instrument_id = (row.get("instrument_id") or "").strip().upper()
                if instrument_id not in instruments:
                    continue
                overrides[instrument_id] = CandidateSuggestion(
                    instrument_id=instrument_id,
                    track_id=row["track_id"].strip(),
                    tier=TrackTier(row["tier"].strip()),
                    business_exposure=float(row["business_exposure"]),
                    confidence=float(row["confidence"]),
                    evidence=row.get("evidence", "").strip(),
                    evidence_date=date_cls.fromisoformat(row["evidence_date"][:10]),
                    source="manual_review",
                )
        if overrides:
            merged = {item.instrument_id: item for item in suggestions}
            merged.update(overrides)
            suggestions = sorted(
                merged.values(),
                key=lambda item: (item.track_id, -item.business_exposure, item.instrument_id),
            )
            print(f"[INFO] 应用人工复核覆盖 {len(overrides)} 条")

    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "instrument_id",
                "name",
                "track_id",
                "tier",
                "business_exposure",
                "confidence",
                "source",
                "valid_from",
                "valid_to",
                "evidence_date",
                "evidence",
            ]
        )
        for item in suggestions:
            writer.writerow(
                [
                    item.instrument_id,
                    instruments[item.instrument_id].name,
                    item.track_id,
                    item.tier.value,
                    f"{item.business_exposure:.6f}",
                    f"{item.confidence:.2f}",
                    item.source,
                    "",
                    "",
                    item.evidence_date.isoformat(),
                    item.evidence,
                ]
            )

    print(
        f"[OK] 候选 {len(suggestions)} 条，未匹配 {unmatched}，失败 {len(errors)}，"
        f"已写入 {output}"
    )
    for instrument_id, reason in errors[:5]:
        print(f"     [FAIL] {instrument_id}: {reason}")

    if args.import_:
        memberships = [
            TrackMembership(
                instrument_id=item.instrument_id,
                track_id=item.track_id,
                tier=item.tier,
                business_exposure=item.business_exposure,
                confidence=item.confidence,
                source=item.source,
                evidence=item.evidence,
                evidence_date=item.evidence_date,
            )
            for item in suggestions
        ]
        count = repo.replace_track_memberships(memberships)
        print(f"[OK] 已导入数据库 {count} 条赛道归属")

    return 0


def _cmd_membership_import(args: argparse.Namespace) -> int:
    import csv

    from .data.repositories.sqlite_repo import SqliteRepository
    from .domain.selection.membership import TrackMembership

    path = Path(args.csv)
    if not path.is_file():
        print(f"[FAIL] CSV 不存在：{path}")
        return 1

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在，请先运行 data-sync：{repo.path}")
        return 1
    repo.init_schema()

    memberships: list[TrackMembership] = []
    errors: list[str] = []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"instrument_id", "track_id", "tier", "business_exposure", "confidence"}
        missing = required - set(reader.fieldnames or [])
        if missing:
            print(f"[FAIL] CSV 缺少列：{', '.join(sorted(missing))}")
            return 1
        for line_number, row in enumerate(reader, start=2):
            try:
                memberships.append(
                    TrackMembership(
                        instrument_id=row["instrument_id"],
                        track_id=row["track_id"],
                        tier=row["tier"],
                        business_exposure=float(row["business_exposure"]),
                        confidence=float(row["confidence"]),
                        source=(row.get("source") or "manual").strip() or "manual",
                        valid_from=(row.get("valid_from") or "").strip() or None,
                        valid_to=(row.get("valid_to") or "").strip() or None,
                        evidence=(row.get("evidence") or "").strip(),
                        evidence_date=(row.get("evidence_date") or "").strip() or None,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - 汇总所有行错误
                errors.append(f"第 {line_number} 行：{exc}")

    count = repo.replace_track_memberships(memberships)
    print(f"[OK] 导入赛道归属 {count} 条，非法 {len(errors)} 行")
    for message in errors[:10]:
        print(f"     [WARN] {message}")
    return 0 if not errors else 1


def _cmd_membership_history(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.membership_history_service import (
        rebuild_membership_history,
        sync_business_segments,
    )
    from .data.repositories.sqlite_repo import SqliteRepository
    from .domain.selection.candidates import MatchRules
    from .infrastructure.config import load_payload

    rules = MatchRules.model_validate(load_payload(args.rules))
    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()

    codes = [item.strip() for item in args.codes.split(",") if item.strip()]
    if not codes:
        codes = sorted({item.instrument_id for item in repo.load_current_memberships()})
    if not codes:
        print("[FAIL] 没有可重建的标的，请先用 membership-candidates 导入归属")
        return 1

    if not args.skip_sync:
        from .data.adapters.akshare_adapter import AkShareAdapter
        from .data.adapters.base import (
            CircuitBreaker,
            RateLimiter,
            RawStore,
            RetryPolicy,
        )

        adapter = AkShareAdapter(
            raw_store=RawStore(args.raw_dir),
            limiter=RateLimiter(args.min_interval),
            breaker=CircuitBreaker(args.breaker_threshold, args.breaker_cooldown),
            policy=RetryPolicy(),
        )
        stats = sync_business_segments(
            repo,
            adapter,
            codes,
            progress=lambda index, total, code, rows: print(
                f"... {index}/{total} {code}：{rows} 行", flush=True
            )
            if index % 20 == 0
            else None,
        )
        print(
            f"[OK] 主营构成：{stats['instruments']} 只，{stats['rows']} 行，"
            f"失败 {len(stats['failures'])} 个"
        )
        for message in stats["failures"][:5]:
            print(f"     [WARN] {message}")

    try:
        result = rebuild_membership_history(
            repo, rules, start=date_cls.fromisoformat(args.start)
        )
    except ValueError as exc:
        print(f"[FAIL] {exc}")
        return 1
    print(
        f"[OK] 时点归属：{result['instruments']} 只，写入 {result['rows']} 条区间，"
        f"赛道 {len(result['tracks'])} 条，最早生效 {result['first_valid_from']}"
    )
    return 0


def _cmd_fx_sync(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.fx_service import sync_fx_rates
    from .data.adapters.akshare_adapter import AkShareAdapter
    from .data.adapters.base import CircuitBreaker, RateLimiter, RawStore, RetryPolicy
    from .data.repositories.sqlite_repo import SqliteRepository

    repo = SqliteRepository(args.db)
    repo.init_schema()
    adapter = AkShareAdapter(
        raw_store=RawStore(args.raw_dir),
        limiter=RateLimiter(args.min_interval),
        breaker=CircuitBreaker(args.breaker_threshold, args.breaker_cooldown),
        policy=RetryPolicy(),
    )
    pairs = [item.strip() for item in args.pairs.split(",") if item.strip()]
    end = date_cls.fromisoformat(args.end) if args.end else date_cls.today()
    try:
        stats = sync_fx_rates(
            repo,
            adapter,
            pairs=pairs,
            start=date_cls.fromisoformat(args.start),
            end=end,
        )
    except ValueError as exc:
        print(f"[FAIL] {exc}")
        return 1
    print(
        f"[OK] 汇率 {', '.join(stats['pairs'])}：{stats['rows']} 行，"
        f"失败 {len(stats['failures'])} 个"
    )
    for message in stats["failures"]:
        print(f"     [WARN] {message}")
    return 0 if not stats["failures"] else 1


def _cmd_hybrid_backtest(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.hybrid_backtest_service import run_hybrid_backtest_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository
    from .infrastructure.config import load_strategy_config

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    strategy = load_strategy_config(args.config)
    end = date_cls.fromisoformat(args.end) if args.end else date_cls.today()
    initial_cash = args.initial_cash
    etf_map: dict[str, str] | None = None
    if args.execution_capital and args.execution_capital > 0:
        from .domain.strategy import ConfigError
        from .infrastructure.config import track_etf_map

        try:
            etf_map = track_etf_map(args.etf_config)
        except (ConfigError, OSError) as exc:
            print(f"[FAIL] 读取赛道 ETF 映射失败：{exc}")
            return 1
        print(
            f"执行版回测：本金 {args.execution_capital:,.0f} 元（理想侧按 "
            f"{initial_cash:,.0f} 元），赛道 ETF 映射 {len(etf_map)} 条（{args.etf_config}）"
        )
    outcome = run_hybrid_backtest_and_archive(
        repo,
        strategy,
        date_cls.fromisoformat(args.start),
        end,
        initial_cash=initial_cash,
        frequency=args.freq,
        benchmark_code=args.benchmark or None,
        out_root=args.out_dir,
        strategy_source=args.config,
        fund_price_mode=args.fund_price_mode,
        execution_notional=args.execution_capital or None,
        etf_map=etf_map,
    )
    if outcome.status != "completed":
        print(f"[FAIL] 混合回测失败：{outcome.error}")
        return 1
    metrics = outcome.summary
    print(f"run_id：{outcome.run_id}")
    print(f"区间：{args.start} ~ {end.isoformat()}")
    print(
        f"年化：{metrics['annualized_return']:.2%}　"
        f"波动：{metrics['annualized_volatility']:.2%}　"
        f"夏普：{metrics['sharpe']:.2f}"
    )
    print(
        f"最大回撤：{metrics['max_drawdown']:.2%}　"
        f"换手：{metrics['annualized_turnover']:.2f}　"
        f"成本：{metrics['cost_ratio']:.2%}"
    )
    print(
        f"基准（{metrics['benchmark_label']}）超额年化："
        f"{metrics['excess_annualized']:.2%}　信息比率：{metrics['information_ratio']:.2f}"
    )
    print(f"期末净值：{metrics['final_nav']:,.2f}　成交：{int(metrics['trade_count'])} 笔")
    if metrics.get("execution_notional"):
        theory = metrics.get("theory_annualized_return")
        gap = metrics.get("annualized_gap")
        drawdown_gap = metrics.get("max_drawdown_gap")
        theory_text = "—" if theory is None else f"{theory:.2%}"
        gap_text = "—" if gap is None else f"{gap:+.2%}"
        drawdown_text = "—" if drawdown_gap is None else f"{drawdown_gap:+.2%}"
        print(
            f"执行版对照（本金 {float(metrics['execution_notional']):,.0f} 元）："
            f"理想年化 {theory_text}，执行年化 {metrics['annualized_return']:.2%}"
            f"（差 {gap_text}）；最大回撤差 {drawdown_text}"
        )
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_execution_portfolio(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.execution_service import run_execution_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository
    from .domain.strategy import ConfigError
    from .infrastructure.config import track_etf_map

    try:
        as_of = date_cls.fromisoformat(args.as_of or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()

    etf_map = None
    if args.etf_config:
        try:
            etf_map = track_etf_map(args.etf_config)
        except (ConfigError, OSError) as exc:
            print(f"[FAIL] 读取赛道 ETF 映射失败：{exc}")
            return 1

    outcome = run_execution_and_archive(
        repo,
        args.source_run,
        as_of=as_of,
        notional=args.notional,
        etf_map=etf_map,
        mode=getattr(args, "execution_mode", "etf_first"),
        out_root=args.out_dir,
    )
    if outcome.status != "completed":
        print(f"[FAIL] 执行版生成失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    summary = outcome.summary
    print(f"run_id：{outcome.run_id}")
    print(f"来源：{summary.get('source_run_id')}　本金 {summary.get('notional'):,.0f}")
    print(
        f"持仓 {summary.get('positions')} 只，现金 {summary.get('cash'):.2%}，"
        f"降级 {summary.get('downgraded')} 只，转现金 {summary.get('dropped')} 只"
    )
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_runs_archive(args: argparse.Namespace) -> int:
    from .application.run_maintenance_service import set_run_archived
    from .data.repositories.sqlite_repo import SqliteRepository

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    archived = not args.restore
    if not set_run_archived(repo, args.run_id, archived):
        print(f"[FAIL] 运行不存在：{args.run_id}")
        return 1
    print(f"[OK] {'已归档' if archived else '已恢复'} {args.run_id}")
    return 0


def _cmd_runs_prune(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.run_maintenance_service import (
        apply_prune_plan,
        build_prune_plan,
    )
    from .data.repositories.sqlite_repo import SqliteRepository

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    before = date_cls.fromisoformat(args.before) if args.before else None
    plan = build_prune_plan(
        repo,
        keep=args.keep,
        run_types=args.type or (),
        before=before,
        status=args.status,
        mode=args.mode,
    )
    if not plan.candidates and not plan.skipped:
        print("没有符合条件的运行")
        return 0
    print(
        f"模式：{plan.mode}　候选：{len(plan.candidates)}　"
        f"跳过：{len(plan.skipped)}"
    )
    for item in plan.candidates:
        print(
            f"  [{'PLAN' if not args.apply else 'DO'}] {item.run_id} "
            f"{item.run_type} {item.status} {item.created_at[:19]}"
        )
    for item in plan.skipped:
        print(
            f"  [SKIP] {item['run_id']} {item['run_type']}：{item['reason']}"
        )
    actions = apply_prune_plan(
        repo, plan, apply=args.apply, keep_output=args.keep_output
    )
    if args.apply:
        for line in actions:
            print(f"  {line}")
    else:
        print("[DRY-RUN] 加 --apply 才会执行；delete 模式会同时移除 output 目录")
    return 0


def _cmd_backtest(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.run_service import execute_backtest_run
    from .data.repositories.sqlite_repo import SqliteRepository
    from .infrastructure.config import load_strategy_config

    try:
        start = date_cls.fromisoformat(args.start)
        end = date_cls.fromisoformat(args.end or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2
    if end <= start:
        print("[FAIL] 结束日期必须晚于开始日期")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()

    strategy = load_strategy_config(args.config)
    outcome = execute_backtest_run(
        repo,
        strategy,
        start,
        end,
        args.out_dir,
        initial_cash=args.initial_cash,
        frequency=args.freq,
        benchmark_code=args.benchmark or None,
        strategy_source=str(args.config),
    )
    if outcome.status != "completed" or outcome.backtest is None:
        print(f"[FAIL] 回测失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1

    report = outcome.backtest
    result = report.result
    nav = sorted(result.nav.items())
    benchmark = sorted(report.benchmark_nav.items())
    metrics = outcome.summary

    def pct(value: float | None) -> str:
        return "—" if value is None else f"{value:.2%}"

    def num(value: float | None) -> str:
        return "—" if value is None else f"{value:.2f}"

    benchmark_total = (
        benchmark[-1][1] / benchmark[0][1] - 1.0 if len(benchmark) > 1 else None
    )

    print(f"run_id：{outcome.run_id}")
    print(f"区间：{start} ~ {end}，交易日 {len(nav)}")
    print(f"期初 {nav[0][1]:,.0f} → 期末 {nav[-1][1]:,.0f}")
    print(
        f"累计 {pct(metrics['total_return'])}，年化 {pct(metrics['annualized_return'])}，"
        f"波动 {pct(metrics['annualized_volatility'])}，夏普 {num(metrics['sharpe'])}"
    )
    print(
        f"最大回撤 {pct(metrics['max_drawdown'])}，卡玛 {num(metrics['calmar'])}，"
        f"年化单边换手 {num(metrics['annualized_turnover'])}，成本占比 {pct(metrics['cost_ratio'])}"
    )
    print(
        f"交易 {len(result.trades)} 笔，拒绝 {len(result.rejections)} 条，"
        f"警告 {len(result.warnings)} 条"
    )
    print(
        f"基准（{report.benchmark_label}）累计 {pct(benchmark_total)}，"
        f"超额年化 {pct(metrics.get('excess_annualized'))}，"
        f"跟踪误差 {pct(metrics.get('tracking_error'))}，"
        f"信息比率 {num(metrics.get('information_ratio'))}"
    )
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_select(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.run_service import execute_selection_run
    from .data.repositories.sqlite_repo import SqliteRepository
    from .infrastructure.config import load_strategy_config

    try:
        as_of = date_cls.fromisoformat(args.as_of or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()

    strategy = load_strategy_config(args.config)
    outcome = execute_selection_run(
        repo,
        strategy,
        as_of,
        args.out_dir,
        strategy_source=str(args.config),
    )
    if (
        outcome.status != "completed"
        or outcome.selection is None
        or outcome.portfolio is None
    ):
        print(f"[FAIL] 选股失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1

    selection = outcome.selection
    portfolio = outcome.portfolio
    names = {item.instrument_id: item.name for item in repo.load_instrument_models()}
    ordered = sorted(
        selection.scores,
        key=lambda item: (
            -portfolio.weights.get(item, 0.0),
            -selection.scores[item],
            item,
        ),
    )

    print(f"run_id：{outcome.run_id}　信号日：{as_of}")
    print(
        f"评分 {len(selection.scores)}，剔除 {len(selection.exclusions)}，"
        f"持仓 {len(portfolio.weights)}，现金 {portfolio.cash_weight:.2%}"
    )
    for instrument_id in ordered[:5]:
        membership = selection.memberships.get(instrument_id)
        print(
            f"  {instrument_id} {names.get(instrument_id, ''):<8} "
            f"{membership.track_id if membership else '—':<24} "
            f"分数 {selection.scores[instrument_id]:.4f}　"
            f"权重 {portfolio.weights.get(instrument_id, 0.0):.2%}"
        )
    for warning in portfolio.warnings[:5]:
        print(f"  [WARN] {warning}")
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_diagnose(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.diagnostics_service import run_diagnostics_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository
    from .infrastructure.config import load_strategy_config

    try:
        start = date_cls.fromisoformat(args.start)
        end = date_cls.fromisoformat(args.end or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    strategy = load_strategy_config(args.config)
    outcome = run_diagnostics_and_archive(
        repo,
        strategy,
        start,
        end,
        args.out_dir,
        frequency=args.freq,
        strategy_source=str(args.config),
    )
    if outcome.status != "completed":
        print(f"[FAIL] 因子诊断失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    print(f"run_id：{outcome.run_id}")
    print(
        f"有效截面 {outcome.summary.get('signal_dates')}，"
        f"综合 IC {outcome.summary.get('composite_ic')}，"
        f"IR {outcome.summary.get('composite_ir')}"
    )
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_risk_diagnose(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.risk_factor_service import run_risk_factor_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository
    from .infrastructure.config import load_strategy_config

    try:
        start = date_cls.fromisoformat(args.start)
        end = date_cls.fromisoformat(args.end or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2
    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    strategy = load_strategy_config(args.config)
    outcome = run_risk_factor_and_archive(
        repo,
        strategy,
        start,
        end,
        frequency=args.freq,
        out_root=args.out_dir,
    )
    if outcome.status != "completed":
        print(f"[FAIL] 风险因子诊断失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    print(f"run_id：{outcome.run_id}")
    for factor_id, ic in (outcome.summary.get("ic") or {}).items():
        print(f"  {factor_id}: IC {ic}")
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.validation_service import run_validation_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository
    from .infrastructure.config import load_strategy_config

    try:
        start = date_cls.fromisoformat(args.start)
        end = date_cls.fromisoformat(args.end or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    strategy = load_strategy_config(args.config)
    outcome = run_validation_and_archive(
        repo,
        strategy,
        start,
        end,
        args.out_dir,
        benchmark_code=args.benchmark or None,
        frequency=args.freq,
        include_sensitivity=not args.no_sensitivity,
        strategy_source=str(args.config),
    )
    if outcome.status != "completed":
        print(f"[FAIL] 样本外验证失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    print(f"run_id：{outcome.run_id}")
    print(
        f"试验 {outcome.summary.get('trials')}，"
        f"walk-forward 窗口 {outcome.summary.get('walk_forward_windows')}，"
        f"测试集累计 {outcome.summary.get('test_total_return')}"
    )
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_stress(args: argparse.Namespace) -> int:
    from .application.stress_service import run_stress_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()

    backtest_run = args.backtest_run
    if not backtest_run:
        runs = repo.load_research_runs(limit=5, run_type="backtest", status="completed")
        if runs.empty:
            print("[FAIL] 没有可用的回测运行")
            return 1
        backtest_run = runs.iloc[0]["run_id"]
    selection_run = args.selection_run
    if not selection_run:
        runs = repo.load_research_runs(limit=5, run_type="selection", status="completed")
        if runs.empty:
            print("[FAIL] 没有可用的选股运行")
            return 1
        selection_run = runs.iloc[0]["run_id"]

    shocks: dict[str, float] = {}
    for item in args.shock.split(","):
        item = item.strip()
        if not item:
            continue
        track, _, raw = item.partition("=")
        try:
            shocks[track.strip()] = float(raw)
        except ValueError:
            print(f"[FAIL] 无法解析冲击：{item}，应形如 idc_compute=-0.3")
            return 2

    try:
        outcome = run_stress_and_archive(
            repo,
            backtest_run_id=backtest_run,
            selection_run_id=selection_run,
            out_root=args.out_dir,
            confidence=args.confidence,
            custom_shocks=shocks or None,
        )
    except ValueError as exc:
        print(f"[FAIL] 压力测试失败：{exc}")
        return 1
    if outcome.status != "completed":
        print(f"[FAIL] 压力测试失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    print(f"run_id：{outcome.run_id}")
    print(
        f"历史阶段 {outcome.summary.get('historical_episodes')}，"
        f"VaR {outcome.summary.get('var')}，"
        f"最差情景 {outcome.summary.get('worst_scenario')} "
        f"{outcome.summary.get('worst_impact')}"
    )
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_holding_add(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.holdings_service import add_holding_event
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        event_date = date_cls.fromisoformat(args.date or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()

    try:
        event = add_holding_event(
            repo,
            instrument_id=args.instrument,
            event_type=args.event_type,
            event_date=event_date,
            quantity=args.quantity,
            price=args.price,
            fee=args.fee,
            note=args.note,
            allow_unknown=args.allow_unknown,
        )
    except ValueError as exc:
        print(f"[FAIL] {exc}")
        return 1

    print(
        f"[OK] 已追加 {event.event_type} {event.instrument_id} "
        f"{event.quantity:g} 股 @ {event.price:g}，事件 {event.event_id}"
    )
    return 0


def _cmd_holding_import(args: argparse.Namespace) -> int:
    from .application.holdings_service import import_holdings
    from .data.repositories.sqlite_repo import SqliteRepository

    path = Path(args.file)
    if not path.is_file():
        print(f"[FAIL] 文件不存在：{path}")
        return 1

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()

    try:
        result = import_holdings(
            repo,
            path,
            apply=args.apply,
            allow_unknown=args.allow_unknown,
        )
    except ValueError as exc:
        print(f"[FAIL] {exc}")
        return 1

    print(
        f"解析 {result.rows} 行，有效事件 {len(result.events)}，"
        f"重复跳过 {len(result.skipped)}，错误 {len(result.errors)}"
    )
    for event in result.events[:10]:
        print(
            f"  {event.event_date} {event.event_type:<4} {event.instrument_id} "
            f"{event.quantity:g} @ {event.price:g}"
        )
    for message in result.errors[:10]:
        print(f"  [FAIL] {message}")
    if result.errors:
        return 1
    if args.apply:
        print(f"[OK] 已写入 {result.appended} 条持仓事件")
    else:
        print("[DRY-RUN] 加 --apply 才会写入数据库")
    return 0


def _cmd_holding_review(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.holdings_service import run_holdings_review_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        as_of = date_cls.fromisoformat(args.as_of or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()

    try:
        outcome = run_holdings_review_and_archive(
            repo,
            as_of=as_of,
            out_root=args.out_dir,
            selection_run_id=args.selection_run or None,
            single_limit=args.single_limit,
            track_limit=args.track_limit,
        )
    except ValueError as exc:
        print(f"[FAIL] 持仓复盘失败：{exc}")
        return 1
    if outcome.status != "completed":
        print(f"[FAIL] 持仓复盘失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1

    summary = outcome.summary
    def pct(value: float | None) -> str:
        return "—" if value is None else f"{value:.2%}"

    print(f"run_id：{outcome.run_id}")
    print(
        f"持仓 {summary.get('positions')}，市值 {summary.get('market_value'):,.2f}，"
        f"浮动盈亏 {summary.get('unrealized_pnl'):,.2f}，"
        f"已实现 {summary.get('realized_pnl'):,.2f}"
    )
    print(
        f"告警 {summary.get('alerts')}，缺行情 {summary.get('missing_prices')}，"
        f"模型重合 {pct(summary.get('overlap_weight'))}，"
        f"单边偏离 {pct(summary.get('tracking_diff'))}"
    )
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_prosperity(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.prosperity_service import run_prosperity_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository
    from .infrastructure.config import load_strategy_config

    try:
        as_of = date_cls.fromisoformat(args.as_of or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    strategy = load_strategy_config(args.config)
    outcome = run_prosperity_and_archive(
        repo,
        strategy,
        as_of,
        out_root=args.out_dir,
        strategy_source=str(args.config),
        report_type=args.report_type,
        baseline_run_id=args.baseline_run or None,
    )
    if outcome.status != "completed":
        print(f"[FAIL] 景气度看板生成失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    summary = outcome.summary
    print(f"run_id：{outcome.run_id}")
    print(
        f"赛道 {summary.get('tracks')}，人工观察 {summary.get('notes')}，"
        f"数据时点 {summary.get('data_date')}，行情日期 {summary.get('price_date')}"
    )
    if summary.get("baseline_run_id"):
        signals = summary.get("signals") or {}
        print(
            f"季度对比：上期 {summary['baseline_run_id']}，"
            + "，".join(f"{key} {value}" for key, value in signals.items())
        )
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_prosperity_note(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.prosperity_service import add_prosperity_note
    from .data.repositories.sqlite_repo import SqliteRepository
    from .infrastructure.config import load_strategy_config

    try:
        as_of = date_cls.fromisoformat(args.as_of or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    strategy = load_strategy_config(args.config)
    try:
        note = add_prosperity_note(
            repo,
            strategy,
            track_id=args.track,
            item=args.item,
            as_of=as_of,
            value=args.value,
            unit=args.unit,
            source=args.source,
            note=args.note,
        )
    except ValueError as exc:
        print(f"[FAIL] {exc}")
        return 1
    print(f"[OK] 已记录 {note.track_id} / {note.item}（{note.as_of}），编号 {note.note_id}")
    return 0


def _cmd_etf_benchmark_sync(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.benchmark_service import sync_etf_benchmarks
    from .data.adapters.akshare_adapter import AkShareAdapter
    from .data.adapters.base import (
        AdapterError,
        CircuitBreaker,
        RateLimiter,
        RawStore,
        RetryPolicy,
    )
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        start = date_cls.fromisoformat(args.start)
        end = date_cls.fromisoformat(args.end or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2
    if end <= start:
        print("[FAIL] 结束日期必须晚于开始日期")
        return 2
    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    codes = [item.strip() for item in args.codes.split(",") if item.strip()] or None
    adapter = AkShareAdapter(
        raw_store=RawStore(args.raw_dir),
        limiter=RateLimiter(args.min_interval),
        breaker=CircuitBreaker(args.breaker_threshold, args.breaker_cooldown),
        policy=RetryPolicy(),
    )
    try:
        stats = sync_etf_benchmarks(
            repo, adapter, start=start, end=end, codes=codes
        )
    except AdapterError as exc:
        print(f"[FAIL] ETF 净值同步失败：{exc}")
        return 1
    print(f"[OK] ETF {len(stats['codes'])} 只，写入 {stats['rows']} 行，失败 {len(stats['failures'])}")
    for message in stats["failures"][:5]:
        print(f"     [WARN] {message}")
    return 0


def _cmd_valuation_risk(args: argparse.Namespace) -> int:
    from .application.valuation_service import run_valuation_risk_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    outcome = run_valuation_risk_and_archive(
        repo,
        selection_run_id=args.selection_run or None,
        watch_percentile=args.watch,
        extreme_percentile=args.extreme,
        min_observations=args.min_observations,
        out_root=args.out_dir,
    )
    if outcome.status != "completed":
        print(f"[FAIL] 估值风险诊断失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    summary = outcome.summary

    def pct(value):
        return "—" if value is None else f"{value:.2%}"

    print(f"run_id：{outcome.run_id}")
    print(
        f"持仓 {summary['holdings']}，已覆盖权重 {pct(summary['covered_weight'])}，"
        f"PE 分位 {pct(summary['pe_weighted_percentile'])}，"
        f"PB 分位 {pct(summary['pb_weighted_percentile'])}"
    )
    print(
        f"高估权重 {pct(summary['high_valuation_weight'])}，"
        f"极端估值权重 {pct(summary['extreme_valuation_weight'])}"
    )
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_overlay_whatif(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.overlay_service import run_overlay_whatif_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository
    from .infrastructure.config import load_strategy_config

    try:
        start = date_cls.fromisoformat(args.start)
        end = date_cls.fromisoformat(args.end or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2
    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    strategy = load_strategy_config(args.config)
    outcome = run_overlay_whatif_and_archive(
        repo,
        strategy,
        start,
        end,
        frequency=args.freq,
        extreme_percentile=args.extreme,
        downside_quantile=args.downside,
        out_root=args.out_dir,
        strategy_source=str(args.config),
    )
    if outcome.status != "completed":
        print(f"[FAIL] 风险叠加试验失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    import json

    payload = json.loads((outcome.out_dir / "whatif.json").read_text(encoding="utf-8"))

    def pct(value):
        return "—" if value is None else f"{value:.2%}"

    print(f"run_id：{outcome.run_id}")
    print(f"调仓 {payload.get('rebalances')} 次")
    print(
        f"{'变体':<16}{'年化':>9}{'相对':>9}{'回撤':>9}{'相对':>9}"
        f"{'夏普':>7}{'换手':>7}{'影响':>6}"
    )
    for row in payload.get("rows", []):
        print(
            f"{row['label']:<16}{pct(row.get('annualized_return')):>9}"
            f"{pct(row.get('delta_annualized')):>9}"
            f"{pct(row.get('max_drawdown')):>9}"
            f"{pct(row.get('delta_max_drawdown')):>9}"
            f"{(row.get('sharpe') or 0):>7.2f}"
            f"{(row.get('annualized_turnover') or 0):>7.2f}"
            f"{row.get('affected_events', 0):>6}"
        )
    print(f"\n结论：{payload.get('takeaway')}")
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_downside_validate(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.overlay_service import run_overlay_whatif_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository
    from .infrastructure.config import load_strategy_config

    try:
        start = date_cls.fromisoformat(args.start)
        end = date_cls.fromisoformat(args.end or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2
    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    strategy = load_strategy_config(args.config)
    outcome = run_overlay_whatif_and_archive(
        repo,
        strategy,
        start,
        end,
        frequency=args.freq,
        extreme_percentile=args.extreme,
        downside_quantile=args.downside,
        variant_labels=("下行波动门槛",),
        include_slices=True,
        run_type="overlay_validation",
        out_root=args.out_dir,
        strategy_source=str(args.config),
    )
    if outcome.status != "completed":
        print(f"[FAIL] 下行波动门槛验证失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    import json

    payload = json.loads((outcome.out_dir / "whatif.json").read_text(encoding="utf-8"))

    def pct(value):
        return "—" if value is None else f"{value:.2%}"

    def signed(value):
        return "—" if value is None else f"{value:+.2%}"

    print(f"run_id：{outcome.run_id}")
    print(f"调仓 {payload.get('rebalances')} 次")
    print("\n滚动起点：")
    print(
        f"{'窗口':<10}{'基线年化':>10}{'门槛年化':>10}{'年化差':>10}"
        f"{'基线回撤':>10}{'门槛回撤':>10}{'回撤差':>10}"
    )
    for row in payload.get("rolling_rows", []):
        print(
            f"{row['label']:<10}{pct(row.get('baseline_annualized')):>10}"
            f"{pct(row.get('gate_annualized')):>10}"
            f"{signed(row.get('delta_annualized')):>10}"
            f"{pct(row.get('baseline_max_drawdown')):>10}"
            f"{pct(row.get('gate_max_drawdown')):>10}"
            f"{signed(row.get('delta_max_drawdown')):>10}"
        )
    print("\n样本外分段：")
    print(
        f"{'分段':<10}{'基线年化':>10}{'门槛年化':>10}{'年化差':>10}"
        f"{'基线回撤':>10}{'门槛回撤':>10}{'回撤差':>10}"
    )
    for row in payload.get("split_rows", []):
        print(
            f"{row['label']:<10}{pct(row.get('baseline_annualized')):>10}"
            f"{pct(row.get('gate_annualized')):>10}"
            f"{signed(row.get('delta_annualized')):>10}"
            f"{pct(row.get('baseline_max_drawdown')):>10}"
            f"{pct(row.get('gate_max_drawdown')):>10}"
            f"{signed(row.get('delta_max_drawdown')):>10}"
        )
    print(f"\n结论：{payload.get('verdict')}")
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_benchmark_review(args: argparse.Namespace) -> int:
    from .application.benchmark_service import build_benchmark_review
    from .data.repositories.sqlite_repo import SqliteRepository

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    run_id = args.backtest_run
    if not run_id:
        runs = repo.load_research_runs(limit=1, run_type="backtest", status="completed")
        if runs.empty:
            print("[FAIL] 没有已完成回测")
            return 1
        run_id = runs.iloc[0]["run_id"]
    try:
        review = build_benchmark_review(repo, run_id)
    except ValueError as exc:
        print(f"[FAIL] {exc}")
        return 1
    strategy = review.strategy_metrics

    def pct(value):
        return "—" if value is None else f"{value:.2%}"

    print(f"回测：{run_id}　区间 {strategy.get('start')} ~ {strategy.get('end')}")
    print(
        f"策略：累计 {pct(strategy.get('total_return'))}，"
        f"年化 {pct(strategy.get('annualized_return'))}，"
        f"最大回撤 {pct(strategy.get('max_drawdown'))}"
    )
    print("\nETF 对照：")
    print(f"{'代码':<12}{'名称':<12}{'策略年化':>10}{'ETF年化':>10}{'超额':>10}{'IR':>8}")
    for row in review.etf_rows:
        print(
            f"{row['code']:<12}{row['name']:<12}"
            f"{pct(row.get('strategy_annualized')):>10}"
            f"{pct(row.get('etf_annualized')):>10}"
            f"{pct(row.get('excess_annualized')):>10}"
            f"{(row.get('information_ratio') if row.get('information_ratio') is not None else 0):>8.2f}"
        )
    print("\n滚动起点：")
    print(f"{'起点':<8}{'策略年化':>10}{'基准年化':>10}{'超额':>10}{'最大回撤':>10}")
    for row in review.rolling_rows:
        print(
            f"{row['start_year']:<8}{pct(row.get('annualized_return')):>10}"
            f"{pct(row.get('benchmark_annualized')):>10}"
            f"{pct(row.get('excess_annualized')):>10}"
            f"{pct(row.get('max_drawdown')):>10}"
        )
    return 0


def _cmd_schedule_status(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.schedule_service import plan_statuses
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        as_of = date_cls.fromisoformat(args.as_of or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2
    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    print(f"数据时点：{as_of}　行情日期：{plan_statuses(repo, as_of)[0].trade_date or '无'}")
    print(f"{'计划':<10}{'到期':<6}{'最后成功':<22}{'数据截至':<14}{'状态':<10}说明")
    print("-" * 92)
    for item in plan_statuses(repo, as_of):
        print(
            f"{item.label:<10}{'是' if item.due else '否':<6}"
            f"{(item.last_success or '—'):<22}{(item.data_cutoff or '—'):<14}"
            f"{(item.last_status or '—'):<10}{item.reason}"
        )
    return 0


def _cmd_schedule_run(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.schedule_service import run_plan
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        as_of = date_cls.fromisoformat(args.as_of or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2
    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    try:
        result = run_plan(
            repo,
            args.plan,
            as_of=as_of,
            config_path=args.config,
            if_due=args.if_due,
            allow_stale=args.allow_stale,
            include_risk=not args.no_risk,
            selections_root=args.selections_dir,
            tracking_root=args.tracking_dir,
            risk_root=args.risk_dir,
        )
    except ValueError as exc:
        print(f"[FAIL] {exc}")
        return 1
    if result["status"] != "success":
        print(f"[{result['status'].upper()}] {result.get('error') or result.get('reason')}")
        return 0 if result["status"] == "skipped" else 1
    print(
        f"[OK] {args.plan}：选股 {result.get('selection_run_id')}，"
        f"报告 {result.get('tracking_run_id')}，数据截至 {result.get('data_cutoff')}"
    )
    if result.get("risk_run_id"):
        print(f"     风险报告 {result['risk_run_id']}")
    return 0


def _cmd_risk_sync(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.risk_service import sync_risk_events
    from .data.adapters.akshare_adapter import AkShareAdapter
    from .data.adapters.base import (
        AdapterError,
        CircuitBreaker,
        RateLimiter,
        RawStore,
        RetryPolicy,
    )
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        as_of = date_cls.fromisoformat(args.as_of or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    adapter = AkShareAdapter(
        raw_store=RawStore(args.raw_dir),
        limiter=RateLimiter(args.min_interval),
        breaker=CircuitBreaker(args.breaker_threshold, args.breaker_cooldown),
        policy=RetryPolicy(),
    )
    try:
        stats = sync_risk_events(
            repo,
            adapter,
            as_of=as_of,
            include_news=not args.no_news,
            max_announcements=args.max_events,
            max_news=args.max_news,
        )
    except AdapterError as exc:
        print(f"[FAIL] 风险事件同步失败：{exc}")
        return 1
    print(
        f"[OK] {stats['as_of']} 候选 {stats['candidates']}，新增 {stats['inserted']}，"
        f"失败 {len(stats['failures'])}"
    )
    for message in stats["failures"][:5]:
        print(f"     [WARN] {message}")
    return 0


def _cmd_risk_note(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.risk_service import add_risk_note
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        as_of = date_cls.fromisoformat(args.as_of or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    try:
        note = add_risk_note(
            repo,
            theme=args.theme,
            score=args.score,
            as_of=as_of,
            scope=args.scope,
            track_id=args.track or "",
            direction=args.direction,
            source=args.source,
            evidence=args.evidence,
            note=args.note,
        )
    except ValueError as exc:
        print(f"[FAIL] {exc}")
        return 1
    print(f"[OK] 已记录 {note.theme} 评分 {note.score:.1f}（{note.as_of}），编号 {note.note_id}")
    return 0


def _cmd_risk_report(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.risk_service import run_risk_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        as_of = date_cls.fromisoformat(args.as_of or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    outcome = run_risk_and_archive(
        repo, as_of=as_of, days=args.days, out_root=args.out_dir
    )
    if outcome.status != "completed":
        print(f"[FAIL] 风险报告失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    summary = outcome.summary
    print(f"run_id：{outcome.run_id}")
    print(
        f"事件 {summary.get('events')}，未复核 {summary.get('unreviewed')}，"
        f"风险/关注 {summary.get('risk_events')}，评分项 {summary.get('scorecard')}"
    )
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_risk_ack(args: argparse.Namespace) -> int:
    from .application.risk_service import ack_risk_event
    from .data.repositories.sqlite_repo import SqliteRepository

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    if not ack_risk_event(repo, args.event_id):
        print(f"[FAIL] 事件不存在：{args.event_id}")
        return 1
    print(f"[OK] 事件已标记复核：{args.event_id}")
    return 0


def _cmd_fund_sync(args: argparse.Namespace) -> int:
    from .application.fund_service import sync_fund_data
    from .data.adapters.akshare_adapter import AkShareAdapter
    from .data.adapters.base import (
        AdapterError,
        CircuitBreaker,
        RateLimiter,
        RawStore,
        RetryPolicy,
    )
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        years = [int(item.strip()) for item in args.years.split(",") if item.strip()]
    except ValueError:
        print(f"[FAIL] 年份格式错误：{args.years}")
        return 2
    if not years:
        print("[FAIL] 至少提供一个年份")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    if args.replace:
        repo.clear_funds()
        print("[INFO] 已清空旧基金与持仓，按本次筛选重建")
    adapter = AkShareAdapter(
        raw_store=RawStore(args.raw_dir),
        limiter=RateLimiter(args.min_interval),
        breaker=CircuitBreaker(args.breaker_threshold, args.breaker_cooldown),
        policy=RetryPolicy(),
    )
    try:
        stats = sync_fund_data(
            repo,
            adapter,
            years=years,
            max_funds=args.max_funds,
        )
    except AdapterError as exc:
        print(f"[FAIL] 基金数据同步失败：{exc}")
        return 1
    print(
        f"[OK] 基金 {stats['funds']} 只，年份 {stats['years']}，"
        f"持仓 {stats['holdings_rows']} 行，失败 {len(stats['failures'])} 个"
    )
    for message in stats["failures"][:5]:
        print(f"     [WARN] {message}")
    return 0


def _cmd_global_sync(args: argparse.Namespace) -> int:
    from .application.fund_service import sync_global_fund_data
    from .data.adapters.akshare_adapter import AkShareAdapter
    from .data.adapters.base import (
        AdapterError,
        CircuitBreaker,
        RateLimiter,
        RawStore,
        RetryPolicy,
    )
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        years = [int(item.strip()) for item in args.years.split(",") if item.strip()]
    except ValueError:
        print(f"[FAIL] 年份格式错误：{args.years}")
        return 2
    if not years:
        print("[FAIL] 至少提供一个年份")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    adapter = AkShareAdapter(
        raw_store=RawStore(args.raw_dir),
        limiter=RateLimiter(args.min_interval),
        breaker=CircuitBreaker(args.breaker_threshold, args.breaker_cooldown),
        policy=RetryPolicy(),
    )
    try:
        stats = sync_global_fund_data(
            repo, adapter, years=years, max_funds=args.max_funds
        )
    except AdapterError as exc:
        print(f"[FAIL] 全球基金数据同步失败：{exc}")
        return 1
    print(
        f"[OK] QDII/全球基金 {stats['funds']} 只，年份 {stats['years']}，"
        f"持仓 {stats['holdings_rows']} 行，失败 {len(stats['failures'])} 个"
    )
    for message in stats["failures"][:5]:
        print(f"     [WARN] {message}")
    return 0


def _cmd_global_map(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.global_service import run_global_mapping_and_archive
    from .data.adapters.akshare_adapter import AkShareAdapter
    from .data.adapters.base import (
        CircuitBreaker,
        RateLimiter,
        RawStore,
        RetryPolicy,
    )
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        as_of = date_cls.fromisoformat(args.as_of or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    adapter = AkShareAdapter(
        raw_store=RawStore(args.raw_dir),
        limiter=RateLimiter(args.min_interval),
        breaker=CircuitBreaker(args.breaker_threshold, args.breaker_cooldown),
        policy=RetryPolicy(),
    )
    outcome = run_global_mapping_and_archive(
        repo,
        adapter,
        as_of=as_of,
        max_stocks=args.max_stocks,
        out_root=args.out_dir,
    )
    if outcome.status != "completed":
        print(f"[FAIL] 全球映射失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    summary = outcome.summary
    print(f"run_id：{outcome.run_id}")
    print(
        f"股票 {summary.get('stocks')}，基金 {summary.get('funds')}，"
        f"有评分 {summary.get('scored')}，高置信 {summary.get('high_confidence')}"
    )
    print(f"报告：{outcome.out_dir / 'report.md'}")
    return 0


def _cmd_fund_nav_sync(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.fund_nav_service import sync_fund_nav
    from .data.adapters.akshare_adapter import AkShareAdapter
    from .data.adapters.base import (
        AdapterError,
        CircuitBreaker,
        RateLimiter,
        RawStore,
        RetryPolicy,
    )
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        start = date_cls.fromisoformat(args.start)
        end = date_cls.fromisoformat(args.end or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2
    if end < start:
        print("[FAIL] 结束日期早于开始日期")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    if repo.load_funds().empty and not args.codes.strip():
        print("[FAIL] fund 表为空，请先运行 fund-sync / global-sync，或用 --codes 指定基金")
        return 1

    adapter = AkShareAdapter(
        raw_store=RawStore(args.raw_dir),
        limiter=RateLimiter(args.min_interval),
        breaker=CircuitBreaker(args.breaker_threshold, args.breaker_cooldown),
        policy=RetryPolicy(),
    )
    codes = [item.strip() for item in args.codes.split(",") if item.strip()]
    try:
        stats = sync_fund_nav(
            repo,
            adapter,
            fund_codes=codes or None,
            start=start,
            end=end,
            progress=lambda index, total, code, rows: print(
                f"... {index}/{total} {code}：{rows} 行"
            ),
        )
    except (AdapterError, ValueError) as exc:
        print(f"[FAIL] 净值同步失败：{exc}")
        return 1
    print(
        f"[OK] 基金 {stats['funds']} 只，净值 {stats['rows']} 行，"
        f"最新 {stats['latest_nav_date'] or '—'}，失败 {len(stats['failures'])} 个"
    )
    for message in stats["failures"][:5]:
        print(f"     [WARN] {message}")
    return 1 if stats["failures"] else 0


def _cmd_etf_quality(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.fund_etf_service import run_etf_quality_and_archive
    from .data.adapters.akshare_adapter import AkShareAdapter
    from .data.adapters.base import CircuitBreaker, RateLimiter, RawStore, RetryPolicy
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        as_of = date_cls.fromisoformat(args.as_of or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    adapter = AkShareAdapter(
        raw_store=RawStore(args.raw_dir),
        limiter=RateLimiter(args.min_interval),
        breaker=CircuitBreaker(args.breaker_threshold, args.breaker_cooldown),
        policy=RetryPolicy(),
    )
    codes = [item.strip() for item in args.codes.split(",") if item.strip()]
    outcome = run_etf_quality_and_archive(
        repo,
        adapter,
        fund_codes=codes or None,
        days=args.days,
        as_of=as_of,
        sync=not args.skip_sync,
        out_root=args.out_dir,
    )
    if outcome.status != "completed":
        print(f"[FAIL] ETF 质量生成失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    summary = outcome.summary
    average = summary.get("average_premium")
    average_text = "—" if average is None else f"{average:.2%}"
    print(f"run_id：{outcome.run_id}")
    print(
        f"基金 {summary.get('funds')}，有基准 {summary.get('with_benchmark')}，"
        f"有跟踪误差 {summary.get('with_tracking_error')}，平均折溢价 {average_text}"
    )
    print(f"报告：{outcome.out_dir / 'report.md'}")
    return 0


def _cmd_fund_fee_sync(args: argparse.Namespace) -> int:
    from .application.fund_attribution_service import sync_fund_fees
    from .data.adapters.akshare_adapter import AkShareAdapter
    from .data.adapters.base import (
        AdapterError,
        CircuitBreaker,
        RateLimiter,
        RawStore,
        RetryPolicy,
    )
    from .data.repositories.sqlite_repo import SqliteRepository

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    adapter = AkShareAdapter(
        raw_store=RawStore(args.raw_dir),
        limiter=RateLimiter(args.min_interval),
        breaker=CircuitBreaker(args.breaker_threshold, args.breaker_cooldown),
        policy=RetryPolicy(),
    )
    codes = [item.strip() for item in args.codes.split(",") if item.strip()]
    try:
        stats = sync_fund_fees(repo, adapter, fund_codes=codes or None)
    except AdapterError as exc:
        print(f"[FAIL] 费率同步失败：{exc}")
        return 1
    print(
        f"[OK] 基金 {stats['funds']} 只，费率 {stats['rows']} 条，"
        f"失败 {len(stats['failures'])} 个"
    )
    for message in stats["failures"][:5]:
        print(f"     [WARN] {message}")
    return 1 if stats["failures"] else 0


def _cmd_fund_attribution(args: argparse.Namespace) -> int:
    from datetime import date as date_cls
    from datetime import timedelta

    from .application.fund_attribution_service import run_fund_attribution_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        end = date_cls.fromisoformat(args.end or date_cls.today().isoformat())
        start = (
            date_cls.fromisoformat(args.start)
            if args.start
            else end - timedelta(days=365)
        )
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2
    if end <= start:
        print("[FAIL] 结束日期必须晚于开始日期")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    codes = [item.strip() for item in args.codes.split(",") if item.strip()]
    outcome = run_fund_attribution_and_archive(
        repo,
        fund_codes=codes or None,
        start=start,
        end=end,
        out_root=args.out_dir,
    )
    if outcome.status != "completed":
        print(f"[FAIL] 基金归因生成失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    summary = outcome.summary
    average_fee = summary.get("average_annual_fee")
    average_excess = summary.get("average_excess_annualized")
    fee_text = "—" if average_fee is None else f"{average_fee:.2%}"
    excess_text = "—" if average_excess is None else f"{average_excess:.2%}"
    print(f"run_id：{outcome.run_id}")
    print(
        f"基金 {summary.get('funds')}，有基准 {summary.get('with_benchmark')}，"
        f"跳过 {summary.get('skipped')}，平均年费率 {fee_text}，"
        f"平均超额年化 {excess_text}"
    )
    print(f"报告：{outcome.out_dir / 'report.md'}")
    return 0


def _cmd_hybrid_portfolio(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.hybrid_service import run_hybrid_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository
    from .infrastructure.config import load_strategy_config
    from .domain.strategy import ConfigError

    try:
        as_of = date_cls.fromisoformat(args.as_of or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2
    try:
        strategy = load_strategy_config(args.config)
    except ConfigError as exc:
        print(f"[FAIL] {exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    outcome = run_hybrid_and_archive(
        repo, strategy, as_of=as_of, out_root=args.out_dir
    )
    if outcome.status != "completed":
        print(f"[FAIL] 混合组合生成失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    summary = outcome.summary
    print(f"run_id：{outcome.run_id}")
    print(
        f"股票 {summary.get('stock_weight', 0.0):.2%}，"
        f"板块替代 {summary.get('a_fund_weight', 0.0):.2%}，"
        f"海外基金 {summary.get('overseas_fund_weight', 0.0):.2%}，"
        f"现金 {summary.get('cash_weight', 0.0):.2%}，"
        f"基金数 {summary.get('funds')}，"
        f"海外暴露 {summary.get('overseas_exposure', 0.0):.2%}"
    )
    print(f"报告：{outcome.out_dir / 'report.md'}")
    return 0


def _cmd_hybrid_benchmark(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.hybrid_benchmark_service import run_hybrid_benchmark_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        end = date_cls.fromisoformat(args.end) if args.end else None
        start = date_cls.fromisoformat(args.start) if args.start else None
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2
    if start is not None and end is not None and end <= start:
        print("[FAIL] 结束日期必须晚于开始日期")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    try:
        outcome = run_hybrid_benchmark_and_archive(
            repo,
            hybrid_run_id=args.hybrid_run or None,
            start=start,
            end=end,
            stock_benchmark=args.stock_benchmark,
            out_root=args.out_dir,
        )
    except ValueError as exc:
        print(f"[FAIL] {exc}")
        return 1
    if outcome.status != "completed":
        print(f"[FAIL] 混合基准生成失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    summary = outcome.summary
    reference = summary.get("reference_annualized")
    benchmark = summary.get("benchmark_annualized")
    excess = summary.get("excess_annualized")
    reference_text = "—" if reference is None else f"{reference:.2%}"
    benchmark_text = "—" if benchmark is None else f"{benchmark:.2%}"
    excess_text = "—" if excess is None else f"{excess:.2%}"
    print(f"run_id：{outcome.run_id}")
    print(
        f"参考组合年化 {reference_text}，混合基准年化 {benchmark_text}，"
        f"超额年化 {excess_text}"
    )
    print(f"报告：{outcome.out_dir / 'report.md'}")
    return 0


def _cmd_fund_map(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.fund_service import run_fund_mapping_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        as_of = date_cls.fromisoformat(args.as_of or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()
    try:
        outcome = run_fund_mapping_and_archive(
            repo,
            as_of=as_of,
            selection_run_id=args.selection_run or None,
            out_root=args.out_dir,
        )
    except ValueError as exc:
        print(f"[FAIL] 基金映射失败：{exc}")
        return 1
    if outcome.status != "completed":
        print(f"[FAIL] 基金映射失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    summary = outcome.summary
    print(f"run_id：{outcome.run_id}")
    print(
        f"基金 {summary.get('funds')}，持仓行 {summary.get('holdings_rows')}，"
        f"平均披露覆盖 {summary.get('average_disclosed')}，"
        f"低置信 {summary.get('low_confidence')}"
    )
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_tracking(args: argparse.Namespace) -> int:
    from datetime import date as date_cls

    from .application.tracking_service import run_tracking_and_archive
    from .data.repositories.sqlite_repo import SqliteRepository

    try:
        as_of = date_cls.fromisoformat(args.as_of or date_cls.today().isoformat())
    except ValueError as exc:
        print(f"[FAIL] 日期格式错误：{exc}")
        return 2

    repo = SqliteRepository(args.db)
    if not repo.path.is_file():
        print(f"[FAIL] 数据库不存在：{repo.path}")
        return 1
    repo.init_schema()

    try:
        outcome = run_tracking_and_archive(
            repo,
            as_of=as_of,
            baseline_run_id=args.baseline_run or None,
            current_run_id=args.current_run or None,
            band=args.band,
            notional=args.notional,
            cost_rate=args.cost_rate,
            report_type=args.report_type,
            profile_id=args.profile or None,
            apply_virtual=args.apply_virtual,
            out_root=args.out_dir,
        )
    except ValueError as exc:
        print(f"[FAIL] 调仓专项失败：{exc}")
        return 1
    if outcome.status != "completed":
        print(f"[FAIL] 调仓专项失败：{outcome.error}")
        print(f"       运行日志：{outcome.out_dir / 'run.log'}")
        return 1
    summary = outcome.summary
    print(f"run_id：{outcome.run_id}")
    print(
        f"基线 {summary.get('baseline_source')} → 本期 {summary.get('current_run_id')}，"
        f"记录 {summary.get('rows')} 条"
    )
    print(
        f"单边换手 严格 {summary.get('turnover_strict'):.2%} / "
        f"带宽后 {summary.get('turnover_banded'):.2%}，"
        f"估算成本 {summary.get('cost_estimate'):,.2f}，告警 {summary.get('alerts')}"
    )
    print(f"[OK] 输出目录：{outcome.out_dir}")
    return 0


def _cmd_prune(args: argparse.Namespace) -> int:
    from .application.storage_service import (
        clean_caches,
        format_bytes,
        prune_raw,
        prune_snapshots,
        scan_storage,
    )
    from .data.repositories.sqlite_repo import SqliteRepository

    protected: set[str] = set()
    db_path = Path(args.db)
    if db_path.is_file():
        repo = SqliteRepository(db_path)
        runs = repo.load_research_runs(limit=100000)
        if not runs.empty and "data_snapshot_id" in runs.columns:
            protected = {value for value in runs["data_snapshot_id"].dropna() if value}

    results = [
        prune_snapshots(
            args.snapshot_dir,
            keep_per_name=args.snapshot_keep,
            apply=args.apply,
            protected_ids=protected,
        ),
    ]
    if not args.no_raw:
        results.insert(
            0,
            prune_raw(args.raw_dir, keep_per_source=args.raw_keep, apply=args.apply),
        )
    if args.caches:
        results.append(clean_caches(Path.cwd(), apply=args.apply))

    mode = "执行" if args.apply else "预览（dry-run）"
    print(f"清理模式：{mode}")
    for result in results:
        print(
            f"[{result.scope}] 删除 {result.deleted_files} 个文件 / "
            f"{format_bytes(result.deleted_bytes)}，"
            f"保留 {result.kept_files} 个文件 / {format_bytes(result.kept_bytes)}"
            + (f"，移除目录 {result.removed_dirs}" if result.removed_dirs else "")
        )
        for detail in result.details[:5]:
            print(f"     - {detail}")

    for directory in (args.raw_dir, args.snapshot_dir):
        stats = scan_storage(directory)
        print(
            f"[当前] {directory}: {stats['files']} 个文件 / "
            f"{format_bytes(stats['bytes'])}"
        )
    if not args.apply:
        print("[DRY-RUN] 加 --apply 才会真正删除")
    return 0


def _cmd_snapshot_list(args: argparse.Namespace) -> int:
    from .data.snapshots import list_snapshots

    manifests = list_snapshots(args.snapshot_dir)
    if not manifests:
        print("暂无快照")
        return 0
    for manifest in manifests:
        rows = sum(item["rows"] for item in manifest.datasets.values())
        print(
            f"{manifest.snapshot_id}  {manifest.created_at:%Y-%m-%d %H:%M}  "
            f"rows={rows}  error={manifest.quality['error']}  warning={manifest.quality['warning']}"
        )
    return 0


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ai-infra-quant", description="AI 基础设施量化工作台")
    subparsers = parser.add_subparsers(dest="command", required=True)

    check = subparsers.add_parser("config-check", help="校验策略配置并打印赛道基线权重")
    check.add_argument("--config", default="configs/default.yaml", help="配置文件路径")

    sync = subparsers.add_parser("data-sync", help="同步证券主数据与公告日，并生成快照")
    sync.add_argument("--db", default="data/quant_workbench.db")
    sync.add_argument("--raw-dir", default="data/raw")
    sync.add_argument("--snapshot-dir", default="data/snapshots")
    sync.add_argument(
        "--period",
        action="append",
        default=[],
        help="公告日报告期，可重复，如 2024三季、2024年报",
    )
    sync.add_argument("--min-interval", type=float, default=0.5, help="请求最小间隔秒数")
    sync.add_argument("--breaker-threshold", type=int, default=3)
    sync.add_argument("--breaker-cooldown", type=float, default=300.0)

    data_check = subparsers.add_parser("data-check", help="检查数据库中的数据质量")
    data_check.add_argument("--db", default="data/quant_workbench.db")

    price = subparsers.add_parser("price-sync", help="从 baostock 同步日线行情与 ST 状态")
    price.add_argument("--db", default="data/quant_workbench.db")
    price.add_argument("--raw-dir", default="data/raw")
    price.add_argument("--snapshot-dir", default="data/snapshots")
    price.add_argument("--start", default="2024-01-01")
    price.add_argument("--end", default=None, help="默认今天")
    price.add_argument("--symbols", default="", help="逗号分隔，留空表示全部上市 A 股")
    price.add_argument(
        "--max-symbols", type=int, default=50, help="本轮最多同步多少只；0 表示全部"
    )
    price.add_argument("--min-interval", type=float, default=0.05)
    price.add_argument("--max-failures", type=int, default=5)
    price.add_argument("--stale-days", type=int, default=10)

    fundamental = subparsers.add_parser("fundamental-sync", help="同步财务指标并关联公告日")
    fundamental.add_argument("--db", default="data/quant_workbench.db")
    fundamental.add_argument("--raw-dir", default="data/raw")
    fundamental.add_argument("--snapshot-dir", default="data/snapshots")
    fundamental.add_argument(
        "--period", action="append", required=True, help="报告期，可重复，如 2024三季"
    )
    fundamental.add_argument("--min-interval", type=float, default=0.5)
    fundamental.add_argument("--breaker-threshold", type=int, default=3)
    fundamental.add_argument("--breaker-cooldown", type=float, default=300.0)

    dividend = subparsers.add_parser("dividend-sync", help="同步分红送转公司行动")
    dividend.add_argument("--db", default="data/quant_workbench.db")
    dividend.add_argument("--raw-dir", default="data/raw")
    dividend.add_argument("--snapshot-dir", default="data/snapshots")
    dividend.add_argument(
        "--period", action="append", required=True, help="报告期，可重复，如 2024年报"
    )
    dividend.add_argument("--min-interval", type=float, default=0.5)
    dividend.add_argument("--breaker-threshold", type=int, default=3)
    dividend.add_argument("--breaker-cooldown", type=float, default=300.0)

    adjust = subparsers.add_parser("adjust-sync", help="同步 baostock 复权因子")
    adjust.add_argument("--db", default="data/quant_workbench.db")
    adjust.add_argument("--raw-dir", default="data/raw")
    adjust.add_argument("--snapshot-dir", default="data/snapshots")
    adjust.add_argument("--start", default="2024-01-01")
    adjust.add_argument("--end", default=None, help="默认今天")
    adjust.add_argument("--symbols", default="", help="逗号分隔，留空表示全部上市 A 股")
    adjust.add_argument(
        "--max-symbols", type=int, default=50, help="本轮最多同步多少只；0 表示全部"
    )
    adjust.add_argument("--min-interval", type=float, default=0.05)
    adjust.add_argument("--max-failures", type=int, default=5)

    benchmark = subparsers.add_parser(
        "benchmark-sync", help="从 baostock 同步外部指数日线（默认沪深300）"
    )
    benchmark.add_argument("--db", default="data/quant_workbench.db")
    benchmark.add_argument("--raw-dir", default="data/raw")
    benchmark.add_argument(
        "--code", action="append", default=None, help="如 sh.000300，可重复；默认沪深300"
    )
    benchmark.add_argument("--start", default="2021-01-01")
    benchmark.add_argument("--end", default=None, help="默认今天")
    benchmark.add_argument("--min-interval", type=float, default=0.05)

    fx_sync = subparsers.add_parser(
        "fx-sync", help="同步人民币汇率（中行牌价，M5-5B 汇率与跨市场对齐）"
    )
    fx_sync.add_argument("--db", default="data/quant_workbench.db")
    fx_sync.add_argument("--raw-dir", default="data/raw")
    fx_sync.add_argument("--pairs", default="USDCNY,HKDCNY", help="逗号分隔")
    fx_sync.add_argument("--start", default="2021-01-01")
    fx_sync.add_argument("--end", default=None, help="默认今天")
    fx_sync.add_argument("--min-interval", type=float, default=0.3)
    fx_sync.add_argument("--breaker-threshold", type=int, default=5)
    fx_sync.add_argument("--breaker-cooldown", type=float, default=120.0)

    backfill = subparsers.add_parser(
        "backfill", help="全量/增量回补行情与复权因子，支持断点续跑"
    )
    backfill.add_argument("--db", default="data/quant_workbench.db")
    backfill.add_argument("--raw-dir", default="data/raw")
    backfill.add_argument("--start", default="2021-01-01")
    backfill.add_argument("--end", default=None, help="默认今天")
    backfill.add_argument("--datasets", default="prices,adjust", help="prices,adjust")
    backfill.add_argument("--chunk-size", type=int, default=200)
    backfill.add_argument("--min-interval", type=float, default=0.05)
    backfill.add_argument("--symbols", default="")
    backfill.add_argument("--max-symbols", type=int, default=0)

    membership = subparsers.add_parser(
        "membership-import", help="从 CSV 导入赛道归属（整表替换）"
    )
    membership.add_argument("--csv", required=True)
    membership.add_argument("--db", default="data/quant_workbench.db")

    candidates = subparsers.add_parser(
        "membership-candidates", help="按主营构成生成赛道归属候选 CSV"
    )
    candidates.add_argument("--db", default="data/quant_workbench.db")
    candidates.add_argument("--raw-dir", default="data/raw")
    candidates.add_argument("--rules", default="configs/track_keywords.yaml")
    candidates.add_argument("--symbols", default="configs/membership_seeds.csv")
    candidates.add_argument("--index", action="append", default=[])
    candidates.add_argument(
        "--industries", default="", help="逗号分隔的申万行业代码前缀，如 C39,C35,I65"
    )
    candidates.add_argument("--out", default="configs/tracks_membership.csv")
    candidates.add_argument("--overrides", default="configs/membership_overrides.csv")
    candidates.add_argument("--min-interval", type=float, default=0.5)
    candidates.add_argument("--breaker-threshold", type=int, default=5)
    candidates.add_argument("--breaker-cooldown", type=float, default=120.0)
    candidates.add_argument("--import", dest="import_", action="store_true")

    history = subparsers.add_parser(
        "membership-history", help="按历史主营构成重建时点赛道归属"
    )
    history.add_argument("--db", default="data/quant_workbench.db")
    history.add_argument("--raw-dir", default="data/raw")
    history.add_argument("--rules", default="configs/track_keywords.yaml")
    history.add_argument("--start", default="2021-01-01", help="生效区间起点")
    history.add_argument("--codes", default="", help="逗号分隔；默认当前归属的全部标的")
    history.add_argument("--skip-sync", action="store_true", help="只用已入库的主营构成")
    history.add_argument("--min-interval", type=float, default=0.3)
    history.add_argument("--breaker-threshold", type=int, default=5)
    history.add_argument("--breaker-cooldown", type=float, default=120.0)

    hybrid_bt = subparsers.add_parser(
        "hybrid-backtest", help="按股票+基金混合组合运行回测（M5-5D）"
    )
    hybrid_bt.add_argument("--db", default="data/quant_workbench.db")
    hybrid_bt.add_argument("--config", default="configs/default.yaml")
    hybrid_bt.add_argument("--start", default="2021-01-01")
    hybrid_bt.add_argument("--end", default=None, help="默认今天")
    hybrid_bt.add_argument("--initial-cash", type=float, default=1_000_000.0)
    hybrid_bt.add_argument("--freq", choices=["monthly", "quarterly"], default="quarterly")
    hybrid_bt.add_argument("--benchmark", default="sh.000300")
    hybrid_bt.add_argument(
        "--fund-price-mode",
        choices=["market", "nav"],
        default="market",
        help="场内 ETF 取价：market=场内价（含折溢价），nav=累计净值（剥离折溢价）",
    )
    hybrid_bt.add_argument("--out-dir", default="output/backtests_hybrid")
    hybrid_bt.add_argument(
        "--execution-capital",
        type=float,
        default=0.0,
        help="执行本金；大于 0 时另跑一遍整手+ETF 降级的执行版并与理想权重对照",
    )
    hybrid_bt.add_argument(
        "--etf-config",
        default="configs/fundized_tracks.yaml",
        help="赛道 ETF 映射来源，读取 hybrid.board_substitutes",
    )

    backtest = subparsers.add_parser("backtest", help="按策略运行历史回测")
    backtest.add_argument("--db", default="data/quant_workbench.db")
    backtest.add_argument("--config", default="configs/default.yaml")
    backtest.add_argument("--start", default="2024-10-01")
    backtest.add_argument("--end", default=None, help="默认今天")
    backtest.add_argument("--initial-cash", type=float, default=1_000_000.0)
    backtest.add_argument("--freq", choices=["monthly", "quarterly"], default="quarterly")
    backtest.add_argument(
        "--benchmark",
        default="sh.000300",
        help="外部指数代码，留空表示使用策略股票池等权",
    )
    backtest.add_argument("--out-dir", default="output/backtests")

    select = subparsers.add_parser("select", help="按指定日期生成候选池与目标权重")
    select.add_argument("--db", default="data/quant_workbench.db")
    select.add_argument("--config", default="configs/default.yaml")
    select.add_argument("--as-of", default=None, help="信号日，默认今天")
    select.add_argument("--out-dir", default="output/selections")

    risk_diagnose = subparsers.add_parser(
        "risk-diagnose", help="风险因子诊断：盈利稳定性与下行波动（不进入默认评分）"
    )
    risk_diagnose.add_argument("--db", default="data/quant_workbench.db")
    risk_diagnose.add_argument("--config", default="configs/default.yaml")
    risk_diagnose.add_argument("--start", default="2021-01-01")
    risk_diagnose.add_argument("--end", default=None, help="默认今天")
    risk_diagnose.add_argument("--freq", choices=["monthly", "quarterly"], default="quarterly")
    risk_diagnose.add_argument("--out-dir", default="output/risk_factors")

    valuation_risk = subparsers.add_parser(
        "valuation-risk", help="估值风险：PE/PB 历史分位与组合估值暴露（不进入默认评分）"
    )
    valuation_risk.add_argument("--db", default="data/quant_workbench.db")
    valuation_risk.add_argument("--selection-run", default="", help="默认最新已完成选股")
    valuation_risk.add_argument("--watch", type=float, default=0.80)
    valuation_risk.add_argument("--extreme", type=float, default=0.90)
    valuation_risk.add_argument("--min-observations", type=int, default=8)
    valuation_risk.add_argument("--out-dir", default="output/valuation")

    overlay_whatif = subparsers.add_parser(
        "overlay-whatif", help="极端估值与下行波动门槛的 what-if 回测（不改默认配置）"
    )
    overlay_whatif.add_argument("--db", default="data/quant_workbench.db")
    overlay_whatif.add_argument("--config", default="configs/default.yaml")
    overlay_whatif.add_argument("--start", default="2021-01-01")
    overlay_whatif.add_argument("--end", default=None, help="默认今天")
    overlay_whatif.add_argument(
        "--freq", choices=["monthly", "quarterly"], default="quarterly"
    )
    overlay_whatif.add_argument("--extreme", type=float, default=0.90)
    overlay_whatif.add_argument("--downside", type=float, default=0.80)
    overlay_whatif.add_argument("--out-dir", default="output/overlay")

    downside_validate = subparsers.add_parser(
        "downside-validate", help="下行波动门槛的滚动起点与样本外分段验证"
    )
    downside_validate.add_argument("--db", default="data/quant_workbench.db")
    downside_validate.add_argument("--config", default="configs/default.yaml")
    downside_validate.add_argument("--start", default="2021-01-01")
    downside_validate.add_argument("--end", default=None, help="默认今天")
    downside_validate.add_argument(
        "--freq", choices=["monthly", "quarterly"], default="quarterly"
    )
    downside_validate.add_argument("--extreme", type=float, default=0.90)
    downside_validate.add_argument("--downside", type=float, default=0.80)
    downside_validate.add_argument("--out-dir", default="output/overlay_validation")

    diagnose = subparsers.add_parser("diagnose", help="因子 IC/IR、分组收益与消融诊断")
    diagnose.add_argument("--db", default="data/quant_workbench.db")
    diagnose.add_argument("--config", default="configs/default.yaml")
    diagnose.add_argument("--start", default="2021-01-01")
    diagnose.add_argument("--end", default=None, help="默认今天")
    diagnose.add_argument("--freq", choices=["monthly", "quarterly"], default="monthly")
    diagnose.add_argument("--out-dir", default="output/diagnostics")

    validate = subparsers.add_parser(
        "validate", help="训练/验证/测试、参数敏感性与 walk-forward"
    )
    validate.add_argument("--db", default="data/quant_workbench.db")
    validate.add_argument("--config", default="configs/default.yaml")
    validate.add_argument("--start", default="2021-01-01")
    validate.add_argument("--end", default=None, help="默认今天")
    validate.add_argument("--freq", choices=["monthly", "quarterly"], default="quarterly")
    validate.add_argument("--benchmark", default="sh.000300")
    validate.add_argument("--no-sensitivity", action="store_true", help="只跑基线切分")
    validate.add_argument("--out-dir", default="output/validations")

    stress = subparsers.add_parser("stress", help="历史阶段与假设情景压力测试")
    stress.add_argument("--db", default="data/quant_workbench.db")
    stress.add_argument("--backtest-run", default="", help="默认最新已完成回测")
    stress.add_argument("--selection-run", default="", help="默认最新已完成选股")
    stress.add_argument("--confidence", type=float, default=0.95)
    stress.add_argument(
        "--shock", default="", help="自定义冲击，如 idc_compute=-0.3,optical_module=-0.2"
    )
    stress.add_argument("--out-dir", default="output/stress")

    holding_add = subparsers.add_parser("holding-add", help="追加一条个人持仓事件")
    holding_add.add_argument("--db", default="data/quant_workbench.db")
    holding_add.add_argument("--instrument", required=True, help="如 600000.SH")
    holding_add.add_argument(
        "--type", dest="event_type", choices=["init", "buy", "sell"], required=True
    )
    holding_add.add_argument("--date", default=None, help="事件日期，默认今天")
    holding_add.add_argument("--quantity", type=float, required=True)
    holding_add.add_argument("--price", type=float, required=True)
    holding_add.add_argument("--fee", type=float, default=0.0)
    holding_add.add_argument("--note", default="")
    holding_add.add_argument("--allow-unknown", action="store_true", help="允许不在主数据中的代码")

    holding_import = subparsers.add_parser(
        "holding-import", help="从 CSV/XLSX 导入持仓事件（默认 dry-run）"
    )
    holding_import.add_argument("--db", default="data/quant_workbench.db")
    holding_import.add_argument("--file", required=True)
    holding_import.add_argument("--apply", action="store_true", help="真正写入数据库")
    holding_import.add_argument("--allow-unknown", action="store_true")

    holding_review = subparsers.add_parser(
        "holding-review", help="生成持仓估值、暴露、告警与模型差异报告"
    )
    holding_review.add_argument("--db", default="data/quant_workbench.db")
    holding_review.add_argument("--as-of", default=None, help="数据时点，默认今天")
    holding_review.add_argument("--selection-run", default="", help="默认最新已完成选股")
    holding_review.add_argument("--single-limit", type=float, default=0.25)
    holding_review.add_argument("--track-limit", type=float, default=0.50)
    holding_review.add_argument("--out-dir", default="output/holdings")

    etf_sync = subparsers.add_parser(
        "etf-benchmark-sync", help="同步半导体/芯片/科技等 ETF 累计净值作为对照基准"
    )
    etf_sync.add_argument("--db", default="data/quant_workbench.db")
    etf_sync.add_argument("--raw-dir", default="data/raw")
    etf_sync.add_argument("--start", default="2021-01-01")
    etf_sync.add_argument("--end", default=None, help="默认今天")
    etf_sync.add_argument(
        "--codes",
        default="",
        help="逗号分隔，如 512480.SH,159995.SZ；留空使用默认 ETF 列表",
    )
    etf_sync.add_argument("--min-interval", type=float, default=0.3)
    etf_sync.add_argument("--breaker-threshold", type=int, default=5)
    etf_sync.add_argument("--breaker-cooldown", type=float, default=120.0)

    benchmark_review = subparsers.add_parser(
        "benchmark-review", help="对比 ETF 年化与滚动起点敏感性"
    )
    benchmark_review.add_argument("--db", default="data/quant_workbench.db")
    benchmark_review.add_argument("--backtest-run", default="", help="默认最新回测")

    schedule_status = subparsers.add_parser(
        "schedule-status", help="查看每日/每周/调仓计划的到期、最后成功与数据截至"
    )
    schedule_status.add_argument("--db", default="data/quant_workbench.db")
    schedule_status.add_argument("--as-of", default=None, help="数据时点，默认今天")

    schedule_run = subparsers.add_parser(
        "schedule-run", help="运行每日/每周/调仓计划（先选股，再生成追踪与风险报告）"
    )
    schedule_run.add_argument("--db", default="data/quant_workbench.db")
    schedule_run.add_argument(
        "--plan", choices=["daily", "weekly", "rebalance"], required=True
    )
    schedule_run.add_argument("--as-of", default=None, help="数据时点，默认今天")
    schedule_run.add_argument("--config", default="configs/default.yaml")
    schedule_run.add_argument("--if-due", action="store_true", help="未到期则跳过")
    schedule_run.add_argument(
        "--allow-stale", action="store_true", help="明确允许使用旧行情生成报告"
    )
    schedule_run.add_argument("--no-risk", action="store_true", help="不生成风险报告")
    schedule_run.add_argument("--selections-dir", default="output/selections")
    schedule_run.add_argument("--tracking-dir", default="output/tracking")
    schedule_run.add_argument("--risk-dir", default="output/risk")

    risk_sync = subparsers.add_parser(
        "risk-sync", help="同步研究池公告与科技主题快讯（日批，不做实时）"
    )
    risk_sync.add_argument("--db", default="data/quant_workbench.db")
    risk_sync.add_argument("--raw-dir", default="data/raw")
    risk_sync.add_argument("--as-of", default=None, help="公告日期，默认今天")
    risk_sync.add_argument("--no-news", action="store_true", help="只同步公告")
    risk_sync.add_argument("--max-events", type=int, default=400)
    risk_sync.add_argument("--max-news", type=int, default=120)
    risk_sync.add_argument("--min-interval", type=float, default=0.3)
    risk_sync.add_argument("--breaker-threshold", type=int, default=5)
    risk_sync.add_argument("--breaker-cooldown", type=float, default=120.0)

    risk_note = subparsers.add_parser("risk-note", help="录入慢变量人工评分卡")
    risk_note.add_argument("--db", default="data/quant_workbench.db")
    risk_note.add_argument("--scope", choices=["portfolio", "track"], default="portfolio")
    risk_note.add_argument("--track", default="")
    risk_note.add_argument("--theme", required=True)
    risk_note.add_argument("--score", type=float, required=True)
    risk_note.add_argument("--direction", type=int, choices=[-1, 0, 1], default=0)
    risk_note.add_argument("--as-of", default=None, help="评分日期，默认今天")
    risk_note.add_argument("--source", default="manual")
    risk_note.add_argument("--evidence", default="")
    risk_note.add_argument("--note", default="")

    risk_report = subparsers.add_parser("risk-report", help="生成风险监控报告")
    risk_report.add_argument("--db", default="data/quant_workbench.db")
    risk_report.add_argument("--as-of", default=None, help="数据时点，默认今天")
    risk_report.add_argument("--days", type=int, default=7)
    risk_report.add_argument("--out-dir", default="output/risk")

    risk_ack = subparsers.add_parser("risk-ack", help="标记事件已复核")
    risk_ack.add_argument("--db", default="data/quant_workbench.db")
    risk_ack.add_argument("--event-id", required=True)

    fund_sync = subparsers.add_parser(
        "fund-sync", help="同步科技主题基金列表与持仓（A 股一期）"
    )
    fund_sync.add_argument("--db", default="data/quant_workbench.db")
    fund_sync.add_argument("--raw-dir", default="data/raw")
    fund_sync.add_argument("--max-funds", type=int, default=20)
    fund_sync.add_argument("--years", default="2024,2025,2026")
    fund_sync.add_argument("--replace", action="store_true", help="先清空旧基金与持仓")
    fund_sync.add_argument("--min-interval", type=float, default=0.3)
    fund_sync.add_argument("--breaker-threshold", type=int, default=5)
    fund_sync.add_argument("--breaker-cooldown", type=float, default=120.0)

    fund_map = subparsers.add_parser(
        "fund-map", help="生成基金持仓穿透、覆盖率与模型重合报告"
    )
    fund_map.add_argument("--db", default="data/quant_workbench.db")
    fund_map.add_argument("--as-of", default=None, help="数据时点，默认今天")
    fund_map.add_argument("--selection-run", default="", help="默认最新已完成选股")
    fund_map.add_argument("--out-dir", default="output/fund_mapping")

    fund_nav_sync = subparsers.add_parser(
        "fund-nav-sync", help="同步 ETF/场外基金历史净值（M5-5B）"
    )
    fund_nav_sync.add_argument("--db", default="data/quant_workbench.db")
    fund_nav_sync.add_argument("--raw-dir", default="data/raw")
    fund_nav_sync.add_argument("--codes", default="", help="逗号分隔；默认 fund 表全部基金")
    fund_nav_sync.add_argument("--start", default="2021-01-01")
    fund_nav_sync.add_argument("--end", default=None, help="默认今天")
    fund_nav_sync.add_argument("--min-interval", type=float, default=0.3)
    fund_nav_sync.add_argument("--breaker-threshold", type=int, default=5)
    fund_nav_sync.add_argument("--breaker-cooldown", type=float, default=120.0)

    etf_quality = subparsers.add_parser(
        "etf-quality", help="生成场内 ETF 折溢价、流动性与跟踪误差（M5-5B）"
    )
    etf_quality.add_argument("--db", default="data/quant_workbench.db")
    etf_quality.add_argument("--raw-dir", default="data/raw")
    etf_quality.add_argument("--codes", default="", help="逗号分隔；默认 fund 表全部场内基金")
    etf_quality.add_argument("--days", type=int, default=60, help="折溢价统计窗口（交易日）")
    etf_quality.add_argument("--as-of", default=None, help="数据时点，默认今天")
    etf_quality.add_argument("--skip-sync", action="store_true", help="只用已入库行情与净值")
    etf_quality.add_argument("--out-dir", default="output/etf_quality")
    etf_quality.add_argument("--min-interval", type=float, default=0.3)
    etf_quality.add_argument("--breaker-threshold", type=int, default=5)
    etf_quality.add_argument("--breaker-cooldown", type=float, default=120.0)

    fund_fee_sync = subparsers.add_parser(
        "fund-fee-sync", help="同步基金运作费率（管理/托管/销售服务）"
    )
    fund_fee_sync.add_argument("--db", default="data/quant_workbench.db")
    fund_fee_sync.add_argument("--raw-dir", default="data/raw")
    fund_fee_sync.add_argument("--codes", default="", help="逗号分隔；默认 fund 表全部基金")
    fund_fee_sync.add_argument("--min-interval", type=float, default=0.3)
    fund_fee_sync.add_argument("--breaker-threshold", type=int, default=5)
    fund_fee_sync.add_argument("--breaker-cooldown", type=float, default=120.0)

    fund_attribution = subparsers.add_parser(
        "fund-attribution", help="生成基金收益归因与费率报告（M5-5D 前置）"
    )
    fund_attribution.add_argument("--db", default="data/quant_workbench.db")
    fund_attribution.add_argument("--codes", default="", help="逗号分隔；默认 fund 表全部基金")
    fund_attribution.add_argument("--start", default=None, help="默认结束日前 365 天")
    fund_attribution.add_argument("--end", default=None, help="默认今天")
    fund_attribution.add_argument("--out-dir", default="output/fund_attribution")

    hybrid_portfolio = subparsers.add_parser(
        "hybrid-portfolio", help="生成个股—基金混合组合目标权重与穿透暴露（M5-5D）"
    )
    hybrid_portfolio.add_argument("--db", default="data/quant_workbench.db")
    hybrid_portfolio.add_argument("--config", default="configs/default.yaml")
    hybrid_portfolio.add_argument("--as-of", default=None, help="数据时点，默认今天")
    hybrid_portfolio.add_argument("--out-dir", default="output/hybrid")

    hybrid_benchmark = subparsers.add_parser(
        "hybrid-benchmark", help="生成混合基准并与固定权重参考组合对比（M5-5D）"
    )
    hybrid_benchmark.add_argument("--db", default="data/quant_workbench.db")
    hybrid_benchmark.add_argument("--hybrid-run", default="", help="默认最新已完成混合组合")
    hybrid_benchmark.add_argument("--start", default=None, help="默认结束日前 365 天")
    hybrid_benchmark.add_argument("--end", default=None, help="默认混合组合数据时点")
    hybrid_benchmark.add_argument(
        "--stock-benchmark", default="sh.000300", help="股票袖套基准；pool_equal 为股票池等权"
    )
    hybrid_benchmark.add_argument("--out-dir", default="output/hybrid_benchmark")





    global_sync = subparsers.add_parser(
        "global-sync", help="同步 QDII/全球科技基金列表与持仓（M5-5A-1）"
    )
    global_sync.add_argument("--db", default="data/quant_workbench.db")
    global_sync.add_argument("--raw-dir", default="data/raw")
    global_sync.add_argument("--max-funds", type=int, default=10)
    global_sync.add_argument("--years", default="2025,2026")
    global_sync.add_argument("--min-interval", type=float, default=0.5)
    global_sync.add_argument("--breaker-threshold", type=int, default=5)
    global_sync.add_argument("--breaker-cooldown", type=float, default=120.0)

    global_map = subparsers.add_parser(
        "global-map", help="生成全球当前映射、评分与覆盖率（M5-5A-1，不做历史回测）"
    )
    global_map.add_argument("--db", default="data/quant_workbench.db")
    global_map.add_argument("--raw-dir", default="data/raw")
    global_map.add_argument("--as-of", default=None, help="数据时点，默认今天")
    global_map.add_argument("--max-stocks", type=int, default=50)
    global_map.add_argument("--out-dir", default="output/global_mapping")
    global_map.add_argument("--min-interval", type=float, default=0.5)
    global_map.add_argument("--breaker-threshold", type=int, default=5)
    global_map.add_argument("--breaker-cooldown", type=float, default=120.0)

    tracking = subparsers.add_parser(
        "tracking", help="生成定期追踪与调仓专项（上期/本期目标权重差异、模拟订单与成本）"
    )
    tracking.add_argument("--db", default="data/quant_workbench.db")
    tracking.add_argument("--as-of", default=None, help="数据时点，默认今天")
    tracking.add_argument("--baseline-run", default="", help="上期基线运行 ID，默认自动找更早一期混合组合")
    tracking.add_argument("--current-run", default="", help="本期目标运行 ID，默认最新已完成混合组合")
    tracking.add_argument("--profile", default="", help="跟踪档案，如 default；使用虚拟/真实基线")
    tracking.add_argument(
        "--apply-virtual", action="store_true", help="把本次目标写回虚拟持仓"
    )
    tracking.add_argument("--band", type=float, default=0.02, help="不交易带，如 0.02")
    tracking.add_argument("--notional", type=float, default=1_000_000.0)
    tracking.add_argument("--cost-rate", type=float, default=0.0015, help="单边成本率")
    tracking.add_argument(
        "--report-type", choices=["daily", "weekly", "rebalance"], default="rebalance"
    )
    tracking.add_argument("--out-dir", default="output/tracking")

    execution = subparsers.add_parser(
        "execution-portfolio",
        help="按执行本金把选股或混合组合整手化，归档为执行版组合（可作为混合组合的股票袖套来源）",
    )
    execution.add_argument("--db", default="data/quant_workbench.db")
    execution.add_argument("--source-run", required=True, help="来源选股或混合组合运行 ID")
    execution.add_argument("--as-of", default=None, help="数据时点，默认今天")
    execution.add_argument("--notional", type=float, default=1_000_000.0, help="执行本金")
    execution.add_argument(
        "--etf-config",
        default="configs/fundized_tracks.yaml",
        help="赛道 ETF 映射来源，读取 hybrid.board_substitutes；传空字符串则不做 ETF 降级",
    )
    execution.add_argument(
        "--execution-mode",
        choices=["etf_first", "downgrade"],
        default="etf_first",
        help="etf_first=整条赛道先聚合成 ETF（小资金推荐）；downgrade=逐只个股整手后再改配 ETF",
    )
    execution.add_argument("--out-dir", default="output/executions")

    prosperity = subparsers.add_parser(
        "prosperity", help="生成赛道景气度看板（财务、估值、动量、成交额与拥挤度）"
    )
    prosperity.add_argument("--db", default="data/quant_workbench.db")
    prosperity.add_argument("--config", default="configs/default.yaml")
    prosperity.add_argument("--as-of", default=None, help="数据时点，默认今天")
    prosperity.add_argument("--out-dir", default="output/prosperity")
    prosperity.add_argument(
        "--report-type",
        choices=["snapshot", "quarterly"],
        default="snapshot",
        help="snapshot=单期看板，quarterly=与上期归档对比的季度简报",
    )
    prosperity.add_argument(
        "--baseline-run", default="", help="季度简报的上期看板运行 ID，默认取更早的最近一次"
    )

    prosperity_note = subparsers.add_parser(
        "prosperity-note", help="录入赛道景气度人工观察（价格、订单、产能、库存等）"
    )
    prosperity_note.add_argument("--db", default="data/quant_workbench.db")
    prosperity_note.add_argument("--config", default="configs/default.yaml")
    prosperity_note.add_argument("--track", required=True)
    prosperity_note.add_argument(
        "--item", required=True, help="产品价格 / 订单/招标 / 产能利用率 / 库存 / 其他"
    )
    prosperity_note.add_argument("--value", type=float, default=None)
    prosperity_note.add_argument("--unit", default="")
    prosperity_note.add_argument("--as-of", default=None, help="观察日期，默认今天")
    prosperity_note.add_argument("--source", default="manual")
    prosperity_note.add_argument("--note", default="")

    prune = subparsers.add_parser(
        "prune", help="清理 raw 冗余、旧快照与 Python 缓存（默认 dry-run）"
    )
    prune.add_argument("--db", default="data/quant_workbench.db")
    prune.add_argument("--raw-dir", default="data/raw")
    prune.add_argument("--snapshot-dir", default="data/snapshots")
    prune.add_argument(
        "--raw-keep", type=int, default=1, help="每个来源目录保留最新几个文件"
    )
    prune.add_argument(
        "--snapshot-keep",
        type=int,
        default=0,
        help="每个快照名称保留最新几份；0 表示不清理快照",
    )
    prune.add_argument("--caches", action="store_true", help="同时清理 __pycache__ 等")
    prune.add_argument("--no-raw", action="store_true", help="跳过 raw 清理，只处理其他范围")
    prune.add_argument("--apply", action="store_true", help="真正执行删除")

    runs_archive = subparsers.add_parser(
        "runs-archive", help="归档或恢复单次运行（默认隐藏于下拉）"
    )
    runs_archive.add_argument("--db", default="data/quant_workbench.db")
    runs_archive.add_argument("--run-id", required=True)
    runs_archive.add_argument("--restore", action="store_true", help="恢复已归档运行")

    runs_prune = subparsers.add_parser(
        "runs-prune", help="批量归档或删除历史运行（默认 dry-run）"
    )
    runs_prune.add_argument("--db", default="data/quant_workbench.db")
    runs_prune.add_argument(
        "--keep", type=int, default=20, help="每种类型保留最近 N 条"
    )
    runs_prune.add_argument(
        "--type", action="append", default=[], help="只处理指定 run_type，可重复"
    )
    runs_prune.add_argument(
        "--before", default=None, help="只处理早于该日期的运行（YYYY-MM-DD）"
    )
    runs_prune.add_argument(
        "--status", default=None, help="只处理指定状态，如 failed"
    )
    runs_prune.add_argument(
        "--mode", choices=["archive", "delete"], default="archive"
    )
    runs_prune.add_argument(
        "--keep-output", action="store_true", help="delete 模式保留 output 目录"
    )
    runs_prune.add_argument("--apply", action="store_true", help="真正执行")

    snapshots = subparsers.add_parser("snapshot-list", help="列出本地数据快照")
    snapshots.add_argument("--snapshot-dir", default="data/snapshots")

    args = parser.parse_args(argv)
    if args.command == "config-check":
        return _cmd_config_check(args.config)
    if args.command == "data-sync":
        return _cmd_data_sync(args)
    if args.command == "data-check":
        return _cmd_data_check(args)
    if args.command == "price-sync":
        return _cmd_price_sync(args)
    if args.command == "fundamental-sync":
        return _cmd_fundamental_sync(args)
    if args.command == "dividend-sync":
        return _cmd_dividend_sync(args)
    if args.command == "adjust-sync":
        return _cmd_adjust_sync(args)
    if args.command == "backfill":
        return _cmd_backfill(args)
    if args.command == "benchmark-sync":
        return _cmd_benchmark_sync(args)
    if args.command == "risk-diagnose":
        return _cmd_risk_diagnose(args)
    if args.command == "valuation-risk":
        return _cmd_valuation_risk(args)
    if args.command == "overlay-whatif":
        return _cmd_overlay_whatif(args)
    if args.command == "downside-validate":
        return _cmd_downside_validate(args)
    if args.command == "diagnose":
        return _cmd_diagnose(args)
    if args.command == "validate":
        return _cmd_validate(args)
    if args.command == "stress":
        return _cmd_stress(args)
    if args.command == "holding-add":
        return _cmd_holding_add(args)
    if args.command == "holding-import":
        return _cmd_holding_import(args)
    if args.command == "holding-review":
        return _cmd_holding_review(args)
    if args.command == "etf-benchmark-sync":
        return _cmd_etf_benchmark_sync(args)
    if args.command == "benchmark-review":
        return _cmd_benchmark_review(args)
    if args.command == "schedule-status":
        return _cmd_schedule_status(args)
    if args.command == "schedule-run":
        return _cmd_schedule_run(args)
    if args.command == "risk-sync":
        return _cmd_risk_sync(args)
    if args.command == "risk-note":
        return _cmd_risk_note(args)
    if args.command == "risk-report":
        return _cmd_risk_report(args)
    if args.command == "risk-ack":
        return _cmd_risk_ack(args)
    if args.command == "fund-sync":
        return _cmd_fund_sync(args)
    if args.command == "fund-map":
        return _cmd_fund_map(args)
    if args.command == "fund-nav-sync":
        return _cmd_fund_nav_sync(args)
    if args.command == "etf-quality":
        return _cmd_etf_quality(args)
    if args.command == "fund-fee-sync":
        return _cmd_fund_fee_sync(args)
    if args.command == "fund-attribution":
        return _cmd_fund_attribution(args)
    if args.command == "hybrid-portfolio":
        return _cmd_hybrid_portfolio(args)
    if args.command == "hybrid-benchmark":
        return _cmd_hybrid_benchmark(args)
    if args.command == "global-sync":
        return _cmd_global_sync(args)
    if args.command == "global-map":
        return _cmd_global_map(args)
    if args.command == "tracking":
        return _cmd_tracking(args)
    if args.command == "execution-portfolio":
        return _cmd_execution_portfolio(args)
    if args.command == "prosperity":
        return _cmd_prosperity(args)
    if args.command == "prosperity-note":
        return _cmd_prosperity_note(args)
    if args.command == "prune":
        return _cmd_prune(args)
    if args.command == "membership-import":
        return _cmd_membership_import(args)
    if args.command == "membership-candidates":
        return _cmd_membership_candidates(args)
    if args.command == "membership-history":
        return _cmd_membership_history(args)
    if args.command == "backtest":
        return _cmd_backtest(args)
    if args.command == "hybrid-backtest":
        return _cmd_hybrid_backtest(args)
    if args.command == "runs-archive":
        return _cmd_runs_archive(args)
    if args.command == "runs-prune":
        return _cmd_runs_prune(args)
    if args.command == "fx-sync":
        return _cmd_fx_sync(args)
    if args.command == "select":
        return _cmd_select(args)
    if args.command == "snapshot-list":
        return _cmd_snapshot_list(args)
    parser.error(f"未知命令：{args.command}")
    return 2


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：把数据库损坏等底层错误转成可读失败信息。"""
    try:
        return _main(argv)
    except sqlite3.DatabaseError as exc:
        print(f"[FAIL] 数据库无法读取：{exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
