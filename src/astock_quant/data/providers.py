from __future__ import annotations

import json
import logging
import math
import random
import re
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from astock_quant.config import AppConfig, MarketConfig
from astock_quant.data.symbol import (
    calc_limit_prices,
    default_limit_pct,
    detect_asset_type,
    infer_price_tick,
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


def _safe_optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        v = float(value)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _normalize_trade_date(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    digits = re.sub(r"\D", "", s)
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return None


def _parse_tencent_timestamp(raw: str) -> tuple[str, str] | None:
    """Parse Tencent quote field [30] into (YYYY-MM-DD, HH:MM:SS)."""
    digits = re.sub(r"\D", "", (raw or "").strip())
    if len(digits) < 14:
        return None
    trade_date = f"{digits[0:4]}-{digits[4:6]}-{digits[6:8]}"
    quote_time = f"{digits[8:10]}:{digits[10:12]}:{digits[12:14]}"
    try:
        datetime.strptime(f"{trade_date} {quote_time}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return trade_date, quote_time


def _compute_safe_adj_factor(raw_close: float, adj_close: float) -> float:
    if raw_close > 0 and adj_close > 0:
        factor = adj_close / raw_close
        if math.isfinite(factor) and factor > 0:
            return factor
    return 1.0


def _split_date_windows(start_date: str, end_date: str, max_days: int = 720) -> list[tuple[str, str]]:
    """Split a multi-year date range into ~2-year windows so Tencent kline never truncates."""
    start_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
    end_dt = datetime.strptime(end_date, "%Y-%m-%d").date()
    if start_dt > end_dt:
        return []
    windows: list[tuple[str, str]] = []
    cursor = start_dt
    while cursor <= end_dt:
        win_end = min(cursor + timedelta(days=max_days), end_dt)
        windows.append((cursor.strftime("%Y-%m-%d"), win_end.strftime("%Y-%m-%d")))
        cursor = win_end + timedelta(days=1)
    return windows


def _extract_kline_amount(row: list[Any], raw_close: float, volume: float, asset_type: AssetType) -> float:
    """Extract turnover in RMB from Tencent kline row when present, otherwise estimate for stock/ETF."""
    # Some Tencent kline rows carry extra trailing columns (e.g. index 8 in 万元 or RMB).
    if len(row) > 8:
        cand = _safe_float(row[8], 0.0)
        if cand > 0:
            # Tencent trailing amount column, when present in fqkline, is in 万元 if much smaller than vol*100*close
            est = volume * 100.0 * raw_close
            if est > 0 and cand < est * 0.01:
                return round(cand * 10000.0, 2)
            return round(cand, 2)
    if asset_type != AssetType.INDEX and volume > 0 and raw_close > 0:
        return round(volume * 100.0 * raw_close, 2)
    return 0.0


def _compute_orderbook_metrics(
    bids: list[tuple[float, float]],
    asks: list[tuple[float, float]],
    asset_type: AssetType,
    limit_up: float,
    limit_down: float,
    is_suspended: bool,
) -> tuple[float | None, float | None, float | None, float | None, float | None, bool, bool]:
    """Compute L1 prices/volumes (in lots), spread_bps, and limit-up/down sealed flags."""
    bid1_price = bids[0][0] if bids else None
    bid1_vol = bids[0][1] if bids else None
    ask1_price = asks[0][0] if asks else None
    ask1_vol = asks[0][1] if asks else None

    spread_bps: float | None = None
    if bid1_price is not None and ask1_price is not None and bid1_price > 0.0 and ask1_price >= bid1_price:
        mid = (ask1_price + bid1_price) / 2.0
        if mid > 0.0:
            spread_bps = round(((ask1_price - bid1_price) / mid) * 10000.0, 2)

    is_limit_up_sealed = False
    is_limit_down_sealed = False
    if asset_type != AssetType.INDEX and not is_suspended:
        eff_tick = infer_price_tick(asset_type)
        if limit_up > 0.0 and bid1_price is not None and (bid1_vol or 0.0) > 0.0:
            if bid1_price >= limit_up - eff_tick * 0.5 - 1e-9 and (
                ask1_price is None or ask1_price <= 0.0 or (ask1_vol or 0.0) <= 0.0
            ):
                is_limit_up_sealed = True
        if limit_down > 0.0 and ask1_price is not None and (ask1_vol or 0.0) > 0.0:
            if ask1_price <= limit_down + eff_tick * 0.5 + 1e-9 and (
                bid1_price is None or bid1_price <= 0.0 or (bid1_vol or 0.0) <= 0.0
            ):
                is_limit_down_sealed = True

    return (
        bid1_price,
        bid1_vol,
        ask1_price,
        ask1_vol,
        spread_bps,
        is_limit_up_sealed,
        is_limit_down_sealed,
    )


def parse_tencent_quote_line(line: str, item: WatchlistItem | None = None) -> RealtimeQuote | None:
    """Parse a single `v_sh600519="...";` line from qt.gtimg.cn into RealtimeQuote."""
    text = (line or "").strip()
    if not text:
        return None
    m = re.match(r'^v_([a-zA-Z]{2}\d{6})="(.*)";?$', text)
    if not m:
        return None
    raw_tc_code, payload = m.group(1), m.group(2)
    if not payload:
        return None

    parts = payload.split("~")
    if len(parts) < 35:
        return None

    parsed_ts = _parse_tencent_timestamp(parts[30])
    if not parsed_ts:
        return None
    trade_date, quote_time = parsed_ts

    code = item.code if item is not None else normalize_code(raw_tc_code)
    asset_type = item.asset_type if item is not None else detect_asset_type(code)
    name = parts[1].strip() or (item.name if item is not None else code)
    price = _safe_float(parts[3], 0.0)
    prev_close = _safe_float(parts[4], 0.0)
    open_price = _safe_float(parts[5], 0.0)

    vol_primary = _safe_float(parts[6], 0.0)
    vol_secondary = _safe_float(parts[36], 0.0) if len(parts) > 36 else 0.0
    volume = vol_primary if vol_primary > 0 else vol_secondary

    high_price = _safe_float(parts[33], 0.0)
    low_price = _safe_float(parts[34], 0.0)

    # Field [37] is turnover in 万元 -> RMB = value * 10000
    amount = 0.0
    if len(parts) > 37:
        amount_wan = _safe_float(parts[37], 0.0)
        if amount_wan > 0:
            amount = round(amount_wan * 10000.0, 2)
    if amount <= 0 and len(parts) > 35 and "/" in parts[35]:
        triple = parts[35].split("/")
        if len(triple) >= 3:
            amount = _safe_float(triple[2], 0.0)

    is_suspended = (price <= 0 and prev_close > 0) or (volume <= 0 and open_price <= 0)
    if price <= 0 and prev_close > 0:
        price = prev_close
    if prev_close <= 0 and price > 0:
        prev_close = price
    if open_price <= 0:
        open_price = price
    if high_price <= 0:
        high_price = max(price, open_price)
    if low_price <= 0:
        low_price = min(price, open_price)

    limit_up = _safe_float(parts[47], 0.0) if len(parts) > 47 else 0.0
    limit_down = _safe_float(parts[48], 0.0) if len(parts) > 48 else 0.0
    if limit_up <= 0 or limit_down <= 0:
        if item is not None:
            limit_pct = item.limit_pct
        else:
            limit_pct = default_limit_pct(code, asset_type, name=name)
        calc_up, calc_down = calc_limit_prices(prev_close, limit_pct, asset_type=asset_type)
        if limit_up <= 0:
            limit_up = calc_up
        if limit_down <= 0:
            limit_down = calc_down

    # Tencent 5-level orderbook: bids at [9,10]..[17,18], asks at [19,20]..[27,28]; volumes are already in lots (手).
    bids: list[tuple[float, float]] = []
    asks: list[tuple[float, float]] = []
    if asset_type != AssetType.INDEX:
        for idx in range(5):
            bp_idx = 9 + idx * 2
            bv_idx = 10 + idx * 2
            if len(parts) > bv_idx:
                bp = _safe_float(parts[bp_idx], 0.0)
                bv = _safe_float(parts[bv_idx], 0.0)
                if bp > 0.0:
                    bids.append((bp, max(0.0, bv)))
            ap_idx = 19 + idx * 2
            av_idx = 20 + idx * 2
            if len(parts) > av_idx:
                ap = _safe_float(parts[ap_idx], 0.0)
                av = _safe_float(parts[av_idx], 0.0)
                if ap > 0.0:
                    asks.append((ap, max(0.0, av)))

    (
        bid1_price,
        bid1_vol,
        ask1_price,
        ask1_vol,
        spread_bps,
        is_limit_up_sealed,
        is_limit_down_sealed,
    ) = _compute_orderbook_metrics(
        bids=bids,
        asks=asks,
        asset_type=asset_type,
        limit_up=limit_up,
        limit_down=limit_down,
        is_suspended=is_suspended,
    )

    return RealtimeQuote(
        code=code,
        name=name,
        trade_date=trade_date,
        quote_time=quote_time,
        price=price,
        open=open_price,
        high=high_price,
        low=low_price,
        prev_close=prev_close,
        volume=volume,
        amount=amount,
        limit_up=limit_up,
        limit_down=limit_down,
        is_suspended=is_suspended,
        source="tencent",
        bid1_price=bid1_price,
        bid1_vol=bid1_vol,
        ask1_price=ask1_price,
        ask1_vol=ask1_vol,
        bids=bids,
        asks=asks,
        spread_bps=spread_bps,
        is_limit_up_sealed=is_limit_up_sealed,
        is_limit_down_sealed=is_limit_down_sealed,
    )


def parse_tencent_jj_line(line: str) -> tuple[str, float] | None:
    """Parse a single `v_jj510300="...";` line from qt.gtimg.cn into (bare_code, iopv)."""
    text = (line or "").strip()
    if not text:
        return None
    m = re.match(r'^v_jj(\d{6})="(.*)";?$', text)
    if not m:
        return None
    bare_code, payload = m.group(1), m.group(2)
    if not payload:
        return None
    parts = payload.split("~")
    for idx in (2, 3):
        if len(parts) > idx:
            cand = _safe_float(parts[idx], 0.0)
            if cand > 0.0:
                return bare_code, cand
    return None


def _apply_etf_iopv(quote: RealtimeQuote, iopv: float | None) -> RealtimeQuote:
    """Attach optional IOPV and bounded premium_rate to an ETF quote."""
    if iopv is None or iopv <= 0.0 or quote.price <= 0.0:
        return quote
    premium_rate = round((quote.price - iopv) / iopv, 6)
    if abs(premium_rate) < 0.50:
        return quote.model_copy(update={"iopv": float(iopv), "premium_rate": premium_rate})
    return quote


def parse_sina_quote_line(line: str, item: WatchlistItem | None = None) -> RealtimeQuote | None:
    """Parse a single `var hq_str_sh600519="...";` line from hq.sinajs.cn into RealtimeQuote."""
    text = (line or "").strip()
    if not text:
        return None
    m = re.match(r'^var\s+hq_str_([a-zA-Z]{2}\d{6})="(.*)";?$', text)
    if not m:
        return None
    raw_tc_code, payload = m.group(1), m.group(2)
    if not payload:
        return None

    parts = payload.split(",")
    if len(parts) < 32:
        return None

    trade_date = _normalize_trade_date(parts[30])
    quote_time = parts[31].strip()
    if not trade_date or not re.fullmatch(r"\d{2}:\d{2}:\d{2}", quote_time):
        return None

    code = item.code if item is not None else normalize_code(raw_tc_code)
    asset_type = item.asset_type if item is not None else detect_asset_type(code)
    name = parts[0].strip() or (item.name if item is not None else code)
    open_price = _safe_float(parts[1], 0.0)
    prev_close = _safe_float(parts[2], 0.0)
    price = _safe_float(parts[3], 0.0)
    high_price = _safe_float(parts[4], 0.0)
    low_price = _safe_float(parts[5], 0.0)
    raw_volume = _safe_float(parts[8], 0.0)
    amount = _safe_float(parts[9], 0.0)

    # Sina reports shares (股) for stocks/ETFs and SZ indices; SH indices are reported in lots (手).
    if asset_type == AssetType.INDEX and code.startswith("SH"):
        volume = raw_volume
    else:
        volume = raw_volume / 100.0

    is_suspended = (price <= 0 and prev_close > 0) or (volume <= 0 and open_price <= 0)
    if price <= 0 and prev_close > 0:
        price = prev_close
    if prev_close <= 0 and price > 0:
        prev_close = price
    if open_price <= 0:
        open_price = price
    if high_price <= 0:
        high_price = max(price, open_price)
    if low_price <= 0:
        low_price = min(price, open_price)

    limit_pct = (
        item.limit_pct
        if item is not None
        else default_limit_pct(code, asset_type, name=name)
    )
    limit_up, limit_down = calc_limit_prices(prev_close, limit_pct, asset_type=asset_type)

    # Sina 5-level orderbook: bids at [10(vol_shares),11(price)]..[18,19], asks at [20(vol_shares),21(price)]..[28,29].
    # Convert shares -> lots (/ 100.0) so unit matches Tencent lots (手).
    bids: list[tuple[float, float]] = []
    asks: list[tuple[float, float]] = []
    if asset_type != AssetType.INDEX:
        for idx in range(5):
            bv_idx = 10 + idx * 2
            bp_idx = 11 + idx * 2
            if len(parts) > bp_idx:
                bp = _safe_float(parts[bp_idx], 0.0)
                if idx == 0 and bp <= 0.0 and len(parts) > 6:
                    bp = _safe_float(parts[6], 0.0)
                bv_shares = _safe_float(parts[bv_idx], 0.0)
                if bp > 0.0:
                    bids.append((bp, round(max(0.0, bv_shares) / 100.0, 4)))
            av_idx = 20 + idx * 2
            ap_idx = 21 + idx * 2
            if len(parts) > ap_idx:
                ap = _safe_float(parts[ap_idx], 0.0)
                if idx == 0 and ap <= 0.0 and len(parts) > 7:
                    ap = _safe_float(parts[7], 0.0)
                av_shares = _safe_float(parts[av_idx], 0.0)
                if ap > 0.0:
                    asks.append((ap, round(max(0.0, av_shares) / 100.0, 4)))

    (
        bid1_price,
        bid1_vol,
        ask1_price,
        ask1_vol,
        spread_bps,
        is_limit_up_sealed,
        is_limit_down_sealed,
    ) = _compute_orderbook_metrics(
        bids=bids,
        asks=asks,
        asset_type=asset_type,
        limit_up=limit_up,
        limit_down=limit_down,
        is_suspended=is_suspended,
    )

    return RealtimeQuote(
        code=code,
        name=name,
        trade_date=trade_date,
        quote_time=quote_time,
        price=price,
        open=open_price,
        high=high_price,
        low=low_price,
        prev_close=prev_close,
        volume=volume,
        amount=amount,
        limit_up=limit_up,
        limit_down=limit_down,
        is_suspended=is_suspended,
        source="sina",
        bid1_price=bid1_price,
        bid1_vol=bid1_vol,
        ask1_price=ask1_price,
        ask1_vol=ask1_vol,
        bids=bids,
        asks=asks,
        spread_bps=spread_bps,
        is_limit_up_sealed=is_limit_up_sealed,
        is_limit_down_sealed=is_limit_down_sealed,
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
        except Exception:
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
                time.sleep(self.request_delay_sec)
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
        quotes: dict[str, RealtimeQuote] = {}
        iopv_by_bare: dict[str, float] = {}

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
        except Exception:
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


class CompositeMarketProvider:
    """Multi-source market data router with retry, pacing, and graceful fallbacks.

    - History fallback chain: Tencent -> AKShare -> BaoStock
    - Realtime fallback chain: Tencent -> Sina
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
            default_map = {
                "tencent": self.tencent,
                "akshare": self.akshare,
                "baostock": self.baostock,
            }
            ordered: list[Any] = []
            for key in getattr(market_cfg, "history_provider_order", ["tencent", "akshare", "baostock"]):
                prov = default_map.get(str(key).strip().lower())
                if prov is not None and prov not in ordered:
                    ordered.append(prov)
            for prov in (self.tencent, self.akshare, self.baostock):
                if prov not in ordered:
                    ordered.append(prov)
            self.history_providers = ordered

        self.realtime_providers = (
            list(realtime_providers)
            if realtime_providers is not None
            else [self.tencent, self.sina]
        )
        self._cooldown_ttl_sec = max(1.0, float(getattr(market_cfg, "cooldown_ttl_sec", 600)))
        self._cooled_down_providers: dict[str, float] = {}
        self._cooldown_lock = threading.Lock()

    def close(self) -> None:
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

    def _ordered_history_providers(self, preferred_source: str | None = None) -> list[Any]:
        if not preferred_source:
            return list(self.history_providers)
        pref = preferred_source.strip().lower()
        prioritized = [
            p for p in self.history_providers if getattr(p, "name", "").lower() == pref
        ]
        rest = [p for p in self.history_providers if p not in prioritized]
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

        for provider in self._ordered_history_providers(preferred_source):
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
                    if self.config.request_delay_sec > 0:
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
