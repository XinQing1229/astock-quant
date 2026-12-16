"""Orthogonal (non-OHLCV) ETF data collectors & parsers for Satellite alpha research.

Covers three orthogonal dimensions independent of secondary-market K-lines:
1. Historical official NAV -> backfilled premium/discount rate (`daily_etf_premium`, source='nav_backfill').
2. Primary-market daily ETF shares & net creation/redemption flows (`daily_etf_shares`).
3. ETF / index option implied volatility indices QVIX (`daily_etf_iv`).

All parsers are pure functions for deterministic offline unit testing; network calls lazily
import `akshare` and isolate per-symbol errors.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from io import BytesIO, StringIO
import logging
import math
import time
from typing import Any

import pandas as pd

from astock_quant.data.symbol import normalize_code

logger = logging.getLogger(__name__)

# Mapping from canonical ETF code -> akshare QVIX function name
DEFAULT_QVIX_FUNC_BY_CODE: dict[str, str] = {
    "SH510300": "index_option_300etf_qvix",
    "SZ159915": "index_option_cyb_qvix",
    "SH588000": "index_option_kcb_qvix",
    "SH512100": "index_option_1000index_qvix",
    "SH510050": "index_option_50etf_qvix",
    "SH510500": "index_option_500etf_qvix",
}

# Mapping from overseas/commodity Core ETF code -> official CBOE daily IV CSV URL
DEFAULT_CBOE_IV_URL_BY_CODE: dict[str, str] = {
    "SH513500": "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv",
    "SH518880": "https://cdn.cboe.com/api/global/us_indices/daily_prices/GVZ_History.csv",
}

# QDII ETFs whose official T-day NAV is published on T+1 evening due to overseas time zones
DEFAULT_QDII_CODES: frozenset[str] = frozenset(
    {"SH513100", "SZ159941", "SH513500", "SZ159655", "SH513180", "SH513010"}
)


def _six_digit_code(code: str) -> str:
    norm = normalize_code(code)
    digits = "".join(ch for ch in norm if ch.isdigit())
    return digits[-6:] if len(digits) >= 6 else digits


def _norm_date(val: Any) -> str | None:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return None
    s = str(val).strip()
    if not s or s.lower() in ("nat", "none", "nan"):
        return None
    s = s.replace("/", "-")
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    if len(s) >= 10:
        return s[:10]
    return None


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    s = str(val).strip().replace(",", "").replace("%", "")
    if not s or s in ("-", "--", "nan", "None"):
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    return f if math.isfinite(f) else None


def compute_nav_premium_rows(
    code: str,
    nav_df: pd.DataFrame,
    raw_close_by_date: dict[str, float],
    *,
    max_abs_premium: float = 0.50,
    source: str = "nav_backfill",
) -> list[dict[str, object]]:
    """Compute historical ETF premium/discount rows from official NAV + raw_close.

    Uses `quote_time='00:00:00'` so `upsert_daily_etf_premium` only fills historical gaps
    and never overwrites higher-priority live intraday IOPV captures (`quote_time >= '09:30:00'`).
    """
    if nav_df is None or nav_df.empty or not raw_close_by_date:
        return []
    norm_code = normalize_code(code)

    date_col = next((c for c in ("净值日期", "date", "trade_date", "日期") if c in nav_df.columns), None)
    nav_col = next((c for c in ("单位净值", "nav", "iopv", "净值") if c in nav_df.columns), None)
    if date_col is None or nav_col is None:
        return []

    rows: list[dict[str, object]] = []
    for rec in nav_df[[date_col, nav_col]].itertuples(index=False):
        td = _norm_date(rec[0])
        nav = _to_float(rec[1])
        if td is None or nav is None or nav <= 0.0:
            continue
        close_px = raw_close_by_date.get(td)
        if close_px is None or not math.isfinite(close_px) or close_px <= 0.0:
            continue
        prem = close_px / nav - 1.0
        if not math.isfinite(prem) or abs(prem) > max_abs_premium:
            continue
        rows.append(
            {
                "code": norm_code,
                "trade_date": td,
                "close_price": float(close_px),
                "iopv": float(nav),
                "premium_rate": float(prem),
                "quote_time": "00:00:00",
                "source": source,
            }
        )
    return rows


def parse_etf_scale_df(
    df: pd.DataFrame,
    target_codes: set[str],
    *,
    exchange_prefix: str,
    default_trade_date: str | None = None,
    source: str = "akshare_exchange_scale",
) -> list[dict[str, object]]:
    """Parse SSE/SZSE ETF share scale DataFrame into normalized `daily_etf_shares` rows."""
    if df is None or df.empty or not target_codes:
        return []

    code_col = next((c for c in ("基金代码", "SEC_CODE", "证券代码", "code") if c in df.columns), None)
    shares_col = next((c for c in ("基金份额", "当前规模(份)", "TOT_VOL", "shares") if c in df.columns), None)
    date_col = next((c for c in ("统计日期", "日期", "trade_date", "STAT_DATE") if c in df.columns), None)
    nav_col = next((c for c in ("净值", "单位净值", "nav") if c in df.columns), None)
    if code_col is None or shares_col is None:
        return []

    norm_targets = {normalize_code(c) for c in target_codes}
    rows: list[dict[str, object]] = []
    for _, rec in df.iterrows():
        raw_c = str(rec[code_col]).strip()
        if not raw_c:
            continue
        if raw_c.isdigit():
            cand_code = normalize_code(f"{exchange_prefix}{raw_c.zfill(6)}")
        else:
            cand_code = normalize_code(raw_c)
        if cand_code not in norm_targets:
            continue

        shares = _to_float(rec[shares_col])
        if shares is None or shares <= 0.0:
            continue
        td = _norm_date(rec[date_col]) if date_col is not None else None
        if td is None:
            td = _norm_date(default_trade_date)
        if td is None:
            continue

        nav = _to_float(rec[nav_col]) if nav_col is not None else None
        rows.append(
            {
                "code": cand_code,
                "trade_date": td,
                "shares": float(shares),
                "nav_hint": nav,
                "source": source,
            }
        )
    return rows


def parse_etf_spot_em_shares_df(
    df: pd.DataFrame,
    target_codes: set[str],
    *,
    default_trade_date: str | None = None,
    source: str = "akshare_em_spot_scale",
) -> list[dict[str, object]]:
    """Parse EastMoney all-market ETF spot DataFrame (`fund_etf_spot_em`) as fallback share source.

    Cross-checks `最新份额` against `总市值 / 最新价` to normalize share units reliably to raw shares.
    """
    if df is None or df.empty or not target_codes:
        return []

    code_col = next((c for c in ("代码", "证券代码", "code") if c in df.columns), None)
    shares_col = next((c for c in ("最新份额", "基金份额", "shares") if c in df.columns), None)
    mcap_col = next((c for c in ("总市值", "流通市值") if c in df.columns), None)
    price_col = next((c for c in ("最新价", "昨收", "close") if c in df.columns), None)
    date_col = next((c for c in ("数据日期", "trade_date", "日期") if c in df.columns), None)
    if code_col is None or (shares_col is None and (mcap_col is None or price_col is None)):
        return []

    norm_targets = {normalize_code(c) for c in target_codes}
    rows: list[dict[str, object]] = []
    for _, rec in df.iterrows():
        raw_c = str(rec[code_col]).strip()
        if not raw_c:
            continue
        if raw_c.isdigit():
            digits = raw_c.zfill(6)
            prefix = "SH" if digits.startswith(("5", "6")) else "SZ"
            cand_code = normalize_code(f"{prefix}{digits}")
        else:
            cand_code = normalize_code(raw_c)
        if cand_code not in norm_targets:
            continue

        raw_sh = _to_float(rec[shares_col]) if shares_col is not None else None
        mcap = _to_float(rec[mcap_col]) if mcap_col is not None else None
        px = _to_float(rec[price_col]) if price_col is not None else None
        est_sh = (mcap / px) if (mcap is not None and px is not None and mcap > 0.0 and px > 0.0) else None

        shares: float | None = None
        if raw_sh is not None and raw_sh > 0.0:
            shares = raw_sh
            # Guard against upstream reporting in 10,000-share units when market cap proves 1e4x scale
            if est_sh is not None and est_sh > 0.0:
                ratio = est_sh / raw_sh
                if 2000.0 <= ratio <= 50000.0:
                    shares = raw_sh * 10_000.0
        elif est_sh is not None and est_sh > 0.0:
            shares = est_sh

        if shares is None or shares <= 0.0:
            continue

        td = _norm_date(rec[date_col]) if date_col is not None else None
        if td is None:
            td = _norm_date(default_trade_date)
        if td is None:
            continue

        rows.append(
            {
                "code": cand_code,
                "trade_date": td,
                "shares": float(shares),
                "nav_hint": px,
                "source": source,
            }
        )
    return rows


def enrich_share_flow_metrics(
    rows: list[dict[str, object]],
    *,
    prior_shares_by_code: dict[str, tuple[str, float]] | None = None,
    raw_close_by_code_date: dict[tuple[str, str], float] | None = None,
) -> list[dict[str, object]]:
    """Compute strictly causal day-over-day `share_change`, `share_change_pct`, `net_inflow_est`."""
    if not rows:
        return []

    grouped: dict[str, list[dict[str, object]]] = {}
    for r in rows:
        grouped.setdefault(str(r["code"]), []).append(dict(r))

    out: list[dict[str, object]] = []
    prior_map = prior_shares_by_code or {}
    close_map = raw_close_by_code_date or {}

    for code, items in grouped.items():
        items.sort(key=lambda x: str(x["trade_date"]))
        prev_td: str | None = None
        prev_sh: float | None = None
        if code in prior_map:
            prev_td, prev_sh = prior_map[code]

        for item in items:
            td = str(item["trade_date"])
            sh = float(item["shares"])
            sh_chg: float | None = None
            sh_pct: float | None = None
            inflow: float | None = None

            if prev_sh is not None and prev_sh > 0.0 and (prev_td is None or td > prev_td):
                sh_chg = sh - prev_sh
                sh_pct = sh_chg / prev_sh
                px = close_map.get((code, td))
                if px is None:
                    nav_hint = item.get("nav_hint")
                    px = float(nav_hint) if isinstance(nav_hint, (int, float)) and nav_hint > 0 else None
                if px is not None and px > 0.0:
                    inflow = sh_chg * px

            out.append(
                {
                    "code": code,
                    "trade_date": td,
                    "shares": sh,
                    "share_change": sh_chg,
                    "share_change_pct": sh_pct,
                    "net_inflow_est": inflow,
                    "source": str(item.get("source") or "akshare_exchange_scale"),
                }
            )
            prev_td, prev_sh = td, sh

    return out


def parse_qvix_df(
    code: str,
    df: pd.DataFrame,
    *,
    source: str = "akshare_qvix",
) -> list[dict[str, object]]:
    """Parse akshare option QVIX DataFrame into normalized `daily_etf_iv` rows."""
    if df is None or df.empty:
        return []
    norm_code = normalize_code(code)
    cols_lower = {str(c).strip().lower(): c for c in df.columns}
    date_col = cols_lower.get("date") or cols_lower.get("trade_date") or cols_lower.get("日期")
    close_col = cols_lower.get("close") or cols_lower.get("收盘")
    if date_col is None or close_col is None:
        return []
    open_col = cols_lower.get("open") or cols_lower.get("开盘")
    high_col = cols_lower.get("high") or cols_lower.get("最高")
    low_col = cols_lower.get("low") or cols_lower.get("最低")

    rows: list[dict[str, object]] = []
    for _, rec in df.iterrows():
        td = _norm_date(rec[date_col])
        iv_c = _to_float(rec[close_col])
        if td is None or iv_c is None or iv_c <= 0.0:
            continue
        rows.append(
            {
                "code": norm_code,
                "trade_date": td,
                "iv_open": _to_float(rec[open_col]) if open_col is not None else None,
                "iv_high": _to_float(rec[high_col]) if high_col is not None else None,
                "iv_low": _to_float(rec[low_col]) if low_col is not None else None,
                "iv_close": float(iv_c),
                "source": source,
            }
        )
    return rows


def parse_cboe_iv_csv(
    code: str,
    csv_text: str,
    *,
    source: str = "cboe_iv_csv",
) -> list[dict[str, object]]:
    """Parse official CBOE VIX/GVZ CSV into normalized `daily_etf_iv` rows."""
    if not csv_text or not csv_text.strip():
        return []
    df = pd.read_csv(StringIO(csv_text))
    if df.empty:
        return []
    norm_code = normalize_code(code)
    cols_upper = {str(c).strip().upper(): c for c in df.columns}
    date_col = cols_upper.get("DATE")
    close_col = (
        cols_upper.get("CLOSE")
        or cols_upper.get("GVZ")
        or cols_upper.get("VIX")
        or (df.columns[-1] if len(df.columns) >= 2 and df.columns[-1] != date_col else None)
    )
    if date_col is None or close_col is None:
        return []
    open_col = cols_upper.get("OPEN")
    high_col = cols_upper.get("HIGH")
    low_col = cols_upper.get("LOW")

    rows: list[dict[str, object]] = []
    dates_ser = pd.to_datetime(df[date_col], errors="coerce").dt.strftime("%Y-%m-%d")
    for idx in range(len(df)):
        td = dates_ser.iat[idx]
        if not isinstance(td, str) or len(td) != 10:
            continue
        iv_c = _to_float(df[close_col].iat[idx])
        if iv_c is None or iv_c <= 0.0:
            continue
        rows.append(
            {
                "code": norm_code,
                "trade_date": td,
                "iv_open": _to_float(df[open_col].iat[idx]) if open_col is not None else None,
                "iv_high": _to_float(df[high_col].iat[idx]) if high_col is not None else None,
                "iv_low": _to_float(df[low_col].iat[idx]) if low_col is not None else None,
                "iv_close": float(iv_c),
                "source": source,
            }
        )
    return rows


def fetch_cboe_iv_csv_via_httpx(url: str, *, timeout_sec: float = 20.0) -> str:
    """Download official CBOE VIX/GVZ CSV text via httpx."""
    import httpx

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
    }
    with httpx.Client(timeout=timeout_sec, follow_redirects=True, trust_env=True) as client:
        resp = client.get(url, headers=headers)
        resp.raise_for_status()
    return resp.text


@dataclass
class OrthogonalSyncSummary:
    nav_premium_written: int = 0
    shares_written: int = 0
    iv_written: int = 0
    errors: list[str] = field(default_factory=list)


def fetch_szse_etf_scale_via_httpx(*, timeout_sec: float = 15.0) -> pd.DataFrame:
    """Fetch official SZSE ETF share scale XLSX directly via httpx (avoids urllib3 SSLEOFError)."""
    import httpx

    url = "https://fund.szse.cn/api/report/ShowReport"
    params = {
        "SHOWTYPE": "xlsx",
        "CATALOGID": "1000_lf",
        "TABKEY": "tab1",
    }
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Referer": "https://fund.szse.cn/marketdata/fundslist/index.html",
    }
    with httpx.Client(timeout=timeout_sec, follow_redirects=True, trust_env=True) as client:
        resp = client.get(url, params=params, headers=headers)
        resp.raise_for_status()
    df = pd.read_excel(BytesIO(resp.content), engine="openpyxl", dtype=str)
    return df


def sync_etf_orthogonal_data(
    db: Any,
    codes: list[str],
    *,
    sync_nav_premium: bool = True,
    sync_shares: bool = True,
    sync_qvix: bool = True,
    share_dates: list[str] | None = None,
    latest_trade_date: str | None = None,
    ak_module: Any | None = None,
    szse_retries: int = 2,
    retry_sleep_sec: float = 0.6,
) -> OrthogonalSyncSummary:
    """Fetch and persist orthogonal ETF datasets into SQLite via `db` repository methods."""
    if ak_module is None:
        import akshare as ak  # Lazy import so offline tests never trigger network/import overhead
    else:
        ak = ak_module

    norm_codes = list(dict.fromkeys(normalize_code(c) for c in codes if c))
    summary = OrthogonalSyncSummary()
    if not norm_codes:
        return summary

    # Load existing raw_close map from daily_bars for premium & net_inflow computation
    raw_close_by_code: dict[str, dict[str, float]] = {}
    raw_close_pair: dict[tuple[str, str], float] = {}
    if sync_nav_premium or sync_shares:
        with db._read_conn() as conn:
            ph = ",".join("?" for _ in norm_codes)
            bar_rows = conn.execute(
                f"SELECT code, trade_date, raw_close FROM daily_bars WHERE code IN ({ph}) AND raw_close > 0",
                norm_codes,
            ).fetchall()
        for r in bar_rows:
            c, td, px = str(r["code"]), str(r["trade_date"]), float(r["raw_close"])
            raw_close_by_code.setdefault(c, {})[td] = px
            raw_close_pair[(c, td)] = px

    # 1) Historical official NAV -> daily_etf_premium backfill
    if sync_nav_premium:
        prem_rows: list[dict[str, object]] = []
        for code in norm_codes:
            six = _six_digit_code(code)
            try:
                nav_df = ak.fund_open_fund_info_em(
                    symbol=six, indicator="单位净值走势", period="成立来"
                )
                prem_rows.extend(
                    compute_nav_premium_rows(
                        code,
                        nav_df,
                        raw_close_by_code.get(code, {}),
                    )
                )
            except Exception as exc:
                msg = f"nav_backfill({code}): {exc}"
                logger.warning(msg)
                summary.errors.append(msg)
        if prem_rows:
            summary.nav_premium_written = int(db.upsert_daily_etf_premium(prem_rows))

    # 2) Exchange ETF shares -> daily_etf_shares
    if sync_shares:
        sse_targets = {c for c in norm_codes if c.startswith("SH")}
        szse_targets = {c for c in norm_codes if c.startswith("SZ")}
        raw_share_rows: list[dict[str, object]] = []

        if sse_targets:
            dates_to_fetch = share_dates if share_dates else [""]
            for d_str in dates_to_fetch:
                compact = d_str.replace("-", "") if d_str else ""
                try:
                    df_sse = ak.fund_etf_scale_sse(date=compact) if compact else ak.fund_etf_scale_sse()
                    raw_share_rows.extend(
                        parse_etf_scale_df(
                            df_sse,
                            sse_targets,
                            exchange_prefix="SH",
                            default_trade_date=d_str or latest_trade_date,
                            source="akshare_sse_scale",
                        )
                    )
                except Exception as exc:
                    msg = f"shares_sse({compact or 'latest'}): {exc}"
                    logger.warning(msg)
                    summary.errors.append(msg)

        if szse_targets:
            szse_ok = False
            last_sz_exc: Exception | None = None
            attempts = max(1, int(szse_retries))
            for attempt in range(attempts):
                try:
                    df_sz = ak.fund_etf_scale_szse()
                    parsed_sz = parse_etf_scale_df(
                        df_sz,
                        szse_targets,
                        exchange_prefix="SZ",
                        default_trade_date=latest_trade_date,
                        source="akshare_szse_scale",
                    )
                    raw_share_rows.extend(parsed_sz)
                    szse_ok = bool(parsed_sz)
                    break
                except Exception as exc:
                    last_sz_exc = exc
                    if attempt + 1 < attempts and retry_sleep_sec > 0:
                        time.sleep(retry_sleep_sec * (attempt + 1))
            if not szse_ok and ak_module is None:
                try:
                    df_sz_httpx = fetch_szse_etf_scale_via_httpx()
                    parsed_sz_httpx = parse_etf_scale_df(
                        df_sz_httpx,
                        szse_targets,
                        exchange_prefix="SZ",
                        default_trade_date=latest_trade_date,
                        source="httpx_szse_scale",
                    )
                    if parsed_sz_httpx:
                        raw_share_rows.extend(parsed_sz_httpx)
                        szse_ok = True
                        logger.info(
                            "ETF shares recovered via direct httpx SZSE XLSX for %d symbol(s)",
                            len(parsed_sz_httpx),
                        )
                except Exception as exc:
                    logger.warning("shares_szse httpx fallback failed: %s", exc)
            if not szse_ok and last_sz_exc is not None:
                logger.warning("shares_szse failed after %d attempt(s): %s", attempts, last_sz_exc)

        # Fallback: fill any missing SH/SZ ETF share snapshots via EastMoney all-market ETF spot API
        covered_share_codes = {str(r["code"]) for r in raw_share_rows}
        missing_share_codes = {c for c in norm_codes if c not in covered_share_codes}
        if missing_share_codes and hasattr(ak, "fund_etf_spot_em"):
            try:
                spot_df = ak.fund_etf_spot_em()
                fallback_rows = parse_etf_spot_em_shares_df(
                    spot_df,
                    missing_share_codes,
                    default_trade_date=latest_trade_date,
                    source="akshare_em_spot_scale",
                )
                if fallback_rows:
                    raw_share_rows.extend(fallback_rows)
                    covered_share_codes |= {str(r["code"]) for r in fallback_rows}
                    logger.info(
                        "ETF shares fallback via fund_etf_spot_em recovered %d symbol(s): %s",
                        len(fallback_rows),
                        sorted({str(r["code"]) for r in fallback_rows}),
                    )
            except Exception as exc:
                msg = f"shares_em_fallback: {exc}"
                logger.warning(msg)
                summary.errors.append(msg)

        still_missing_sz = sorted(szse_targets - covered_share_codes)
        if still_missing_sz:
            msg = f"shares_szse_missing({','.join(still_missing_sz)})"
            summary.errors.append(msg)

        if raw_share_rows:
            # Fetch prior latest share record before min date per code for seamless delta chaining
            prior_map: dict[str, tuple[str, float]] = {}
            min_date_by_code: dict[str, str] = {}
            for r in raw_share_rows:
                c, td = str(r["code"]), str(r["trade_date"])
                if c not in min_date_by_code or td < min_date_by_code[c]:
                    min_date_by_code[c] = td
            existing = db.list_daily_etf_shares(codes=list(min_date_by_code.keys()))
            for r in existing:
                c, td, sh = str(r["code"]), str(r["trade_date"]), float(r["shares"])
                if td < min_date_by_code[c]:
                    prev = prior_map.get(c)
                    if prev is None or td > prev[0]:
                        prior_map[c] = (td, sh)

            enriched = enrich_share_flow_metrics(
                raw_share_rows,
                prior_shares_by_code=prior_map,
                raw_close_by_code_date=raw_close_pair,
            )
            summary.shares_written = int(db.upsert_daily_etf_shares(enriched))

    # 3) Option implied volatility QVIX + overseas CBOE VIX/GVZ -> daily_etf_iv
    if sync_qvix:
        iv_rows: list[dict[str, object]] = []
        for code in norm_codes:
            fn_name = DEFAULT_QVIX_FUNC_BY_CODE.get(code)
            if fn_name and hasattr(ak, fn_name):
                try:
                    qvix_df = getattr(ak, fn_name)()
                    iv_rows.extend(parse_qvix_df(code, qvix_df, source=f"akshare_{fn_name}"))
                except Exception as exc:
                    msg = f"qvix({code}/{fn_name}): {exc}"
                    logger.warning(msg)
                    summary.errors.append(msg)
                continue

            cboe_url = DEFAULT_CBOE_IV_URL_BY_CODE.get(code)
            if cboe_url and ak_module is None:
                try:
                    csv_text = fetch_cboe_iv_csv_via_httpx(cboe_url)
                    iv_rows.extend(parse_cboe_iv_csv(code, csv_text, source="cboe_iv_csv"))
                except Exception as exc:
                    msg = f"cboe_iv({code}): {exc}"
                    logger.warning(msg)
                    summary.errors.append(msg)
        if iv_rows:
            summary.iv_written = int(db.upsert_daily_etf_iv(iv_rows))

    return summary
