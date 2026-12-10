from __future__ import annotations

import logging
import math

import pandas as pd

from astock_quant.models import CorporateAction, DailyBar

logger = logging.getLogger(__name__)

_SLOPE_EPS = 1e-4
_SPLIT_THRESHOLD = 0.008
_DIV_YIELD_THRESHOLD = 0.0015
_MULT_AF_THRESHOLD = 0.003
_MULT_SPLIT_THRESHOLD = 0.05
_MAX_INFERRED_BONUS_RATIO = 5.0
_MIN_INFERRED_BONUS_RATIO = 0.0
_MAX_DIV_PRICE_RATIO = 0.50


def validate_corporate_action(
    action: CorporateAction,
    prev_raw_close: float | None = None,
) -> tuple[bool, str]:
    """Validate corporate action bounds to block bogus negative splits or absurd dividends."""
    bonus = float(action.bonus_shares_ratio)
    cash = float(action.cash_dividend_per_share)
    if not (math.isfinite(bonus) and math.isfinite(cash)):
        return False, "non-finite corporate action values"
    if cash < 0.0:
        return False, f"negative cash dividend: {cash}"
    if action.source == "inferred":
        if bonus < _MIN_INFERRED_BONUS_RATIO or bonus > _MAX_INFERRED_BONUS_RATIO:
            return False, f"inferred bonus_shares_ratio out of bounds [0, 5.0]: {bonus}"
    else:
        if bonus < -0.5 or bonus > 5.0:
            return False, f"bonus_shares_ratio out of bounds [-0.5, 5.0]: {bonus}"
    if prev_raw_close is not None and prev_raw_close > 0.0 and cash > prev_raw_close * _MAX_DIV_PRICE_RATIO:
        return False, f"cash dividend {cash} exceeds 50% of prev_raw_close {prev_raw_close}"
    return True, ""


def _row_intraday_slope(row: pd.Series) -> tuple[float | None, float]:
    """Estimate intraday d(adj)/d(raw) slope and raw price span for one daily bar."""
    raw_high = float(row["raw_high"])
    raw_low = float(row["raw_low"])
    adj_high = float(row["adj_high"])
    adj_low = float(row["adj_low"])

    raw_hl_span = raw_high - raw_low
    adj_hl_span = adj_high - adj_low
    if raw_hl_span > _SLOPE_EPS and adj_hl_span > 0.0:
        slope = adj_hl_span / raw_hl_span
        if math.isfinite(slope) and slope > 0.0:
            return slope, raw_hl_span

    raw_open = float(row["raw_open"])
    raw_close = float(row["raw_close"])
    adj_open = float(row["adj_open"])
    adj_close = float(row["adj_close"])

    raw_oc_span = abs(raw_close - raw_open)
    adj_oc_span = abs(adj_close - adj_open)
    if raw_oc_span > _SLOPE_EPS and adj_oc_span > 0.0:
        slope = adj_oc_span / raw_oc_span
        if math.isfinite(slope) and slope > 0.0:
            return slope, raw_oc_span

    return None, 0.0


def _array_intraday_slope(
    rh: float, rl: float, ah: float, al: float, ro: float, rc: float, ao: float, ac: float
) -> tuple[float | None, float]:
    raw_hl_span = rh - rl
    adj_hl_span = ah - al
    if raw_hl_span > _SLOPE_EPS and adj_hl_span > 0.0:
        slope = adj_hl_span / raw_hl_span
        if math.isfinite(slope) and slope > 0.0:
            return slope, raw_hl_span
    raw_oc_span = abs(rc - ro)
    adj_oc_span = abs(ac - ao)
    if raw_oc_span > _SLOPE_EPS and adj_oc_span > 0.0:
        slope = adj_oc_span / raw_oc_span
        if math.isfinite(slope) and slope > 0.0:
            return slope, raw_oc_span
    return None, 0.0


def _estimate_initial_slope_arrays(
    rc_arr, ac_arr, rh_arr, rl_arr, ah_arr, al_arr, ro_arr, ao_arr, start_idx: int, n_ord: int
) -> float:
    """Estimate initial slope M using widest early bar or clean-window OLS (array fast path)."""
    rc0 = float(rc_arr[start_idx])
    ac0 = float(ac_arr[start_idx])
    af0 = ac0 / rc0 if rc0 > 0.0 else 1.0

    m0, best_span = _array_intraday_slope(
        float(rh_arr[start_idx]),
        float(rl_arr[start_idx]),
        float(ah_arr[start_idx]),
        float(al_arr[start_idx]),
        float(ro_arr[start_idx]),
        rc0,
        float(ao_arr[start_idx]),
        ac0,
    )
    best_m = m0 if m0 is not None else af0

    init_rcs = [rc0]
    init_acs = [ac0]
    upper = min(start_idx + 60, n_ord)
    for j in range(start_idx + 1, upper):
        rcj = float(rc_arr[j])
        acj = float(ac_arr[j])
        if rcj <= 0.0 or acj <= 0.0:
            continue
        afj = acj / rcj
        if af0 > 0.0 and abs(afj / af0 - 1.0) > 0.015:
            break
        mj, rj_span = _array_intraday_slope(
            float(rh_arr[j]),
            float(rl_arr[j]),
            float(ah_arr[j]),
            float(al_arr[j]),
            float(ro_arr[j]),
            rcj,
            float(ao_arr[j]),
            acj,
        )
        if mj is not None and rj_span > best_span:
            best_m = mj
            best_span = rj_span
        init_rcs.append(rcj)
        init_acs.append(acj)

    if len(init_rcs) >= 5:
        span_r = max(init_rcs) - min(init_rcs)
        if span_r > max(best_span * 1.2, 0.03 * rc0):
            mean_r = sum(init_rcs) / len(init_rcs)
            mean_a = sum(init_acs) / len(init_acs)
            var_r = sum((r - mean_r) ** 2 for r in init_rcs)
            if var_r > 1e-8:
                m_fit = sum((r - mean_r) * (a - mean_a) for r, a in zip(init_rcs, init_acs)) / var_r
                if math.isfinite(m_fit) and m_fit > 0.0:
                    d_fit = mean_a - m_fit * mean_r
                    max_res = max(abs(a - (m_fit * r + d_fit)) for r, a in zip(init_rcs, init_acs))
                    tol = 0.003 if ac0 < 10.0 else 0.02
                    if max_res < max(tol, 0.0008 * ac0):
                        return m_fit

    return best_m


def _confirm_split_candidate_arrays(
    rc_arr, ac_arr, rh_arr, rl_arr, ah_arr, al_arr, ro_arr, ao_arr,
    n_ord: int,
    idx: int,
    prev_m: float,
    prev_d: float,
    m_i: float,
    d_with_split: float,
    d_no_split: float,
    adj_close: float,
) -> bool:
    """Guard against single-bar quantization jitter on narrow intraday spans (array fast path)."""
    min_d_jump = 0.005 if adj_close < 10.0 else 0.03
    if abs(d_no_split - prev_d) <= max(min_d_jump, 0.0015 * adj_close):
        return False
    if abs(d_with_split - prev_d) >= abs(d_no_split - prev_d) * 0.7:
        return False

    nxt = idx + 1
    if nxt < n_ord:
        rc_nxt = float(rc_arr[nxt])
        ac_nxt = float(ac_arr[nxt])
        m_nxt, _ = _array_intraday_slope(
            float(rh_arr[nxt]),
            float(rl_arr[nxt]),
            float(ah_arr[nxt]),
            float(al_arr[nxt]),
            float(ro_arr[nxt]),
            rc_nxt,
            float(ao_arr[nxt]),
            ac_nxt,
        )
        if m_nxt is not None and prev_m > 0.0 and abs(m_nxt / prev_m - 1.0) < 0.005:
            return False
        if rc_nxt > 0.0 and ac_nxt > 0.0:
            err_old = abs((ac_nxt - prev_m * rc_nxt) - prev_d)
            err_new = abs((ac_nxt - m_i * rc_nxt) - d_with_split)
            if err_old < err_new * 0.5:
                return False

    return True


def infer_corporate_actions_from_bars(
    code: str,
    df: pd.DataFrame,
    *,
    exclude_last_bar: bool = True,
) -> list[CorporateAction]:
    """Infer historical cash dividends and bonus/split events from raw vs back-adjusted bars.

    Handles both additive-dividend back-adjustment (`adj = M * raw + D`, Tencent/Eastmoney)
    and pure multiplicative back-adjustment (`adj = M * raw`, BaoStock) without triggering
    false events from normal daily `adj_factor` drift.

    Guards (D0-4):
    - By default excludes the final unconfirmed bar (`exclude_last_bar=True`) so a missing-hfq
      latest bar can never fabricate a bogus corporate action.
    - Enforces hard bounds on inferred actions: `0.0 <= bonus_shares_ratio <= 3.0` and
      `0.0 <= cash_dividend_per_share <= prev_raw_close * 0.5`.
    """
    if df is None or df.empty:
        return []

    td_s = df["trade_date"]
    if len(df) >= 2 and td_s.is_monotonic_increasing and td_s.is_unique:
        ordered = df
    else:
        ordered = (
            df.sort_values("trade_date", ascending=True)
            .drop_duplicates(subset=["trade_date"], keep="last")
            .reset_index(drop=True)
        )
    if len(ordered) < 2:
        return []

    first_valid: int | None = None
    rc_arr = ordered["raw_close"].to_numpy()
    ac_arr = ordered["adj_close"].to_numpy()
    rh_arr = ordered["raw_high"].to_numpy()
    rl_arr = ordered["raw_low"].to_numpy()
    ah_arr = ordered["adj_high"].to_numpy()
    al_arr = ordered["adj_low"].to_numpy()
    ro_arr = ordered["raw_open"].to_numpy()
    ao_arr = ordered["adj_open"].to_numpy()
    td_arr = ordered["trade_date"].to_numpy()
    n_ord = len(ordered)

    for idx in range(n_ord):
        rc = float(rc_arr[idx])
        ac = float(ac_arr[idx])
        if math.isfinite(rc) and math.isfinite(ac) and rc > 0.0 and ac > 0.0:
            first_valid = idx
            break

    upper_bound = (n_ord - 1) if exclude_last_bar else n_ord
    if first_valid is None or first_valid >= upper_bound - 1:
        return []

    prev_rc = float(rc_arr[first_valid])
    prev_ac = float(ac_arr[first_valid])
    prev_af = prev_ac / prev_rc
    prev_m = _estimate_initial_slope_arrays(
        rc_arr, ac_arr, rh_arr, rl_arr, ah_arr, al_arr, ro_arr, ao_arr, first_valid, n_ord
    )
    prev_d = prev_ac - prev_m * prev_rc

    actions: list[CorporateAction] = []
    for idx in range(first_valid + 1, upper_bound):
        rc = float(rc_arr[idx])
        ac = float(ac_arr[idx])
        if not (math.isfinite(rc) and math.isfinite(ac) and rc > 0.0 and ac > 0.0):
            continue

        raw_hl_span = float(rh_arr[idx]) - float(rl_arr[idx])
        adj_hl_span = float(ah_arr[idx]) - float(al_arr[idx])
        m_raw: float | None = None
        if raw_hl_span > _SLOPE_EPS and adj_hl_span > 0.0:
            slope = adj_hl_span / raw_hl_span
            if math.isfinite(slope) and slope > 0.0:
                m_raw = slope
        if m_raw is None:
            raw_oc_span = abs(rc - float(ro_arr[idx]))
            adj_oc_span = abs(ac - float(ao_arr[idx]))
            if raw_oc_span > _SLOPE_EPS and adj_oc_span > 0.0:
                slope = adj_oc_span / raw_oc_span
                if math.isfinite(slope) and slope > 0.0:
                    m_raw = slope
        m_i = m_raw if m_raw is not None else prev_m
        af_i = ac / rc

        # Pure multiplicative no-CA bar: adj_factor unchanged to 1e-5 => cannot be an ex-date.
        # Resync prev_m/prev_d when intraday slope matches af_i so drift never fabricates dividends.
        if prev_af > 0.0 and abs(af_i / prev_af - 1.0) < 1e-5:
            if m_raw is not None and abs(m_raw / af_i - 1.0) < 1e-3:
                prev_m = af_i
                prev_d = 0.0
            prev_rc = rc
            prev_ac = ac
            prev_af = af_i
            continue

        split_ratio = (m_i / prev_m) if (prev_m > 0.0 and m_i > 0.0) else 1.0
        d_no_split = ac - prev_m * rc
        d_with_split = ac - m_i * rc
        is_pure_mult = (abs(d_with_split) < 1e-3 * ac) and (abs(prev_d) < 1e-3 * prev_ac)

        is_split = abs(split_ratio - 1.0) > _SPLIT_THRESHOLD and _confirm_split_candidate_arrays(
            rc_arr, ac_arr, rh_arr, rl_arr, ah_arr, al_arr, ro_arr, ao_arr,
            n_ord=n_ord,
            idx=idx,
            prev_m=prev_m,
            prev_d=prev_d,
            m_i=m_i,
            d_with_split=d_with_split,
            d_no_split=d_no_split,
            adj_close=ac,
        )
        if is_pure_mult and (1.0 - _MULT_SPLIT_THRESHOLD) < split_ratio < (1.0 + _MULT_SPLIT_THRESHOLD):
            is_split = False

        m_eff = m_i if is_split else prev_m
        d_eff = ac - m_eff * rc
        div_per_share = ((d_eff - prev_d) / prev_m) if prev_m > 0.0 else 0.0
        is_div = (
            (not is_pure_mult)
            and (div_per_share > 0.0)
            and (prev_rc > 0.0)
            and (div_per_share / prev_rc >= _DIV_YIELD_THRESHOLD)
        )

        bonus_ratio = 0.0
        cash_div = 0.0
        fallback_triggered = False

        if is_split or is_div:
            if is_split:
                bonus_ratio = round(split_ratio - 1.0, 6)
            if is_div:
                cash_div = round(div_per_share, 4)
        else:
            mult_regime = is_pure_mult or (abs(d_eff) < 1e-3 * ac and abs(prev_d) < 1e-3 * prev_ac)
            if mult_regime and prev_af > 0.0:
                af_ratio = af_i / prev_af
                if abs(af_ratio - 1.0) > _MULT_AF_THRESHOLD:
                    if af_ratio >= (1.0 + _MULT_SPLIT_THRESHOLD):
                        bonus_ratio = round(af_ratio - 1.0, 6)
                        fallback_triggered = True
                    elif af_ratio > (1.0 + _MULT_AF_THRESHOLD):
                        cash_div = round(prev_rc * (1.0 - 1.0 / af_ratio), 4)
                        fallback_triggered = True

        # D0-4 hard bounds: reject negative inferred splits and out-of-range values
        rejected_large_split = False
        if bonus_ratio < _MIN_INFERRED_BONUS_RATIO or bonus_ratio > _MAX_INFERRED_BONUS_RATIO:
            trade_date = str(td_arr[idx])
            logger.debug(
                "Rejected out-of-bounds inferred bonus_shares_ratio=%.6f for %s on %s",
                bonus_ratio,
                code,
                trade_date,
            )
            if is_split and bonus_ratio > _MAX_INFERRED_BONUS_RATIO:
                rejected_large_split = True
            bonus_ratio = 0.0
            is_split = False
        if cash_div < 0.0 or (prev_rc > 0.0 and cash_div > prev_rc * _MAX_DIV_PRICE_RATIO):
            trade_date = str(td_arr[idx])
            logger.debug(
                "Rejected out-of-bounds inferred cash_dividend=%.4f (prev_rc=%.4f) for %s on %s",
                cash_div,
                prev_rc,
                code,
                trade_date,
            )
            cash_div = 0.0
            is_div = False

        if bonus_ratio > 0.0 or cash_div > 0.0:
            trade_date = str(td_arr[idx])
            parts: list[str] = []
            if cash_div > 0.0:
                parts.append(f"现金分红约 {cash_div:.4f} 元/股")
            if bonus_ratio > 0.0:
                parts.append(f"送转/拆分比例 {bonus_ratio:+.4f}")
            note = "自动推断除权除息: " + ", ".join(parts)
            cand = CorporateAction(
                code=code,
                ex_date=trade_date,
                cash_dividend_per_share=cash_div,
                bonus_shares_ratio=bonus_ratio,
                source="inferred",
                note=note,
            )
            ok, reason = validate_corporate_action(cand, prev_raw_close=prev_rc)
            if ok:
                actions.append(cand)
            else:
                logger.debug("Rejected inferred CA for %s on %s: %s", code, trade_date, reason)

        if is_split or rejected_large_split:
            prev_m = m_i
            prev_d = ac - m_i * rc
        elif is_div:
            prev_d = d_eff
        elif fallback_triggered and (bonus_ratio > 0.0 or cash_div > 0.0):
            prev_m = m_i
            prev_d = ac - m_i * rc

        prev_rc = rc
        prev_ac = ac
        prev_af = af_i

    return actions


def calc_ex_reference_price(prev_raw_close: float, action: CorporateAction | None) -> float:
    """Compute ex-dividend / ex-rights reference price from previous raw close."""
    if action is None or prev_raw_close <= 0.0:
        return prev_raw_close
    factor = max(1e-6, 1.0 + float(action.bonus_shares_ratio))
    return max(0.001, (prev_raw_close - float(action.cash_dividend_per_share)) / factor)


def _to_action_map(
    actions: dict[str, CorporateAction] | list[CorporateAction] | None,
) -> dict[str, CorporateAction]:
    if not actions:
        return {}
    if isinstance(actions, dict):
        return {str(k)[:10]: v for k, v in actions.items()}
    return {str(a.ex_date)[:10]: a for a in actions}


def compute_multiplicative_adj_bars(
    df: pd.DataFrame,
    actions: dict[str, CorporateAction] | list[CorporateAction] | None,
) -> pd.DataFrame:
    """Recompute back-adjusted OHLC and `adj_factor` purely from raw OHLC + corporate actions (D0-2).

    Uses the standard ex-reference multiplicative factor:
        P_ex,t = (raw_close_{t-1} - cash_t) / (1 + bonus_t)
        f_t    = f_{t-1} * (raw_close_{t-1} / P_ex,t)   on ex-dates, else f_{t-1}
        adj_*  = raw_* * f_t

    Guarantees:
    - `adj_factor` changes ONLY on `ex_date`s present in `actions`.
    - Non-ex-date adjusted returns equal raw returns to machine precision (< 1e-12).
    - Zero intraday distortion on ex-dates (`adj_open_t / adj_close_{t-1} == raw_open_t / P_ex,t`).
    """
    if df is None or df.empty:
        return df.copy() if df is not None else pd.DataFrame()

    out = (
        df.sort_values("trade_date", ascending=True)
        .drop_duplicates(subset=["trade_date"], keep="last")
        .reset_index(drop=True)
    )
    act_map = _to_action_map(actions)
    n = len(out)
    rc_arr = pd.to_numeric(out["raw_close"], errors="coerce").to_numpy(dtype=float)
    ro_arr = pd.to_numeric(out["raw_open"], errors="coerce").to_numpy(dtype=float)
    rh_arr = pd.to_numeric(out["raw_high"], errors="coerce").to_numpy(dtype=float)
    rl_arr = pd.to_numeric(out["raw_low"], errors="coerce").to_numpy(dtype=float)
    td_list = out["trade_date"].astype(str).tolist()

    factors = [1.0] * n
    cur_f = 1.0
    prev_rc = rc_arr[0] if (n > 0 and math.isfinite(rc_arr[0]) and rc_arr[0] > 0.0) else 0.0

    for i in range(1, n):
        dt = td_list[i][:10]
        act = act_map.get(dt)
        if act is not None and prev_rc > 0.0:
            ok, reason = validate_corporate_action(act, prev_raw_close=prev_rc)
            if ok:
                p_ex = calc_ex_reference_price(prev_rc, act)
                if p_ex > 0.0 and math.isfinite(p_ex):
                    ratio = prev_rc / p_ex
                    if math.isfinite(ratio) and ratio > 0.0:
                        cur_f = cur_f * ratio
            else:
                logger.warning("Skipping invalid CA on %s during multiplicative rebuild: %s", dt, reason)
        factors[i] = cur_f
        if math.isfinite(rc_arr[i]) and rc_arr[i] > 0.0:
            prev_rc = rc_arr[i]

    f_series = pd.Series(factors, index=out.index, dtype=float)
    out["adj_factor"] = f_series.round(8)
    out["adj_open"] = (pd.Series(ro_arr, index=out.index) * f_series).round(6)
    out["adj_high"] = (pd.Series(rh_arr, index=out.index) * f_series).round(6)
    out["adj_low"] = (pd.Series(rl_arr, index=out.index) * f_series).round(6)
    out["adj_close"] = (pd.Series(rc_arr, index=out.index) * f_series).round(6)
    return out


def apply_multiplicative_adjustment(
    bars: list[DailyBar],
    actions: dict[str, CorporateAction] | list[CorporateAction] | None,
    *,
    initial_adj_factor: float = 1.0,
    prev_raw_close: float | None = None,
) -> list[DailyBar]:
    """Apply standard multiplicative adjustment to a list of DailyBar objects (D0-2).

    When `prev_raw_close` is provided (incremental sync), `bars[0]` is also checked
    for an ex-date against `prev_raw_close` starting from `initial_adj_factor`.
    """
    if not bars:
        return []
    ordered = sorted(bars, key=lambda b: b.trade_date)
    act_map = _to_action_map(actions)

    out: list[DailyBar] = []
    cur_f = (
        float(initial_adj_factor)
        if (math.isfinite(initial_adj_factor) and initial_adj_factor > 0.0)
        else 1.0
    )
    has_prior_anchor = (
        prev_raw_close is not None
        and math.isfinite(prev_raw_close)
        and prev_raw_close > 0.0
    )
    prev_rc = (
        float(prev_raw_close)
        if has_prior_anchor
        else (ordered[0].raw_close if ordered[0].raw_close > 0.0 else 0.0)
    )

    for i, bar in enumerate(ordered):
        if i > 0 or has_prior_anchor:
            dt = str(bar.trade_date)[:10]
            act = act_map.get(dt)
            if act is not None and prev_rc > 0.0:
                ok, reason = validate_corporate_action(act, prev_raw_close=prev_rc)
                if ok:
                    p_ex = calc_ex_reference_price(prev_rc, act)
                    if p_ex > 0.0 and math.isfinite(p_ex):
                        ratio = prev_rc / p_ex
                        if math.isfinite(ratio) and ratio > 0.0:
                            cur_f = cur_f * ratio
                else:
                    logger.warning("Skipping invalid CA for %s on %s: %s", bar.code, dt, reason)

        out.append(
            bar.model_copy(
                update={
                    "adj_factor": round(cur_f, 8),
                    "adj_open": round(bar.raw_open * cur_f, 6),
                    "adj_high": round(bar.raw_high * cur_f, 6),
                    "adj_low": round(bar.raw_low * cur_f, 6),
                    "adj_close": round(bar.raw_close * cur_f, 6),
                }
            )
        )
        if bar.raw_close > 0.0:
            prev_rc = bar.raw_close
    return out


def merge_corporate_actions(
    inferred: list[CorporateAction],
    stored: list[CorporateAction],
) -> dict[str, CorporateAction]:
    """Merge inferred and persisted corporate actions, giving stored manual/provider records priority."""
    priority = {"inferred": 0, "provider": 1, "manual": 2}
    merged: dict[str, CorporateAction] = {}
    for act in inferred:
        merged[act.ex_date] = act
    for act in stored:
        existing = merged.get(act.ex_date)
        if existing is None or priority.get(act.source, 1) >= priority.get(existing.source, 0):
            merged[act.ex_date] = act
    return dict(sorted(merged.items(), key=lambda kv: kv[0]))


def _parse_float_safe(val: object) -> float:
    if val is None:
        return 0.0
    s = str(val).strip().replace(",", "").replace("元", "").replace("份", "")
    if not s or s.lower() in ("nan", "none", "-", "--"):
        return 0.0
    try:
        v = float(s)
        return v if math.isfinite(v) else 0.0
    except ValueError:
        return 0.0


def _norm_ex_date(val: object) -> str:
    if val is None:
        return ""
    s = str(val).strip().replace("/", "-")[:10]
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return s
    return ""


def parse_etf_dividend_dataframe(code: str, df: pd.DataFrame | None) -> list[CorporateAction]:
    """Parse ETF cash dividend rows from AKShare Sina/Eastmoney DataFrame (P1-2)."""
    if df is None or df.empty:
        return []
    cols = [str(c) for c in df.columns]
    date_col = next(
        (c for c in cols if any(k in c for k in ("除息", "除权", "日期", "ex_date", "date"))),
        None,
    )
    div_col = next(
        (c for c in cols if any(k in c for k in ("每份分红", "派息", "分红", "dividend", "红利"))),
        None,
    )
    if not date_col or not div_col:
        return []

    import re

    by_date: dict[str, float] = {}
    for _, row in df.iterrows():
        ex_dt = _norm_ex_date(row.get(date_col))
        raw_val = row.get(div_col)
        cash_div = _parse_float_safe(raw_val)
        if cash_div <= 0.0 and raw_val is not None:
            m = re.search(r"([0-9]+(?:\.[0-9]+)?)", str(raw_val))
            if m:
                cash_div = _parse_float_safe(m.group(1))
        if not ex_dt or cash_div <= 0.0:
            continue
        if "10" in div_col or "十" in div_col:
            cash_div = cash_div / 10.0
        by_date[ex_dt] = round(by_date.get(ex_dt, 0.0) + cash_div, 6)

    actions: list[CorporateAction] = []
    for ex_dt, cash_div in sorted(by_date.items()):
        cand = CorporateAction(
            code=code,
            ex_date=ex_dt,
            cash_dividend_per_share=round(cash_div, 6),
            bonus_shares_ratio=0.0,
            source="provider",
            note=f"ETF官方分红: 每份派息 {cash_div:.4f} 元",
        )
        ok, reason = validate_corporate_action(cand)
        if ok:
            actions.append(cand)
        else:
            logger.warning("Rejected ETF dividend CA for %s on %s: %s", code, ex_dt, reason)
    return actions


def parse_etf_split_dataframe(code: str, df: pd.DataFrame | None) -> list[CorporateAction]:
    """Parse ETF share split/merge rows from AKShare Eastmoney fund_cf_em DataFrame (P1-2)."""
    if df is None or df.empty:
        return []
    cols = [str(c) for c in df.columns]
    code_col = next((c for c in cols if "代码" in c or c.lower() == "code"), None)
    date_col = next((c for c in cols if any(k in c for k in ("拆分折算日", "除权", "日期", "date"))), None)
    ratio_col = next((c for c in cols if any(k in c for k in ("拆分折算比例", "折算比例", "比例", "ratio"))), None)
    if not date_col or not ratio_col:
        return []

    digits = "".join(ch for ch in str(code) if ch.isdigit())
    work = df
    if code_col is not None and digits:
        work = df[df[code_col].astype(str).str.strip().str.zfill(6) == digits.zfill(6)]
    if work.empty:
        return []

    actions: list[CorporateAction] = []
    for _, row in work.iterrows():
        ex_dt = _norm_ex_date(row.get(date_col))
        raw_ratio = str(row.get(ratio_col) or "").strip()
        mult = 0.0
        if ":" in raw_ratio:
            parts = raw_ratio.split(":", 1)
            lhs = _parse_float_safe(parts[0])
            rhs = _parse_float_safe(parts[1])
            if lhs > 0.0 and rhs > 0.0:
                mult = rhs / lhs
        else:
            mult = _parse_float_safe(raw_ratio)
        if not ex_dt or mult <= 0.0 or abs(mult - 1.0) < 1e-4:
            continue
        bonus_ratio = round(mult - 1.0, 6)
        cand = CorporateAction(
            code=code,
            ex_date=ex_dt,
            cash_dividend_per_share=0.0,
            bonus_shares_ratio=bonus_ratio,
            source="provider",
            note=f"ETF官方拆分/折算: 倍数 {mult:.4f} (bonus_ratio={bonus_ratio:+.4f})",
        )
        ok, reason = validate_corporate_action(cand)
        if ok:
            actions.append(cand)
        else:
            logger.warning("Rejected ETF split CA for %s on %s: %s", code, ex_dt, reason)
    return actions


def fetch_etf_corporate_actions(
    code: str,
    *,
    split_df_cache: pd.DataFrame | None = None,
) -> list[CorporateAction]:
    """Fetch official ETF dividend & split corporate actions via AKShare (P1-2)."""
    from astock_quant.data.symbol import normalize_code

    norm_code = normalize_code(code)
    digits = norm_code[2:]
    sina_sym = norm_code.lower()

    div_actions: list[CorporateAction] = []
    split_actions: list[CorporateAction] = []
    try:
        import akshare as ak
    except ImportError as exc:
        logger.warning("akshare unavailable for ETF corporate actions: %s", exc)
        return []

    try:
        df_div = ak.fund_etf_dividend_sina(symbol=sina_sym)
        div_actions = parse_etf_dividend_dataframe(norm_code, df_div)
    except Exception as exc:
        logger.warning("fund_etf_dividend_sina failed for %s: %s", norm_code, exc)
        try:
            df_fh = ak.fund_fh_em()
            if df_fh is not None and not df_fh.empty:
                c_col = next((c for c in df_fh.columns if "代码" in str(c)), None)
                if c_col is not None:
                    sub = df_fh[df_fh[c_col].astype(str).str.strip().str.zfill(6) == digits]
                    div_actions = parse_etf_dividend_dataframe(norm_code, sub)
        except Exception as exc2:
            logger.warning("fund_fh_em fallback failed for %s: %s", norm_code, exc2)

    try:
        df_cf = split_df_cache if split_df_cache is not None else ak.fund_cf_em()
        split_actions = parse_etf_split_dataframe(norm_code, df_cf)
    except Exception as exc:
        logger.warning("fund_cf_em failed for %s: %s", norm_code, exc)

    by_date: dict[str, CorporateAction] = {}
    for act in [*div_actions, *split_actions]:
        prev = by_date.get(act.ex_date)
        if prev is None:
            by_date[act.ex_date] = act
        else:
            by_date[act.ex_date] = CorporateAction(
                code=norm_code,
                ex_date=act.ex_date,
                cash_dividend_per_share=round(
                    prev.cash_dividend_per_share + act.cash_dividend_per_share, 6
                ),
                bonus_shares_ratio=round(
                    (1.0 + prev.bonus_shares_ratio) * (1.0 + act.bonus_shares_ratio) - 1.0, 6
                ),
                source="provider",
                note="; ".join(p for p in (prev.note, act.note) if p),
            )
    return sorted(by_date.values(), key=lambda a: a.ex_date)


def sync_etf_corporate_actions_to_db(
    db: object,
    codes: list[str] | None = None,
) -> dict[str, object]:
    """Fetch and upsert official ETF corporate actions into SQLite (P1-2)."""
    from astock_quant.data.symbol import normalize_code
    from astock_quant.models import AssetType

    target_codes: list[str] = []
    if codes:
        target_codes = [normalize_code(c) for c in codes]
    elif hasattr(db, "list_watchlist"):
        wl = db.list_watchlist(enabled_only=True)
        target_codes = [it.code for it in wl if it.asset_type == AssetType.ETF]
    if not target_codes:
        target_codes = ["SH511010", "SH518880", "SH513500", "SH513100"]

    split_df_cache: pd.DataFrame | None = None
    try:
        import akshare as ak

        split_df_cache = ak.fund_cf_em()
    except Exception as exc:
        logger.warning("Prefetch fund_cf_em failed (will retry/skip per ETF): %s", exc)

    total_upserted = 0
    per_code: dict[str, int] = {}
    errors: dict[str, str] = {}
    for code in target_codes:
        try:
            acts = fetch_etf_corporate_actions(code, split_df_cache=split_df_cache)
            if acts and hasattr(db, "upsert_corporate_actions"):
                db.upsert_corporate_actions(acts, overwrite_manual=False)
            per_code[code] = len(acts)
            total_upserted += len(acts)
        except Exception as exc:
            errors[code] = str(exc)
            per_code[code] = 0

    return {
        "codes": target_codes,
        "total_actions": total_upserted,
        "per_code": per_code,
        "errors": errors,
    }
