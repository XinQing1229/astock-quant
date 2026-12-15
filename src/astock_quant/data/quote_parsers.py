from __future__ import annotations

import math
import re
from datetime import datetime, timedelta
from typing import Any

from astock_quant.core.utils import safe_float as _safe_float
from astock_quant.data.symbol import (
    calc_limit_prices,
    default_limit_pct,
    detect_asset_type,
    infer_price_tick,
    normalize_code,
)
from astock_quant.models import AssetType, RealtimeQuote, WatchlistItem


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
    for idx in (2, 3, 5):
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
