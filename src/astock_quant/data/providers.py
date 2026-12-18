from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
from datetime import date, datetime
from typing import Any

import httpx

from astock_quant.config import AppConfig, MarketConfig
from astock_quant.data.symbol import (
    default_limit_pct,
    detect_asset_type,
    normalize_code,
    to_baostock_code,
    to_bare_code,
    to_tencent_code,
)
from astock_quant.models import AssetType, CorporateAction, DailyBar, RealtimeQuote, WatchlistItem

logger = logging.getLogger(__name__)
_BAOSTOCK_LOCK = threading.Lock()

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)


from astock_quant.core.utils import safe_float as _safe_float


def _jittered_backoff(base_delay: float, attempt: int, *, cap: float = 30.0) -> float:
    """Compute exponential backoff with ±25% random jitter to avoid thundering-herd retries (R2-2)."""
    eff_base = max(0.05, float(base_delay))
    exp_delay = min(float(cap), eff_base * (2 ** max(0, int(attempt) - 1)))
    return round(exp_delay * random.uniform(0.75, 1.25), 4)


from astock_quant.data.quote_parsers import (
    _apply_etf_iopv,
    _compute_orderbook_metrics,
    _compute_safe_adj_factor,
    _extract_kline_amount,
    _normalize_trade_date,
    _parse_tencent_timestamp,
    _safe_optional_float,
    _split_date_windows,
    parse_sina_quote_line,
    parse_tencent_jj_line,
    parse_tencent_quote_line,
)


class TencentHttpProvider:
    """Pure httpx client for Tencent daily kline (raw + hfq) and batch realtime quotes."""

    name = "tencent"
    KLINE_URL = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
    QUOTE_URL = "https://qt.gtimg.cn/q="

    def __init__(
        self,
        timeout_sec: float = 10.0,
        request_delay_sec: float = 0.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.timeout_sec = timeout_sec
        self.request_delay_sec = request_delay_sec
        self._external_client = client
        self._owned_client: httpx.Client | None = None
        self._client_lock = threading.Lock()
        self._headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "*/*",
        }

    def _get_client(self) -> httpx.Client:
        if self._external_client is not None:
            return self._external_client
        with self._client_lock:
            if self._owned_client is None or self._owned_client.is_closed:
                self._owned_client = httpx.Client(
                    timeout=self.timeout_sec,
                    headers=self._headers,
                    follow_redirects=True,
                )
            return self._owned_client

    def close(self) -> None:
        with self._client_lock:
            if self._owned_client is not None and not self._owned_client.is_closed:
                self._owned_client.close()
                self._owned_client = None

    def __del__(self) -> None:
        try:
            self.close()
        except (OSError, RuntimeError):
            pass

    def _fetch_kline_window(
        self,
        client: httpx.Client,
        tc_code: str,
        start_date: str,
        end_date: str,
        adjust: str,
        count: int = 640,
    ) -> list[list[Any]]:
        param = f"{tc_code},day,{start_date},{end_date},{count},{adjust}"
        resp = client.get(
            self.KLINE_URL,
            params={"_var": f"kline_day{adjust}", "param": param},
            headers=self._headers,
        )
        resp.raise_for_status()
        text = resp.text.strip()
        if text.startswith("{"):
            payload = json.loads(text)
        else:
            eq_idx = text.find("={")
            if eq_idx == -1:
                return []
            payload = json.loads(text[eq_idx + 1 :])
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return []
        node = data.get(tc_code)
        if not isinstance(node, dict):
            return []
        if adjust == "hfq":
            rows = node.get("hfqday") or node.get("day") or []
        elif adjust == "qfq":
            rows = node.get("qfqday") or node.get("day") or []
        else:
            rows = node.get("day") or []
        return rows if isinstance(rows, list) else []

    def _fetch_kline_series(
        self,
        client: httpx.Client,
        tc_code: str,
        start_date: str,
        end_date: str,
        adjust: str,
    ) -> dict[str, list[Any]]:
        merged: dict[str, list[Any]] = {}
        windows = _split_date_windows(start_date, end_date, max_days=720)
        for idx, (win_start, win_end) in enumerate(windows):
            if idx > 0 and self.request_delay_sec > 0:
                time.sleep(self.request_delay_sec)
            rows = self._fetch_kline_window(client, tc_code, win_start, win_end, adjust=adjust)
            for row in rows:
                if not isinstance(row, list) or len(row) < 6:
                    continue
                td = _normalize_trade_date(row[0])
                if not td or td < start_date or td > end_date:
                    continue
                merged[td] = row
        return merged

    def fetch_history(
        self,
        code: str,
        asset_type: AssetType,
        start_date: str,
        end_date: str,
        *,
        raw_only: bool = False,
    ) -> list[DailyBar]:
        norm_code = normalize_code(code, is_index=(asset_type == AssetType.INDEX))
        tc_code = to_tencent_code(norm_code)

        client = self._get_client()
        raw_map = self._fetch_kline_series(client, tc_code, start_date, end_date, adjust="")
        if not raw_map:
            return []

        if asset_type == AssetType.INDEX or raw_only:
            hfq_map: dict[str, list[Any]] = {}
        else:
            if self.request_delay_sec > 0:
                time.sleep(min(0.05, self.request_delay_sec))
            try:
                hfq_map = self._fetch_kline_series(client, tc_code, start_date, end_date, adjust="hfq")
            except Exception as exc:
                logger.warning("Tencent hfq fetch failed for %s: %s", norm_code, exc)
                raise RuntimeError(f"Tencent hfq unavailable for {norm_code}: {exc}") from exc

        bars: list[DailyBar] = []
        last_valid_adj_factor: float | None = None
        has_any_hfq = bool(hfq_map)
        for trade_date in sorted(raw_map.keys()):
            raw_row = raw_map[trade_date]
            # Tencent kline row order: [date, open, close, high, low, volume, ...]
            raw_open = _safe_float(raw_row[1], 0.0)
            raw_close = _safe_float(raw_row[2], 0.0)
            raw_high = _safe_float(raw_row[3], 0.0)
            raw_low = _safe_float(raw_row[4], 0.0)
            volume = max(0.0, _safe_float(raw_row[5], 0.0))
            # D1-1: Tencent kline reports STAR board (688/689) volume in shares (股); normalize to lots (手).
            if asset_type == AssetType.STOCK and norm_code.startswith(("SH688", "SH689")) and volume > 0.0:
                volume = volume / 100.0

            if raw_close <= 0:
                continue
            if raw_open <= 0:
                raw_open = raw_close
            if raw_high <= 0:
                raw_high = max(raw_open, raw_close)
            if raw_low <= 0:
                raw_low = min(raw_open, raw_close)

            hfq_row = hfq_map.get(trade_date)
            if hfq_row and len(hfq_row) >= 5:
                adj_open = _safe_float(hfq_row[1], 0.0)
                adj_close = _safe_float(hfq_row[2], 0.0)
                adj_high = _safe_float(hfq_row[3], 0.0)
                adj_low = _safe_float(hfq_row[4], 0.0)
                adj_factor = _compute_safe_adj_factor(raw_close, adj_close)
                if adj_close <= 0:
                    adj_close = raw_close * adj_factor
                if adj_open <= 0:
                    adj_open = raw_open * adj_factor
                if adj_high <= 0:
                    adj_high = raw_high * adj_factor
                if adj_low <= 0:
                    adj_low = raw_low * adj_factor
                last_valid_adj_factor = adj_factor
            elif asset_type == AssetType.INDEX:
                adj_factor = 1.0
                adj_open = raw_open
                adj_high = raw_high
                adj_low = raw_low
                adj_close = raw_close
            elif last_valid_adj_factor is not None and last_valid_adj_factor > 0.0:
                # D0-1: carry forward last valid adj_factor instead of resetting to 1.0
                adj_factor = last_valid_adj_factor
                adj_open = raw_open * adj_factor
                adj_high = raw_high * adj_factor
                adj_low = raw_low * adj_factor
                adj_close = raw_close * adj_factor
                logger.warning(
                    "Tencent hfq missing for %s on %s; carried forward adj_factor=%.6f",
                    norm_code,
                    trade_date,
                    adj_factor,
                )
            elif has_any_hfq:
                logger.warning(
                    "Tencent hfq missing for %s on %s with no prior factor; dropping bar",
                    norm_code,
                    trade_date,
                )
                continue
            else:
                adj_factor = 1.0
                adj_open = raw_open
                adj_high = raw_high
                adj_low = raw_low
                adj_close = raw_close

            amount = _extract_kline_amount(raw_row, raw_close, volume, asset_type)
            bars.append(
                DailyBar(
                    code=norm_code,
                    trade_date=trade_date,
                    raw_open=raw_open,
                    raw_high=raw_high,
                    raw_low=raw_low,
                    raw_close=raw_close,
                    adj_open=adj_open,
                    adj_high=adj_high,
                    adj_low=adj_low,
                    adj_close=adj_close,
                    adj_factor=adj_factor,
                    volume=volume,
                    amount=amount,
                    turnover_rate=None,
                    is_suspended=(volume <= 0 and asset_type != AssetType.INDEX),
                    source=self.name,
                )
            )
        return bars

    def fetch_realtime_quotes(self, items: list[WatchlistItem]) -> dict[str, RealtimeQuote]:
        if not items:
            return {}

        item_by_tc = {to_tencent_code(item.code): item for item in items}
        tc_codes = list(item_by_tc.keys())
        etf_jj_codes = list(
            dict.fromkeys(
                f"jj{to_bare_code(it.code)}"
                for it in items
                if it.asset_type == AssetType.ETF
            )
        )
        requested_jj_bare = {c[2:] for c in etf_jj_codes}
        request_codes = [*tc_codes, *etf_jj_codes]
        quotes: dict[str, RealtimeQuote] = {}
        iopv_by_bare: dict[str, float] = {}

        client = self._get_client()
        chunk_size = 50
        for offset in range(0, len(request_codes), chunk_size):
            if offset > 0 and self.request_delay_sec > 0:
                time.sleep(self.request_delay_sec)
            chunk = request_codes[offset : offset + chunk_size]
            url = f"{self.QUOTE_URL}{','.join(chunk)}"
            resp = client.get(url, headers=self._headers)
            resp.raise_for_status()
            batch_fetch_ts = datetime.now().isoformat(timespec="milliseconds")
            text = resp.content.decode("gbk", errors="replace")
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                jj_parsed = parse_tencent_jj_line(line)
                if jj_parsed is not None:
                    iopv_by_bare[jj_parsed[0]] = jj_parsed[1]
                    continue
                m = re.match(r"^v_([a-zA-Z]{2}\d{6})=", line)
                item = item_by_tc.get(m.group(1).lower()) if m else None
                quote = parse_tencent_quote_line(line, item=item)
                if quote is not None:
                    quotes[quote.code] = quote.model_copy(update={"fetch_ts": batch_fetch_ts})

        etf_items = [
            it
            for it in items
            if it.asset_type == AssetType.ETF
            and it.code in quotes
            and to_bare_code(it.code) not in iopv_by_bare
            and to_bare_code(it.code) not in requested_jj_bare
        ]
        if etf_items:
            jj_codes = list(dict.fromkeys(f"jj{to_bare_code(it.code)}" for it in etf_items))
            try:
                for offset in range(0, len(jj_codes), chunk_size):
                    if self.request_delay_sec > 0:
                        time.sleep(self.request_delay_sec)
                    jj_chunk = jj_codes[offset : offset + chunk_size]
                    jj_url = f"{self.QUOTE_URL}{','.join(jj_chunk)}"
                    jj_resp = client.get(jj_url, headers=self._headers)
                    jj_resp.raise_for_status()
                    jj_text = jj_resp.content.decode("gbk", errors="replace")
                    for line in jj_text.splitlines():
                        jj_parsed = parse_tencent_jj_line(line)
                        if jj_parsed is not None:
                            iopv_by_bare[jj_parsed[0]] = jj_parsed[1]
            except Exception as exc:
                logger.debug("Optional ETF IOPV fetch skipped: %s", exc)

        for it in items:
            if it.asset_type == AssetType.ETF and it.code in quotes:
                bare = to_bare_code(it.code)
                if bare in iopv_by_bare:
                    quotes[it.code] = _apply_etf_iopv(quotes[it.code], iopv_by_bare[bare])
        return quotes


class SinaQuoteProvider:
    """Fallback batch realtime quote provider via hq.sinajs.cn."""

    name = "sina"
    QUOTE_URL = "https://hq.sinajs.cn/list="

    def __init__(
        self,
        timeout_sec: float = 10.0,
        request_delay_sec: float = 0.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.timeout_sec = timeout_sec
        self.request_delay_sec = request_delay_sec
        self._external_client = client
        self._owned_client: httpx.Client | None = None
        self._client_lock = threading.Lock()
        self._headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": "https://finance.sina.com.cn",
            "Accept": "*/*",
        }

    def _get_client(self) -> httpx.Client:
        if self._external_client is not None:
            return self._external_client
        with self._client_lock:
            if self._owned_client is None or self._owned_client.is_closed:
                self._owned_client = httpx.Client(
                    timeout=self.timeout_sec,
                    headers=self._headers,
                    follow_redirects=True,
                )
            return self._owned_client

    def close(self) -> None:
        with self._client_lock:
            if self._owned_client is not None and not self._owned_client.is_closed:
                self._owned_client.close()
                self._owned_client = None

    def __del__(self) -> None:
        try:
            self.close()
        except (OSError, RuntimeError):
            pass

    def fetch_realtime_quotes(self, items: list[WatchlistItem]) -> dict[str, RealtimeQuote]:
        if not items:
            return {}

        item_by_tc = {to_tencent_code(item.code): item for item in items}
        tc_codes = list(item_by_tc.keys())
        quotes: dict[str, RealtimeQuote] = {}

        client = self._get_client()
        chunk_size = 50
        for offset in range(0, len(tc_codes), chunk_size):
            if offset > 0 and self.request_delay_sec > 0:
                time.sleep(self.request_delay_sec)
            chunk = tc_codes[offset : offset + chunk_size]
            url = f"{self.QUOTE_URL}{','.join(chunk)}"
            resp = client.get(url, headers=self._headers)
            resp.raise_for_status()
            batch_fetch_ts = datetime.now().isoformat(timespec="milliseconds")
            text = resp.content.decode("gbk", errors="replace")
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                m = re.match(r"^var\s+hq_str_([a-zA-Z]{2}\d{6})=", line)
                item = item_by_tc.get(m.group(1).lower()) if m else None
                quote = parse_sina_quote_line(line, item=item)
                if quote is not None:
                    quotes[quote.code] = quote.model_copy(update={"fetch_ts": batch_fetch_ts})
        return quotes


class AkshareHistoryProvider:
    """Primary historical kline provider backed by AKShare (lazy imported)."""

    name = "akshare"

    def __init__(self, request_delay_sec: float = 0.0) -> None:
        self.request_delay_sec = request_delay_sec

    def fetch_history(
        self,
        code: str,
        asset_type: AssetType,
        start_date: str,
        end_date: str,
        *,
        raw_only: bool = False,
    ) -> list[DailyBar]:
        import akshare as ak  # Lazy import so offline tests never load akshare eagerly

        norm_code = normalize_code(code, is_index=(asset_type == AssetType.INDEX))
        bare = to_bare_code(norm_code)
        s_compact = start_date.replace("-", "")
        e_compact = end_date.replace("-", "")

        if asset_type == AssetType.STOCK:
            stock_fn = getattr(ak, "stock_zh_a_hist_em", None) or ak.stock_zh_a_hist
            raw_df = stock_fn(
                symbol=bare,
                period="daily",
                start_date=s_compact,
                end_date=e_compact,
                adjust="",
            )
            if raw_only:
                hfq_df = None
            else:
                if self.request_delay_sec > 0:
                    time.sleep(self.request_delay_sec)
                hfq_df = stock_fn(
                    symbol=bare,
                    period="daily",
                    start_date=s_compact,
                    end_date=e_compact,
                    adjust="hfq",
                )
        elif asset_type == AssetType.ETF:
            raw_df = ak.fund_etf_hist_em(
                symbol=bare,
                period="daily",
                start_date=s_compact,
                end_date=e_compact,
                adjust="",
            )
            if raw_only:
                hfq_df = None
            else:
                if self.request_delay_sec > 0:
                    time.sleep(self.request_delay_sec)
                hfq_df = ak.fund_etf_hist_em(
                    symbol=bare,
                    period="daily",
                    start_date=s_compact,
                    end_date=e_compact,
                    adjust="hfq",
                )
        else:
            index_fn = getattr(ak, "index_zh_hist_em", None) or ak.index_zh_a_hist
            raw_df = index_fn(
                symbol=bare,
                period="daily",
                start_date=s_compact,
                end_date=e_compact,
            )
            hfq_df = None

        if raw_df is None or raw_df.empty:
            return []

        raw_records: dict[str, dict[str, Any]] = {}
        for row in raw_df.to_dict(orient="records"):
            td = _normalize_trade_date(row.get("日期"))
            if not td or td < start_date or td > end_date:
                continue
            raw_records[td] = row

        hfq_records: dict[str, dict[str, Any]] = {}
        if hfq_df is not None and not hfq_df.empty:
            for row in hfq_df.to_dict(orient="records"):
                td = _normalize_trade_date(row.get("日期"))
                if not td or td < start_date or td > end_date:
                    continue
                hfq_records[td] = row

        bars: list[DailyBar] = []
        last_valid_adj_factor: float | None = None
        has_any_hfq = bool(hfq_records)
        for trade_date in sorted(raw_records.keys()):
            r = raw_records[trade_date]
            raw_open = _safe_float(r.get("开盘"), 0.0)
            raw_high = _safe_float(r.get("最高"), 0.0)
            raw_low = _safe_float(r.get("最低"), 0.0)
            raw_close = _safe_float(r.get("收盘"), 0.0)
            volume = max(0.0, _safe_float(r.get("成交量"), 0.0))  # Eastmoney daily volume is in lots (手)
            amount = max(0.0, _safe_float(r.get("成交额"), 0.0))  # RMB (元)
            turnover = _safe_optional_float(r.get("换手率"))

            if raw_close <= 0:
                continue
            if raw_open <= 0:
                raw_open = raw_close
            if raw_high <= 0:
                raw_high = max(raw_open, raw_close)
            if raw_low <= 0:
                raw_low = min(raw_open, raw_close)

            h = hfq_records.get(trade_date)
            if h is not None and asset_type != AssetType.INDEX:
                adj_open = _safe_float(h.get("开盘"), 0.0)
                adj_high = _safe_float(h.get("最高"), 0.0)
                adj_low = _safe_float(h.get("最低"), 0.0)
                adj_close = _safe_float(h.get("收盘"), 0.0)
                adj_factor = _compute_safe_adj_factor(raw_close, adj_close)
                if adj_close <= 0:
                    adj_close = raw_close * adj_factor
                if adj_open <= 0:
                    adj_open = raw_open * adj_factor
                if adj_high <= 0:
                    adj_high = raw_high * adj_factor
                if adj_low <= 0:
                    adj_low = raw_low * adj_factor
                last_valid_adj_factor = adj_factor
            elif asset_type == AssetType.INDEX:
                adj_factor = 1.0
                adj_open = raw_open
                adj_high = raw_high
                adj_low = raw_low
                adj_close = raw_close
            elif last_valid_adj_factor is not None and last_valid_adj_factor > 0.0:
                adj_factor = last_valid_adj_factor
                adj_open = raw_open * adj_factor
                adj_high = raw_high * adj_factor
                adj_low = raw_low * adj_factor
                adj_close = raw_close * adj_factor
            elif has_any_hfq:
                continue
            else:
                adj_factor = 1.0
                adj_open = raw_open
                adj_high = raw_high
                adj_low = raw_low
                adj_close = raw_close

            bars.append(
                DailyBar(
                    code=norm_code,
                    trade_date=trade_date,
                    raw_open=raw_open,
                    raw_high=raw_high,
                    raw_low=raw_low,
                    raw_close=raw_close,
                    adj_open=adj_open,
                    adj_high=adj_high,
                    adj_low=adj_low,
                    adj_close=adj_close,
                    adj_factor=adj_factor,
                    volume=volume,
                    amount=amount,
                    turnover_rate=turnover,
                    is_suspended=(volume <= 0 and asset_type != AssetType.INDEX),
                    source=self.name,
                )
            )
        return bars


class BaostockHistoryProvider:
    """Fallback historical kline provider for STOCK and INDEX via baostock (lazy imported)."""

    name = "baostock"

    def fetch_history(
        self,
        code: str,
        asset_type: AssetType,
        start_date: str,
        end_date: str,
        *,
        raw_only: bool = False,
    ) -> list[DailyBar]:
        import baostock as bs  # Lazy import

        norm_code = normalize_code(code, is_index=(asset_type == AssetType.INDEX))
        bs_code = to_baostock_code(norm_code)
        fields = "date,open,high,low,close,volume,amount,turn,tradestatus"

        def _query(adjustflag: str) -> dict[str, dict[str, str]]:
            rs = bs.query_history_k_data_plus(
                bs_code,
                fields,
                start_date=start_date,
                end_date=end_date,
                frequency="d",
                adjustflag=adjustflag,
            )
            if rs.error_code != "0":
                raise RuntimeError(f"baostock error {rs.error_code}: {rs.error_msg}")
            out: dict[str, dict[str, str]] = {}
            col_names = list(rs.fields)
            while rs.next():
                vals = rs.get_row_data()
                row_dict = dict(zip(col_names, vals))
                td = _normalize_trade_date(row_dict.get("date"))
                if td and start_date <= td <= end_date:
                    out[td] = row_dict
            return out

        with _BAOSTOCK_LOCK:
            lg = bs.login()
            if lg.error_code != "0":
                raise RuntimeError(f"baostock login failed: {lg.error_msg}")
            try:
                raw_map = _query(adjustflag="3")
                if not raw_map:
                    return []
                hfq_map = (
                    _query(adjustflag="1")
                    if (asset_type == AssetType.STOCK and not raw_only)
                    else {}
                )
            finally:
                bs.logout()

        bars: list[DailyBar] = []
        last_valid_adj_factor: float | None = None
        has_any_hfq = bool(hfq_map)
        for trade_date in sorted(raw_map.keys()):
            r = raw_map[trade_date]
            raw_open = _safe_float(r.get("open"), 0.0)
            raw_high = _safe_float(r.get("high"), 0.0)
            raw_low = _safe_float(r.get("low"), 0.0)
            raw_close = _safe_float(r.get("close"), 0.0)
            # BaoStock reports volume in shares (股); convert to lots (手)
            volume = max(0.0, _safe_float(r.get("volume"), 0.0) / 100.0)
            amount = max(0.0, _safe_float(r.get("amount"), 0.0))
            turnover = _safe_optional_float(r.get("turn"))
            tradestatus = str(r.get("tradestatus", "1")).strip()

            if raw_close <= 0:
                continue
            if raw_open <= 0:
                raw_open = raw_close
            if raw_high <= 0:
                raw_high = max(raw_open, raw_close)
            if raw_low <= 0:
                raw_low = min(raw_open, raw_close)

            h = hfq_map.get(trade_date)
            if h is not None:
                adj_open = _safe_float(h.get("open"), 0.0)
                adj_high = _safe_float(h.get("high"), 0.0)
                adj_low = _safe_float(h.get("low"), 0.0)
                adj_close = _safe_float(h.get("close"), 0.0)
                adj_factor = _compute_safe_adj_factor(raw_close, adj_close)
                if adj_close <= 0:
                    adj_close = raw_close * adj_factor
                if adj_open <= 0:
                    adj_open = raw_open * adj_factor
                if adj_high <= 0:
                    adj_high = raw_high * adj_factor
                if adj_low <= 0:
                    adj_low = raw_low * adj_factor
                last_valid_adj_factor = adj_factor
            elif asset_type == AssetType.INDEX:
                adj_factor = 1.0
                adj_open = raw_open
                adj_high = raw_high
                adj_low = raw_low
                adj_close = raw_close
            elif last_valid_adj_factor is not None and last_valid_adj_factor > 0.0:
                adj_factor = last_valid_adj_factor
                adj_open = raw_open * adj_factor
                adj_high = raw_high * adj_factor
                adj_low = raw_low * adj_factor
                adj_close = raw_close * adj_factor
            elif has_any_hfq:
                continue
            else:
                adj_factor = 1.0
                adj_open = raw_open
                adj_high = raw_high
                adj_low = raw_low
                adj_close = raw_close

            is_suspended = (tradestatus == "0") or (volume <= 0 and asset_type != AssetType.INDEX)
            bars.append(
                DailyBar(
                    code=norm_code,
                    trade_date=trade_date,
                    raw_open=raw_open,
                    raw_high=raw_high,
                    raw_low=raw_low,
                    raw_close=raw_close,
                    adj_open=adj_open,
                    adj_high=adj_high,
                    adj_low=adj_low,
                    adj_close=adj_close,
                    adj_factor=adj_factor,
                    volume=volume,
                    amount=amount,
                    turnover_rate=turnover,
                    is_suspended=is_suspended,
                    source=self.name,
                )
            )
        return bars


from astock_quant.data.provider_hithink import (
    HithinkProvider,
    _CST_TZ,
    _ms_to_cst_date_time,
    _read_dotenv_var,
    _ths_to_norm_code,
    resolve_hithink_api_key,
)


class CompositeMarketProvider:
    """Multi-source market data router with retry, pacing, and graceful fallbacks.

    - History fallback chain: Hithink (when API key configured) -> Tencent -> AKShare -> BaoStock
    - Realtime fallback chain: Hithink (stocks/indices when configured) -> Tencent (ETFs + fallback) -> Sina
    """

    def __init__(
        self,
        config: MarketConfig | AppConfig | None = None,
        history_providers: list[Any] | None = None,
        realtime_providers: list[Any] | None = None,
        max_retries: int = 2,
    ) -> None:
        if isinstance(config, AppConfig):
            market_cfg = config.market
        elif isinstance(config, MarketConfig):
            market_cfg = config
        else:
            market_cfg = MarketConfig()

        self.config = market_cfg
        self.max_retries = max(1, int(max_retries))
        self.hithink = HithinkProvider(
            api_key=getattr(market_cfg, "hithink_api_key", ""),
            base_url=getattr(market_cfg, "hithink_base_url", "https://fuyao.aicubes.cn"),
            timeout_sec=max(15.0, float(market_cfg.request_timeout_sec)),
            request_delay_sec=market_cfg.request_delay_sec,
            cache_dir=getattr(market_cfg, "hithink_dump_cache_dir", "data/cache/hithink"),
            cache_ttl_sec=int(getattr(market_cfg, "hithink_dump_cache_ttl_sec", 14400)),
        )
        self.tencent = TencentHttpProvider(
            timeout_sec=market_cfg.request_timeout_sec,
            request_delay_sec=market_cfg.request_delay_sec,
        )
        self.sina = SinaQuoteProvider(
            timeout_sec=market_cfg.request_timeout_sec,
            request_delay_sec=market_cfg.request_delay_sec,
        )
        self.akshare = AkshareHistoryProvider(request_delay_sec=market_cfg.request_delay_sec)
        self.baostock = BaostockHistoryProvider()

        self.history_providers: list[Any]
        if history_providers is not None:
            self.history_providers = list(history_providers)
        else:
            default_map: dict[str, Any] = {
                "tencent": self.tencent,
                "akshare": self.akshare,
                "baostock": self.baostock,
            }
            if self.hithink.is_configured:
                default_map["hithink"] = self.hithink
            ordered: list[Any] = []
            for key in getattr(market_cfg, "history_provider_order", ["hithink", "tencent", "akshare", "baostock"]):
                prov = default_map.get(str(key).strip().lower())
                if prov is not None and prov not in ordered:
                    ordered.append(prov)
            fallback_all = [self.tencent, self.akshare, self.baostock]
            if self.hithink.is_configured:
                fallback_all.insert(0, self.hithink)
            for prov in fallback_all:
                if prov not in ordered:
                    ordered.append(prov)
            self.history_providers = ordered

        if realtime_providers is not None:
            self.realtime_providers = list(realtime_providers)
        else:
            rt_map: dict[str, Any] = {
                "tencent": self.tencent,
                "sina": self.sina,
            }
            if self.hithink.is_configured:
                rt_map["hithink"] = self.hithink
            rt_ordered: list[Any] = []
            for key in getattr(market_cfg, "realtime_provider_order", ["tencent", "sina", "hithink"]):
                prov = rt_map.get(str(key).strip().lower())
                if prov is not None and prov not in rt_ordered:
                    rt_ordered.append(prov)
            for prov in (self.tencent, self.sina):
                if prov not in rt_ordered:
                    rt_ordered.append(prov)
            if self.hithink.is_configured and self.hithink not in rt_ordered:
                rt_ordered.append(self.hithink)
            self.realtime_providers = rt_ordered

        self._cooldown_ttl_sec = max(1.0, float(getattr(market_cfg, "cooldown_ttl_sec", 600)))
        self._cooled_down_providers: dict[str, float] = {}
        self._cooldown_lock = threading.Lock()

    def close(self) -> None:
        self.hithink.close()
        self.tencent.close()
        self.sina.close()

    def is_provider_cooled_down(self, pname: str) -> bool:
        now = time.monotonic()
        with self._cooldown_lock:
            until = self._cooled_down_providers.get(pname)
            if until is None:
                return False
            if now >= until:
                del self._cooled_down_providers[pname]
                return False
            return True

    def mark_provider_cooled_down(self, pname: str, ttl_sec: float | None = None) -> None:
        ttl = self._cooldown_ttl_sec if ttl_sec is None else max(0.0, float(ttl_sec))
        with self._cooldown_lock:
            self._cooled_down_providers[pname] = time.monotonic() + ttl

    def reset_cooldowns(self) -> None:
        with self._cooldown_lock:
            self._cooled_down_providers.clear()

    def _ordered_history_providers(
        self,
        preferred_source: str | None = None,
        asset_type: AssetType | None = None,
    ) -> list[Any]:
        providers = list(self.history_providers)
        if asset_type == AssetType.ETF:
            etf_compatible = [
                p
                for p in providers
                if getattr(p, "name", "").lower() not in ("hithink", "baostock")
            ]
            if etf_compatible:
                providers = etf_compatible
        if not preferred_source:
            return providers
        pref = preferred_source.strip().lower()
        prioritized = [
            p for p in providers if getattr(p, "name", "").lower() == pref
        ]
        rest = [p for p in providers if p not in prioritized]
        return [*prioritized, *rest]

    def fetch_history(
        self,
        code: str,
        asset_type: AssetType,
        start_date: str,
        end_date: str | None = None,
        preferred_source: str | None = None,
        *,
        raw_only: bool = False,
    ) -> list[DailyBar]:
        eff_end = end_date or date.today().strftime("%Y-%m-%d")
        norm_code = normalize_code(code, is_index=(asset_type == AssetType.INDEX))
        errors: list[str] = []

        for provider in self._ordered_history_providers(preferred_source, asset_type=asset_type):
            pname = getattr(provider, "name", provider.__class__.__name__)
            if self.is_provider_cooled_down(pname):
                errors.append(f"{pname}: cooled down (rate-limited)")
                continue
            for attempt in range(1, self.max_retries + 1):
                try:
                    if raw_only:
                        try:
                            bars = provider.fetch_history(
                                code=norm_code,
                                asset_type=asset_type,
                                start_date=start_date,
                                end_date=eff_end,
                                raw_only=True,
                            )
                        except TypeError:
                            bars = provider.fetch_history(
                                code=norm_code,
                                asset_type=asset_type,
                                start_date=start_date,
                                end_date=eff_end,
                            )
                    else:
                        bars = provider.fetch_history(
                            code=norm_code,
                            asset_type=asset_type,
                            start_date=start_date,
                            end_date=eff_end,
                        )
                    if self.config.request_delay_sec > 0 and pname not in ("hithink", "tencent"):
                        time.sleep(self.config.request_delay_sec)
                    if bars:
                        for bar in bars:
                            if not bar.source:
                                bar.source = str(pname)
                        return bars
                    errors.append(f"{pname}: empty result")
                    break  # Empty result from this source -> move to next provider
                except Exception as exc:
                    msg = str(exc)
                    errors.append(f"{pname} (try {attempt}): {msg}")
                    logger.warning(
                        "History provider %s failed for %s (attempt %d/%d): %s",
                        pname,
                        norm_code,
                        attempt,
                        self.max_retries,
                        msg,
                    )
                    if any(k in msg for k in ("限流", "断开了连接", "429", "Too Many Requests")):
                        self.mark_provider_cooled_down(pname)
                        break
                    if attempt < self.max_retries and self.config.request_delay_sec > 0:
                        time.sleep(_jittered_backoff(self.config.request_delay_sec, attempt))

        logger.error("All history providers failed for %s: %s", norm_code, "; ".join(errors))
        raise RuntimeError(f"无法获取 {norm_code} 历史行情: {'; '.join(errors)}")

    def fetch_trading_calendar(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[str]:
        """Fetch official SSE/SZSE trading dates via AKShare with BaoStock fallback (D0-3)."""
        dates: list[str] = []
        try:
            import akshare as ak

            cal_fn = getattr(ak, "calendar_trade_date_hist_sina", None) or getattr(
                ak, "tool_trade_date_hist_sina", None
            )
            df = cal_fn() if cal_fn is not None else None
            if df is not None and not df.empty:
                col = "trade_date" if "trade_date" in df.columns else df.columns[0]
                for raw_dt in df[col].tolist():
                    norm_dt = _normalize_trade_date(raw_dt)
                    if not norm_dt:
                        continue
                    if start_date and norm_dt < start_date:
                        continue
                    if end_date and norm_dt > end_date:
                        continue
                    dates.append(norm_dt)
        except Exception as exc:
            logger.warning("Failed to fetch trading calendar via AKShare: %s", exc)

        if dates:
            return sorted(set(dates))

        # D0-3 fallback: BaoStock query_trade_dates
        try:
            import baostock as bs

            eff_start = start_date or "2015-01-01"
            eff_end = end_date or f"{date.today().year}-12-31"
            with _BAOSTOCK_LOCK:
                lg = bs.login()
                if lg.error_code == "0":
                    try:
                        rs = bs.query_trade_dates(start_date=eff_start, end_date=eff_end)
                        if rs.error_code == "0":
                            fields = list(rs.fields)
                            while rs.next():
                                rec = dict(zip(fields, rs.get_row_data()))
                                if str(rec.get("is_trading_day", "0")).strip() != "1":
                                    continue
                                norm_dt = _normalize_trade_date(rec.get("calendar_date"))
                                if not norm_dt:
                                    continue
                                if start_date and norm_dt < start_date:
                                    continue
                                if end_date and norm_dt > end_date:
                                    continue
                                dates.append(norm_dt)
                    finally:
                        bs.logout()
        except Exception as exc:
            logger.warning("Failed to fetch trading calendar via BaoStock fallback: %s", exc)
        return sorted(set(dates))

    def fetch_corporate_actions(
        self,
        code: str,
        asset_type: AssetType,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[CorporateAction]:
        """Fetch official ex-dividend/bonus events from AKShare or BaoStock (best effort)."""
        if asset_type == AssetType.INDEX:
            return []
        norm_code = normalize_code(code, is_index=False)
        bare = to_bare_code(norm_code)

        actions: list[CorporateAction] = []
        if asset_type == AssetType.STOCK:
            if self.hithink.is_configured and not self.is_provider_cooled_down(self.hithink.name):
                try:
                    h_actions = self.hithink.fetch_corporate_actions(
                        code=norm_code,
                        asset_type=asset_type,
                        start_date=start_date,
                        end_date=end_date,
                    )
                    if h_actions:
                        return sorted(h_actions, key=lambda a: a.ex_date)
                except Exception as exc:
                    logger.debug("Hithink corporate actions unavailable for %s: %s", norm_code, exc)

            try:
                import akshare as ak

                fn = getattr(ak, "stock_history_dividend_detail", None)
                if fn is not None:
                    df = fn(symbol=bare, indicator="分红")
                    if df is not None and not df.empty:
                        for row in df.to_dict(orient="records"):
                            ex_dt = _normalize_trade_date(
                                row.get("除权除息日") or row.get("除权日") or row.get("除息日")
                            )
                            if not ex_dt:
                                continue
                            if start_date and ex_dt < start_date:
                                continue
                            if end_date and ex_dt > end_date:
                                continue
                            cash_10 = _safe_float(row.get("派息(税前)(元)") or row.get("派息"), 0.0)
                            bonus_10 = _safe_float(row.get("送股(股)") or row.get("送股"), 0.0)
                            reserve_10 = _safe_float(row.get("转增(股)") or row.get("转增"), 0.0)
                            cash_ps = round(max(0.0, cash_10 / 10.0), 4)
                            bonus_ratio = round(max(0.0, (bonus_10 + reserve_10) / 10.0), 6)
                            if cash_ps > 0.0 or bonus_ratio > 0.0:
                                actions.append(
                                    CorporateAction(
                                        code=norm_code,
                                        ex_date=ex_dt,
                                        cash_dividend_per_share=cash_ps,
                                        bonus_shares_ratio=bonus_ratio,
                                        source="provider",
                                        note=f"AKShare 官方分红送转: 派息 {cash_ps:.4f} 元/股, 送转 {bonus_ratio:.4f}",
                                    )
                                )
                        if actions:
                            return sorted(actions, key=lambda a: a.ex_date)
            except Exception as exc:
                logger.debug("AKShare corporate actions unavailable for %s: %s", norm_code, exc)

            try:
                import baostock as bs

                bs_code = to_baostock_code(norm_code)
                start_year = int((start_date or "2015-01-01")[:4])
                end_year = int((end_date or date.today().strftime("%Y-%m-%d"))[:4])
                with _BAOSTOCK_LOCK:
                    lg = bs.login()
                    if lg.error_code == "0":
                        try:
                            for yr in range(start_year, end_year + 1):
                                rs = bs.query_dividend_data(code=bs_code, year=str(yr), yearType="operate")
                                if rs.error_code != "0":
                                    continue
                                fields = list(rs.fields)
                                while rs.next():
                                    rec = dict(zip(fields, rs.get_row_data()))
                                    ex_dt = _normalize_trade_date(rec.get("dividOperateDate"))
                                    if not ex_dt:
                                        continue
                                    if start_date and ex_dt < start_date:
                                        continue
                                    if end_date and ex_dt > end_date:
                                        continue
                                    cash_ps = round(max(0.0, _safe_float(rec.get("dividCashPsBeforeTax"), 0.0)), 4)
                                    bonus_ratio = round(
                                        max(0.0, _safe_float(rec.get("dividStocksPs"), 0.0))
                                        + max(0.0, _safe_float(rec.get("dividReserveToStockPs"), 0.0)),
                                        6,
                                    )
                                    if cash_ps > 0.0 or bonus_ratio > 0.0:
                                        actions.append(
                                            CorporateAction(
                                                code=norm_code,
                                                ex_date=ex_dt,
                                                cash_dividend_per_share=cash_ps,
                                                bonus_shares_ratio=bonus_ratio,
                                                source="provider",
                                                note=f"BaoStock 官方分红送转: 派息 {cash_ps:.4f} 元/股, 送转 {bonus_ratio:.4f}",
                                            )
                                        )
                        finally:
                            bs.logout()
            except Exception as exc:
                logger.debug("BaoStock corporate actions unavailable for %s: %s", norm_code, exc)

        return sorted(actions, key=lambda a: a.ex_date)

    def fetch_realtime_quotes(self, items: list[WatchlistItem]) -> dict[str, RealtimeQuote]:
        if not items:
            return {}

        collected: dict[str, RealtimeQuote] = {}
        remaining = list(items)
        errors: list[str] = []

        for provider in self.realtime_providers:
            if not remaining:
                break
            pname = getattr(provider, "name", provider.__class__.__name__)
            for attempt in range(1, self.max_retries + 1):
                try:
                    batch = provider.fetch_realtime_quotes(remaining)
                    if batch:
                        collected.update(batch)
                        remaining = [it for it in remaining if it.code not in collected]
                    break
                except Exception as exc:
                    errors.append(f"{pname} (try {attempt}): {exc}")
                    logger.warning(
                        "Realtime provider %s failed (attempt %d/%d): %s",
                        pname,
                        attempt,
                        self.max_retries,
                        exc,
                    )
                    if attempt < self.max_retries and self.config.request_delay_sec > 0:
                        time.sleep(_jittered_backoff(self.config.request_delay_sec, attempt))

        if not collected and errors:
            raise RuntimeError(f"无法获取实时行情: {'; '.join(errors)}")
        return collected

    def lookup_symbol_name(self, code: str, is_index: bool = False) -> str | None:
        """Auto-resolve Chinese stock/ETF/index name via Tencent (fallback Sina) realtime quote."""
        try:
            norm_code = normalize_code(code, is_index=is_index)
            asset_type = detect_asset_type(norm_code, is_index=is_index)
        except ValueError:
            return None

        probe = WatchlistItem(
            code=norm_code,
            name="",
            asset_type=asset_type,
            limit_pct=default_limit_pct(norm_code, asset_type),
        )
        try:
            quotes = self.fetch_realtime_quotes([probe])
        except Exception as exc:
            logger.warning("lookup_symbol_name failed for %s: %s", norm_code, exc)
            return None

        quote = quotes.get(norm_code)
        if quote and quote.name and quote.name != norm_code:
            return quote.name.strip()
        return None


__all__ = [
    "AkshareHistoryProvider",
    "BaostockHistoryProvider",
    "CompositeMarketProvider",
    "DEFAULT_USER_AGENT",
    "HithinkProvider",
    "SinaQuoteProvider",
    "TencentHttpProvider",
    "_CST_TZ",
    "_apply_etf_iopv",
    "_compute_orderbook_metrics",
    "_compute_safe_adj_factor",
    "_extract_kline_amount",
    "_jittered_backoff",
    "_ms_to_cst_date_time",
    "_normalize_trade_date",
    "_parse_tencent_timestamp",
    "_read_dotenv_var",
    "_safe_optional_float",
    "_split_date_windows",
    "_ths_to_norm_code",
    "parse_sina_quote_line",
    "parse_tencent_jj_line",
    "parse_tencent_quote_line",
    "resolve_hithink_api_key",
]
