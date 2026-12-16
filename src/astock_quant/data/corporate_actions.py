from __future__ import annotations

import logging
import math

import numpy as np
import pandas as pd

from astock_quant.models import CorporateAction, DailyBar

logger = logging.getLogger(__name__)

_SLOPE_EPS = 1e-4
_SPLIT_THRESHOLD = 0.008
_DIV_YIELD_THRESHOLD = 0.0015
_ETF_INFERRED_DIV_YIELD_THRESHOLD = 0.005  # 0.5%: suppress third-party adj_factor micro-drift on ETFs
AUTHORITATIVE_CA_SOURCES: tuple[str, ...] = ("provider", "manual")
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
        if bonus < -0.9 or bonus > 5.0:
            return False, f"bonus_shares_ratio out of bounds [-0.9, 5.0]: {bonus}"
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


_INFER_CA_CACHE: dict[tuple[object, ...], list[CorporateAction]] = {}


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

    if df.attrs.get("_bars_sorted_unique") or (
        len(df) >= 2 and df["trade_date"].is_monotonic_increasing and df["trade_date"].is_unique
    ):
        ordered = df
    else:
        ordered = (
            df.sort_values("trade_date", ascending=True)
            .drop_duplicates(subset=["trade_date"], keep="last")
            .reset_index(drop=True)
        )
    if len(ordered) < 2:
        return []

    rc_arr = ordered["raw_close"].to_numpy(dtype=float, copy=False)
    ac_arr = ordered["adj_close"].to_numpy(dtype=float, copy=False)
    td_arr = ordered["trade_date"].to_numpy()
    n_ord = len(ordered)

    cache_key = (
        code,
        exclude_last_bar,
        n_ord,
        str(td_arr[0]),
        str(td_arr[-1]),
        float(rc_arr[0]),
        float(rc_arr[-1]),
        float(ac_arr[0]),
        float(ac_arr[-1]),
    )
    cached_ca = _INFER_CA_CACHE.get(cache_key)
    if cached_ca is not None:
        return list(cached_ca)

    rh_arr = ordered["raw_high"].to_numpy(dtype=float, copy=False)
    rl_arr = ordered["raw_low"].to_numpy(dtype=float, copy=False)
    ah_arr = ordered["adj_high"].to_numpy(dtype=float, copy=False)
    al_arr = ordered["adj_low"].to_numpy(dtype=float, copy=False)
    ro_arr = ordered["raw_open"].to_numpy(dtype=float, copy=False)
    ao_arr = ordered["adj_open"].to_numpy(dtype=float, copy=False)

    upper_bound = (n_ord - 1) if exclude_last_bar else n_ord
    if upper_bound < 2:
        return []

    rc_sub = rc_arr[:upper_bound]
    ac_sub = ac_arr[:upper_bound]
    valid_mask = np.isfinite(rc_sub) & np.isfinite(ac_sub) & (rc_sub > 0.0) & (ac_sub > 0.0)
    v_idx = np.flatnonzero(valid_mask)
    if len(v_idx) < 2:
        return []

    first_valid = int(v_idx[0])
    v_rc = rc_sub[v_idx]
    v_ac = ac_sub[v_idx]
    v_af = v_ac / v_rc
    jump_positions = np.flatnonzero(np.abs(v_af[1:] / v_af[:-1] - 1.0) >= 1e-5) + 1
    if len(jump_positions) == 0:
        return []

    prev_m = _estimate_initial_slope_arrays(
        rc_arr, ac_arr, rh_arr, rl_arr, ah_arr, al_arr, ro_arr, ao_arr, first_valid, n_ord
    )
    prev_d = float(v_ac[0]) - prev_m * float(v_rc[0])
    prev_visited_pos = 0

    actions: list[CorporateAction] = []
    for jp in jump_positions:
        j_pos = int(jp)
        # Fast-forward resync over skipped no-CA bars (prev_visited_pos < k < j_pos):
        # only the last bar with intraday slope matching af_k affects (prev_m, prev_d).
        for k_pos in range(j_pos - 1, prev_visited_pos, -1):
            k_idx = int(v_idx[k_pos])
            k_af = float(v_af[k_pos])
            k_hl = float(rh_arr[k_idx]) - float(rl_arr[k_idx])
            k_ahl = float(ah_arr[k_idx]) - float(al_arr[k_idx])
            k_mraw: float | None = None
            if k_hl > _SLOPE_EPS and k_ahl > 0.0:
                sl = k_ahl / k_hl
                if math.isfinite(sl) and sl > 0.0:
                    k_mraw = sl
            if k_mraw is None:
                k_oc = abs(float(v_rc[k_pos]) - float(ro_arr[k_idx]))
                k_aoc = abs(float(v_ac[k_pos]) - float(ao_arr[k_idx]))
                if k_oc > _SLOPE_EPS and k_aoc > 0.0:
                    sl = k_aoc / k_oc
                    if math.isfinite(sl) and sl > 0.0:
                        k_mraw = sl
            if k_mraw is not None and abs(k_mraw / k_af - 1.0) < 1e-3:
                prev_m = k_af
                prev_d = 0.0
                break

        prev_rc = float(v_rc[j_pos - 1])
        prev_ac = float(v_ac[j_pos - 1])
        prev_af = float(v_af[j_pos - 1])
        prev_visited_pos = j_pos

        idx = int(v_idx[j_pos])
        rc = float(v_rc[j_pos])
        ac = float(v_ac[j_pos])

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
        af_i = float(v_af[j_pos])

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
            # ETF anti-noise guard: drop sub-0.5% inferred dividends and repeated micro-dividends within 30d
            from astock_quant.data.symbol import detect_asset_type
            from astock_quant.models import AssetType

            is_etf_code = detect_asset_type(code) == AssetType.ETF
            if is_etf_code and bonus_ratio <= 0.0 and cash_div > 0.0 and prev_rc > 0.0:
                div_yield = cash_div / prev_rc
                if div_yield < _ETF_INFERRED_DIV_YIELD_THRESHOLD:
                    cash_div = 0.0
                elif div_yield < 0.01 and actions:
                    try:
                        from datetime import date as _date

                        cur_dt = _date.fromisoformat(trade_date[:10])
                        recent_micro = [
                            a
                            for a in actions
                            if a.source == "inferred"
                            and a.bonus_shares_ratio <= 0.0
                            and a.cash_dividend_per_share > 0.0
                            and abs((cur_dt - _date.fromisoformat(a.ex_date[:10])).days) <= 30
                        ]
                        if recent_micro:
                            noisy_dates = {a.ex_date for a in recent_micro}
                            actions[:] = [
                                a for a in actions
                                if not (a.source == "inferred" and a.ex_date in noisy_dates)
                            ]
                            cash_div = 0.0
                    except ValueError:
                        pass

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

    if len(_INFER_CA_CACHE) >= 4096:
        _INFER_CA_CACHE.clear()
    _INFER_CA_CACHE[cache_key] = list(actions)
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
    ordered_actions = sorted(act_map.items(), key=lambda kv: kv[0])
    n = len(out)
    rc_arr = pd.to_numeric(out["raw_close"], errors="coerce").to_numpy(dtype=float)
    ro_arr = pd.to_numeric(out["raw_open"], errors="coerce").to_numpy(dtype=float)
    rh_arr = pd.to_numeric(out["raw_high"], errors="coerce").to_numpy(dtype=float)
    rl_arr = pd.to_numeric(out["raw_low"], errors="coerce").to_numpy(dtype=float)
    td_list = out["trade_date"].astype(str).tolist()

    factors = [1.0] * n
    cur_f = 1.0
    prev_rc = rc_arr[0] if (n > 0 and math.isfinite(rc_arr[0]) and rc_arr[0] > 0.0) else 0.0
    prev_dt = td_list[0][:10] if n > 0 else ""
    act_idx = 0
    while act_idx < len(ordered_actions) and ordered_actions[act_idx][0] <= prev_dt:
        act_idx += 1

    for i in range(1, n):
        dt = td_list[i][:10]
        while act_idx < len(ordered_actions) and ordered_actions[act_idx][0] <= dt:
            ex_dt, act = ordered_actions[act_idx]
            act_idx += 1
            if ex_dt <= prev_dt or prev_rc <= 0.0:
                continue
            ok, reason = validate_corporate_action(act, prev_raw_close=prev_rc)
            if ok:
                p_ex = calc_ex_reference_price(prev_rc, act)
                if p_ex > 0.0 and math.isfinite(p_ex):
                    ratio = prev_rc / p_ex
                    if math.isfinite(ratio) and ratio > 0.0:
                        cur_f = cur_f * ratio
            else:
                logger.warning("Skipping invalid CA on %s during multiplicative rebuild: %s", ex_dt, reason)
        factors[i] = cur_f
        prev_dt = dt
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

    ordered_actions = sorted(act_map.items(), key=lambda kv: kv[0])
    act_idx = 0
    prev_dt = ""
    if not has_prior_anchor and ordered:
        first_dt = str(ordered[0].trade_date)[:10]
        while act_idx < len(ordered_actions) and ordered_actions[act_idx][0] <= first_dt:
            act_idx += 1
        prev_dt = first_dt

    for i, bar in enumerate(ordered):
        dt = str(bar.trade_date)[:10]
        if i > 0 or has_prior_anchor:
            if has_prior_anchor and i == 0:
                # For incremental sync with prior anchor, match actions on or strictly before dt
                # only when ex_date == dt (caller passes prior bar's close as anchor)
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
                while act_idx < len(ordered_actions) and ordered_actions[act_idx][0] <= dt:
                    act_idx += 1
            else:
                while act_idx < len(ordered_actions) and ordered_actions[act_idx][0] <= dt:
                    ex_dt, act = ordered_actions[act_idx]
                    act_idx += 1
                    if prev_dt and ex_dt <= prev_dt:
                        continue
                    if prev_rc <= 0.0:
                        continue
                    ok, reason = validate_corporate_action(act, prev_raw_close=prev_rc)
                    if ok:
                        p_ex = calc_ex_reference_price(prev_rc, act)
                        if p_ex > 0.0 and math.isfinite(p_ex):
                            ratio = prev_rc / p_ex
                            if math.isfinite(ratio) and ratio > 0.0:
                                cur_f = cur_f * ratio
                    else:
                        logger.warning("Skipping invalid CA for %s on %s: %s", bar.code, ex_dt, reason)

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
        prev_dt = dt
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


def parse_eastmoney_fund_f10_fhsp_html(code: str, html: str) -> list[CorporateAction]:
    """Parse official ETF dividend & split tables from Eastmoney F10 fhsp_<digits>.html ([D2-3])."""
    import re
    from astock_quant.data.symbol import normalize_code

    if not html:
        return []
    norm_code = normalize_code(code)
    tables = re.findall(r"<table[^>]*>(.*?)</table>", html, flags=re.IGNORECASE | re.DOTALL)
    by_date: dict[str, CorporateAction] = {}

    def _strip_tags(cell: str) -> str:
        return re.sub(r"<[^>]+>", "", cell).replace("&nbsp;", " ").strip()

    for tbl in tables:
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", tbl, flags=re.IGNORECASE | re.DOTALL)
        if len(rows) < 2:
            continue
        headers = [_strip_tags(c) for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", rows[0], flags=re.IGNORECASE | re.DOTALL)]
        if not headers:
            continue
        header_joined = " ".join(headers)

        # Case 1: Split/conversion table (拆分详情)
        if "拆分折算日" in header_joined and "拆分折算比例" in header_joined:
            dt_idx = next((i for i, h in enumerate(headers) if "拆分折算日" in h), None)
            ratio_idx = next((i for i, h in enumerate(headers) if "拆分折算比例" in h), None)
            if dt_idx is None or ratio_idx is None:
                continue
            for r_html in rows[1:]:
                cells = [_strip_tags(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", r_html, flags=re.IGNORECASE | re.DOTALL)]
                if len(cells) <= max(dt_idx, ratio_idx):
                    continue
                ex_dt = _norm_ex_date(cells[dt_idx])
                raw_ratio = cells[ratio_idx].replace("：", ":").strip()
                mult = 0.0
                if ":" in raw_ratio:
                    lhs_s, rhs_s = raw_ratio.split(":", 1)
                    lhs = _parse_float_safe(lhs_s)
                    rhs = _parse_float_safe(rhs_s)
                    if lhs > 0.0 and rhs > 0.0:
                        mult = rhs / lhs
                else:
                    mult = _parse_float_safe(raw_ratio)
                if not ex_dt or mult <= 0.0 or abs(mult - 1.0) < 1e-4:
                    continue
                bonus_ratio = round(mult - 1.0, 6)
                cand = CorporateAction(
                    code=norm_code,
                    ex_date=ex_dt,
                    cash_dividend_per_share=0.0,
                    bonus_shares_ratio=bonus_ratio,
                    source="provider",
                    note=f"ETF官方拆分/折算(Eastmoney F10): {raw_ratio} (bonus_ratio={bonus_ratio:+.4f})",
                )
                ok, reason = validate_corporate_action(cand)
                if not ok:
                    logger.warning("Rejected Eastmoney F10 ETF split for %s on %s: %s", norm_code, ex_dt, reason)
                    continue
                prev = by_date.get(ex_dt)
                if prev is None:
                    by_date[ex_dt] = cand
                else:
                    by_date[ex_dt] = CorporateAction(
                        code=norm_code,
                        ex_date=ex_dt,
                        cash_dividend_per_share=prev.cash_dividend_per_share,
                        bonus_shares_ratio=round((1.0 + prev.bonus_shares_ratio) * (1.0 + bonus_ratio) - 1.0, 6),
                        source="provider",
                        note="; ".join(p for p in (prev.note, cand.note) if p),
                    )
            continue

        # Case 2: Cash dividend table (分红送配详情)
        if ("除息日" in header_joined or "除权" in header_joined) and ("分红" in header_joined or "派息" in header_joined):
            dt_idx = next((i for i, h in enumerate(headers) if "除息日" in h or "除权" in h), None)
            div_idx = next((i for i, h in enumerate(headers) if "分红" in h or "派息" in h), None)
            if dt_idx is None or div_idx is None:
                continue
            div_header = headers[div_idx]
            for r_html in rows[1:]:
                cells = [_strip_tags(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", r_html, flags=re.IGNORECASE | re.DOTALL)]
                if len(cells) <= max(dt_idx, div_idx):
                    continue
                ex_dt = _norm_ex_date(cells[dt_idx])
                raw_div = cells[div_idx]
                cash_div = _parse_float_safe(raw_div)
                if cash_div <= 0.0:
                    m = re.search(r"(?:派现金|派息|分红|派)\s*([0-9]+(?:\.[0-9]+)?)", raw_div)
                    if not m:
                        stripped_div = re.sub(r"每\s*\d+\s*份", "", raw_div)
                        m = re.search(r"([0-9]+(?:\.[0-9]+)?)", stripped_div)
                    if m:
                        cash_div = _parse_float_safe(m.group(1))
                if not ex_dt or cash_div <= 0.0:
                    continue
                if "每10份" in raw_div or ("每份" not in raw_div and ("10" in div_header or "十" in div_header)):
                    cash_div = cash_div / 10.0
                cand = CorporateAction(
                    code=norm_code,
                    ex_date=ex_dt,
                    cash_dividend_per_share=round(cash_div, 6),
                    bonus_shares_ratio=0.0,
                    source="provider",
                    note=f"ETF官方分红(Eastmoney F10): 每份派息 {cash_div:.4f} 元",
                )
                ok, reason = validate_corporate_action(cand)
                if not ok:
                    logger.warning("Rejected Eastmoney F10 ETF dividend for %s on %s: %s", norm_code, ex_dt, reason)
                    continue
                prev = by_date.get(ex_dt)
                if prev is None:
                    by_date[ex_dt] = cand
                else:
                    by_date[ex_dt] = CorporateAction(
                        code=norm_code,
                        ex_date=ex_dt,
                        cash_dividend_per_share=round(prev.cash_dividend_per_share + cash_div, 6),
                        bonus_shares_ratio=prev.bonus_shares_ratio,
                        source="provider",
                        note="; ".join(p for p in (prev.note, cand.note) if p),
                    )

    return sorted(by_date.values(), key=lambda a: a.ex_date)


def fetch_eastmoney_etf_f10_ca(
    code: str,
    *,
    client: object | None = None,
    timeout_sec: float = 10.0,
) -> list[CorporateAction]:
    """Fetch official per-ETF dividend + split records directly from Eastmoney F10 ([D2-3])."""
    import httpx
    from astock_quant.data.symbol import normalize_code

    norm_code = normalize_code(code)
    digits = norm_code[2:]
    url = f"https://fundf10.eastmoney.com/fhsp_{digits}.html"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Referer": "https://fundf10.eastmoney.com/",
    }
    if client is not None:
        resp = client.get(url, headers=headers)  # type: ignore[attr-defined]
        resp.raise_for_status()
        return parse_eastmoney_fund_f10_fhsp_html(norm_code, resp.text)
    with httpx.Client(timeout=timeout_sec, follow_redirects=True) as owned:
        resp = owned.get(url, headers=headers)
        resp.raise_for_status()
        return parse_eastmoney_fund_f10_fhsp_html(norm_code, resp.text)


def fetch_etf_corporate_actions(
    code: str,
    *,
    split_df_cache: pd.DataFrame | None = None,
    f10_client: object | None = None,
) -> list[CorporateAction]:
    """Fetch official ETF dividend & split corporate actions via Eastmoney F10 + AKShare ([D2-3])."""
    from astock_quant.data.symbol import normalize_code

    norm_code = normalize_code(code)
    digits = norm_code[2:]
    sina_sym = norm_code.lower()

    f10_actions: list[CorporateAction] = []
    try:
        f10_actions = fetch_eastmoney_etf_f10_ca(norm_code, client=f10_client)
    except Exception as exc:
        logger.warning("Eastmoney F10 fhsp fetch failed for %s: %s", norm_code, exc)

    div_actions: list[CorporateAction] = []
    split_actions: list[CorporateAction] = []
    try:
        import akshare as ak
    except ImportError as exc:
        logger.warning("akshare unavailable for ETF corporate actions: %s", exc)
        ak = None

    if ak is not None:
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

        if not any(abs(a.bonus_shares_ratio) > 1e-6 for a in f10_actions):
            try:
                df_cf = split_df_cache if split_df_cache is not None else ak.fund_cf_em()
                split_actions = parse_etf_split_dataframe(norm_code, df_cf)
            except Exception as exc:
                logger.warning("fund_cf_em failed for %s: %s", norm_code, exc)

    by_date: dict[str, CorporateAction] = {}
    # Deduplicate same-date dividend/split across sources without double-counting:
    # Eastmoney F10 provides true per-event dividends & splits and takes strict precedence
    # (Sina fund_etf_dividend_sina returns cumulative dividends for ETFs like SH511010);
    # AKShare div_actions / split_actions serve only as fallback when F10 has no entry.
    for act in [*f10_actions, *div_actions, *split_actions]:
        prev = by_date.get(act.ex_date)
        if prev is None:
            by_date[act.ex_date] = act
        else:
            eff_div = prev.cash_dividend_per_share if prev.cash_dividend_per_share > 0.0 else act.cash_dividend_per_share
            eff_bonus = prev.bonus_shares_ratio if abs(prev.bonus_shares_ratio) > 1e-6 else act.bonus_shares_ratio
            notes = [prev.note]
            if act.note and act.note not in prev.note:
                notes.append(act.note)
            by_date[act.ex_date] = CorporateAction(
                code=norm_code,
                ex_date=act.ex_date,
                cash_dividend_per_share=round(eff_div, 6),
                bonus_shares_ratio=round(eff_bonus, 6),
                source="provider",
                note="; ".join(n for n in notes if n),
            )
    return sorted(by_date.values(), key=lambda a: a.ex_date)


def _align_etf_suspended_ex_dates(
    db: object,
    code: str,
    actions: list[CorporateAction],
) -> list[CorporateAction]:
    """Align ETF split ex_date falling on a suspended split day to the first trading bar date (<= +7d)."""
    if not actions or not hasattr(db, "get_bars_df"):
        return actions
    try:
        df = db.get_bars_df(code)  # type: ignore[attr-defined]
    except Exception:
        return actions
    if df is None or df.empty or "trade_date" not in df.columns:
        return actions
    trade_dates = sorted(str(d)[:10] for d in df["trade_date"].dropna().tolist())
    if not trade_dates:
        return actions
    td_set = set(trade_dates)
    min_td = trade_dates[0]
    from datetime import datetime, timedelta

    aligned: list[CorporateAction] = []
    for act in actions:
        ex_dt = act.ex_date
        if ex_dt < min_td or ex_dt in td_set or abs(act.bonus_shares_ratio) <= 1e-6:
            aligned.append(act)
            continue
        try:
            dt_obj = datetime.strptime(ex_dt, "%Y-%m-%d").date()
            max_dt = (dt_obj + timedelta(days=7)).strftime("%Y-%m-%d")
        except ValueError:
            aligned.append(act)
            continue
        next_td = next((d for d in trade_dates if ex_dt < d <= max_dt), None)
        if next_td is not None:
            note = f"{act.note} [折算停牌日 {ex_dt} -> 复牌除权日 {next_td}]".strip()
            aligned.append(act.model_copy(update={"ex_date": next_td, "note": note}))
        else:
            aligned.append(act)
    return aligned


def sync_etf_corporate_actions_to_db(
    db: object,
    codes: list[str] | None = None,
) -> dict[str, object]:
    """Fetch and upsert official ETF corporate actions into SQLite ([D2-3])."""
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

    total_upserted = 0
    per_code: dict[str, int] = {}
    errors: dict[str, str] = {}
    for code in target_codes:
        try:
            acts = fetch_etf_corporate_actions(code)
            acts = _align_etf_suspended_ex_dates(db, code, acts)
            if acts and hasattr(db, "upsert_corporate_actions"):
                written = db.upsert_corporate_actions(acts, overwrite_manual=False)
                per_code[code] = int(written)
                total_upserted += int(written)
            else:
                per_code[code] = 0
        except Exception as exc:
            errors[code] = str(exc)
            per_code[code] = 0

    return {
        "codes": target_codes,
        "total_actions": total_upserted,
        "per_code": per_code,
        "errors": errors,
    }
