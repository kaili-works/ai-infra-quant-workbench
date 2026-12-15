"""AkShare 适配器（FR-DATA-001）。

只负责取数与标准化映射；文件保存、入库与快照由应用层编排。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import pandas as pd

from ..schemas.actions import CorporateAction
from ..schemas.disclosure import DisclosureRecord, normalize_disclosure
from ..schemas.fundamentals import FundamentalRecord
from ..schemas.instruments import (
    Instrument,
    infer_exchange,
    is_b_share,
    merge_instruments,
    normalize_bj_instruments,
    normalize_delisted_sh,
    normalize_delisted_sz,
    normalize_sh_instruments,
    normalize_sz_instruments,
    six_digit_code,
    to_instrument_id,
)
from ...domain.selection.candidates import Segment
from .base import (
    AdapterError,
    CircuitBreaker,
    RateLimiter,
    RawStore,
    RetryPolicy,
    call_with_policy,
)

__all__ = ["AkShareAdapter"]


class AkShareAdapter:
    def __init__(
        self,
        raw_store: RawStore | None = None,
        limiter: RateLimiter | None = None,
        breaker: CircuitBreaker | None = None,
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._raw_store = raw_store
        self._limiter = limiter or RateLimiter(0.5)
        self._breaker = breaker or CircuitBreaker(3, 300.0)
        self._policy = policy or RetryPolicy()
        self._sleep = sleep

    def _fetch(self, source: str, func: Callable[..., pd.DataFrame], **kwargs: Any) -> pd.DataFrame:
        frame = call_with_policy(
            lambda: func(**kwargs),
            policy=self._policy,
            limiter=self._limiter,
            breaker=self._breaker,
            sleep=self._sleep,
        )
        if not isinstance(frame, pd.DataFrame):
            raise AdapterError(f"{source} 返回类型非法：{type(frame).__name__}")
        if self._raw_store is not None:
            self._raw_store.save_frame(source, frame)
        return frame

    def fetch_instruments(self) -> list[Instrument]:
        import akshare as ak

        main = self._fetch("akshare.sh_main", ak.stock_info_sh_name_code, symbol="主板A股")
        star = self._fetch("akshare.sh_star", ak.stock_info_sh_name_code, symbol="科创板")
        szse = self._fetch("akshare.sz_a", ak.stock_info_sz_name_code, symbol="A股列表")
        bjse = self._fetch("akshare.bj", ak.stock_info_bj_name_code)

        return merge_instruments(
            normalize_sh_instruments(main, "akshare.stock_info_sh_name_code"),
            normalize_sh_instruments(star, "akshare.stock_info_sh_name_code"),
            normalize_sz_instruments(szse, "akshare.stock_info_sz_name_code"),
            normalize_bj_instruments(bjse, "akshare.stock_info_bj_name_code"),
        )

    def fetch_delisted(self) -> list[Instrument]:
        import akshare as ak

        shse = self._fetch("akshare.sh_delist", ak.stock_info_sh_delist, symbol="全部")
        szse = self._fetch("akshare.sz_delist", ak.stock_info_sz_delist, symbol="终止上市公司")
        return merge_instruments(
            normalize_delisted_sh(shse, "akshare.stock_info_sh_delist"),
            normalize_delisted_sz(szse, "akshare.stock_info_sz_delist"),
        )

    def fetch_disclosure(self, period_label: str) -> list[DisclosureRecord]:
        import akshare as ak

        # 巨潮接口的半年报标签是“2021半年报”，项目内部统一用“2021半年”
        api_period = f"{period_label}报" if period_label.endswith("半年") else period_label
        frame = self._fetch(
            f"akshare.disclosure_{period_label}",
            ak.stock_report_disclosure,
            market="沪深京",
            period=api_period,
        )
        return normalize_disclosure(frame, period_label)

    def fetch_fundamentals(self, period_label: str) -> tuple[list[FundamentalRecord], int]:
        import akshare as ak

        from ..schemas.disclosure import parse_report_period
        from ..schemas.fundamentals import normalize_fundamentals

        date_str = parse_report_period(period_label).strftime("%Y%m%d")
        frame = self._fetch(
            f"akshare.yjbb_{date_str}", ak.stock_yjbb_em, date=date_str
        )
        return normalize_fundamentals(frame, period_label)

    def fetch_corporate_actions(
        self, period_label: str
    ) -> tuple[list[CorporateAction], int]:
        import akshare as ak

        from ..schemas.actions import normalize_corporate_actions
        from ..schemas.disclosure import parse_report_period

        date_str = parse_report_period(period_label).strftime("%Y%m%d")
        frame = self._fetch(f"akshare.fhps_{date_str}", ak.stock_fhps_em, date=date_str)
        return normalize_corporate_actions(frame, period_label)

    def fetch_business_composition(self, instrument_id: str) -> list[Segment]:
        import akshare as ak

        code, _, exchange = instrument_id.partition(".")
        symbol = f"{exchange}{code}"
        frame = self._fetch(f"akshare.zygc_{symbol}", ak.stock_zygc_em, symbol=symbol)
        return normalize_composition(frame)

    def fetch_business_profile(self, instrument_id: str) -> str:
        import akshare as ak

        code = instrument_id.partition(".")[0]
        frame = self._fetch(f"akshare.zyjs_{code}", ak.stock_zyjs_ths, symbol=code)
        if frame.empty:
            return ""
        row = frame.iloc[0]
        return " ".join(
            str(row.get(column, "")) for column in ("主营业务", "产品类型", "产品名称")
        )

    def fetch_fund_list(self) -> pd.DataFrame:
        import akshare as ak

        return self._fetch("akshare.fund_name", ak.fund_name_em)

    def fetch_etf_nav(
        self, code: str, start: date, end: date
    ) -> pd.DataFrame:
        import akshare as ak

        fund = code.split(".")[0]
        return self._fetch(
            f"akshare.etf_nav_{fund}",
            ak.fund_exchange_nav_hist_em,
            fund=fund,
            start_date=start.strftime("%Y%m%d"),
            end_date=end.strftime("%Y%m%d"),
        )

    def fetch_announcements(self, day: date) -> pd.DataFrame:
        import akshare as ak

        return self._fetch(
            f"akshare.notice_{day.strftime('%Y%m%d')}",
            ak.stock_notice_report,
            symbol="全部",
            date=day.strftime("%Y%m%d"),
        )

    def fetch_global_news(self) -> pd.DataFrame:
        import akshare as ak

        return self._fetch("akshare.news_global", ak.stock_news_global_em)

    def fetch_fund_holdings(self, fund_code: str, year: int) -> pd.DataFrame:
        import akshare as ak

        return self._fetch(
            f"akshare.fund_hold_{fund_code}_{year}",
            ak.fund_portfolio_hold_em,
            symbol=fund_code,
            date=str(year),
        )

    def fetch_us_daily(self, symbol: str) -> pd.DataFrame:
        import akshare as ak

        return self._fetch(
            f"akshare.us_daily_{symbol}",
            ak.stock_us_hist_sina,
            symbol=symbol,
        )

    def fetch_hk_daily(self, symbol: str) -> pd.DataFrame:
        import akshare as ak

        return self._fetch(
            f"akshare.hk_daily_{symbol}",
            ak.stock_hk_hist_sina,
            symbol=symbol,
        )

    def fetch_us_financial(self, symbol: str, indicator: str = "年报") -> pd.DataFrame:
        import akshare as ak

        return self._fetch(
            f"akshare.us_fin_{symbol}",
            ak.stock_financial_us_analysis_indicator_em,
            symbol=symbol,
            indicator=indicator,
        )

    def fetch_hk_financial(self, symbol: str) -> pd.DataFrame:
        import akshare as ak

        return self._fetch(
            f"akshare.hk_fin_{symbol}",
            ak.stock_hk_financial_indicator_em,
            symbol=symbol,
        )

    def fetch_fund_nav_exchange(
        self, fund_code: str, start: str, end: str
    ) -> pd.DataFrame:
        """场内基金/ETF 历史净值；日期为 YYYYMMDD。"""
        import akshare as ak

        return self._fetch(
            f"akshare.fund_nav_ex_{fund_code}",
            ak.fund_exchange_nav_hist_em,
            fund=fund_code,
            start_date=start,
            end_date=end,
        )

    def fetch_fund_nav_open(self, fund_code: str) -> pd.DataFrame:
        """场外基金单位净值走势；返回全部历史，由调用方按日期截取。"""
        import akshare as ak

        return self._fetch(
            f"akshare.fund_nav_open_{fund_code}",
            ak.fund_open_fund_info_em,
            symbol=fund_code,
            indicator="单位净值走势",
        )

    def fetch_fund_nav_accum(self, fund_code: str) -> pd.DataFrame:
        """场外基金累计净值走势；用于分红调整，返回全部历史。"""
        import akshare as ak

        return self._fetch(
            f"akshare.fund_nav_accum_{fund_code}",
            ak.fund_open_fund_info_em,
            symbol=fund_code,
            indicator="累计净值走势",
        )

    def fetch_fx_boc(self, symbol: str, start: str, end: str) -> pd.DataFrame:
        """新浪·中行人民币牌价历史（symbol 用中文，如 美元/港币）。"""
        import akshare as ak

        return self._fetch(
            f"akshare.fx_boc_{symbol}",
            ak.fx_boc_rate_sina,
            symbol=symbol,
            start_date=start,
            end_date=end,
        )

    def fetch_etf_daily(self, symbol: str) -> pd.DataFrame:
        """Sina 场内基金日线，symbol 形如 sh513100 / sz159915。"""
        import akshare as ak

        return self._fetch(
            f"akshare.etf_daily_{symbol}",
            ak.fund_etf_hist_sina,
            symbol=symbol,
        )

    def fetch_index_us_daily(self, symbol: str) -> pd.DataFrame:
        """Sina 美股指数日线，symbol 形如 .NDX / .INX / .DJI。"""
        import akshare as ak

        return self._fetch(
            f"akshare.index_us_{symbol.strip('.')}",
            ak.index_us_daily_sina,
            symbol=symbol,
        )

    def fetch_index_hk_daily(self, symbol: str) -> pd.DataFrame:
        """Sina 港股指数日线，symbol 形如 HSTECH / HSI。"""
        import akshare as ak

        return self._fetch(
            f"akshare.index_hk_{symbol}",
            ak.index_hk_daily_sina,
            symbol=symbol,
        )

    def fetch_fund_operating_fees(self, fund_code: str) -> pd.DataFrame:
        """东财基金-运作费用（管理费/托管费/销售服务费）。"""
        import akshare as ak

        return self._fetch(
            f"akshare.fund_fee_{fund_code}",
            ak.fund_fee_em,
            symbol=fund_code,
            indicator="运作费用",
        )

    def fetch_index_constituents(self, index_code: str) -> list[str]:
        import akshare as ak

        frame = self._fetch(
            f"akshare.index_cons_{index_code}", ak.index_stock_cons_csindex, symbol=index_code
        )
        instrument_ids: list[str] = []
        for row in frame.to_dict("records"):
            raw = row.get("成分券代码") or row.get("证券代码") or row.get("code")
            if raw is None:
                continue
            try:
                digits = six_digit_code(raw)
            except ValueError:
                continue
            if is_b_share(digits):
                continue
            instrument_ids.append(to_instrument_id(digits, infer_exchange(digits)))
        return instrument_ids


def normalize_composition(frame: pd.DataFrame) -> list[Segment]:
    if frame.empty:
        return []
    segments: list[Segment] = []
    for row in frame.to_dict("records"):
        ratio = pd.to_numeric(row.get("收入比例"), errors="coerce")
        if pd.isna(ratio):
            continue
        report_date = str(row.get("报告日期") or "")[:10]
        if not report_date:
            continue
        segments.append(
            Segment(
                report_date=report_date,
                category=str(row.get("分类类型") or ""),
                name=str(row.get("主营构成") or "").strip(),
                revenue_ratio=float(ratio),
            )
        )
    return segments
