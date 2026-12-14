"""D2-1 / D2-2: Point-in-Time 财务报表抓取、历史行业回填与严格因果日频面板构建。"""

from __future__ import annotations

import logging
import math
import mmap
import os
import sys
import threading
from datetime import date
from typing import Any, Callable

import numpy as np
import pandas as pd

from astock_quant.data.symbol import normalize_code
from astock_quant.data.universe import normalize_sw_industry
from astock_quant.storage.db import QuantDB

logger = logging.getLogger(__name__)


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if isinstance(val, int):
        return float(val)
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _clip_scalar(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else (hi if val > hi else val)


def _date_str_to_int(s: str) -> int:
    return int(s[0:4]) * 10000 + int(s[5:7]) * 100 + int(s[8:10])


def _statutory_deadline(report_date: str) -> str:
    """Conservative A-share statutory filing deadline fallback when announce_date is missing."""
    y = int(report_date[:4])
    md = report_date[5:10]
    if md == "03-31":
        return f"{y}-04-30"
    if md == "06-30":
        return f"{y}-08-31"
    if md == "09-30":
        return f"{y}-10-31"
    return f"{y + 1}-04-30"


def _parse_announce_date(raw: Any, report_date: str) -> str:
    deadline = _statutory_deadline(report_date)
    s = str(raw or "").strip()[:10]
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        try:
            date.fromisoformat(s)
            if report_date <= s <= deadline:
                return s
        except ValueError:
            pass
    return deadline


def _pick_col(cols: list[str], candidates: tuple[str, ...]) -> str | None:
    for c in candidates:
        if c in cols:
            return c
    return None


def generate_quarter_dates(start_year: int = 2013, end_year: int = 2026, *, as_of: date | None = None) -> list[str]:
    """Generate YYYYMMDD quarter-end strings up to `as_of`."""
    ref = as_of or date.today()
    out: list[str] = []
    for y in range(int(start_year), int(end_year) + 1):
        for m, d in ((3, 31), (6, 30), (9, 30), (12, 31)):
            qdt = date(y, m, d)
            if qdt <= ref:
                out.append(f"{y:04d}{m:02d}{d:02d}")
    return out


def fetch_quarter_pit_financials(
    quarter_yyyymmdd: str,
    *,
    wanted_codes: set[str] | None = None,
    include_cashflow: bool = True,
    include_balance_sheet: bool = True,
    ak_module: Any | None = None,
) -> list[dict[str, object]]:
    """Fetch one quarter of A-share financial statements in bulk (O(3) calls via AKShare Eastmoney)."""
    if ak_module is None:
        import akshare as ak
        ak_module = ak

    report_date = f"{quarter_yyyymmdd[:4]}-{quarter_yyyymmdd[4:6]}-{quarter_yyyymmdd[6:8]}"
    records: dict[str, dict[str, object]] = {}

    # 1. Core earnings summary (stock_yjbb_em)
    yjbb_fn = getattr(ak_module, "stock_yjbb_em", None)
    if yjbb_fn is not None:
        try:
            df = yjbb_fn(date=quarter_yyyymmdd)
        except Exception as exc:
            logger.warning("stock_yjbb_em(%s) failed: %s", quarter_yyyymmdd, exc)
            df = None
        if df is not None and not df.empty:
            cols = list(df.columns)
            c_col = _pick_col(cols, ("股票代码", "代码", "code"))
            eps_col = _pick_col(cols, ("每股收益",))
            bps_col = _pick_col(cols, ("每股净资产",))
            roe_col = _pick_col(cols, ("净资产收益率",))
            ocfps_col = _pick_col(cols, ("每股经营现金流量",))
            rev_col = _pick_col(cols, ("营业总收入-营业总收入", "营业总收入"))
            np_col = _pick_col(cols, ("净利润-净利润", "净利润"))
            gm_col = _pick_col(cols, ("销售毛利率",))
            ann_col = _pick_col(cols, ("最新公告日期", "公告日期"))
            if c_col is not None:
                for r in df.to_dict(orient="records"):
                    raw_c = str(r.get(c_col, "") or "").strip()
                    if not raw_c:
                        continue
                    try:
                        norm = normalize_code(raw_c, is_index=False)
                    except ValueError:
                        continue
                    if wanted_codes is not None and norm not in wanted_codes:
                        continue
                    ann_dt = _parse_announce_date(r.get(ann_col) if ann_col else None, report_date)
                    roe_raw = _safe_float(r.get(roe_col)) if roe_col else None
                    gm_raw = _safe_float(r.get(gm_col)) if gm_col else None
                    records[norm] = {
                        "code": norm,
                        "report_date": report_date,
                        "announce_date": ann_dt,
                        "eps": _safe_float(r.get(eps_col)) if eps_col else None,
                        "bps": _safe_float(r.get(bps_col)) if bps_col else None,
                        "roe": (roe_raw / 100.0) if roe_raw is not None else None,
                        "ocfps": _safe_float(r.get(ocfps_col)) if ocfps_col else None,
                        "revenue": _safe_float(r.get(rev_col)) if rev_col else None,
                        "net_profit": _safe_float(r.get(np_col)) if np_col else None,
                        "cfo": None,
                        "total_assets": None,
                        "total_equity": None,
                        "gross_margin": (gm_raw / 100.0) if gm_raw is not None else None,
                        "total_shares": None,
                        "source": "akshare_em",
                    }

    # 2. Cash flow statement (stock_xjll_em)
    if include_cashflow:
        xjll_fn = getattr(ak_module, "stock_xjll_em", None)
        if xjll_fn is not None:
            try:
                df_cf = xjll_fn(date=quarter_yyyymmdd)
            except Exception as exc:
                logger.warning("stock_xjll_em(%s) failed: %s", quarter_yyyymmdd, exc)
                df_cf = None
            if df_cf is not None and not df_cf.empty:
                cols = list(df_cf.columns)
                c_col = _pick_col(cols, ("股票代码", "代码", "code"))
                cfo_col = _pick_col(cols, ("经营性现金流-现金流量净额", "经营活动产生的现金流量净额"))
                ann_col = _pick_col(cols, ("公告日期", "最新公告日期"))
                if c_col is not None and cfo_col is not None:
                    for r in df_cf.to_dict(orient="records"):
                        raw_c = str(r.get(c_col, "") or "").strip()
                        if not raw_c:
                            continue
                        try:
                            norm = normalize_code(raw_c, is_index=False)
                        except ValueError:
                            continue
                        if wanted_codes is not None and norm not in wanted_codes:
                            continue
                        cfo_val = _safe_float(r.get(cfo_col))
                        if cfo_val is None:
                            continue
                        rec = records.get(norm)
                        if rec is not None:
                            rec["cfo"] = cfo_val
                        else:
                            records[norm] = {
                                "code": norm,
                                "report_date": report_date,
                                "announce_date": _parse_announce_date(r.get(ann_col) if ann_col else None, report_date),
                                "cfo": cfo_val,
                                "source": "akshare_em",
                            }

    # 3. Balance sheet (stock_zcfz_em)
    if include_balance_sheet:
        zcfz_fn = getattr(ak_module, "stock_zcfz_em", None)
        if zcfz_fn is not None:
            try:
                df_bs = zcfz_fn(date=quarter_yyyymmdd)
            except Exception as exc:
                logger.warning("stock_zcfz_em(%s) failed: %s", quarter_yyyymmdd, exc)
                df_bs = None
            if df_bs is not None and not df_bs.empty:
                cols = list(df_bs.columns)
                c_col = _pick_col(cols, ("股票代码", "代码", "code"))
                ta_col = _pick_col(cols, ("资产-总资产", "总资产"))
                eq_col = _pick_col(cols, ("股东权益合计", "所有者权益合计"))
                ann_col = _pick_col(cols, ("公告日期", "最新公告日期"))
                if c_col is not None:
                    for r in df_bs.to_dict(orient="records"):
                        raw_c = str(r.get(c_col, "") or "").strip()
                        if not raw_c:
                            continue
                        try:
                            norm = normalize_code(raw_c, is_index=False)
                        except ValueError:
                            continue
                        if wanted_codes is not None and norm not in wanted_codes:
                            continue
                        ta_val = _safe_float(r.get(ta_col)) if ta_col else None
                        eq_val = _safe_float(r.get(eq_col)) if eq_col else None
                        rec = records.get(norm)
                        if rec is not None:
                            if ta_val is not None:
                                rec["total_assets"] = ta_val
                            if eq_val is not None:
                                rec["total_equity"] = eq_val
                        elif eq_val is not None or ta_val is not None:
                            records[norm] = {
                                "code": norm,
                                "report_date": report_date,
                                "announce_date": _parse_announce_date(r.get(ann_col) if ann_col else None, report_date),
                                "total_assets": ta_val,
                                "total_equity": eq_val,
                                "source": "akshare_em",
                            }

    # Derive PIT total_shares from total_equity / bps (or net_profit / eps fallback)
    for rec in records.values():
        eq = rec.get("total_equity")
        bps = rec.get("bps")
        np_val = rec.get("net_profit")
        eps = rec.get("eps")
        shares: float | None = None
        if isinstance(eq, (int, float)) and isinstance(bps, (int, float)) and eq > 0.0 and bps > 0.05:
            cand = float(eq) / float(bps)
            if 1e6 <= cand <= 1e12:
                shares = cand
        if shares is None and isinstance(np_val, (int, float)) and isinstance(eps, (int, float)) and abs(eps) > 0.02:
            cand = float(np_val) / float(eps)
            if 1e6 <= cand <= 1e12:
                shares = cand
        rec["total_shares"] = shares

    return list(records.values())


def sync_pit_financials_to_db(
    db: QuantDB,
    *,
    start_year: int = 2013,
    end_year: int = 2026,
    codes: list[str] | None = None,
    include_cashflow: bool = True,
    include_balance_sheet: bool = True,
    quarter_fetcher: Callable[[str], list[dict[str, object]]] | None = None,
) -> dict[str, object]:
    """Bulk-sync quarterly PIT financial statements into SQLite `pit_financials`."""
    wanted = {normalize_code(c, is_index=False) for c in codes} if codes else None
    quarters = generate_quarter_dates(start_year=start_year, end_year=end_year)
    total_rows = 0
    quarters_synced = 0
    errors: list[str] = []

    for q in quarters:
        try:
            rows = (
                quarter_fetcher(q)
                if quarter_fetcher is not None
                else fetch_quarter_pit_financials(
                    q,
                    wanted_codes=wanted,
                    include_cashflow=include_cashflow,
                    include_balance_sheet=include_balance_sheet,
                )
            )
            if rows:
                total_rows += db.upsert_pit_financials(rows)
                quarters_synced += 1
        except Exception as exc:
            errors.append(f"{q}: {exc}")
            logger.warning("PIT financials sync failed for %s: %s", q, exc)

    return {
        "quarters_requested": len(quarters),
        "quarters_synced": quarters_synced,
        "rows_upserted": total_rows,
        "total_in_db": db.count_pit_financials(),
        "errors": errors,
    }


def sync_industry_history_from_snapshots(db: QuantDB) -> dict[str, int]:
    """Seed `industry_history` (D2-2) from PIT `universe_snapshots` and `instruments`."""
    snaps = db.list_universe_snapshots_range()
    insts = {m.code: m for m in db.list_instruments()}
    rows: list[dict[str, str]] = []
    seen_last_ind: dict[str, str] = {}

    for as_of_date in sorted(snaps.keys()):
        snap_map = snaps[as_of_date]
        for code, snap in sorted(snap_map.items()):
            meta = insts.get(code)
            raw_ind = snap.industry or (meta.industry if meta else "")
            nm = meta.name if meta else ""
            ind = normalize_sw_industry(raw_ind, name=nm) if raw_ind else ""
            if not ind:
                continue
            if seen_last_ind.get(code) != ind:
                rows.append(
                    {
                        "code": code,
                        "effective_from": as_of_date,
                        "industry": ind,
                        "source": "universe_snapshot",
                    }
                )
                seen_last_ind[code] = ind

    # Ensure every instrument has at least one baseline record
    for code, meta in sorted(insts.items()):
        if code in seen_last_ind or not meta.industry:
            continue
        ind = normalize_sw_industry(meta.industry, name=meta.name)
        if ind:
            eff = str(meta.list_date or "2010-01-01")[:10]
            if len(eff) != 10:
                eff = "2010-01-01"
            rows.append(
                {
                    "code": code,
                    "effective_from": eff,
                    "industry": ind,
                    "source": "instrument_meta",
                }
            )

    written = db.upsert_industry_history(rows)
    return {"rows_written": written, "unique_codes": len({r["code"] for r in rows})}


def _quarter_key(report_date: str) -> tuple[int, int] | None:
    if len(report_date) < 10:
        return None
    try:
        y = int(report_date[:4])
        m = int(report_date[5:7])
    except ValueError:
        return None
    q = {3: 1, 6: 2, 9: 3, 12: 4}.get(m)
    return (y, q) if q is not None else None


def _compute_ttm_value(
    known: dict[tuple[int, int], dict[str, float | None]],
    latest_key: tuple[int, int],
    field: str,
) -> float | None:
    y, q = latest_key
    cur_rec = known.get((y, q))
    if not cur_rec:
        return None
    cur_val = cur_rec.get(field)
    if cur_val is None:
        return None
    if q == 4:
        return float(cur_val)
    prev_ann = known.get((y - 1, 4), {}).get(field)
    prev_same = known.get((y - 1, q), {}).get(field)
    if prev_ann is not None and prev_same is not None:
        return float(cur_val) + float(prev_ann) - float(prev_same)
    # Fallback: annualize H1/Q3 YTD only when prior-year same quarter is unavailable
    if q in (2, 3):
        return float(cur_val) * (4.0 / float(q))
    return None


_POSITIVE_FORECAST_PRIORS: dict[str, float] = {
    "预增": 0.50,
    "扭亏": 0.60,
    "略增": 0.20,
    "续盈": 0.05,
}


def build_pit_earnings_surprise_panel(
    forecast_rows: list[Any],
    *,
    dates: list[str],
    codes: list[str],
    decay_days: int = 40,
) -> pd.DataFrame:
    """Build strictly causal (T x N) positive earnings-forecast PEAD panel.

    Causality guarantee:
      - Events only activate on or after `announce_date` (`trade_date >= announce_date`).
      - Zero lookahead: future announcements never affect prior dates.
      - Linear decay over `decay_days` trading days: `score * max(0, 1 - age / decay_days)`.
    """
    T = len(dates)
    N = len(codes)
    if T == 0 or N == 0:
        return pd.DataFrame(index=dates, columns=codes, dtype=float)

    arr = np.zeros((T, N), dtype=float)
    if not forecast_rows:
        return pd.DataFrame(arr, index=dates, columns=codes, dtype=float)

    decay = max(1, int(decay_days))
    code_to_j = {c: j for j, c in enumerate(codes)}
    dates_arr = np.array(dates, dtype="<U10")

    by_code: dict[str, list[tuple[str, str, str, float | None, float | None]]] = {}
    for r in forecast_rows:
        if isinstance(r, dict):
            c = str(r.get("code") or "")
            ann = str(r.get("announce_date") or "")[:10]
            rep = str(r.get("report_date") or "")[:10]
            ft = str(r.get("forecast_type") or "").strip()
            cmin = _safe_float(r.get("change_min_pct"))
            cmax = _safe_float(r.get("change_max_pct"))
        else:
            c = str(getattr(r, "code", "") or "")
            ann = str(getattr(r, "announce_date", "") or "")[:10]
            rep = str(getattr(r, "report_date", "") or "")[:10]
            ft = str(getattr(r, "forecast_type", "") or "").strip()
            cmin = _safe_float(getattr(r, "change_min_pct", None))
            cmax = _safe_float(getattr(r, "change_max_pct", None))
        if c in code_to_j and len(ann) == 10:
            by_code.setdefault(c, []).append((ann, rep, ft, cmin, cmax))

    t_idx = np.arange(T, dtype=np.int64)
    for c, rows in by_code.items():
        j = code_to_j[c]
        rows.sort(key=lambda x: (x[0], x[1]))
        ev_t: list[int] = []
        ev_v: list[float] = []
        for ann, _rep, ft, cmin, cmax in rows:
            prior = _POSITIVE_FORECAST_PRIORS.get(ft)
            ti = int(np.searchsorted(dates_arr, ann, side="left"))
            if ti >= T:
                continue
            if prior is None:
                # Non-positive / downward revision immediately clears any active prior positive drift
                score = 0.0
            else:
                vals = [v for v in (cmin, cmax) if v is not None]
                mid = (sum(vals) / len(vals)) if vals else None
                mag = mid if (mid is not None and mid > 0.0) else prior
                if ft == "扭亏":
                    mag = max(mag, 0.30)
                score = math.log1p(min(max(mag, 0.0), 5.0))
            if ev_t and ev_t[-1] == ti:
                ev_v[-1] = score
            else:
                ev_t.append(ti)
                ev_v.append(score)
        if not ev_t:
            continue
        ev_t_arr = np.asarray(ev_t, dtype=np.int64)
        ev_v_arr = np.asarray(ev_v, dtype=float)
        pos = np.searchsorted(ev_t_arr, t_idx, side="right") - 1
        ok = pos >= 0
        if np.any(ok):
            age = t_idx[ok] - ev_t_arr[pos[ok]]
            w = np.maximum(0.0, 1.0 - age / float(decay))
            arr[ok, j] = ev_v_arr[pos[ok]] * w

    return pd.DataFrame(arr, index=dates, columns=codes, dtype=float)


def build_pit_fundamental_panels(
    pit_rows: list[dict[str, object]],
    *,
    dates: list[str],
    codes: list[str],
    raw_close: pd.DataFrame,
    corporate_actions_by_code: dict[str, list[Any]] | None = None,
    earnings_forecasts: list[Any] | None = None,
    needed_fields: set[str] | None = None,
) -> dict[str, pd.DataFrame]:
    """Build strictly causal (T x N) daily PIT fundamental panels aligned to `announce_date <= trade_date`.

    Returns dict with keys:
      - `roe_ttm`
      - `delta_roe_yoy`
      - `delta_gross_margin_yoy`
      - `np_yoy_growth_ttm`
      - `cfo_to_ni_ttm`
      - `ep_ttm`
      - `div_yield_ttm`
      - `log_mkt_cap`
      - `earnings_surprise_pos` (when `earnings_forecasts` is provided)
    """
    T = len(dates)
    N = len(codes)
    if T == 0 or N == 0:
        empty = pd.DataFrame(index=dates, columns=codes, dtype=float)
        out_empty = {k: empty.copy() for k in ("roe_ttm", "delta_roe_yoy", "delta_gross_margin_yoy", "np_yoy_growth_ttm", "cfo_to_ni_ttm", "ep_ttm", "div_yield_ttm", "log_mkt_cap")}
        if earnings_forecasts is not None:
            out_empty["earnings_surprise_pos"] = empty.copy()
        return out_empty

    code_to_col = {c: j for j, c in enumerate(codes)}
    dates_int = np.array([_date_str_to_int(d) for d in dates], dtype=np.int32)
    if len(raw_close.index) == T and len(raw_close.columns) == N and list(raw_close.columns) == codes:
        rc_arr = raw_close.to_numpy(dtype=float, copy=False)
    else:
        rc_arr = raw_close.reindex(index=dates, columns=codes).to_numpy(dtype=float)

    # Fast path when only log_mkt_cap is needed (e.g. price-volume strategies using PIT size neutralization)
    if needed_fields is not None and needed_fields == {"log_mkt_cap"} and earnings_forecasts is None:
        log_mc_arr = np.full((T, N), np.nan, dtype=float)
        by_code_mc: dict[str, list[dict[str, object]]] = {}
        for row in pit_rows:
            c = str(row.get("code") or "")
            if c in code_to_col:
                by_code_mc.setdefault(c, []).append(row)
        for code, rows in by_code_mc.items():
            j = code_to_col[code]
            rows_sorted = sorted(
                rows,
                key=lambda r: (str(r.get("announce_date") or ""), str(r.get("report_date") or "")),
            )
            latest_key: tuple[int, int] | None = None
            latest_shares: float | None = None
            ev_dates_i: list[int] = []
            ev_shares: list[float] = []
            ev_rep_i: list[int] = []
            for r in rows_sorted:
                rep_dt = str(r.get("report_date") or "")[:10]
                ann_dt = str(r.get("announce_date") or "")[:10]
                qk = _quarter_key(rep_dt)
                if qk is None or len(ann_dt) != 10:
                    continue
                sh_val = _safe_float(r.get("total_shares"))
                if latest_key is None or qk >= latest_key:
                    latest_key = qk
                    latest_shares = sh_val
                sh_out = latest_shares if (latest_shares is not None and latest_shares > 0.0) else np.nan
                ann_i = _date_str_to_int(ann_dt)
                rep_i = _date_str_to_int(rep_dt)
                if ev_dates_i and ev_dates_i[-1] == ann_i:
                    ev_shares[-1] = sh_out
                    ev_rep_i[-1] = rep_i
                else:
                    ev_dates_i.append(ann_i)
                    ev_shares.append(sh_out)
                    ev_rep_i.append(rep_i)
            if not ev_dates_i:
                continue
            ev_dates_arr = np.asarray(ev_dates_i, dtype=np.int32)
            idx = np.searchsorted(ev_dates_arr, dates_int, side="right") - 1
            valid_t = idx >= 0
            if not np.any(valid_t):
                continue
            ev_idx = idx[valid_t]
            shares_vec = np.asarray(ev_shares, dtype=float)[ev_idx]
            rc_vec = rc_arr[valid_t, j]
            if corporate_actions_by_code and code in corporate_actions_by_code:
                cas = corporate_actions_by_code[code]
                bonus_evs = []
                for ca in cas:
                    ratio = float(getattr(ca, "bonus_shares_ratio", 0.0) or 0.0)
                    if ratio > 0.0:
                        ex_s = str(getattr(ca, "ex_date", "") or "")[:10]
                        if len(ex_s) == 10:
                            bonus_evs.append((_date_str_to_int(ex_s), ratio))
                if bonus_evs:
                    rep_vec = np.asarray(ev_rep_i, dtype=np.int32)[ev_idx]
                    t_dates_v = dates_int[valid_t]
                    mult = np.ones(len(ev_idx), dtype=float)
                    for ex_i, ratio in bonus_evs:
                        hit = (ex_i > rep_vec) & (ex_i <= t_dates_v)
                        if np.any(hit):
                            mult[hit] *= (1.0 + ratio)
                    shares_vec = shares_vec * mult
            mc_vec = shares_vec * rc_vec
            ok_mc = np.isfinite(mc_vec) & (mc_vec > 1e6) & np.isfinite(rc_vec) & (rc_vec > 0.0)
            if np.any(ok_mc):
                t_positions = np.flatnonzero(valid_t)[ok_mc]
                log_mc_arr[t_positions, j] = np.log(mc_vec[ok_mc])
        return {"log_mkt_cap": pd.DataFrame(log_mc_arr, index=dates, columns=codes)}

    div_arr = np.full((T, N), np.nan, dtype=float)

    # Group PIT financial rows by code
    by_code: dict[str, list[dict[str, object]]] = {}
    for row in pit_rows:
        c = str(row.get("code") or "")
        if c in code_to_col:
            by_code.setdefault(c, []).append(row)

    _nan = float("nan")
    by_code_items = list(by_code.items())

    def _process_code_slice(
        code_slice: list[tuple[str, list[dict[str, object]]]],
        roe_out: np.ndarray,
        droe_out: np.ndarray,
        dgm_out: np.ndarray,
        npg_out: np.ndarray,
        cfo_ni_out: np.ndarray,
        ep_out: np.ndarray,
        log_mc_out: np.ndarray,
    ) -> None:
      for code, rows in code_slice:
        j = code_to_col[code]
        rows_sorted = sorted(
            rows,
            key=lambda r: (str(r.get("announce_date") or ""), str(r.get("report_date") or "")),
        )
        known: dict[tuple[int, int], dict[str, float | None]] = {}
        known_roe_ttm: dict[tuple[int, int], float] = {}
        known_np_ttm: dict[tuple[int, int], float] = {}
        latest_key: tuple[int, int] | None = None

        ev_dates_i: list[int] = []
        ev_roe: list[float] = []
        ev_droe: list[float] = []
        ev_dgm: list[float] = []
        ev_npg: list[float] = []
        ev_cfo_ni: list[float] = []
        ev_np_ttm: list[float] = []
        ev_shares: list[float] = []
        ev_rep_i: list[int] = []

        for r in rows_sorted:
            rep_dt = str(r.get("report_date") or "")[:10]
            ann_dt = str(r.get("announce_date") or "")[:10]
            qk = _quarter_key(rep_dt)
            if qk is None or len(ann_dt) != 10:
                continue
            known[qk] = {
                "eps": _safe_float(r.get("eps")),
                "bps": _safe_float(r.get("bps")),
                "roe": _safe_float(r.get("roe")),
                "ocfps": _safe_float(r.get("ocfps")),
                "net_profit": _safe_float(r.get("net_profit")),
                "cfo": _safe_float(r.get("cfo")),
                "gross_margin": _safe_float(r.get("gross_margin")),
                "total_equity": _safe_float(r.get("total_equity")),
                "total_shares": _safe_float(r.get("total_shares")),
            }
            if latest_key is None or qk >= latest_key:
                latest_key = qk

            np_ttm = _compute_ttm_value(known, latest_key, "net_profit")
            cfo_ttm = _compute_ttm_value(known, latest_key, "cfo")
            eps_ttm = _compute_ttm_value(known, latest_key, "eps")
            ocfps_ttm = _compute_ttm_value(known, latest_key, "ocfps")
            cur_meta = known[latest_key]
            eq_mrq = cur_meta["total_equity"]
            bps_mrq = cur_meta["bps"]
            shares_mrq = cur_meta["total_shares"]

            # 1. ROE TTM
            roe_val = _nan
            if np_ttm is not None and eq_mrq is not None and eq_mrq > 0.0:
                roe_val = _clip_scalar(np_ttm / eq_mrq, -1.0, 1.5)
            elif eps_ttm is not None and bps_mrq is not None and bps_mrq > 0.05:
                roe_val = _clip_scalar(eps_ttm / bps_mrq, -1.0, 1.5)
            roe_finite = math.isfinite(roe_val)
            if roe_finite:
                known_roe_ttm[latest_key] = roe_val

            # 2. Delta ROE YoY (same quarter prior year)
            droe_val = _nan
            prev_yr_key = (latest_key[0] - 1, latest_key[1])
            if roe_finite and prev_yr_key in known_roe_ttm:
                droe_val = _clip_scalar(roe_val - known_roe_ttm[prev_yr_key], -1.0, 1.0)

            # 2b. Delta Gross Margin YoY (pricing power / prosperity improvement)
            dgm_val = _nan
            cur_gm = cur_meta["gross_margin"]
            prev_rec = known.get(prev_yr_key)
            prev_gm = prev_rec["gross_margin"] if prev_rec is not None else None
            if cur_gm is not None and prev_gm is not None:
                dgm_val = _clip_scalar(cur_gm - prev_gm, -0.5, 0.5)

            # 2c. Net Profit TTM YoY Growth (stabilized by equity floor to avoid tiny-base explosion)
            npg_val = _nan
            if np_ttm is not None and math.isfinite(np_ttm):
                known_np_ttm[latest_key] = np_ttm
                prev_np = known_np_ttm.get(prev_yr_key)
                if prev_np is not None and math.isfinite(prev_np):
                    denom = abs(prev_np)
                    if eq_mrq is not None and eq_mrq > 0.0:
                        floor_d = 0.05 * eq_mrq
                        if floor_d > denom:
                            denom = floor_d
                    if denom > 1e-6:
                        npg_val = _clip_scalar((np_ttm - prev_np) / denom, -2.0, 3.0)

            # 3. CFO / Net Income TTM (earnings cash-conversion quality)
            cfo_ni_val = _nan
            if cfo_ttm is not None and np_ttm is not None:
                if np_ttm > 0.0:
                    cfo_ni_val = _clip_scalar(cfo_ttm / np_ttm, -3.0, 3.0)
                elif eq_mrq is not None and eq_mrq > 0.0:
                    cfo_ni_val = _clip_scalar(cfo_ttm / eq_mrq, -1.0, 0.0) - 1.0
            elif ocfps_ttm is not None and eps_ttm is not None:
                if eps_ttm > 0.02:
                    cfo_ni_val = _clip_scalar(ocfps_ttm / eps_ttm, -3.0, 3.0)
                elif bps_mrq is not None and bps_mrq > 0.05:
                    cfo_ni_val = _clip_scalar(ocfps_ttm / bps_mrq, -1.0, 0.0) - 1.0

            ann_i = _date_str_to_int(ann_dt)
            rep_i = _date_str_to_int(rep_dt)
            np_out = np_ttm if np_ttm is not None else _nan
            sh_out = shares_mrq if (shares_mrq is not None and shares_mrq > 0.0) else _nan
            # Collapse same-day multiple announcements by keeping latest
            if ev_dates_i and ev_dates_i[-1] == ann_i:
                ev_roe[-1] = roe_val
                ev_droe[-1] = droe_val
                ev_dgm[-1] = dgm_val
                ev_npg[-1] = npg_val
                ev_cfo_ni[-1] = cfo_ni_val
                ev_np_ttm[-1] = np_out
                ev_shares[-1] = sh_out
                ev_rep_i[-1] = rep_i
            else:
                ev_dates_i.append(ann_i)
                ev_roe.append(roe_val)
                ev_droe.append(droe_val)
                ev_dgm.append(dgm_val)
                ev_npg.append(npg_val)
                ev_cfo_ni.append(cfo_ni_val)
                ev_np_ttm.append(np_out)
                ev_shares.append(sh_out)
                ev_rep_i.append(rep_i)

        if not ev_dates_i:
            continue

        ev_dates_arr = np.asarray(ev_dates_i, dtype=np.int32)
        idx = np.searchsorted(ev_dates_arr, dates_int, side="right") - 1
        valid_t = idx >= 0
        if not np.any(valid_t):
            continue

        ev_idx = idx[valid_t]
        roe_out[valid_t, j] = np.asarray(ev_roe, dtype=float)[ev_idx]
        droe_out[valid_t, j] = np.asarray(ev_droe, dtype=float)[ev_idx]
        dgm_out[valid_t, j] = np.asarray(ev_dgm, dtype=float)[ev_idx]
        npg_out[valid_t, j] = np.asarray(ev_npg, dtype=float)[ev_idx]
        cfo_ni_out[valid_t, j] = np.asarray(ev_cfo_ni, dtype=float)[ev_idx]

        np_ttm_vec = np.asarray(ev_np_ttm, dtype=float)[ev_idx]
        shares_vec = np.asarray(ev_shares, dtype=float)[ev_idx]
        rc_vec = rc_arr[valid_t, j]

        # Adjust shares for any stock splits/bonuses occurring after report_date and <= trade_date
        if corporate_actions_by_code and code in corporate_actions_by_code:
            cas = corporate_actions_by_code[code]
            bonus_evs = []
            for ca in cas:
                ratio = float(getattr(ca, "bonus_shares_ratio", 0.0) or 0.0)
                if ratio > 0.0:
                    ex_s = str(getattr(ca, "ex_date", "") or "")[:10]
                    if len(ex_s) == 10:
                        bonus_evs.append((_date_str_to_int(ex_s), ratio))
            if bonus_evs:
                rep_vec = np.asarray(ev_rep_i, dtype=np.int32)[ev_idx]
                t_dates_v = dates_int[valid_t]
                mult = np.ones(len(ev_idx), dtype=float)
                for ex_i, ratio in bonus_evs:
                    hit = (ex_i > rep_vec) & (ex_i <= t_dates_v)
                    if np.any(hit):
                        mult[hit] *= (1.0 + ratio)
                shares_vec = shares_vec * mult

        mc_vec = shares_vec * rc_vec
        ok_mc = np.isfinite(mc_vec) & (mc_vec > 1e6) & np.isfinite(rc_vec) & (rc_vec > 0.0)
        if np.any(ok_mc):
            t_positions = np.flatnonzero(valid_t)[ok_mc]
            log_mc_out[t_positions, j] = np.log(mc_vec[ok_mc])
            ep_raw = np_ttm_vec[ok_mc] / mc_vec[ok_mc]
            ok_ep = np.isfinite(ep_raw)
            if np.any(ok_ep):
                ep_out[t_positions[ok_ep], j] = np.clip(ep_raw[ok_ep], -0.5, 0.5)

    use_fork = (
        os.name == "posix"
        and hasattr(os, "fork")
        and hasattr(mmap, "MAP_ANON")
        and len(by_code_items) >= 64
        and T >= 100
        and threading.active_count() == 1
        and "lightgbm" not in sys.modules
        and os.environ.get("ASTOCK_DISABLE_FORK_NORM") != "1"
    )
    fork_ok = False
    if use_fork:
        n_workers = min(8, max(2, (os.cpu_count() or 4) - 2))
        buf: mmap.mmap | None = None
        pids: list[int] = []
        try:
            buf = mmap.mmap(-1, 7 * T * N * 8, flags=mmap.MAP_SHARED | mmap.MAP_ANON)
            shm = np.ndarray((7, T, N), dtype=np.float64, buffer=buf)
            shm.fill(np.nan)
            bounds = np.linspace(0, len(by_code_items), n_workers + 1, dtype=int)
            slices = [
                by_code_items[int(bounds[w]) : int(bounds[w + 1])]
                for w in range(n_workers)
                if int(bounds[w]) < int(bounds[w + 1])
            ]
            for sl in slices[:-1]:
                pid = os.fork()
                if pid == 0:
                    try:
                        _process_code_slice(sl, shm[0], shm[1], shm[2], shm[3], shm[4], shm[5], shm[6])
                        os._exit(0)
                    except BaseException:
                        os._exit(1)
                pids.append(pid)
            _process_code_slice(slices[-1], shm[0], shm[1], shm[2], shm[3], shm[4], shm[5], shm[6])
            all_ok = True
            for pid in pids:
                _, st = os.waitpid(pid, 0)
                if st != 0:
                    all_ok = False
            pids.clear()
            if all_ok:
                roe_arr = shm[0]
                droe_arr = shm[1]
                dgm_arr = shm[2]
                npg_arr = shm[3]
                cfo_ni_arr = shm[4]
                ep_arr = shm[5]
                log_mc_arr = shm[6]
                buf = None  # Owned by shm views until GC
                fork_ok = True
        except Exception:
            fork_ok = False
        finally:
            for pid in pids:
                try:
                    os.waitpid(pid, 0)
                except ChildProcessError:
                    pass
            if buf is not None:
                buf.close()

    if not fork_ok:
        roe_arr = np.full((T, N), np.nan, dtype=float)
        droe_arr = np.full((T, N), np.nan, dtype=float)
        dgm_arr = np.full((T, N), np.nan, dtype=float)
        npg_arr = np.full((T, N), np.nan, dtype=float)
        cfo_ni_arr = np.full((T, N), np.nan, dtype=float)
        ep_arr = np.full((T, N), np.nan, dtype=float)
        log_mc_arr = np.full((T, N), np.nan, dtype=float)
        _process_code_slice(by_code_items, roe_arr, droe_arr, dgm_arr, npg_arr, cfo_ni_arr, ep_arr, log_mc_arr)

    # 4. Trailing 365-day Cash Dividend Yield from local corporate_actions
    if corporate_actions_by_code:
        # Convert dates to ordinal ints for fast 365d trailing window
        ord_dates = np.array([date.fromisoformat(d).toordinal() for d in dates], dtype=np.int64)
        for code, cas in corporate_actions_by_code.items():
            j = code_to_col.get(code)
            if j is None or not cas:
                continue
            cash_evs = []
            for ca in cas:
                div = float(getattr(ca, "cash_dividend_per_share", 0.0) or 0.0)
                ex_dt = str(getattr(ca, "ex_date", "") or "")[:10]
                if div > 0.0 and len(ex_dt) == 10:
                    try:
                        cash_evs.append((date.fromisoformat(ex_dt).toordinal(), div))
                    except ValueError:
                        continue
            if not cash_evs:
                continue
            cash_evs.sort(key=lambda x: x[0])
            ev_ords = np.array([x[0] for x in cash_evs], dtype=np.int64)
            ev_divs = np.array([x[1] for x in cash_evs], dtype=float)
            csum = np.concatenate([[0.0], np.cumsum(ev_divs)])
            hi = np.searchsorted(ev_ords, ord_dates, side="right")
            lo = np.searchsorted(ev_ords, ord_dates - 365, side="right")
            trailing_div = csum[hi] - csum[lo]
            rc_col = rc_arr[:, j]
            ok = np.isfinite(rc_col) & (rc_col > 0.0) & (hi > 0)
            if np.any(ok):
                div_arr[ok, j] = np.clip(trailing_div[ok] / rc_col[ok], 0.0, 0.20)

    out_panels = {
        "roe_ttm": pd.DataFrame(roe_arr, index=dates, columns=codes),
        "delta_roe_yoy": pd.DataFrame(droe_arr, index=dates, columns=codes),
        "delta_gross_margin_yoy": pd.DataFrame(dgm_arr, index=dates, columns=codes),
        "np_yoy_growth_ttm": pd.DataFrame(npg_arr, index=dates, columns=codes),
        "cfo_to_ni_ttm": pd.DataFrame(cfo_ni_arr, index=dates, columns=codes),
        "ep_ttm": pd.DataFrame(ep_arr, index=dates, columns=codes),
        "div_yield_ttm": pd.DataFrame(div_arr, index=dates, columns=codes),
        "log_mkt_cap": pd.DataFrame(log_mc_arr, index=dates, columns=codes),
    }
    if earnings_forecasts is not None:
        out_panels["earnings_surprise_pos"] = build_pit_earnings_surprise_panel(
            earnings_forecasts,
            dates=dates,
            codes=codes,
            decay_days=40,
        )
    return out_panels


def build_pit_financial_risk_mask(
    pit_rows: list[dict[str, object]],
    *,
    dates: pd.Index,
    codes: list[str],
    list_dates_by_code: dict[str, str] | None = None,
) -> pd.DataFrame:
    """Strictly causal PIT financial risk mask (True = distressed/excluded on trade_date).

    Triggered on trade_date `t` if either:
      1) Latest announced report (announce_date <= t) has total_equity <= 0 AND
         the latest two consecutive announced quarters have negative profit
         (np_ttm < 0 or net_profit < 0); OR
      2) The stock has been listed for at least 365 days (`list_date + 365d <= t`)
         yet has zero announced `pit_financials` records on or before `t`.
    """
    from datetime import date, timedelta

    n_days = len(dates)
    n_codes = len(codes)
    if n_days == 0 or n_codes == 0:
        return pd.DataFrame(False, index=dates, columns=codes, dtype=bool)

    date_strs = [str(d)[:10] for d in dates]
    by_code: dict[str, list[dict[str, object]]] = {}
    for row in pit_rows or []:
        c = str(row.get("code", "")).strip()
        if not c:
            continue
        ann = str(row.get("announce_date") or "").strip()[:10]
        if len(ann) != 10:
            continue
        by_code.setdefault(c, []).append(row)

    out_arr = np.zeros((n_days, n_codes), dtype=bool)
    list_map = list_dates_by_code or {}

    for j, code in enumerate(codes):
        recs = by_code.get(code)
        recs_sorted = (
            sorted(
                recs,
                key=lambda r: (
                    str(r.get("announce_date") or "")[:10],
                    str(r.get("report_date") or "")[:10],
                ),
            )
            if recs
            else []
        )
        list_cutoff: str | None = None
        raw_ld = str(list_map.get(code) or "").strip()[:10]
        if len(raw_ld) == 10:
            try:
                ld_dt = date.fromisoformat(raw_ld)
                list_cutoff = (ld_dt + timedelta(days=365)).isoformat()
            except ValueError:
                list_cutoff = None

        ptr = 0
        m_recs = len(recs_sorted)
        # Keep chronologically ordered announced reports by report_date
        seen_by_rep: dict[str, dict[str, object]] = {}
        seen_rep_order: list[str] = []

        for i, td in enumerate(date_strs):
            while ptr < m_recs and str(recs_sorted[ptr].get("announce_date") or "")[:10] <= td:
                rec = recs_sorted[ptr]
                rep = str(rec.get("report_date") or "")[:10]
                if rep not in seen_by_rep:
                    seen_rep_order.append(rep)
                seen_by_rep[rep] = rec
                ptr += 1

            if not seen_by_rep:
                if list_cutoff is not None and td >= list_cutoff:
                    out_arr[i, j] = True
                continue

            if len(seen_rep_order) > 1:
                seen_rep_order.sort()
            latest_rec = seen_by_rep[seen_rep_order[-1]]
            eq_val = _safe_float(latest_rec.get("total_equity"))
            if eq_val is not None and eq_val <= 0.0:
                neg_count = 0
                for rep_k in seen_rep_order[-2:]:
                    rk = seen_by_rep[rep_k]
                    p_val = _safe_float(rk.get("np_ttm"))
                    if p_val is None:
                        p_val = _safe_float(rk.get("net_profit"))
                    if p_val is not None and p_val < 0.0:
                        neg_count += 1
                if neg_count >= 2:
                    out_arr[i, j] = True

    return pd.DataFrame(out_arr, index=dates, columns=codes, dtype=bool)
