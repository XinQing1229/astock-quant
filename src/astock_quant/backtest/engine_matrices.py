from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import timedelta
from itertools import repeat
import math
from typing import Any

import numpy as np
import pandas as pd

from astock_quant.backtest.metrics import (
    compute_backtest_metrics,
    compute_regime_breakdown,
    compute_risk_attribution,
    compute_stress_scenarios,
)
from astock_quant.backtest.prepared_data import (
    _BenchArrays,
    _PreparedBacktestData,
    _SymbolArrays,
    _compute_fast_pretrade_stats,
    _compute_is_oos_metrics,
)
from astock_quant.config import AppConfig, RiskProfile
from astock_quant.core.utils import parse_iso_date as _parse_iso_date
from astock_quant.data.symbol import (
    MAIN_ST_10PCT_EFFECTIVE_DATE,
    default_limit_pct,
    infer_board,
    infer_price_tick,
)
from astock_quant.models import (
    AssetType,
    BacktestMetrics,
    BacktestResult,
    CorporateAction,
    InstrumentMeta,
    MarketRegime,
    Position,
    RegimeStatus,
    RiskEventRecord,
    SecurityStatusRecord,
    TradeRecord,
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.portfolio.risk_model import (
    compute_corr_from_returns,
    compute_shrunk_cov_from_returns,
    resolve_local_cov_top_k,
)
from astock_quant.strategy.regime import (
    blend_composite_regime,
    resolve_continuous_regime_state,
)
from astock_quant.strategy.risk_rules import evaluate_limit_tradability


@dataclass
class _ItemTradabilityPrecomp:
    is_st_arr: list[bool]
    delist_arr: list[str]
    min_list_ok_arr: list[str | None]
    base_can_buy_arr: list[np.ndarray]
    base_can_sell_arr: list[np.ndarray]
    item_board_map: dict[str, str]
    item_default_lim_map: dict[str, float]


@dataclass
class _AlignedBacktestMatrices:
    code_to_item_idx: dict[str, int]
    item_use_regime_arr: np.ndarray
    code_tiebreak_arr: np.ndarray
    unique_bms: list[str]
    item_bm_idx_arr: np.ndarray
    pos_idx_mat: np.ndarray
    raw_close_mat: np.ndarray
    adj_close_mat: np.ndarray
    ma20_filled_mat: np.ndarray
    ma60_filled_mat: np.ndarray
    score_mat: np.ndarray
    adv20_mat: np.ndarray
    base_buy_mat: np.ndarray
    base_sell_mat: np.ndarray
    pretrade_static_ok_mat: np.ndarray
    pit_susp_mat: np.ndarray
    valid_bar_mat: np.ndarray
    enough_hist_mat: np.ndarray
    eff_score_mat: np.ndarray
    actions_by_date: dict[str, dict[str, CorporateAction]]


def _precompute_item_tradability(
    items: list[WatchlistItem],
    sym_arrs: list[_SymbolArrays],
    inst_map: dict[str, InstrumentMeta],
    status_records_by_code: dict[str, list[SecurityStatusRecord]],
    min_listing_days: int,
) -> _ItemTradabilityPrecomp:
    """Precompute per-symbol static flags and daily limit-up/down tradability masks."""
    is_st_arr: list[bool] = []
    delist_arr: list[str] = []
    min_list_ok_arr: list[str | None] = []
    base_can_buy_arr: list[np.ndarray] = []
    base_can_sell_arr: list[np.ndarray] = []
    item_board_map: dict[str, str] = {}
    item_default_lim_map: dict[str, float] = {}

    for item, arr in zip(items, sym_arrs):
        inst_meta = inst_map.get(item.code)
        sym_is_st = bool(inst_meta is not None and inst_meta.is_st) or ("ST" in item.name.upper())
        is_st_arr.append(sym_is_st)
        delist_arr.append(
            str(inst_meta.delist_date) if (inst_meta is not None and inst_meta.delist_date) else ""
        )
        list_dt = (
            _parse_iso_date(inst_meta.list_date)
            if (min_listing_days > 0 and inst_meta is not None)
            else None
        )
        min_list_ok_arr.append(
            (list_dt + timedelta(days=min_listing_days)).isoformat()
            if list_dt is not None
            else None
        )

        board = infer_board(item.code, item.asset_type)
        default_etf_lim = (
            default_limit_pct(item.code, item.asset_type, name=item.name)
            if item.asset_type != AssetType.STOCK
            else 0.10
        )
        item_board_map[item.code] = board
        item_default_lim_map[item.code] = default_etf_lim

        tick = inst_meta.price_tick if inst_meta is not None else None
        eff_tick = (
            float(tick)
            if (tick is not None and math.isfinite(float(tick)) and float(tick) > 0.0)
            else infer_price_tick(item.asset_type)
        )
        n_sym = len(arr.dates)
        b_buy = ~arr.is_risk_suspended
        b_sell = ~arr.is_risk_suspended
        if n_sym > 1:
            rc_arr = arr.raw_close
            pr_arr = arr.prev_ref_close
            margin = eff_tick + 0.015
            if item.code not in status_records_by_code:
                # Vectorized fast path: no PIT status overrides for this symbol
                if item.asset_type != AssetType.STOCK:
                    lim_vec: float | np.ndarray = default_etf_lim
                elif board == "CHINEXT":
                    cut = bisect_left(arr.dates, "2020-08-24")
                    if cut <= 1:
                        lim_vec = 0.20
                    elif cut >= n_sym:
                        lim_vec = 0.05 if sym_is_st else 0.10
                    else:
                        lim_arr = np.full(n_sym - 1, 0.20, dtype=float)
                        lim_arr[: cut - 1] = 0.05 if sym_is_st else 0.10
                        lim_vec = lim_arr
                elif board == "STAR":
                    lim_vec = 0.20
                elif board == "BSE":
                    lim_vec = 0.30
                elif sym_is_st:
                    cut_st = bisect_left(arr.dates, MAIN_ST_10PCT_EFFECTIVE_DATE)
                    if cut_st <= 1:
                        lim_vec = 0.10
                    elif cut_st >= n_sym:
                        lim_vec = 0.05
                    else:
                        lim_st_arr = np.full(n_sym - 1, 0.10, dtype=float)
                        lim_st_arr[: cut_st - 1] = 0.05
                        lim_vec = lim_st_arr
                else:
                    lim_vec = 0.10

                rc1 = rc_arr[1:]
                pr1 = pr_arr[1:]
                cand_mask = (
                    b_buy[1:]
                    & (rc1 > 0.0)
                    & (pr1 > 0.0)
                    & (
                        (rc1 >= pr1 * (1.0 + lim_vec) - margin)
                        | (rc1 <= pr1 * (1.0 - lim_vec) + margin)
                    )
                )
                if np.any(cand_mask):
                    is_scalar_lim = isinstance(lim_vec, float)
                    for idx_rel in np.flatnonzero(cand_mask):
                        i = int(idx_rel) + 1
                        lim_pct = lim_vec if is_scalar_lim else float(lim_vec[idx_rel])
                        hit_up, hit_down, _, _ = evaluate_limit_tradability(
                            raw_close=float(rc_arr[i]),
                            prev_ref_close=float(pr_arr[i]),
                            limit_pct=lim_pct,
                            asset_type=item.asset_type,
                            price_tick=eff_tick,
                        )
                        if hit_up:
                            b_buy[i] = False
                        if hit_down:
                            b_sell[i] = False
            else:
                # Vectorized PIT status projection: 0=None, 1=ST, 2=SUSPENDED, 3=DELISTED, 4=OTHER
                pit_st_code = np.zeros(n_sym, dtype=np.int8)
                for rec in status_records_by_code[item.code]:
                    eff_from = str(rec.effective_from or "")[:10]
                    eff_to = str(rec.effective_to or "9999-12-31")[:10]
                    lo_r = bisect_left(arr.dates, eff_from)
                    hi_r = bisect_right(arr.dates, eff_to)
                    if lo_r < hi_r:
                        st_up = str(rec.status_type or "").upper()
                        code_v = (
                            1
                            if st_up == "ST"
                            else (2 if st_up == "SUSPENDED" else (3 if st_up == "DELISTED" else 4))
                        )
                        pit_st_code[lo_r:hi_r] = code_v
                susp_mask_1 = pit_st_code[1:] == 2
                if np.any(susp_mask_1):
                    b_buy[1:][susp_mask_1] = False
                    b_sell[1:][susp_mask_1] = False
                eff_st_1 = np.where(pit_st_code[1:] == 0, sym_is_st, pit_st_code[1:] == 1)
                if item.asset_type != AssetType.STOCK:
                    lim_vec_pit: float | np.ndarray = default_etf_lim
                elif board == "CHINEXT":
                    cut = bisect_left(arr.dates, "2020-08-24")
                    lim_arr_p = np.full(n_sym - 1, 0.20, dtype=float)
                    if cut > 1:
                        hi_c = min(cut - 1, n_sym - 1)
                        lim_arr_p[:hi_c] = np.where(eff_st_1[:hi_c], 0.05, 0.10)
                    lim_vec_pit = lim_arr_p
                elif board == "STAR":
                    lim_vec_pit = 0.20
                elif board == "BSE":
                    lim_vec_pit = 0.30
                else:
                    cut_st = bisect_left(arr.dates, MAIN_ST_10PCT_EFFECTIVE_DATE)
                    lim_arr_p = np.full(n_sym - 1, 0.10, dtype=float)
                    if cut_st > 1:
                        hi_st = min(cut_st - 1, n_sym - 1)
                        lim_arr_p[:hi_st] = np.where(eff_st_1[:hi_st], 0.05, 0.10)
                    lim_vec_pit = lim_arr_p
                rc1 = rc_arr[1:]
                pr1 = pr_arr[1:]
                cand_mask = (
                    b_buy[1:]
                    & (rc1 > 0.0)
                    & (pr1 > 0.0)
                    & (
                        (rc1 >= pr1 * (1.0 + lim_vec_pit) - margin)
                        | (rc1 <= pr1 * (1.0 - lim_vec_pit) + margin)
                    )
                )
                if np.any(cand_mask):
                    is_scalar_lim = isinstance(lim_vec_pit, float)
                    for idx_rel in np.flatnonzero(cand_mask):
                        i = int(idx_rel) + 1
                        lim_pct = lim_vec_pit if is_scalar_lim else float(lim_vec_pit[idx_rel])
                        hit_up, hit_down, _, _ = evaluate_limit_tradability(
                            raw_close=float(rc_arr[i]),
                            prev_ref_close=float(pr_arr[i]),
                            limit_pct=lim_pct,
                            asset_type=item.asset_type,
                            price_tick=eff_tick,
                        )
                        if hit_up:
                            b_buy[i] = False
                        if hit_down:
                            b_sell[i] = False
        base_can_buy_arr.append(b_buy)
        base_can_sell_arr.append(b_sell)

    return _ItemTradabilityPrecomp(
        is_st_arr=is_st_arr,
        delist_arr=delist_arr,
        min_list_ok_arr=min_list_ok_arr,
        base_can_buy_arr=base_can_buy_arr,
        base_can_sell_arr=base_can_sell_arr,
        item_board_map=item_board_map,
        item_default_lim_map=item_default_lim_map,
    )


def _build_aligned_matrices(
    *,
    calendar: list[str],
    cal_pos_map: dict[str, int],
    items: list[WatchlistItem],
    item_map: dict[str, WatchlistItem],
    inst_map: dict[str, InstrumentMeta],
    sym_arrs: list[_SymbolArrays],
    score_arrs: list[np.ndarray],
    item_bm_list: list[str],
    tradability: _ItemTradabilityPrecomp,
    prepared: _PreparedBacktestData,
    status_records_by_code: dict[str, list[SecurityStatusRecord]],
    pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None,
    pit_dates: list[str],
    enable_pretrade: bool,
    enable_anomaly: bool,
    block_st: bool,
    min_listing_days: int,
    min_adv: float,
    etf_min_adv: Any,
    enable_fund_filter: bool,
    min_history_bars: int,
) -> _AlignedBacktestMatrices:
    """Pre-align (n_days, n_items) matrices once to eliminate per-day dict lookups & Python loops."""
    n_days = len(calendar)
    n_items = len(items)
    code_to_item_idx: dict[str, int] = {it.code: idx for idx, it in enumerate(items)}
    item_use_regime_arr = np.array([bool(it.use_market_regime) for it in items], dtype=bool)
    code_sort_order = sorted(range(n_items), key=lambda i: items[i].code)
    code_tiebreak_arr = np.empty(n_items, dtype=np.int32)
    for r_i, orig_i in enumerate(code_sort_order):
        code_tiebreak_arr[orig_i] = r_i

    unique_bms: list[str] = list(dict.fromkeys(item_bm_list))
    bm_to_idx: dict[str, int] = {b: i for i, b in enumerate(unique_bms)}
    item_bm_idx_arr = np.array([bm_to_idx[b] for b in item_bm_list], dtype=np.int32)

    pos_idx_mat = np.full((n_days, n_items), -1, dtype=np.int32)
    raw_close_mat = np.zeros((n_days, n_items), dtype=float)
    adj_close_mat = np.zeros((n_days, n_items), dtype=float)
    ma20_filled_mat = np.zeros((n_days, n_items), dtype=float)
    ma60_filled_mat = np.zeros((n_days, n_items), dtype=float)
    score_mat = np.zeros((n_days, n_items), dtype=float)
    adv20_mat = np.zeros((n_days, n_items), dtype=float)
    base_buy_mat = np.zeros((n_days, n_items), dtype=bool)
    base_sell_mat = np.zeros((n_days, n_items), dtype=bool)
    pretrade_static_ok_mat = np.ones((n_days, n_items), dtype=bool)
    pit_susp_mat = np.zeros((n_days, n_items), dtype=bool)

    is_st_arr = tradability.is_st_arr
    delist_arr = tradability.delist_arr
    min_list_ok_arr = tradability.min_list_ok_arr
    base_can_buy_arr = tradability.base_can_buy_arr
    base_can_sell_arr = tradability.base_can_sell_arr

    cal_first = calendar[0]
    cal_last = calendar[-1]
    for j, (item, arr) in enumerate(zip(items, sym_arrs)):
        lo = bisect_left(arr.dates, cal_first)
        hi = bisect_right(arr.dates, cal_last)
        if lo < hi:
            sub_dates = arr.dates[lo:hi]
            c_indices = np.fromiter(
                map(cal_pos_map.get, sub_dates, repeat(-1)), dtype=np.intp, count=hi - lo
            )
            valid_c = c_indices >= 0
            if np.all(valid_c):
                ci = c_indices
                src = np.arange(lo, hi, dtype=np.int64)
            elif np.any(valid_c):
                ci = c_indices[valid_c]
                src = np.flatnonzero(valid_c) + lo
            else:
                ci = np.empty(0, dtype=np.int64)
                src = np.empty(0, dtype=np.int64)
            if len(ci) > 0:
                pos_idx_mat[ci, j] = src
                raw_close_mat[ci, j] = arr.raw_close[src]
                adj_close_mat[ci, j] = arr.adj_close[src]
                ma20_filled_mat[ci, j] = arr.ma20_filled[src]
                ma60_filled_mat[ci, j] = arr.ma60_filled[src]
                score_mat[ci, j] = score_arrs[j][src]
                adv20_mat[ci, j] = arr.adv20[src]
                base_buy_mat[ci, j] = base_can_buy_arr[j][src]
                base_sell_mat[ci, j] = base_can_sell_arr[j][src]
                if enable_pretrade:
                    if enable_anomaly:
                        anom = arr.price_anomaly[src]
                        if np.any(anom):
                            ca_dates = prepared.corporate_actions.get(item.code, {})
                            for rel_k in np.flatnonzero(anom):
                                c_i = int(ci[rel_k])
                                if calendar[c_i] not in ca_dates:
                                    pretrade_static_ok_mat[c_i, j] = False
                    item_min_adv = (
                        float(etf_min_adv)
                        if (not item.use_market_regime and etf_min_adv is not None)
                        else min_adv
                    )
                    if item_min_adv > 0.0:
                        pretrade_static_ok_mat[ci, j] &= arr.adv20[src] >= item_min_adv

        if (pit_snapshots is None) and enable_fund_filter and item.use_market_regime:
            inst_meta_f = inst_map.get(item.code)
            if inst_meta_f is not None and inst_meta_f.fundamental_risk:
                pretrade_static_ok_mat[:, j] = False

        if enable_pretrade:
            has_pit_st = item.code in status_records_by_code
            if not has_pit_st:
                if block_st and is_st_arr[j]:
                    pretrade_static_ok_mat[:, j] = False
                if block_st and delist_arr[j]:
                    cut = bisect_left(calendar, delist_arr[j])
                    if cut < n_days:
                        pretrade_static_ok_mat[cut:, j] = False
            else:
                pit_cal_code = np.zeros(n_days, dtype=np.int8)
                for rec in status_records_by_code[item.code]:
                    eff_from = str(rec.effective_from or "")[:10]
                    eff_to = str(rec.effective_to or "9999-12-31")[:10]
                    lo_r = bisect_left(calendar, eff_from)
                    hi_r = bisect_right(calendar, eff_to)
                    if lo_r < hi_r:
                        st_up = str(rec.status_type or "").upper()
                        code_v = (
                            1
                            if st_up == "ST"
                            else (2 if st_up == "SUSPENDED" else (3 if st_up == "DELISTED" else 4))
                        )
                        pit_cal_code[lo_r:hi_r] = code_v
                is_susp_c = pit_cal_code == 2
                if np.any(is_susp_c):
                    pit_susp_mat[is_susp_c, j] = True
                    pretrade_static_ok_mat[is_susp_c, j] = False
                if block_st:
                    eff_st_c = np.where(pit_cal_code == 0, is_st_arr[j], pit_cal_code == 1)
                    eff_del_c = pit_cal_code == 3
                    delist_d = delist_arr[j]
                    if delist_d:
                        cut = bisect_left(calendar, delist_d)
                        if cut < n_days:
                            eff_del_c[cut:] = True
                    bad_c = eff_st_c | eff_del_c
                    if np.any(bad_c):
                        pretrade_static_ok_mat[bad_c, j] = False
            if min_listing_days > 0:
                ml_ok = min_list_ok_arr[j]
                if ml_ok is not None:
                    cut = bisect_left(calendar, ml_ok)
                    if cut > 0:
                        pretrade_static_ok_mat[:cut, j] = False
                else:
                    short_mask = (pos_idx_mat[:, j] >= 0) & (
                        (pos_idx_mat[:, j] + 1) < min_listing_days
                    )
                    pretrade_static_ok_mat[short_mask, j] = False
        elif item.code in status_records_by_code:
            pit_cal_code = np.zeros(n_days, dtype=np.int8)
            for rec in status_records_by_code[item.code]:
                eff_from = str(rec.effective_from or "")[:10]
                eff_to = str(rec.effective_to or "9999-12-31")[:10]
                lo_r = bisect_left(calendar, eff_from)
                hi_r = bisect_right(calendar, eff_to)
                if lo_r < hi_r:
                    st_up = str(rec.status_type or "").upper()
                    pit_cal_code[lo_r:hi_r] = 2 if st_up == "SUSPENDED" else 4
            is_susp_c = pit_cal_code == 2
            if np.any(is_susp_c):
                pit_susp_mat[is_susp_c, j] = True

    if pit_snapshots:
        eq_item_indices = np.flatnonzero(item_use_regime_arr)
        if len(eq_item_indices) > 0:
            n_snaps = len(pit_dates)
            for s_idx, s_date in enumerate(pit_dates):
                start_t = bisect_left(calendar, s_date)
                if start_t >= n_days:
                    break
                end_t = (
                    bisect_left(calendar, pit_dates[s_idx + 1])
                    if (s_idx + 1) < n_snaps
                    else n_days
                )
                if end_t <= start_t:
                    continue
                snap_map = pit_snapshots[s_date]
                allow_vec = np.ones(len(eq_item_indices), dtype=bool)
                for k_eq, j_eq in enumerate(eq_item_indices):
                    row = snap_map.get(items[j_eq].code)
                    if row is None:
                        allow_vec[k_eq] = False
                    elif (block_st and row.is_st) or (enable_fund_filter and row.fundamental_risk):
                        allow_vec[k_eq] = False
                pretrade_static_ok_mat[start_t:end_t, eq_item_indices] &= allow_vec[None, :]

    valid_bar_mat = (pos_idx_mat >= 0) & (raw_close_mat > 0.0)
    enough_hist_mat = (pos_idx_mat + 1) >= min_history_bars
    eff_score_mat = np.where(valid_bar_mat & enough_hist_mat, score_mat, 0.0)

    actions_by_date: dict[str, dict[str, CorporateAction]] = {}
    for _ca_code, _ca_map in prepared.corporate_actions.items():
        if _ca_code in item_map and _ca_map:
            for _ex_dt, _act in _ca_map.items():
                actions_by_date.setdefault(_ex_dt, {})[_ca_code] = _act

    return _AlignedBacktestMatrices(
        code_to_item_idx=code_to_item_idx,
        item_use_regime_arr=item_use_regime_arr,
        code_tiebreak_arr=code_tiebreak_arr,
        unique_bms=unique_bms,
        item_bm_idx_arr=item_bm_idx_arr,
        pos_idx_mat=pos_idx_mat,
        raw_close_mat=raw_close_mat,
        adj_close_mat=adj_close_mat,
        ma20_filled_mat=ma20_filled_mat,
        ma60_filled_mat=ma60_filled_mat,
        score_mat=score_mat,
        adv20_mat=adv20_mat,
        base_buy_mat=base_buy_mat,
        base_sell_mat=base_sell_mat,
        pretrade_static_ok_mat=pretrade_static_ok_mat,
        pit_susp_mat=pit_susp_mat,
        valid_bar_mat=valid_bar_mat,
        enough_hist_mat=enough_hist_mat,
        eff_score_mat=eff_score_mat,
        actions_by_date=actions_by_date,
    )


def _evaluate_day_style_regimes(
    *,
    t: str,
    day_profile: RiskProfile,
    style_bm_items: list[tuple[str, _BenchArrays]],
    benchmark_code: str,
    style_weights: dict[str, float] | None,
    weighted_style_pairs: list[tuple[str, float]],
    day_b20: float | None,
    day_b60: float | None,
    day_b20_chg5: float | None,
    enable_continuous_reg: bool,
    enable_asym_reg: bool,
    enable_composite_reg: bool,
    composite_reg_weights: Any,
    downside_damper_only: bool,
    deep_bear_min_exp: float,
) -> tuple[dict[str, RegimeStatus], dict[str, bool], RegimeStatus]:
    """Fast O(log T) style regime evaluation from precomputed _BenchArrays + causal market breadth."""
    style_regimes: dict[str, RegimeStatus] = {}
    style_has_slice: dict[str, bool] = {}
    reg_exp_map = day_profile.regime_exposure
    reg_buy_map = day_profile.regime_buy_threshold
    neutral_exp = float(reg_exp_map.get(MarketRegime.NEUTRAL.value, 0.70))
    neutral_buy = float(reg_buy_map.get(MarketRegime.NEUTRAL.value, 64.0))
    min_exp_prof = float(getattr(day_profile, "min_exposure", reg_exp_map.get("BEAR", 0.20)))
    max_exp_prof = float(getattr(day_profile, "max_exposure", reg_exp_map.get("BULL", 1.00)))
    bull_th_prof = float(reg_buy_map.get(MarketRegime.BULL.value, 60.0))
    bear_th_prof = float(reg_buy_map.get(MarketRegime.BEAR.value, 70.0))
    crash_th_prof = float(reg_buy_map.get(MarketRegime.CRASH.value, 999.0))
    crash_exp_prof = float(reg_exp_map.get(MarketRegime.CRASH.value, min_exp_prof))

    for bm_code, bm_arr in style_bm_items:
        bm_dates = bm_arr.dates
        bm_pos = (bisect_right(bm_dates, t) - 1) if bm_dates else -1
        if bm_pos < 0:
            style_has_slice[bm_code] = False
            style_regimes[bm_code] = RegimeStatus.model_construct(
                trade_date="",
                benchmark_code=bm_code,
                regime=MarketRegime.NEUTRAL,
                close=0.0,
                ma20=0.0,
                ma60=0.0,
                ret_10d=0.0,
                ret_20d=0.0,
                max_total_exposure=neutral_exp,
                buy_threshold=neutral_buy,
                summary="",
                breadth_ma20=day_b20,
                breadth_ma60=day_b60,
                continuous_score=0.5,
            )
        else:
            style_has_slice[bm_code] = True
            bm_c = float(bm_arr.close[bm_pos])
            bm_m20 = float(bm_arr.ma20[bm_pos])
            bm_m60 = float(bm_arr.ma60[bm_pos])
            bm_m120_raw = float(bm_arr.ma120[bm_pos])
            bm_m250_raw = float(bm_arr.ma250[bm_pos])
            bm_m120 = bm_m120_raw if math.isfinite(bm_m120_raw) else None
            bm_m250 = bm_m250_raw if math.isfinite(bm_m250_raw) else None
            bm_sl = float(bm_arr.ma20_slope5[bm_pos])
            bm_r5 = float(bm_arr.ret_5d[bm_pos])
            bm_r10 = float(bm_arr.ret_10d[bm_pos])
            bm_r20 = float(bm_arr.ret_20d[bm_pos])
            bm_vr = float(bm_arr.vol_20d_ratio[bm_pos])
            if enable_continuous_reg and bm_arr.indicators_ready[bm_pos]:
                reg_enum, reg_exp, reg_buy, cont_sc, _, _ = resolve_continuous_regime_state(
                    close=bm_c,
                    ma20=bm_m20,
                    ma60=bm_m60,
                    ma20_slope5=bm_sl,
                    ret_10d=bm_r10,
                    ret_20d=bm_r20,
                    min_exposure=min_exp_prof,
                    max_exposure=max_exp_prof,
                    bull_buy_threshold=bull_th_prof,
                    bear_buy_threshold=bear_th_prof,
                    crash_exposure=crash_exp_prof,
                    crash_buy_threshold=crash_th_prof,
                    breadth_ma20=day_b20,
                    breadth_ma60=day_b60,
                    vol_ratio_20_120=bm_vr,
                    ma120=bm_m120,
                    ma250=bm_m250,
                    ret_5d=bm_r5,
                    breadth_ma20_chg5=day_b20_chg5,
                    enable_asymmetric=enable_asym_reg,
                    downside_vol_damper_only=downside_damper_only,
                    deep_bear_min_exposure=deep_bear_min_exp,
                )
            else:
                reg_enum = bm_arr.regimes[bm_pos]
                reg_exp = float(reg_exp_map.get(reg_enum.value, 0.70))
                reg_buy = float(reg_buy_map.get(reg_enum.value, 64.0))
                cont_sc = 0.5

            style_regimes[bm_code] = RegimeStatus.model_construct(
                trade_date=bm_dates[bm_pos],
                benchmark_code=bm_code,
                regime=reg_enum,
                close=round(bm_c, 4),
                ma20=round(bm_m20, 4),
                ma60=round(bm_m60, 4),
                ret_10d=round(bm_r10, 6),
                ret_20d=round(bm_r20, 6),
                max_total_exposure=reg_exp,
                buy_threshold=reg_buy,
                summary="",
                breadth_ma20=day_b20,
                breadth_ma60=day_b60,
                continuous_score=round(cont_sc, 4),
            )

    primary_regime = style_regimes.get(benchmark_code)
    if primary_regime is None:
        primary_regime = RegimeStatus.model_construct(
            trade_date="",
            benchmark_code=benchmark_code,
            regime=MarketRegime.NEUTRAL,
            close=0.0,
            ma20=0.0,
            ma60=0.0,
            ret_10d=0.0,
            ret_20d=0.0,
            max_total_exposure=neutral_exp,
            buy_threshold=neutral_buy,
            summary="",
        )
        style_regimes[benchmark_code] = primary_regime

    if enable_composite_reg:
        regime = blend_composite_regime(
            style_regimes=style_regimes,
            primary_benchmark=benchmark_code,
            profile=day_profile,
            composite_weights=composite_reg_weights,
            fallback_style_weights=style_weights,
        )
    else:
        blended_exp = primary_regime.max_total_exposure
        if style_weights:
            w_num = 0.0
            w_den = 0.0
            for k, w_val in weighted_style_pairs:
                st_r = style_regimes.get(k)
                if st_r is not None:
                    w_num += st_r.max_total_exposure * w_val
                    w_den += w_val
            if w_den > 0.0:
                blended_exp = w_num / w_den
            elif style_regimes:
                blended_exp = sum(r.max_total_exposure for r in style_regimes.values()) / len(
                    style_regimes
                )
        elif style_regimes:
            blended_exp = sum(r.max_total_exposure for r in style_regimes.values()) / len(
                style_regimes
            )

        regime = primary_regime.model_copy(update={"max_total_exposure": round(blended_exp, 4)})

    return style_regimes, style_has_slice, regime


def _compute_local_corr_cov(
    *,
    need_corr: bool,
    need_cov: bool,
    pos_in_all: int,
    eff_config: AppConfig,
    valid_eq_count_pos: int,
    positions: dict[str, Position],
    valid_bar_row: np.ndarray,
    eff_score_row: np.ndarray,
    code_tiebreak_arr: np.ndarray,
    items: list[WatchlistItem],
    code_to_col: dict[str, int],
    prepared: _PreparedBacktestData,
    corr_lookback: int,
    corr_min_obs: int,
    vol_lookback: int,
    vol_min_obs: int,
) -> tuple[pd.DataFrame | None, pd.DataFrame | None]:
    """Compute causal local correlation and Ledoit-Wolf shrunk covariance matrices for active focus set."""
    corr_df: pd.DataFrame | None = None
    cov_df: pd.DataFrame | None = None

    local_top_k = resolve_local_cov_top_k(eff_config, valid_eq_count_pos)
    local_focus = set(positions.keys())
    if local_top_k > 0:
        v_all_idx = np.flatnonzero(valid_bar_row)
        n_v_all = len(v_all_idx)
        if n_v_all > 0:
            if n_v_all <= local_top_k:
                top_idx = v_all_idx
            else:
                v_scores = eff_score_row[v_all_idx]
                neg_scores = -v_scores
                kth_val = float(np.partition(neg_scores, local_top_k - 1)[local_top_k - 1])
                cand_mask = neg_scores <= kth_val
                cand_idx = v_all_idx[cand_mask]
                if len(cand_idx) == local_top_k:
                    top_idx = cand_idx
                else:
                    c_order = np.lexsort((code_tiebreak_arr[cand_idx], -eff_score_row[cand_idx]))
                    top_idx = cand_idx[c_order[:local_top_k]]
            for ti in top_idx:
                local_focus.add(items[int(ti)].code)

    local_cols = sorted(code_to_col[c] for c in local_focus if c in code_to_col)
    local_codes = [prepared.item_codes[idx] for idx in local_cols]

    if need_corr and len(local_codes) >= 2:
        start_row = max(0, pos_in_all + 1 - corr_lookback)
        ret_window = prepared.return_matrix[start_row : pos_in_all + 1, local_cols]
        if ret_window.shape[0] >= corr_min_obs:
            corr_candidate = compute_corr_from_returns(
                ret_window,
                local_codes,
                min_obs=corr_min_obs,
            )
            if not corr_candidate.empty and len(corr_candidate.columns) >= 2:
                corr_df = corr_candidate

    if need_cov and len(local_codes) >= 1:
        start_row = max(0, pos_in_all + 1 - vol_lookback)
        ret_window = prepared.return_matrix[start_row : pos_in_all + 1, local_cols]
        if ret_window.shape[0] >= vol_min_obs:
            cov_candidate, _ = compute_shrunk_cov_from_returns(
                ret_window,
                local_codes,
                min_obs=vol_min_obs,
            )
            if not cov_candidate.empty:
                cov_df = cov_candidate

    return corr_df, cov_df


def _assemble_backtest_result(
    *,
    calendar: list[str],
    items: list[WatchlistItem],
    prepared: _PreparedBacktestData,
    equity_curve: list[dict[str, Any]],
    trades: list[TradeRecord],
    risk_events: list[RiskEventRecord],
    fast_pretrade_days: list[tuple[int, np.ndarray, float]],
    initial_capital: float,
    fill_mode: str,
    profile_name: str,
    eff_scoring_mode: str,
    total_dividend_tax: float,
    missed_sell_count: int,
    carried_sell_filled_count: int,
    carried_sell_expired_count: int,
    partial_fill_count: int,
    volume_capped_count: int,
    delisted_forced_exit_count: int,
    long_suspended_position_days: int,
    eff_delist_haircut: float,
    eff_long_susp_days: int,
) -> BacktestResult:
    """Compute post-loop metrics, IS/OOS splits, regime/stress/risk attribution, and BacktestResult."""
    first_pt = equity_curve[0]
    last_pt = equity_curve[-1]
    bench_ret = (
        (last_pt["benchmark_nav"] / first_pt["benchmark_nav"]) - 1.0
        if first_pt["benchmark_nav"] > 0.0
        else 0.0
    )
    bh_ret = (
        (last_pt["buy_hold_nav"] / first_pt["buy_hold_nav"]) - 1.0
        if first_pt["buy_hold_nav"] > 0.0
        else 0.0
    )
    ma20_ret = (
        (last_pt["ma20_nav"] / first_pt["ma20_nav"]) - 1.0
        if first_pt["ma20_nav"] > 0.0
        else 0.0
    )

    metrics = compute_backtest_metrics(
        equity_curve=equity_curve,
        trades=trades,
        initial_capital=initial_capital,
        benchmark_return=bench_ret,
        buy_and_hold_return=bh_ret,
        ma20_baseline_return=ma20_ret,
        corporate_actions_by_code=prepared.corporate_actions,
    ).model_copy(
        update={
            "total_dividend_tax": round(total_dividend_tax, 2),
            "missed_sell_count": int(missed_sell_count),
            "carried_sell_filled_count": int(carried_sell_filled_count),
            "carried_sell_expired_count": int(carried_sell_expired_count),
            "partial_fill_count": int(partial_fill_count),
            "volume_capped_count": int(volume_capped_count),
            "delisted_forced_exit_count": int(delisted_forced_exit_count),
            "long_suspended_position_days": int(long_suspended_position_days),
            "valuation_assumption_note": (
                f"退市清算压力情景(折价{eff_delist_haircut:.0%})；停牌按末次收盘价估值(超{eff_long_susp_days}日计入长期停牌统计)"
                if eff_delist_haircut > 0.0
                else f"常规估值：停牌/退市按末次已知收盘价估值(超{eff_long_susp_days}日计入长期停牌统计)"
            ),
        }
    )

    in_sample_metrics: BacktestMetrics | None = None
    out_of_sample_metrics: BacktestMetrics | None = None
    if len(equity_curve) >= 60:
        split_idx = int(len(equity_curve) * 0.6)
        in_sample_metrics, out_of_sample_metrics = _compute_is_oos_metrics(
            equity_curve=equity_curve,
            trades=trades,
            initial_capital=initial_capital,
            split_idx=split_idx,
            corporate_actions=prepared.corporate_actions,
        )

    regime_breakdown = compute_regime_breakdown(equity_curve)
    stress_scenarios = compute_stress_scenarios(equity_curve)
    extra_risk_stats = (
        _compute_fast_pretrade_stats(
            fast_pretrade_days,
            calendar,
            items,
            prepared.preindexed_risk_bars,
            horizon_days=10,
        )
        if fast_pretrade_days
        else None
    )
    risk_attribution = compute_risk_attribution(
        events=risk_events,
        bars_by_code=prepared.symbol_dfs,
        calendar=calendar,
        horizon_days=10,
        preindexed_bars=prepared.preindexed_risk_bars or None,
        extra_rule_stats=extra_risk_stats,
    )

    if fill_mode == "next_vwap":
        execution_bias_note = "next_vwap 模式采用次日全日成交均价近似（amount/(volume*100)），严格因果但不可等同于 14:35–14:50 分钟级可执行 VWAP。"
    else:
        execution_bias_note = ""
    return BacktestResult(
        start_date=calendar[0],
        end_date=calendar[-1],
        initial_capital=initial_capital,
        fill_mode=fill_mode,
        profile_name=profile_name,
        scoring_mode=eff_scoring_mode,
        metrics=metrics,
        equity_curve=equity_curve,
        trades=trades,
        in_sample_metrics=in_sample_metrics,
        out_of_sample_metrics=out_of_sample_metrics,
        regime_breakdown=regime_breakdown,
        stress_scenarios=stress_scenarios,
        risk_attribution=risk_attribution,
        execution_bias_note=execution_bias_note,
    )
