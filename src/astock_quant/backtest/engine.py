from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import inspect
import math
import multiprocessing
import os
import sys
import threading
from bisect import bisect_left, bisect_right
from itertools import repeat
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd

from astock_quant.backtest.metrics import (
    compute_backtest_metrics,
    compute_breakeven_slippage_mult,
    compute_regime_breakdown,
    compute_risk_attribution,
    compute_stress_scenarios,
    evaluate_l1_l2_gate,
    evaluate_l3_gate,
    index_bars_for_risk_attribution,
)
from astock_quant.config import AppConfig, FeeConfig, RiskProfile
from astock_quant.core.stats import compute_deflated_sharpe_ratio, compute_return_moments
from astock_quant.data.corporate_actions import (

    calc_ex_reference_price,
    infer_corporate_actions_from_bars,
    merge_corporate_actions,
)
from astock_quant.data.symbol import (
    calc_limit_prices,
    compute_style_weights,
    default_limit_pct,
    default_style_benchmark,
    infer_board,
    infer_price_tick,
    normalize_code,
    MAIN_ST_10PCT_EFFECTIVE_DATE,
    resolve_lot_rule,
    resolve_pit_limit_pct,
    resolve_pit_limit_pct_fast,
    resolve_slippage_rate,
    round_buy_shares,
    round_sell_shares,
)
from astock_quant.models import (
    AccountSummary,
    AssetType,
    BacktestMetrics,
    BacktestResult,
    CorporateAction,
    ExecutionGapComparison,
    ExecutionGapRow,
    InstrumentMeta,
    L3RobustnessResult,
    LayeredBacktestLayer,
    LayeredBacktestResult,
    MarketRegime,
    OrderPlan,
    OrderSide,
    Position,
    RegimeStatus,
    RiskEventRecord,
    SecurityStatusRecord,
    SignalAction,
    SlippageStressPoint,
    StopLossCooldown,
    TradeRecord,
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.portfolio.allocator import allocate_orders
from astock_quant.portfolio.fees import calculate_fees, max_affordable_shares
from astock_quant.portfolio.fill_kernel import apply_fill
from astock_quant.portfolio.risk_model import (
    compute_corr_from_returns,
    compute_shrunk_cov_from_returns,
    evaluate_drawdown_guard,
    resolve_local_cov_top_k,
)
from astock_quant.strategy.indicators import compute_indicators
from astock_quant.strategy.pipeline import DecisionPipeline
from astock_quant.strategy.rebalance import (
    resolve_rebalance_day_backtest,
    should_trigger_right_side_refill,
)
from astock_quant.strategy.regime import (
    blend_composite_regime,
    compute_market_breadth_series,
    resolve_continuous_regime_state,
)
from astock_quant.strategy.risk_rules import (
    compute_hard_stop_price,
    compute_trailing_stop_price,
    evaluate_limit_tradability,
    evaluate_position_stops,
)
from astock_quant.strategy.scorer import decide_action
from astock_quant.core.utils import (
    parse_iso_date as _parse_iso_date,
    safe_bool as _safe_bool,
    safe_float as _safe_float,
)

_LIMIT_TOLERANCE = 0.002

_FORK_RUNNER: Any = None
_FORK_TASKS: list[tuple[Any, ...]] | None = None


def _fork_dispatch(task_idx: int) -> Any:
    assert _FORK_RUNNER is not None and _FORK_TASKS is not None
    return _FORK_RUNNER(*_FORK_TASKS[task_idx])


def _run_parallel_backtests(
    fn: Any,
    tasks: list[tuple[Any, ...]],
    max_workers: int,
) -> list[Any]:
    """Run independent backtest variants in parallel.

    Uses POSIX fork copy-on-write ProcessPoolExecutor (bypassing GIL with zero
    serialization of _PreparedBacktestData) when single-threaded and LightGBM
    is not loaded; falls back cleanly to ThreadPoolExecutor otherwise.
    """
    if not tasks:
        return []
    eff_workers = max(1, min(len(tasks), int(max_workers)))
    if eff_workers == 1 or len(tasks) == 1:
        return [fn(*t) for t in tasks]

    global _FORK_RUNNER, _FORK_TASKS
    can_fork = (
        os.name == "posix"
        and threading.active_count() == 1
        and "lightgbm" not in sys.modules
        and _FORK_RUNNER is None
    )
    if can_fork:
        _FORK_RUNNER = fn
        _FORK_TASKS = tasks
        try:
            ctx = multiprocessing.get_context("fork")
            with ProcessPoolExecutor(max_workers=eff_workers, mp_context=ctx) as pool:
                futs = [pool.submit(_fork_dispatch, i) for i in range(len(tasks))]
                return [f.result() for f in futs]
        except Exception:
            pass
        finally:
            _FORK_RUNNER = None
            _FORK_TASKS = None

    with ThreadPoolExecutor(max_workers=eff_workers) as pool:
        futs = [pool.submit(fn, *t) for t in tasks]
        return [f.result() for f in futs]


def _prepare_indicator_df(df: pd.DataFrame | None) -> pd.DataFrame:
    """Sort by trade_date, deduplicate, and compute strictly causal indicators once."""
    if df is None or df.empty:
        return pd.DataFrame()
    work = df.copy()
    work["trade_date"] = work["trade_date"].astype(str)
    work = (
        work.sort_values("trade_date", kind="mergesort")
        .drop_duplicates(subset=["trade_date"], keep="last")
        .reset_index(drop=True)
    )
    return compute_indicators(work)



from pandas._libs.window.aggregations import roll_mean as _pd_roll_mean


def _prepare_backtest_symbol_fast(
    df: pd.DataFrame | None,
) -> tuple[pd.DataFrame, np.ndarray, np.ndarray, np.ndarray]:
    """Sort/deduplicate by trade_date without copying clean DataFrames and compute ma20/ma60/atr_raw."""
    empty_f = np.empty(0, dtype=float)
    if df is None or df.empty:
        return pd.DataFrame(), empty_f, empty_f, empty_f
    td = df["trade_date"]
    td_is_str = td.dtype == object or isinstance(td.dtype, pd.StringDtype)
    is_clean = (
        td_is_str
        and (bool(df.attrs.get("_bars_sorted_unique")) or (td.is_monotonic_increasing and td.is_unique))
        and isinstance(df.index, pd.RangeIndex)
        and df.index.start == 0
        and df.index.step == 1
    )
    if is_clean:
        work = df
    else:
        work = df.copy()
        if not td_is_str:
            work["trade_date"] = work["trade_date"].astype(str)
        if not (work["trade_date"].is_monotonic_increasing and work["trade_date"].is_unique):
            work = (
                work.sort_values("trade_date", kind="mergesort")
                .drop_duplicates(subset=["trade_date"], keep="last")
                .reset_index(drop=True)
            )
        elif not isinstance(work.index, pd.RangeIndex) or work.index.start != 0 or work.index.step != 1:
            work = work.reset_index(drop=True)

    n = len(work)
    if n == 0:
        return work, empty_f, empty_f, empty_f

    close = np.ascontiguousarray(work["adj_close"].to_numpy(dtype=np.float64, copy=False))
    high = work["adj_high"].to_numpy(dtype=np.float64, copy=False)
    low = work["adj_low"].to_numpy(dtype=np.float64, copy=False)

    end_idx = np.arange(1, n + 1, dtype=np.int64)
    start20 = np.maximum(0, end_idx - 20)
    start60 = np.maximum(0, end_idx - 60)
    ma20 = _pd_roll_mean(close, start20, end_idx, 20)
    ma60 = _pd_roll_mean(close, start60, end_idx, 30)

    hl = np.abs(high - low)
    tr = hl.copy()
    if n > 1:
        prev_c = close[:-1]
        hc = np.abs(high[1:] - prev_c)
        lc = np.abs(low[1:] - prev_c)
        tr[1:] = np.fmax(hl[1:], np.fmax(hc, lc))

    atr14 = (
        pd.Series(tr)
        .ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False)
        .mean()
        .to_numpy(dtype=float)
    )

    if "adj_factor" in work.columns:
        adj_factor = work["adj_factor"].to_numpy(dtype=float, copy=False)
    elif "raw_close" in work.columns:
        rc = work["raw_close"].to_numpy(dtype=float, copy=False)
        with np.errstate(divide="ignore", invalid="ignore"):
            adj_factor = np.where(rc != 0.0, close / rc, np.nan)
    else:
        adj_factor = np.ones(n, dtype=float)

    with np.errstate(divide="ignore", invalid="ignore"):
        atr_raw = np.where(adj_factor != 0.0, atr14 / adj_factor, np.nan)

    return work, ma20, ma60, atr_raw


def _prepare_backtest_symbol_df(df: pd.DataFrame | None) -> pd.DataFrame:
    """Sort/deduplicate by trade_date and compute ONLY ma20 & atr_raw needed by BacktestEngine.

    Exact numerical match to indicators.compute_indicators() for ma20 and atr_raw, while avoiding
    38 unused indicators (including O(N*60) rolling rank/skew) per symbol.
    """
    work, ma20, ma60, atr_raw = _prepare_backtest_symbol_fast(df)
    if work.empty:
        return pd.DataFrame()
    out = work.copy()
    out["ma20"] = ma20
    out["ma60"] = ma60
    out["atr_raw"] = atr_raw
    return out


def _is_row_suspended(row: pd.Series) -> bool:
    volume = _safe_float(row.get("volume"), 0.0)
    return _safe_bool(row.get("is_suspended", False)) or volume <= 0.0


def _is_limit_up(
    price: float,
    prev_raw_close: float,
    limit_pct: float,
    asset_type: AssetType = AssetType.STOCK,
    price_tick: float | None = None,
) -> bool:
    if prev_raw_close <= 0.0 or price <= 0.0:
        return False
    hit_up, _, up_px, _ = evaluate_limit_tradability(
        raw_close=price,
        prev_ref_close=prev_raw_close,
        limit_pct=limit_pct,
        asset_type=asset_type,
        price_tick=price_tick,
    )
    if up_px > 0.0:
        return hit_up
    return price >= prev_raw_close * (1.0 + limit_pct - _LIMIT_TOLERANCE)


def _is_limit_down(
    price: float,
    prev_raw_close: float,
    limit_pct: float,
    asset_type: AssetType = AssetType.STOCK,
    price_tick: float | None = None,
) -> bool:
    if prev_raw_close <= 0.0 or price <= 0.0:
        return False
    _, hit_down, _, down_px = evaluate_limit_tradability(
        raw_close=price,
        prev_ref_close=prev_raw_close,
        limit_pct=limit_pct,
        asset_type=asset_type,
        price_tick=price_tick,
    )
    if down_px > 0.0:
        return hit_down
    return price <= prev_raw_close * (1.0 - limit_pct + _LIMIT_TOLERANCE)


def _one_way_cost_rate(
    asset_type: AssetType,
    side: OrderSide,
    fee_config: FeeConfig,
    slippage_rate: float,
) -> float:
    if asset_type == AssetType.STOCK:
        fee_rate = fee_config.stock_commission_rate + fee_config.stock_transfer_fee_rate
        if side == OrderSide.SELL:
            fee_rate += fee_config.stock_stamp_duty_rate
    elif asset_type == AssetType.ETF:
        fee_rate = fee_config.etf_commission_rate
    else:
        fee_rate = 0.0
    return max(0.0, slippage_rate + fee_rate)


def _infer_actions_map(code: str, df: pd.DataFrame) -> dict[str, CorporateAction]:
    if df is None or df.empty:
        return {}
    try:
        res = infer_corporate_actions_from_bars(df, code=code)
    except TypeError:
        try:
            res = infer_corporate_actions_from_bars(code, df)
        except TypeError:
            res = infer_corporate_actions_from_bars(df)
    if isinstance(res, dict):
        return {str(k): v for k, v in res.items()}
    return {str(a.ex_date): a for a in res}


def _merge_actions_map(
    inferred: dict[str, CorporateAction],
    explicit: dict[str, CorporateAction] | None,
) -> dict[str, CorporateAction]:
    if not explicit:
        return dict(inferred)
    sig = inspect.signature(merge_corporate_actions)
    params = list(sig.parameters.values())
    try:
        if len(params) >= 2 and params[0].name in ("explicit", "manual", "provider", "primary"):
            res = merge_corporate_actions(explicit, inferred)
        else:
            res = merge_corporate_actions(inferred, explicit)
    except (TypeError, AttributeError):
        res = merge_corporate_actions(list(inferred.values()), list(explicit.values()))
    if isinstance(res, dict):
        return {str(k): v for k, v in res.items()}
    return {str(a.ex_date): a for a in res}


def _to_float_array(df: pd.DataFrame, col: str) -> np.ndarray:
    n = len(df)
    if n == 0:
        return np.full(0, np.nan, dtype=float)
    try:
        loc = df.columns.get_loc(col)
    except KeyError:
        return np.full(n, np.nan, dtype=float)
    if isinstance(loc, (int, np.integer)):
        raw = df._get_column_array(int(loc))
        if isinstance(raw, np.ndarray) and raw.dtype.kind in ("f", "i", "u"):
            return raw.astype(np.float64, copy=False)
    s = df[col]
    if pd.api.types.is_numeric_dtype(s.dtype):
        return s.to_numpy(dtype=float, copy=False)
    return pd.to_numeric(s, errors="coerce").to_numpy(dtype=float, copy=False)


def _to_bool_array(df: pd.DataFrame, col: str) -> np.ndarray:
    n = len(df)
    if n == 0:
        return np.zeros(0, dtype=bool)
    try:
        loc = df.columns.get_loc(col)
    except KeyError:
        return np.zeros(n, dtype=bool)
    if isinstance(loc, (int, np.integer)):
        raw = df._get_column_array(int(loc))
        if isinstance(raw, np.ndarray):
            if raw.dtype == np.bool_:
                return raw
            if raw.dtype.kind in ("f", "i", "u"):
                vals = raw.astype(np.float64, copy=False)
                return np.isfinite(vals) & (vals != 0.0)
    s = df[col]
    dt = s.dtype
    if dt == bool or dt == np.bool_:
        return s.to_numpy(dtype=bool, copy=False)
    if pd.api.types.is_numeric_dtype(dt):
        vals = s.to_numpy(dtype=float, copy=False)
        return np.isfinite(vals) & (vals != 0.0)
    vals = s.to_numpy()
    out = np.zeros(n, dtype=bool)
    for i, v in enumerate(vals):
        out[i] = _safe_bool(v)
    return out



@dataclass(slots=True)
class _SymbolArrays:
    dates: list[str]
    date_to_pos: dict[str, int]
    raw_open_or_close: np.ndarray
    raw_high_for_open: np.ndarray
    raw_low_for_open: np.ndarray
    raw_close: np.ndarray
    raw_high_for_risk: np.ndarray
    raw_low_for_risk: np.ndarray
    adj_open_or_close: np.ndarray
    adj_close: np.ndarray
    ma20: np.ndarray
    ma20_filled: np.ndarray
    ma60_filled: np.ndarray
    atr_raw: np.ndarray
    is_exec_suspended: np.ndarray
    is_risk_suspended: np.ndarray
    adv20: np.ndarray
    price_anomaly: np.ndarray
    prev_ref_close: np.ndarray
    prev_raw_close_ex: np.ndarray
    volume_shares: np.ndarray
    raw_vwap: np.ndarray


@dataclass(slots=True)
class _BenchArrays:
    dates: list[str]
    close: np.ndarray
    ma20: np.ndarray
    ma60: np.ndarray
    ma120: np.ndarray
    ma250: np.ndarray
    ma20_slope5: np.ndarray
    ret_5d: np.ndarray
    ret_10d: np.ndarray
    ret_20d: np.ndarray
    ret_20d_aligned: np.ndarray
    vol_20d_ratio: np.ndarray
    indicators_ready: np.ndarray
    regimes: list[MarketRegime]


@dataclass(slots=True)
class _FastRisk:
    can_buy_today: bool
    can_sell_today: bool
    hard_stop_triggered: bool = False
    trailing_stop_triggered: bool = False
    time_stop_triggered: bool = False
    trailing_activated: bool = False
    pretrade_blocked: bool = False
    hard_stop_price: float | None = None
    trailing_stop_price: float | None = None
    warnings: tuple[str, ...] = ()
    block_reasons: tuple[str, ...] = ()


@dataclass(slots=True)
class _FastBreakdown:
    reasons: tuple[str, ...] = ()


@dataclass(slots=True)
class _FastSignal:
    code: str
    name: str
    asset_type: AssetType
    trade_date: str
    price: float
    action: SignalAction
    score: float
    breakdown: _FastBreakdown
    risk: _FastRisk
    atr_raw: float
    use_market_regime: bool
    benchmark_code: str
    next_buy_trigger_price: float | None = None
    next_sell_trigger_price: float | None = None


def _build_symbol_arrays(
    df: pd.DataFrame,
    dates: list[str],
    date_to_pos: dict[str, int],
    ca_map: dict[str, CorporateAction],
    limit_pct: float,
    ma20_in: np.ndarray | None = None,
    ma60_in: np.ndarray | None = None,
    atr_raw_in: np.ndarray | None = None,
) -> _SymbolArrays:
    n = len(df)
    if n == 0:
        empty_f = np.empty(0, dtype=float)
        empty_b = np.empty(0, dtype=bool)
        return _SymbolArrays(
            dates=dates,
            date_to_pos=date_to_pos,
            raw_open_or_close=empty_f,
            raw_high_for_open=empty_f,
            raw_low_for_open=empty_f,
            raw_close=empty_f,
            raw_high_for_risk=empty_f,
            raw_low_for_risk=empty_f,
            adj_open_or_close=empty_f,
            adj_close=empty_f,
            ma20=empty_f,
            ma20_filled=empty_f,
            ma60_filled=empty_f,
            atr_raw=empty_f,
            is_exec_suspended=empty_b,
            is_risk_suspended=empty_b,
            adv20=empty_f,
            price_anomaly=empty_b,
            prev_ref_close=empty_f,
            prev_raw_close_ex=empty_f,
            volume_shares=empty_f,
            raw_vwap=empty_f,
        )

    rc_raw = _to_float_array(df, "raw_close")
    ac_raw = _to_float_array(df, "adj_close")
    ro_raw = _to_float_array(df, "raw_open")
    rh_raw = _to_float_array(df, "raw_high")
    rl_raw = _to_float_array(df, "raw_low")
    ao_raw = _to_float_array(df, "adj_open")
    vol_raw = _to_float_array(df, "volume")
    ma20_raw = ma20_in if ma20_in is not None else _to_float_array(df, "ma20")
    ma60_raw = (
        ma60_in
        if ma60_in is not None
        else (_to_float_array(df, "ma60") if "ma60" in df.columns else np.full(n, np.nan, dtype=float))
    )
    atr_raw_raw = atr_raw_in if atr_raw_in is not None else _to_float_array(df, "atr_raw")
    susp_bool = _to_bool_array(df, "is_suspended")

    raw_close = np.where(np.isfinite(rc_raw), rc_raw, 0.0)
    adj_close = np.where(np.isfinite(ac_raw), ac_raw, 0.0)

    raw_open_or_close = np.where(np.isfinite(ro_raw), ro_raw, raw_close)
    raw_high_for_open = np.where(np.isfinite(rh_raw), rh_raw, raw_open_or_close)
    raw_low_for_open = np.where(np.isfinite(rl_raw), rl_raw, raw_open_or_close)

    raw_high_for_risk = np.where(np.isfinite(rh_raw), rh_raw, raw_close)
    raw_low_for_risk = np.where(np.isfinite(rl_raw), rl_raw, raw_close)

    adj_open_or_close = np.where(np.isfinite(ao_raw), ao_raw, adj_close)
    ma20_filled = np.where(np.isfinite(ma20_raw), ma20_raw, adj_close)
    ma60_filled = np.where(np.isfinite(ma60_raw), ma60_raw, adj_close)
    atr_raw = np.where(np.isfinite(atr_raw_raw) & (atr_raw_raw > 0.0), atr_raw_raw, 0.0)

    volume = np.where(np.isfinite(vol_raw), vol_raw, 0.0)
    is_exec_suspended = susp_bool | (volume <= 0.0)
    is_risk_suspended = susp_bool | ((volume <= 0.0) & (raw_high_for_risk == raw_low_for_risk))

    # Exact causal ADV20 matching pretrade_gate.py:151-194 (vectorized cumsum)
    adv20 = np.zeros(n, dtype=float)
    cols = df.columns
    if "amount" in cols:
        amt_raw = _to_float_array(df, "amount")
        has_ohlcv_susp = ("volume" in cols) and ("raw_high" in cols) and ("raw_low" in cols)
        if has_ohlcv_susp:
            rh_zero = np.where(np.isfinite(rh_raw), rh_raw, 0.0)
            rl_zero = np.where(np.isfinite(rl_raw), rl_raw, 0.0)
            skip = susp_bool | ((volume <= 0.0) & (rh_zero == rl_zero))
        else:
            skip = susp_bool
        keep = ~skip
        if np.any(keep):
            a_keep = amt_raw[keep]
            fin_k = np.isfinite(a_keep)
            vals_k = np.where(fin_k, a_keep, 0.0)
            m = len(a_keep)
            csum_k = np.empty(m + 1, dtype=float)
            csum_k[0] = 0.0
            np.cumsum(vals_k, out=csum_k[1:])
            ccnt_k = np.empty(m + 1, dtype=np.int32)
            ccnt_k[0] = 0
            np.cumsum(fin_k, out=ccnt_k[1:])
            lo_idx = np.maximum(0, np.arange(1, m + 1, dtype=np.int32) - 20)
            w_sum = csum_k[1:] - csum_k[lo_idx]
            w_cnt = ccnt_k[1:] - ccnt_k[lo_idx]
            adv_keep = np.where(w_cnt > 0, np.maximum(0.0, w_sum / np.where(w_cnt > 0, w_cnt, 1)), 0.0)
            keep_cnt = np.cumsum(keep)
            has_k = keep_cnt > 0
            adv20[has_k] = adv_keep[keep_cnt[has_k] - 1]

    # Exact causal price_anomaly and ex-rights reference closes (vectorized + sparse CA patch)
    price_anomaly = np.zeros(n, dtype=bool)
    prev_ref_close = np.zeros(n, dtype=float)
    prev_raw_close_ex = np.zeros(n, dtype=float)
    limit_guard = float(limit_pct) + 0.02

    if n > 1:
        prev_rc = raw_close[:-1]
        cur_rc = raw_close[1:]
        prev_ref_close[1:] = prev_rc
        prev_raw_close_ex[1:] = prev_rc
        pos_mask = (prev_rc > 0.0) & (cur_rc > 0.0)
        with np.errstate(divide="ignore", invalid="ignore"):
            price_anomaly[1:] = pos_mask & (np.abs(cur_rc / np.where(pos_mask, prev_rc, 1.0) - 1.0) > limit_guard)
        if ca_map:
            for ex_dt, ex_act in ca_map.items():
                i = date_to_pos.get(ex_dt)
                if i is not None and i >= 1:
                    prev_rc_0 = float(raw_close[i - 1])
                    ex_px = calc_ex_reference_price(prev_rc_0, ex_act) if prev_rc_0 > 0.0 else 0.0
                    prev_ref_close[i] = ex_px
                    prev_raw_close_ex[i] = ex_px
                    price_anomaly[i] = False

    # P2-1: daily_bars.volume is normalized in lots (1 lot = 100 shares); full-day VWAP = amount / (volume * 100)
    volume_shares = np.maximum(0.0, volume * 100.0)
    amt_for_vwap = _to_float_array(df, 'amount') if 'amount' in df.columns else np.zeros(n, dtype=float)
    amt_for_vwap = np.where(np.isfinite(amt_for_vwap) & (amt_for_vwap > 0.0), amt_for_vwap, 0.0)
    ohlc4 = (raw_open_or_close + raw_high_for_open + raw_low_for_open + raw_close) * 0.25
    with np.errstate(divide='ignore', invalid='ignore'):
        raw_vwap_calc = np.where(
            (volume_shares > 0.0) & (amt_for_vwap > 0.0),
            amt_for_vwap / volume_shares,
            ohlc4,
        )
    valid_bounds = (raw_low_for_open > 0.0) & (raw_high_for_open >= raw_low_for_open)
    raw_vwap = np.where(
        valid_bounds,
        np.clip(raw_vwap_calc, raw_low_for_open, raw_high_for_open),
        np.where(raw_vwap_calc > 0.0, raw_vwap_calc, raw_close),
    )

    return _SymbolArrays(
        dates=dates,
        date_to_pos=date_to_pos,
        raw_open_or_close=raw_open_or_close,
        raw_high_for_open=raw_high_for_open,
        raw_low_for_open=raw_low_for_open,
        raw_close=raw_close,
        raw_high_for_risk=raw_high_for_risk,
        raw_low_for_risk=raw_low_for_risk,
        adj_open_or_close=adj_open_or_close,
        adj_close=adj_close,
        ma20=ma20_raw,
        ma20_filled=ma20_filled,
        ma60_filled=ma60_filled,
        atr_raw=atr_raw,
        is_exec_suspended=is_exec_suspended,
        is_risk_suspended=is_risk_suspended,
        adv20=adv20,
        price_anomaly=price_anomaly,
        prev_ref_close=prev_ref_close,
        prev_raw_close_ex=prev_raw_close_ex,
        volume_shares=volume_shares,
        raw_vwap=raw_vwap,
    )


def _build_bench_arrays(df: pd.DataFrame, dates: list[str]) -> _BenchArrays:
    n = len(df)
    if n == 0:
        empty_f = np.empty(0, dtype=float)
        empty_b = np.empty(0, dtype=bool)
        return _BenchArrays(
            dates=[],
            close=empty_f,
            ma20=empty_f,
            ma60=empty_f,
            ma120=empty_f,
            ma250=empty_f,
            ma20_slope5=empty_f,
            ret_5d=empty_f,
            ret_10d=empty_f,
            ret_20d=empty_f,
            ret_20d_aligned=empty_f,
            vol_20d_ratio=empty_f,
            indicators_ready=empty_b,
            regimes=[],
        )

    ac_raw = _to_float_array(df, "adj_close")
    rc_raw = _to_float_array(df, "raw_close")
    rc_0 = np.where(np.isfinite(rc_raw), rc_raw, 0.0)
    close = np.where(np.isfinite(ac_raw), ac_raw, rc_0)

    ma20_raw = _to_float_array(df, "ma20")
    ma60_raw = _to_float_array(df, "ma60")
    ma120_raw = _to_float_array(df, "ma120")
    ma250_raw = _to_float_array(df, "ma250")
    slope5_raw = _to_float_array(df, "ma20_slope5")
    ret5_raw = _to_float_array(df, "ret_5d")
    ret10_raw = _to_float_array(df, "ret_10d")
    ret20_raw = _to_float_array(df, "ret_20d")
    ret1_raw = _to_float_array(df, "ret_1d")
    if n >= 60:
        r1_s = pd.Series(ret1_raw)
        v20 = r1_s.rolling(window=20, min_periods=15).std()
        v20_med = v20.rolling(window=120, min_periods=40).median().replace(0.0, np.nan)
        vr = (v20 / v20_med).fillna(1.0).to_numpy(dtype=float)
    else:
        vr = np.ones(n, dtype=float)

    indicators_ready = np.isfinite(ma20_raw) & np.isfinite(ma60_raw)
    ma20 = np.where(indicators_ready, ma20_raw, close)
    ma60 = np.where(indicators_ready, ma60_raw, close)
    ma20_slope5 = np.where(np.isfinite(slope5_raw), slope5_raw, 0.0)
    ret_5d = np.where(np.isfinite(ret5_raw), ret5_raw, 0.0)
    ret_10d = np.where(np.isfinite(ret10_raw), ret10_raw, 0.0)
    ret_20d = np.where(np.isfinite(ret20_raw), ret20_raw, 0.0)

    # Match _aligned_benchmark_ret20 fallback
    ret_20d_aligned = np.full(n, np.nan, dtype=float)
    for i in range(n):
        v = float(ret20_raw[i])
        if math.isfinite(v):
            ret_20d_aligned[i] = v
        elif i >= 20:
            c_cur = float(ac_raw[i]) if math.isfinite(ac_raw[i]) else 0.0
            c_prev = float(ac_raw[i - 20]) if math.isfinite(ac_raw[i - 20]) else 0.0
            if c_cur > 0.0 and c_prev > 0.0:
                ret_20d_aligned[i] = (c_cur / c_prev) - 1.0

    regimes: list[MarketRegime] = []
    for i in range(n):
        if not indicators_ready[i]:
            regimes.append(MarketRegime.NEUTRAL)
            continue
        c_v = float(close[i])
        m20_v = float(ma20[i])
        m60_v = float(ma60[i])
        r10_v = float(ret_10d[i])
        r20_v = float(ret_20d[i])
        sl_v = float(ma20_slope5[i])
        is_bear = (c_v < m20_v) and (m20_v < m60_v)
        if is_bear and (r10_v < -0.06 or r20_v < -0.10):
            regimes.append(MarketRegime.CRASH)
        elif is_bear:
            regimes.append(MarketRegime.BEAR)
        elif (c_v > m20_v) and (m20_v > m60_v) and (sl_v >= 0.0):
            regimes.append(MarketRegime.BULL)
        else:
            regimes.append(MarketRegime.NEUTRAL)

    return _BenchArrays(
        dates=dates,
        close=close,
        ma20=ma20,
        ma60=ma60,
        ma120=ma120_raw,
        ma250=ma250_raw,
        ma20_slope5=ma20_slope5,
        ret_5d=ret_5d,
        ret_10d=ret_10d,
        ret_20d=ret_20d,
        ret_20d_aligned=ret_20d_aligned,
        vol_20d_ratio=vr,
        indicators_ready=indicators_ready,
        regimes=regimes,
    )


@dataclass
class _PreparedBacktestData:
    symbol_dfs: dict[str, pd.DataFrame]
    symbol_date_to_pos: dict[str, dict[str, int]]
    symbol_dates: dict[str, list[str]]
    bench_df: pd.DataFrame
    bench_dates: list[str]
    calendar: list[str]
    style_bench_dfs: dict[str, pd.DataFrame] = field(default_factory=dict)
    style_bench_dates: dict[str, list[str]] = field(default_factory=dict)
    corporate_actions: dict[str, dict[str, CorporateAction]] = field(default_factory=dict)
    item_codes: list[str] = field(default_factory=list)
    all_cal_idx: dict[str, int] = field(default_factory=dict)
    return_matrix: np.ndarray = field(default_factory=lambda: np.empty((0, 0), dtype=float))
    symbol_arrays: dict[str, _SymbolArrays] = field(default_factory=dict)
    bench_arrays: dict[str, _BenchArrays] = field(default_factory=dict)
    item_bm_codes: dict[str, str] = field(default_factory=dict)
    preindexed_risk_bars: dict[str, tuple[list[str], list[float], dict[str, int]]] = field(
        default_factory=dict
    )
    breadth_df: pd.DataFrame = field(default_factory=pd.DataFrame)
    score_cache: dict[tuple[Any, ...], dict[str, np.ndarray]] = field(
        default_factory=dict
    )
    score_cache_lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass(frozen=True)
class _PreparedRunParams:
    """Shared parameters for parallel backtest variant runs."""

    items: list[WatchlistItem]
    prepared: _PreparedBacktestData
    start_date: str
    end_date: str | None
    initial_capital: float
    fill_mode: str
    profile_name: str
    profile: RiskProfile
    fee_config: FeeConfig
    scoring_mode: str | None = None
    instruments_by_code: dict[str, InstrumentMeta] | None = None
    enable_intraday_stop: bool | None = None
    pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None
    pit_financials: list[dict[str, object]] | None = None
    earnings_forecasts: list[Any] | None = None


def _build_pit_status_lookup(
    status_history: list[SecurityStatusRecord] | None,
):
    """Build a fast (code, trade_date) -> status_type lookup closure."""
    status_records_by_code: dict[str, list[SecurityStatusRecord]] = {}
    if status_history:
        for rec in status_history:
            status_records_by_code.setdefault(rec.code, []).append(rec)
        for recs in status_records_by_code.values():
            recs.sort(key=lambda r: (str(r.effective_from), str(r.updated_at)))

    def _pit_status_on(code: str, td: str) -> str | None:
        recs = status_records_by_code.get(code)
        if not recs:
            return None
        td_s = str(td)[:10]
        for rec in reversed(recs):
            eff_from = str(rec.effective_from or "")[:10]
            eff_to = str(rec.effective_to or "9999-12-31")[:10]
            if eff_from <= td_s <= eff_to:
                return str(rec.status_type or "").upper()
        return None

    return status_records_by_code, _pit_status_on


def _compute_fast_pretrade_stats(
    fast_pretrade_days: list[tuple[int, np.ndarray, float]],
    calendar: list[str],
    items: list[WatchlistItem],
    pre_bars: dict[str, Any] | None,
    *,
    horizon_days: int = 10,
) -> dict[str, dict[str, Any]]:
    """Compute vectorized pretrade-gate attribution stats over blocked buy days."""
    cal_last_idx = len(calendar) - 1
    trig_cnt = 0
    tot_not = 0.0
    eval_c_parts: list[np.ndarray] = []
    eval_i_parts: list[np.ndarray] = []
    eval_n_parts: list[np.ndarray] = []
    for d_cidx, b_arr, b_not in fast_pretrade_days:
        n_b = len(b_arr)
        trig_cnt += n_b
        b_not_pos = max(0.0, float(b_not))
        tot_not += b_not_pos * n_b
        if d_cidx + horizon_days <= cal_last_idx:
            eval_c_parts.append(np.full(n_b, d_cidx, dtype=np.int32))
            eval_i_parts.append(b_arr)
            eval_n_parts.append(np.full(n_b, b_not_pos, dtype=float))

    eval_cnt = 0
    avoided_amt = 0.0
    missed_amt = 0.0
    win_cnt = 0
    if eval_i_parts and pre_bars:
        ev_c = np.concatenate(eval_c_parts)
        ev_i = np.concatenate(eval_i_parts)
        ev_n = np.concatenate(eval_n_parts)
        order = np.argsort(ev_i, kind="mergesort")
        ev_i = ev_i[order]
        ev_c = ev_c[order]
        ev_n = ev_n[order]
        uniq_items, split_idx = np.unique(ev_i, return_index=True)
        cal_np = np.asarray(calendar, dtype=str)
        n_u = len(uniq_items)
        for u_pos in range(n_u):
            i_idx = int(uniq_items[u_pos])
            s_p = int(split_idx[u_pos])
            e_p = int(split_idx[u_pos + 1]) if u_pos + 1 < n_u else len(ev_i)
            sym_entry = pre_bars.get(items[i_idx].code)
            if sym_entry is None:
                continue
            sym_dates, sym_prices, _ = sym_entry
            sym_last_idx = len(sym_dates) - 1
            if sym_last_idx <= 0:
                continue
            sd_np = np.asarray(sym_dates, dtype=str)
            c_sl = ev_c[s_p:e_p]
            n_sl = ev_n[s_p:e_p]
            t_dates = cal_np[c_sl]
            s_idx = np.searchsorted(sd_np, t_dates)
            valid = (s_idx < sym_last_idx) & (sd_np[np.minimum(s_idx, sym_last_idx)] == t_dates)
            if not np.any(valid):
                continue
            s_idx = s_idx[valid]
            c_v = c_sl[valid]
            n_v = n_sl[valid]
            tgt_dates = cal_np[c_v + horizon_days]
            f_idx = np.searchsorted(sd_np, tgt_dates, side="right") - 1
            valid2 = f_idx > s_idx
            if not np.any(valid2):
                continue
            px_np = np.asarray(sym_prices, dtype=float)
            p0 = px_np[s_idx[valid2]]
            pf = px_np[f_idx[valid2]]
            nv = n_v[valid2]
            fwd_ret = (pf / p0) - 1.0
            eval_cnt += len(fwd_ret)
            neg = fwd_ret < 0.0
            pos = fwd_ret > 0.0
            if np.any(neg):
                avoided_amt += float(np.sum(nv[neg] * (-fwd_ret[neg])))
                win_cnt += int(np.count_nonzero(neg))
            if np.any(pos):
                missed_amt += float(np.sum(nv[pos] * fwd_ret[pos]))

    return {
        "PRETRADE_GATE": {
            "trigger_count": trig_cnt,
            "total_notional": tot_not,
            "evaluated_count": eval_cnt,
            "avoided_loss_amount": avoided_amt,
            "missed_gain_amount": missed_amt,
            "win_count": win_cnt,
        }
    }


def _compute_is_oos_metrics(
    equity_curve: list[dict[str, Any]],
    trades: list[BacktestTrade],
    initial_capital: float,
    split_idx: int,
    corporate_actions: dict[str, dict[str, CorporateAction]],
) -> tuple[Any, Any]:
    """Split equity curve and trades at `split_idx` and compute IS/OOS metrics."""
    is_curve = equity_curve[:split_idx]
    oos_curve = equity_curve[split_idx:]
    split_date = is_curve[-1]["trade_date"]
    boundary_pt = equity_curve[split_idx - 1]

    is_trades = [tr for tr in trades if tr.trade_date <= split_date]
    oos_trades = [tr for tr in trades if tr.trade_date > split_date]

    def _rel_ret(end_pt: dict[str, Any], base_pt: dict[str, Any], key: str) -> float:
        base_val = float(base_pt[key])
        return (float(end_pt[key]) / base_val) - 1.0 if base_val > 0.0 else 0.0

    in_sample_metrics = compute_backtest_metrics(
        equity_curve=is_curve,
        trades=is_trades,
        initial_capital=initial_capital,
        benchmark_return=_rel_ret(is_curve[-1], is_curve[0], "benchmark_nav"),
        buy_and_hold_return=_rel_ret(is_curve[-1], is_curve[0], "buy_hold_nav"),
        ma20_baseline_return=_rel_ret(is_curve[-1], is_curve[0], "ma20_nav"),
        corporate_actions_by_code=corporate_actions,
    )
    out_of_sample_metrics = compute_backtest_metrics(
        equity_curve=oos_curve,
        trades=oos_trades,
        initial_capital=float(boundary_pt["equity"]),
        benchmark_return=_rel_ret(oos_curve[-1], boundary_pt, "benchmark_nav"),
        buy_and_hold_return=_rel_ret(oos_curve[-1], boundary_pt, "buy_hold_nav"),
        ma20_baseline_return=_rel_ret(oos_curve[-1], boundary_pt, "ma20_nav"),
        corporate_actions_by_code=corporate_actions,
    )
    return in_sample_metrics, out_of_sample_metrics


class BacktestEngine:
    """Strictly causal day-by-day A-share backtesting engine (zero lookahead)."""

    def __init__(
        self,
        config: AppConfig,
        *,
        security_status_history: list[SecurityStatusRecord] | None = None,
        industry_history: list[dict[str, str]] | None = None,
        dataset_hash: str | None = None,
    ) -> None:
        self.config = config
        self._default_security_status_history = list(security_status_history) if security_status_history else None
        self._default_industry_history = list(industry_history) if industry_history else None
        self._default_dataset_hash = dataset_hash

    def _prepare_data(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
    ) -> _PreparedBacktestData:
        normalized_lookup: dict[str, pd.DataFrame] = {}
        for k, v in bars_by_code.items():
            normalized_lookup[k] = v
            try:
                normalized_lookup.setdefault(normalize_code(k), v)
            except ValueError:
                pass

        normalized_ca_lookup: dict[str, dict[str, CorporateAction]] = {}
        for k, v in (corporate_actions_by_code or {}).items():
            normalized_ca_lookup[k] = v
            try:
                normalized_ca_lookup.setdefault(normalize_code(k), v)
            except ValueError:
                pass

        symbol_dfs: dict[str, pd.DataFrame] = {}
        symbol_date_to_pos: dict[str, dict[str, int]] = {}
        symbol_dates: dict[str, list[str]] = {}
        symbol_arrays: dict[str, _SymbolArrays] = {}
        corporate_actions: dict[str, dict[str, CorporateAction]] = {}
        all_dates: set[str] = set()

        for item in items:
            raw_df = bars_by_code.get(item.code)
            if raw_df is None:
                raw_df = normalized_lookup.get(item.code)
            ind_df, ma20_arr, ma60_arr, atr_raw_arr = _prepare_backtest_symbol_fast(raw_df)
            symbol_dfs[item.code] = ind_df
            if not ind_df.empty:
                dates = ind_df["trade_date"].tolist()
                d2p = {d: idx for idx, d in enumerate(dates)}
                symbol_dates[item.code] = dates
                symbol_date_to_pos[item.code] = d2p
                all_dates.update(dates)
            else:
                dates = []
                d2p = {}
                symbol_dates[item.code] = dates
                symbol_date_to_pos[item.code] = d2p

            explicit_ca = normalized_ca_lookup.get(item.code)
            has_provider_ca = bool(
                explicit_ca and any(a.source == "provider" for a in explicit_ca.values())
            )
            if has_provider_ca and explicit_ca is not None:
                ca_map = {
                    dt: act
                    for dt, act in explicit_ca.items()
                    if act.source in ("provider", "manual")
                }
            else:
                inferred_ca = _infer_actions_map(item.code, ind_df)
                ca_map = _merge_actions_map(inferred_ca, explicit_ca)
            corporate_actions[item.code] = ca_map
            symbol_arrays[item.code] = _build_symbol_arrays(
                df=ind_df,
                dates=dates,
                date_to_pos=d2p,
                ca_map=ca_map,
                limit_pct=item.limit_pct,
                ma20_in=ma20_arr,
                ma60_in=ma60_arr,
                atr_raw_in=atr_raw_arr,
            )

        bench_ind = _prepare_indicator_df(benchmark_df)
        bench_dates = bench_ind["trade_date"].tolist() if not bench_ind.empty else []
        all_dates.update(bench_dates)

        primary_bm = normalize_code(self.config.market.benchmark_code, is_index=True)
        style_bench_dfs: dict[str, pd.DataFrame] = {primary_bm: bench_ind}
        style_bench_dates: dict[str, list[str]] = {primary_bm: bench_dates}
        bench_arrays: dict[str, _BenchArrays] = {
            primary_bm: _build_bench_arrays(bench_ind, bench_dates)
        }

        for k, sdf in (style_benchmark_dfs or {}).items():
            try:
                norm_k = normalize_code(k, is_index=True)
            except ValueError:
                norm_k = k
            ind_sdf = _prepare_indicator_df(sdf)
            if norm_k == primary_bm and ind_sdf.empty and not bench_ind.empty:
                continue
            s_dates = ind_sdf["trade_date"].tolist() if not ind_sdf.empty else []
            style_bench_dfs[norm_k] = ind_sdf
            style_bench_dates[norm_k] = s_dates
            bench_arrays[norm_k] = _build_bench_arrays(ind_sdf, s_dates)

        item_bm_codes: dict[str, str] = {}
        for item in items:
            raw_bm = (item.benchmark_code or "").strip()
            if raw_bm:
                try:
                    item_bm_codes[item.code] = normalize_code(raw_bm, is_index=True)
                except ValueError:
                    item_bm_codes[item.code] = primary_bm
            else:
                item_bm_codes[item.code] = default_style_benchmark(
                    item.code,
                    item.asset_type,
                    item.name,
                    self.config.market.style_benchmarks,
                )

        calendar = sorted(
            d
            for d in all_dates
            if d >= start_date and (end_date is None or d <= end_date)
        )

        # Precompute aligned daily adj_close return matrix up to end_date for O(1) causal slicing
        all_cal = sorted(d for d in all_dates if end_date is None or d <= end_date)
        all_cal_idx = {d: idx for idx, d in enumerate(all_cal)}
        all_cal_index = pd.Index(all_cal)
        item_codes = [item.code for item in items]
        return_matrix = np.full((len(all_cal), len(item_codes)), np.nan, dtype=float)

        for col_idx, code in enumerate(item_codes):
            arr = symbol_arrays[code]
            dates = arr.dates
            n_d = len(dates)
            if n_d < 2:
                continue
            adj = arr.adj_close
            prev_adj = adj[:-1]
            cur_adj = adj[1:]
            valid = (cur_adj > 0.0) & (prev_adj > 0.0)
            if not np.any(valid):
                continue
            sub_d = dates[1:]
            c_indices = np.fromiter(map(all_cal_idx.get, sub_d, repeat(-1)), dtype=np.intp, count=len(sub_d))
            ok = valid & (c_indices >= 0)
            if np.any(ok):
                return_matrix[c_indices[ok], col_idx] = (cur_adj[ok] / prev_adj[ok]) - 1.0

        # Build preindexed_risk_bars directly from symbol_arrays (exact match to index_bars_for_risk_attribution)
        preindexed_risk_bars: dict[str, tuple[list[str], list[float], dict[str, int]]] = {}
        for code, arr in symbol_arrays.items():
            if not arr.dates:
                continue
            px_arr = np.where(arr.adj_close > 0.0, arr.adj_close, arr.raw_close)
            valid_px = np.isfinite(px_arr) & (px_arr > 0.0)
            if not np.any(valid_px):
                continue
            if np.all(valid_px):
                entry = (arr.dates, px_arr.tolist(), arr.date_to_pos)
            else:
                v_idx = np.flatnonzero(valid_px)
                v_dates = [arr.dates[int(k)] for k in v_idx]
                v_prices = px_arr[v_idx].tolist()
                entry = (v_dates, v_prices, {d: i for i, d in enumerate(v_dates)})
            preindexed_risk_bars[code] = entry
            try:
                preindexed_risk_bars.setdefault(normalize_code(code), entry)
            except ValueError:
                pass

        # Fast vectorized market breadth matching compute_market_breadth_series bit-for-bit
        regime_codes = [it.code for it in items if it.use_market_regime]
        breadth_span = max(1, int(getattr(self.config.strategy, "regime_breadth_ema_span", 3)))
        reg_valid_codes = [
            c for c in regime_codes
            if (c in symbol_dfs) and (not symbol_dfs[c].empty) and ("adj_close" in symbol_dfs[c].columns)
        ]
        if not reg_valid_codes:
            breadth_df = pd.DataFrame(columns=["breadth_ma20", "breadth_ma60", "breadth_ma20_chg5"])
        else:
            full_dates = sorted(all_dates)
            full_date_map = {d: i for i, d in enumerate(full_dates)}
            n_full = len(full_dates)
            n_reg = len(reg_valid_codes)
            close_mat = np.full((n_full, n_reg), np.nan, dtype=float)
            for r_col, r_code in enumerate(reg_valid_codes):
                r_arr = symbol_arrays[r_code]
                if not r_arr.dates:
                    continue
                pos_idx = np.fromiter(map(full_date_map.__getitem__, r_arr.dates), dtype=np.intp, count=len(r_arr.dates))
                ac_v = _to_float_array(symbol_dfs[r_code], "adj_close")
                close_mat[pos_idx, r_col] = ac_v
            has_any_reg = np.any(np.isfinite(close_mat), axis=1)
            if not np.all(has_any_reg):
                close_mat = close_mat[has_any_reg]
                reg_dates = [full_dates[int(k)] for k in np.flatnonzero(has_any_reg)]
            else:
                reg_dates = full_dates
            reg_idx = pd.Index(reg_dates, name="trade_date")
            close_df_b = pd.DataFrame(close_mat, index=reg_idx)
            ma20_b = close_df_b.rolling(window=20, min_periods=20).mean().to_numpy(dtype=float, copy=False)
            ma60_b = close_df_b.rolling(window=60, min_periods=60).mean().to_numpy(dtype=float, copy=False)
            fin_m = np.isfinite(close_mat)
            ok20 = fin_m & np.isfinite(ma20_b)
            den20 = np.sum(ok20, axis=1)
            num20 = np.sum(ok20 & (close_mat > ma20_b), axis=1)
            raw_b20_arr = np.where(den20 > 0, num20 / np.where(den20 > 0, den20, 1), np.nan)
            ok60 = fin_m & np.isfinite(ma60_b)
            den60 = np.sum(ok60, axis=1)
            num60 = np.sum(ok60 & (close_mat > ma60_b), axis=1)
            raw_b60_arr = np.where(den60 > 0, num60 / np.where(den60 > 0, den60, 1), np.nan)
            raw_b20 = pd.Series(raw_b20_arr, index=reg_idx)
            raw_b60 = pd.Series(raw_b60_arr, index=reg_idx)
            b20 = raw_b20.ewm(span=breadth_span, min_periods=1, adjust=False).mean() if breadth_span > 1 else raw_b20
            b60 = raw_b60.ewm(span=breadth_span, min_periods=1, adjust=False).mean() if breadth_span > 1 else raw_b60
            breadth_df = pd.DataFrame(
                {
                    "breadth_ma20": b20,
                    "breadth_ma60": b60,
                    "breadth_ma20_chg5": b20 - b20.shift(5),
                }
            )

        return _PreparedBacktestData(
            symbol_dfs=symbol_dfs,
            symbol_date_to_pos=symbol_date_to_pos,
            symbol_dates=symbol_dates,
            bench_df=bench_ind,
            bench_dates=bench_dates,
            calendar=calendar,
            style_bench_dfs=style_bench_dfs,
            style_bench_dates=style_bench_dates,
            corporate_actions=corporate_actions,
            item_codes=item_codes,
            all_cal_idx=all_cal_idx,
            return_matrix=return_matrix,
            symbol_arrays=symbol_arrays,
            bench_arrays=bench_arrays,
            item_bm_codes=item_bm_codes,
            preindexed_risk_bars=preindexed_risk_bars,
            breadth_df=breadth_df,
        )

    def _get_or_compute_scores(
        self,
        prepared: _PreparedBacktestData,
        items: list[WatchlistItem],
        scoring_mode: str,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        eff_config: AppConfig | None = None,
        security_status_history: list[SecurityStatusRecord] | None = None,
        dataset_hash: str | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
        industry_history: list[dict[str, str]] | None = None,
    ) -> dict[str, np.ndarray]:
        cfg = eff_config or self.config.resolve_effective_config(scoring_mode)
        w = cfg.strategy.weights
        eff_industry_history = (
            industry_history
            if industry_history is not None
            else self._default_industry_history
        )
        pit_key = (
            (len(pit_snapshots), max(pit_snapshots.keys()))
            if pit_snapshots
            else None
        )
        status_key = len(security_status_history) if security_status_history else 0
        ih_key = len(eff_industry_history) if eff_industry_history else 0
        pit_fin_key = len(pit_financials) if pit_financials else 0
        ef_key = len(earnings_forecasts) if earnings_forecasts else 0
        fam_neut_key = tuple(
            sorted(
                (str(k), float(v))
                for k, v in (getattr(cfg.strategy, "family_neutralize_strength", None) or {}).items()
            )
        )
        active_fac_key = tuple(
            sorted(
                (str(k), tuple(v))
                for k, v in (getattr(cfg.strategy, "active_factors", None) or {}).items()
            )
        )
        mode_ov = (getattr(cfg.strategy, "model_overrides", None) or {}).get(scoring_mode) or {}
        mode_ov_key = tuple(sorted((str(k), repr(v)) for k, v in mode_ov.items()))
        uni_cfg = getattr(cfg, "universe", None)
        cache_key = (
            scoring_mode,
            (
                float(w.trend_quality),
                float(w.tail_stability),
                float(w.volume_price_alpha),
                float(w.pullback_control),
                float(getattr(w, "fundamental_quality", 0.0)),
            ),
            active_fac_key,
            float(getattr(cfg.strategy, "neutralize_strength", 0.70)),
            fam_neut_key,
            int(getattr(cfg.strategy, "alpha_ema_span", 5)),
            int(getattr(cfg.strategy, "icir_lookback_days", 120)),
            bool(getattr(cfg.strategy, "icir_use_neutralized_label", False)),
            mode_ov_key,
            str(getattr(cfg.strategy, "score_calibration", "logistic")),
            float(getattr(uni_cfg, "min_avg_daily_amount", 0.0)) if uni_cfg else 0.0,
            float(getattr(uni_cfg, "liquidity_bottom_pct", 0.0)) if uni_cfg else 0.0,
            bool(getattr(uni_cfg, "use_float_mv_neutralize", True)) if uni_cfg else True,
            pit_key,
            status_key,
            ih_key,
            pit_fin_key,
            ef_key,
            bool(getattr(cfg.strategy, "enable_pit_financial_risk_mask", False)),
            float(getattr(cfg.strategy, "missing_fundamental_penalty", 0.0) or 0.0),
            str(getattr(cfg.strategy, "defensive_etf_scoring_mode", "legacy") or "legacy"),
        )
        with prepared.score_cache_lock:
            cached = prepared.score_cache.get(cache_key)
        if cached is not None:
            return cached

        ts_df: pd.DataFrame | None = None
        score_disk_sig: str | None = None
        if dataset_hash:
            import hashlib
            from astock_quant.strategy.alpha_engine import (
                get_cached_factor_matrix,
                set_cached_factor_matrix,
            )
            score_disk_sig = (
                "total_scores_v1_"
                + hashlib.sha256(f"{cache_key!r}|{len(items)}".encode("utf-8")).hexdigest()[:16]
            )
            cached_ts = get_cached_factor_matrix(dataset_hash, score_disk_sig)
            if cached_ts is not None and "total_scores" in cached_ts:
                ts_df = cached_ts["total_scores"]

        if ts_df is None:
            ca_lists = (
                {c: list(m.values()) for c, m in prepared.corporate_actions.items() if m}
                if pit_financials
                else None
            )
            pipeline = DecisionPipeline.from_config(cfg)
            panel = pipeline.compute_panel_scores(
                items=items,
                bars_by_code=prepared.symbol_dfs,
                benchmark_df=prepared.bench_df,
                instruments_by_code=instruments_by_code,
                scoring_mode=scoring_mode,
                compute_barra=False,
                pit_snapshots=pit_snapshots,
                security_status_history=security_status_history,
                dataset_hash=dataset_hash,
                pit_financials=pit_financials,
                corporate_actions_by_code=ca_lists,
                earnings_forecasts=earnings_forecasts,
                industry_history=eff_industry_history,
                only_total_scores=True,
            )
            ts_df = panel.total_scores
            if dataset_hash and score_disk_sig and not ts_df.empty:
                set_cached_factor_matrix(dataset_hash, score_disk_sig, {"total_scores": ts_df})

        scores_by_code: dict[str, np.ndarray] = {}
        if ts_df.empty:
            for item in items:
                scores_by_code[item.code] = np.zeros(len(prepared.symbol_arrays[item.code].dates), dtype=float)
        else:
            ts_vals = ts_df.to_numpy(dtype=float, copy=False)
            ts_date_map = {str(d): i for i, d in enumerate(ts_df.index)}
            ts_col_map = {str(c): i for i, c in enumerate(ts_df.columns)}
            for item in items:
                arr = prepared.symbol_arrays[item.code]
                n = len(arr.dates)
                col_j = ts_col_map.get(item.code)
                if n == 0 or col_j is None:
                    scores_by_code[item.code] = np.zeros(n, dtype=float)
                    continue
                pos = np.fromiter(map(ts_date_map.get, arr.dates, repeat(-1)), dtype=np.intp, count=n)
                out = np.zeros(n, dtype=float)
                ok = pos >= 0
                if np.any(ok):
                    vals = ts_vals[pos[ok], col_j]
                    out[ok] = np.where(np.isfinite(vals), vals, 0.0)
                scores_by_code[item.code] = out

        with prepared.score_cache_lock:
            prepared.score_cache[cache_key] = scores_by_code
        return scores_by_code

    def _build_comparison_curves(
        self,
        items: list[WatchlistItem],
        prepared: _PreparedBacktestData,
        fill_mode: str,
        fee_config: FeeConfig,
        slippage_rate: float,
    ) -> tuple[dict[str, float], dict[str, float], dict[str, float]]:
        """Compute benchmark_nav, buy_hold_nav, and ma20_nav normalized to 1.0 on calendar[0]."""
        calendar = prepared.calendar
        if not calendar:
            return {}, {}, {}

        n_days = len(calendar)

        # 1. Benchmark NAV (CSI 300 adj_close)
        bench_nav: dict[str, float] = {}
        bench_base: float | None = None
        primary_bm = normalize_code(self.config.market.benchmark_code, is_index=True)
        bench_arr = prepared.bench_arrays.get(primary_bm)
        bench_dates = bench_arr.dates if bench_arr is not None else prepared.bench_dates
        bench_close = bench_arr.close if bench_arr is not None else np.empty(0, dtype=float)
        for d in calendar:
            val: float | None = None
            if bench_dates:
                pos = bisect_right(bench_dates, d) - 1
                if pos >= 0:
                    px = float(bench_close[pos])
                    if px > 0.0:
                        val = px
            if val is not None:
                if bench_base is None:
                    bench_base = val
                bench_nav[d] = val / bench_base
            else:
                bench_nav[d] = 1.0

        # 2 & 3. Equal-weight Buy & Hold NAV + MA20 trend baseline sharing one (n_days, n_act) alignment
        active_items = [item for item in items if len(prepared.symbol_arrays[item.code].dates) > 0]
        n_act = len(active_items)
        if n_act == 0:
            ones = {d: 1.0 for d in calendar}
            return bench_nav, ones, dict(ones)

        first_day = calendar[0]
        last_day = calendar[-1]
        act_arrays = [prepared.symbol_arrays[item.code] for item in active_items]

        prev_adj_close = np.zeros(n_act, dtype=float)
        has_prev_adj = np.zeros(n_act, dtype=bool)
        item_nav = np.ones(n_act, dtype=float)
        in_pos = np.zeros(n_act, dtype=bool)
        prev_signal = np.zeros(n_act, dtype=bool)
        ma_prev_close = np.zeros(n_act, dtype=float)
        buy_cost_arr = np.empty(n_act, dtype=float)
        sell_cost_arr = np.empty(n_act, dtype=float)

        # Pre-align (n_days, n_act) matrices once for both BH and MA20 vectorized stepping
        has_bar_mat = np.zeros((n_days, n_act), dtype=bool)
        adj_c_mat = np.zeros((n_days, n_act), dtype=float)
        adj_o_mat = np.zeros((n_days, n_act), dtype=float)
        ma20_mat = np.full((n_days, n_act), np.nan, dtype=float)
        susp_mat = np.zeros((n_days, n_act), dtype=bool)
        cal_map = {d: i for i, d in enumerate(calendar)}

        for j, (item, arr) in enumerate(zip(active_items, act_arrays)):
            item_slip = resolve_slippage_rate(
                item.code, item.asset_type, item.limit_pct, self.config.backtest
            )
            buy_cost_arr[j] = max(
                0.0, 1.0 - _one_way_cost_rate(item.asset_type, OrderSide.BUY, fee_config, item_slip)
            )
            sell_cost_arr[j] = max(
                0.0, 1.0 - _one_way_cost_rate(item.asset_type, OrderSide.SELL, fee_config, item_slip)
            )
            pos = bisect_right(arr.dates, first_day) - 1
            if pos >= 0:
                adj_c = float(arr.adj_close[pos])
                ma20_val = float(arr.ma20[pos])
                if adj_c > 0.0:
                    prev_adj_close[j] = adj_c
                    has_prev_adj[j] = True
                    ma_prev_close[j] = adj_c
                if adj_c > 0.0 and math.isfinite(ma20_val) and ma20_val > 0.0:
                    prev_signal[j] = adj_c > ma20_val

            # Slice only dates within [first_day, last_day] to skip warmup history
            lo = bisect_left(arr.dates, first_day)
            hi = bisect_right(arr.dates, last_day)
            if lo < hi:
                sub_dates = arr.dates[lo:hi]
                c_indices = np.fromiter(map(cal_map.get, sub_dates, repeat(-1)), dtype=np.intp, count=hi - lo)
                valid_c = c_indices >= 0
                if np.all(valid_c):
                    has_bar_mat[c_indices, j] = True
                    adj_c_mat[c_indices, j] = arr.adj_close[lo:hi]
                    adj_o_mat[c_indices, j] = arr.adj_open_or_close[lo:hi]
                    ma20_mat[c_indices, j] = arr.ma20[lo:hi]
                    susp_mat[c_indices, j] = arr.is_exec_suspended[lo:hi]
                elif np.any(valid_c):
                    ci = c_indices[valid_c]
                    src = np.flatnonzero(valid_c) + lo
                    has_bar_mat[ci, j] = True
                    adj_c_mat[ci, j] = arr.adj_close[src]
                    adj_o_mat[ci, j] = arr.adj_open_or_close[src]
                    ma20_mat[ci, j] = arr.ma20[src]
                    susp_mat[ci, j] = arr.is_exec_suspended[src]

        bh_nav: dict[str, float] = {first_day: 1.0}
        cur_bh = 1.0
        for idx in range(1, n_days):
            has_bar = has_bar_mat[idx]
            adj_c = adj_c_mat[idx]
            has_px = has_bar & (adj_c > 0.0)
            ret_mask = has_px & has_prev_adj
            if np.any(ret_mask):
                ret_sum = float(np.sum((adj_c[ret_mask] / prev_adj_close[ret_mask]) - 1.0))
            else:
                ret_sum = 0.0
            ret_cnt = int(np.count_nonzero(ret_mask) + np.count_nonzero((~has_bar) & has_prev_adj))
            if np.any(has_px):
                prev_adj_close[has_px] = adj_c[has_px]
                has_prev_adj[has_px] = True
            avg_ret = (ret_sum / float(ret_cnt)) if ret_cnt > 0 else 0.0
            cur_bh *= max(0.0, 1.0 + avg_ret)
            bh_nav[calendar[idx]] = cur_bh

        ma20_nav: dict[str, float] = {first_day: 1.0}

        is_next_open = fill_mode in ("next_open", "next_vwap")
        for idx in range(1, n_days):
            d = calendar[idx]
            has_bar = has_bar_mat[idx]
            adj_c = adj_c_mat[idx]
            adj_o = adj_o_mat[idx]
            ma20_v = ma20_mat[idx]
            tradable = has_bar & (~susp_mat[idx]) & (adj_c > 0.0)

            hold_mask = tradable & in_pos & prev_signal & (ma_prev_close > 0.0)
            if np.any(hold_mask):
                item_nav[hold_mask] *= adj_c[hold_mask] / ma_prev_close[hold_mask]

            enter_mask = tradable & (~in_pos) & prev_signal
            if np.any(enter_mask):
                item_nav[enter_mask] *= buy_cost_arr[enter_mask]
                if is_next_open:
                    ok_o = enter_mask & (adj_o > 0.0)
                    if np.any(ok_o):
                        item_nav[ok_o] *= adj_c[ok_o] / adj_o[ok_o]
                else:
                    ok_p = enter_mask & (ma_prev_close > 0.0)
                    if np.any(ok_p):
                        item_nav[ok_p] *= adj_c[ok_p] / ma_prev_close[ok_p]
                in_pos[enter_mask] = True

            exit_mask = tradable & in_pos & (~prev_signal)
            if np.any(exit_mask):
                if is_next_open:
                    ok_exit = exit_mask & (ma_prev_close > 0.0) & (adj_o > 0.0)
                    if np.any(ok_exit):
                        item_nav[ok_exit] *= adj_o[ok_exit] / ma_prev_close[ok_exit]
                item_nav[exit_mask] *= sell_cost_arr[exit_mask]
                in_pos[exit_mask] = False

            upd_close = has_bar & (adj_c > 0.0)
            if np.any(upd_close):
                ma_prev_close[upd_close] = adj_c[upd_close]

            sig_true = has_bar & (adj_c > 0.0) & np.isfinite(ma20_v) & (ma20_v > 0.0) & (adj_c > ma20_v)
            sig_false = has_bar & (~sig_true)
            prev_signal[sig_true] = True
            prev_signal[sig_false] = False

            ma20_nav[d] = float(np.sum(item_nav)) / float(n_act)

        return bench_nav, bh_nav, ma20_nav

    def _run_prepared(
        self,
        items: list[WatchlistItem],
        prepared: _PreparedBacktestData,
        start_date: str,
        end_date: str | None,
        initial_capital: float,
        fill_mode: str,
        profile_name: str,
        profile: RiskProfile,
        fee_config: FeeConfig,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        enable_intraday_stop: bool | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        security_status_history: list[SecurityStatusRecord] | None = None,
        dataset_hash: str | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
        enable_dividend_tax: bool | None = None,
        enable_pending_sell_carryover: bool | None = None,
        pending_sell_ttl_days: int | None = None,
        slippage_override: float | None = None,
        config_override: AppConfig | None = None,
        industry_history: list[dict[str, str]] | None = None,
    ) -> BacktestResult:
        if fill_mode not in ("next_open", "next_vwap"):
            raise ValueError(f"Unsupported fill_mode: {fill_mode!r}; expected 'next_open' or 'next_vwap'")
        if initial_capital <= 0.0:
            raise ValueError(f"initial_capital must be positive, got {initial_capital}")

        base_cfg = config_override or self.config
        eff_scoring_mode = scoring_mode or base_cfg.strategy.scoring_mode
        eff_config = base_cfg.resolve_effective_config(eff_scoring_mode)
        eff_status_history = (
            security_status_history
            if security_status_history is not None
            else self._default_security_status_history
        )
        eff_dataset_hash = dataset_hash if dataset_hash is not None else self._default_dataset_hash
        status_records_by_code, _pit_status_on = _build_pit_status_lookup(eff_status_history)

        calendar = prepared.calendar
        if not calendar:
            empty_metrics = compute_backtest_metrics(
                equity_curve=[],
                trades=[],
                initial_capital=initial_capital,
            )
            return BacktestResult(
                start_date=start_date,
                end_date=end_date or start_date,
                initial_capital=initial_capital,
                fill_mode=fill_mode,
                profile_name=profile_name,
                scoring_mode=eff_scoring_mode,
                metrics=empty_metrics,
                equity_curve=[],
                trades=[],
                in_sample_metrics=None,
                out_of_sample_metrics=None,
                regime_breakdown={},
                risk_attribution=compute_risk_attribution(
                    [],
                    prepared.symbol_dfs,
                    [],
                    horizon_days=10,
                    preindexed_bars=prepared.preindexed_risk_bars or None,
                ),
                execution_bias_note=(
                    "next_vwap 模式采用次日全日成交均价近似（amount/(volume*100)），严格因果但不可等同于 14:35–14:50 分钟级可执行 VWAP。"
                    if fill_mode == "next_vwap"
                    else ""
                ),
            )

        slippage_rate = max(0.0, float(self.config.backtest.slippage_rate))
        benchmark_code = normalize_code(self.config.market.benchmark_code, is_index=True)
        item_map: dict[str, WatchlistItem] = {item.code: item for item in items}
        inst_map: dict[str, InstrumentMeta] = {}
        if instruments_by_code:
            for raw_c, meta in instruments_by_code.items():
                inst_map[raw_c] = meta
                try:
                    inst_map.setdefault(normalize_code(raw_c), meta)
                except ValueError:
                    pass
        industries: dict[str, str] = {}
        item_bm_codes: dict[str, str] = {}
        for item in items:
            meta = inst_map.get(item.code)
            if meta is not None and meta.industry and meta.industry.strip():
                industries[item.code] = meta.industry.strip()
            if item.code in prepared.item_bm_codes:
                item_bm_codes[item.code] = prepared.item_bm_codes[item.code]
            else:
                raw_bm = (item.benchmark_code or "").strip()
                if raw_bm:
                    try:
                        item_bm_codes[item.code] = normalize_code(raw_bm, is_index=True)
                    except ValueError:
                        item_bm_codes[item.code] = benchmark_code
                else:
                    item_bm_codes[item.code] = default_style_benchmark(
                        item.code,
                        item.asset_type,
                        item.name,
                        self.config.market.style_benchmarks,
                    )

        style_weights = compute_style_weights(items, self.config.market.style_benchmarks)
        cal_pos_map: dict[str, int] = {d: idx for idx, d in enumerate(calendar)}

        scores_by_code = self._get_or_compute_scores(
            prepared,
            items,
            eff_scoring_mode,
            instruments_by_code=instruments_by_code,
            pit_snapshots=pit_snapshots,
            eff_config=eff_config,
            security_status_history=eff_status_history,
            dataset_hash=eff_dataset_hash,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
            industry_history=industry_history,
        )

        bench_nav, bh_nav, ma20_nav = self._build_comparison_curves(
            items=items,
            prepared=prepared,
            fill_mode=fill_mode,
            fee_config=fee_config,
            slippage_rate=slippage_rate,
        )

        # Precompute per-item constants and base tradability arrays once
        n_items = len(items)
        sym_arrs: list[_SymbolArrays] = [prepared.symbol_arrays[it.code] for it in items]
        score_arrs: list[np.ndarray] = [scores_by_code[it.code] for it in items]
        item_bm_list: list[str] = [item_bm_codes[it.code] for it in items]
        code_to_col: dict[str, int] = {c: idx for idx, c in enumerate(prepared.item_codes)}

        strat = eff_config.strategy
        enable_pretrade = bool(strat.enable_pretrade_gate)
        block_st = bool(strat.block_st_buy)
        min_listing_days = max(0, int(strat.min_listing_days))
        enable_anomaly = bool(strat.enable_price_anomaly_guard)
        min_adv = float(strat.min_avg_daily_amount)
        etf_min_adv = getattr(strat, "etf_min_avg_daily_amount", None)
        def_scoring_mode = str(getattr(strat, "defensive_etf_scoring_mode", "legacy") or "legacy")
        enable_same_day_def = bool(getattr(strat, "enable_same_day_defensive_takeover", False))
        enable_early_refill = bool(getattr(strat, "enable_right_side_early_refill", False))
        refill_min_jump = float(getattr(strat, "right_side_refill_min_score_jump", 0.25))
        refill_min_gap = float(getattr(strat, "right_side_refill_min_gap", 0.20))
        adv_ratio = float(strat.max_order_adv_ratio)
        min_history_bars = int(strat.min_history_bars)
        sell_threshold = float(strat.sell_score_threshold)
        enable_time_stop = bool(getattr(strat, "enable_time_stop", False))
        time_stop_days = int(getattr(strat, "time_stop_days", 25))
        time_stop_min_pnl = float(getattr(strat, "time_stop_min_pnl", 0.02))
        time_stop_max_score = float(getattr(strat, "time_stop_max_score", 60.0))
        enable_corr_pen = bool(strat.enable_correlation_penalty)
        corr_lookback = max(2, int(strat.correlation_lookback_days))
        corr_min_obs = max(5, min(15, corr_lookback // 3))
        enable_vol_tgt = bool(strat.enable_vol_targeting)
        vol_lookback = max(2, int(strat.vol_lookback_days))
        vol_min_obs = max(5, min(15, vol_lookback // 3))
        rebal_freq = str(getattr(strat, "rebalance_frequency", "weekly") or "weekly").lower()
        rebal_interval = max(1, int(getattr(strat, "rebalance_interval_days", 5)))
        enable_continuous_reg = bool(getattr(strat, "enable_continuous_regime", True))
        enable_asym_reg = bool(getattr(strat, "enable_asymmetric_regime", False))
        enable_composite_reg = bool(getattr(strat, "enable_composite_regime_benchmark", False))
        composite_reg_weights = getattr(strat, "composite_regime_weights", None)
        downside_damper_only = bool(getattr(strat, "regime_downside_vol_damper_only", False))
        deep_bear_min_exp = float(getattr(strat, "deep_bear_min_exposure", 0.25))
        def_etf_buy_th = float(getattr(strat, "defensive_etf_buy_threshold", 60.0))
        last_rebal_idx: int | None = None
        regime_score_history: list[float] = []
        breadth_b20_map: dict[str, float] = {}
        breadth_b60_map: dict[str, float] = {}
        breadth_b20_chg5_map: dict[str, float] = {}
        if not prepared.breadth_df.empty:
            bdf = prepared.breadth_df
            b_dates = [str(d) for d in bdf.index]
            b20_vals = bdf["breadth_ma20"].to_numpy(dtype=float, copy=False)
            b60_vals = bdf["breadth_ma60"].to_numpy(dtype=float, copy=False)
            chg5_vals = (
                bdf["breadth_ma20_chg5"].to_numpy(dtype=float, copy=False)
                if "breadth_ma20_chg5" in bdf.columns
                else None
            )
            for idx_b, dt_s in enumerate(b_dates):
                v20 = b20_vals[idx_b]
                if math.isfinite(v20):
                    breadth_b20_map[dt_s] = float(v20)
                v60 = b60_vals[idx_b]
                if math.isfinite(v60):
                    breadth_b60_map[dt_s] = float(v60)
                if chg5_vals is not None:
                    vc5 = chg5_vals[idx_b]
                    if math.isfinite(vc5):
                        breadth_b20_chg5_map[dt_s] = float(vc5)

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
                            code_v = 1 if st_up == "ST" else (2 if st_up == "SUSPENDED" else (3 if st_up == "DELISTED" else 4))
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

        style_bm_items: list[tuple[str, _BenchArrays]] = [
            (bm_code, bm_arr)
            for bm_code, bm_arr in prepared.bench_arrays.items()
            if bm_code == benchmark_code or len(bm_arr.dates) > 0
        ]
        weighted_style_pairs = [
            (k, float(w))
            for k, w in (style_weights or {}).items()
            if _safe_float(w, 0.0) > 0.0
        ]

        cash = float(initial_capital)
        positions: dict[str, Position] = {}
        holding_lots: dict[str, deque[list[Any]]] = {}
        trades: list[TradeRecord] = []
        risk_events: list[RiskEventRecord] = []
        fast_pretrade_days: list[tuple[int, np.ndarray, float]] = []
        stop_loss_cooldowns: dict[str, StopLossCooldown] = {}
        pending_orders: list[OrderPlan] = []
        pending_hard_stop_codes: set[str] = set()
        carried_sells: dict[str, tuple[OrderPlan, int, bool]] = {}
        total_dividend_tax: float = 0.0
        missed_sell_count: int = 0
        carried_sell_filled_count: int = 0
        carried_sell_expired_count: int = 0
        partial_fill_count: int = 0
        volume_capped_count: int = 0
        delisted_forced_exit_count: int = 0
        long_suspended_position_days: int = 0
        consecutive_suspended_days: dict[str, int] = {}
        last_known_close: dict[str, float] = {}
        equity_curve: list[dict[str, Any]] = []
        equity_peak = float(initial_capital)
        prev_dd_level = "NORMAL"
        dd_halted_days = 0
        dd_probation_anchor: float | None = None
        active_day_profile: RiskProfile = profile
        eff_intraday_stop = (
            bool(getattr(base_cfg.backtest, "enable_intraday_stop_sim", False))
            if enable_intraday_stop is None
            else bool(enable_intraday_stop)
        )
        extra_stop_slip = max(
            0.0, float(getattr(base_cfg.backtest, "intraday_stop_extra_slippage", 0.003))
        )
        eff_dividend_tax = (
            bool(getattr(base_cfg.backtest, "enable_dividend_tax", False))
            if enable_dividend_tax is None
            else bool(enable_dividend_tax)
        )
        eff_carryover = (
            bool(getattr(base_cfg.backtest, "enable_pending_sell_carryover", False))
            if enable_pending_sell_carryover is None
            else bool(enable_pending_sell_carryover)
        )
        eff_carryover_ttl = max(
            1,
            int(getattr(base_cfg.backtest, "pending_sell_ttl_days", 5))
            if pending_sell_ttl_days is None
            else int(pending_sell_ttl_days),
        )
        eff_vol_cap = bool(getattr(base_cfg.backtest, "enable_volume_participation_cap", False))
        eff_max_part_rate = max(
            0.001,
            min(1.0, float(getattr(base_cfg.backtest, "max_volume_participation_rate", 0.10))),
        )
        eff_delist_haircut = max(
            0.0,
            min(1.0, float(getattr(base_cfg.backtest, "delist_liquidation_haircut", 0.0))),
        )
        eff_long_susp_days = max(
            1, int(getattr(base_cfg.backtest, "long_suspension_valuation_days", 20))
        )

        def _queue_carried_sell(
            plan: OrderPlan,
            is_hard_stop: bool,
            remaining_shares: int | None = None,
            count_missed: bool = True,
        ) -> None:
            nonlocal missed_sell_count
            pos_chk = positions.get(plan.code)
            if pos_chk is None or pos_chk.available_shares <= 0:
                return
            if count_missed:
                missed_sell_count += 1
            if not eff_carryover:
                return
            eff_plan = plan
            if remaining_shares is not None and remaining_shares > 0:
                rem = min(int(remaining_shares), pos_chk.available_shares)
                eff_plan = plan.model_copy(
                    update={
                        "delta_shares": -rem,
                        "target_shares": max(0, pos_chk.total_shares - rem),
                    }
                )
            prev_entry = carried_sells.get(plan.code)
            if prev_entry is not None:
                _, prev_ttl, prev_hard = prev_entry
                # Priority: hard-stop > existing carried sell > signal reversal
                merged_hard = bool(prev_hard or is_hard_stop)
                merged_ttl = eff_carryover_ttl if is_hard_stop else max(prev_ttl, eff_carryover_ttl)
                carried_sells[plan.code] = (eff_plan, merged_ttl, merged_hard)
            else:
                carried_sells[plan.code] = (eff_plan, eff_carryover_ttl, bool(is_hard_stop))

        def execute_sell(
            plan: OrderPlan,
            trade_date: str,
            raw_price: float,
            prev_raw_close: float,
            suspended: bool,
            note: str,
            raw_high: float | None = None,
            lot_scale: float = 1.0,
            daily_volume_shares: float | None = None,
        ) -> tuple[int, int]:
            nonlocal cash, total_dividend_tax, partial_fill_count, volume_capped_count
            if suspended or raw_price <= 0.0:
                return 0, 0
            pos = positions.get(plan.code)
            if pos is None or pos.available_shares <= 0:
                return 0, 0
            item = item_map.get(plan.code)
            meta = inst_map.get(plan.code)
            pit_st = _pit_status_on(plan.code, trade_date)
            if pit_st == "SUSPENDED":
                return 0, 0
            eff_is_st = (pit_st == "ST") if pit_st is not None else bool(meta is not None and meta.is_st)
            board_s = item_board_map.get(plan.code)
            if board_s is not None:
                limit_pct = resolve_pit_limit_pct_fast(
                    board_s,
                    plan.asset_type,
                    item_default_lim_map.get(plan.code, 0.10),
                    trade_date,
                    is_st=eff_is_st or ("ST" in (item.name if item is not None else plan.name).upper()),
                )
            else:
                limit_pct = resolve_pit_limit_pct(
                    plan.code,
                    plan.asset_type,
                    trade_date,
                    name=item.name if item is not None else plan.name,
                    is_st=eff_is_st,
                )
            tick = meta.price_tick if meta is not None else None
            if _is_limit_down(
                raw_price,
                prev_raw_close,
                limit_pct,
                asset_type=plan.asset_type,
                price_tick=tick,
            ):
                return 0, 0
            if raw_high is not None and _is_limit_down(
                raw_high,
                prev_raw_close,
                limit_pct,
                asset_type=plan.asset_type,
                price_tick=tick,
            ):
                return 0, 0

            requested = int(round(abs(int(plan.delta_shares)) * lot_scale))
            if plan.target_shares == 0 and lot_scale > 1.0 + 1e-9:
                requested = pos.available_shares
            desired_sell = min(requested, pos.available_shares)
            if desired_sell <= 0:
                return 0, 0
            sell_shares = desired_sell
            was_partial = False
            if eff_vol_cap and daily_volume_shares is not None:
                max_part = int(math.floor(max(0.0, float(daily_volume_shares)) * eff_max_part_rate))
                if sell_shares > max_part:
                    volume_capped_count += 1
                    lot_rule_s = resolve_lot_rule(plan.code, plan.asset_type, trade_date)
                    capped = round_sell_shares(max_part, pos.available_shares, lot_rule_s, full_exit=False)
                    if capped <= 0:
                        return 0, desired_sell
                    sell_shares = min(sell_shares, capped)
                    was_partial = sell_shares < desired_sell

            item_slippage = (
                max(0.0, float(slippage_override))
                if slippage_override is not None
                else resolve_slippage_rate(
                    plan.code, plan.asset_type, limit_pct, base_cfg.backtest
                )
            )
            fill_px = round(raw_price * (1.0 - item_slippage), 4)
            if fill_px <= 0.0:
                return 0, desired_sell
            gross = round(sell_shares * fill_px, 2)
            fees = calculate_fees(plan.asset_type, OrderSide.SELL, gross, fee_config)
            outcome = apply_fill(
                cash,
                pos,
                account="backtest",
                trade_date=trade_date,
                code=plan.code,
                name=plan.name,
                asset_type=plan.asset_type,
                side=OrderSide.SELL,
                shares=sell_shares,
                price=fill_px,
                total_fee=fees.total_fee,
                override_t1=False,
                enforce_lot_100=False,
            )
            cash = outcome.new_cash
            # P1-1: FIFO holding-lot dividend tax on A-share stock sells (<=30d 20%, 31-365d 10%, >365d 0%)
            lots_q = holding_lots.get(plan.code)
            if lots_q:
                rem = int(sell_shares)
                sell_div_tax = 0.0
                td_dt_sell = _parse_iso_date(trade_date) if eff_dividend_tax else None
                while rem > 0 and lots_q:
                    lot = lots_q[0]
                    lot_dt_s, lot_sh, lot_div = str(lot[0]), int(lot[1]), float(lot[2])
                    take = min(rem, lot_sh)
                    if (
                        eff_dividend_tax
                        and plan.asset_type == AssetType.STOCK
                        and lot_div > 0.0
                        and td_dt_sell is not None
                    ):
                        buy_dt_lot = _parse_iso_date(lot_dt_s)
                        held_cal = (td_dt_sell - buy_dt_lot).days if buy_dt_lot is not None else 0
                        tax_rate = 0.20 if held_cal <= 30 else (0.10 if held_cal <= 365 else 0.0)
                        if tax_rate > 0.0:
                            sell_div_tax += take * lot_div * tax_rate
                    rem -= take
                    if take >= lot_sh:
                        lots_q.popleft()
                    else:
                        lot[1] = lot_sh - take
                if sell_div_tax > 0.0:
                    tax_rounded = round(sell_div_tax, 2)
                    cash = round(max(0.0, cash - tax_rounded), 2)
                    total_dividend_tax = round(total_dividend_tax + tax_rounded, 2)
            if outcome.new_position is None:
                positions.pop(plan.code, None)
                holding_lots.pop(plan.code, None)
            else:
                positions[plan.code] = outcome.new_position

            trades.append(
                TradeRecord(
                    account="backtest",
                    trade_date=trade_date,
                    code=plan.code,
                    name=plan.name,
                    asset_type=plan.asset_type,
                    side=OrderSide.SELL,
                    shares=sell_shares,
                    price=fill_px,
                    gross_amount=outcome.gross_amount,
                    commission=fees.commission,
                    stamp_duty=fees.stamp_duty,
                    transfer_fee=fees.transfer_fee,
                    total_fee=outcome.total_fee,
                    net_cash_flow=outcome.net_cash_flow,
                    note=(f"{note}_partial" if was_partial else note),
                )
            )
            if was_partial:
                partial_fill_count += 1
            return sell_shares, desired_sell

        def execute_buy(
            plan: OrderPlan,
            trade_date: str,
            raw_price: float,
            prev_raw_close: float,
            suspended: bool,
            entry_atr: float,
            note: str,
            raw_low: float | None = None,
            lot_scale: float = 1.0,
            daily_volume_shares: float | None = None,
        ) -> None:
            nonlocal cash, partial_fill_count, volume_capped_count
            if suspended or raw_price <= 0.0:
                return
            item = item_map.get(plan.code)
            meta = inst_map.get(plan.code)
            pit_st = _pit_status_on(plan.code, trade_date)
            if pit_st in ("SUSPENDED", "DELISTED"):
                return
            eff_is_st = (pit_st == "ST") if pit_st is not None else bool(meta is not None and meta.is_st)
            board_b = item_board_map.get(plan.code)
            if board_b is not None:
                limit_pct = resolve_pit_limit_pct_fast(
                    board_b,
                    plan.asset_type,
                    item_default_lim_map.get(plan.code, 0.10),
                    trade_date,
                    is_st=eff_is_st or ("ST" in (item.name if item is not None else plan.name).upper()),
                )
            else:
                limit_pct = resolve_pit_limit_pct(
                    plan.code,
                    plan.asset_type,
                    trade_date,
                    name=item.name if item is not None else plan.name,
                    is_st=eff_is_st,
                )
            tick = meta.price_tick if meta is not None else None
            if _is_limit_up(
                raw_price,
                prev_raw_close,
                limit_pct,
                asset_type=plan.asset_type,
                price_tick=tick,
            ):
                return
            if raw_low is not None and _is_limit_up(
                raw_low,
                prev_raw_close,
                limit_pct,
                asset_type=plan.asset_type,
                price_tick=tick,
            ):
                return

            lot_rule = resolve_lot_rule(plan.code, plan.asset_type, trade_date)
            requested = int(round(int(plan.delta_shares) * lot_scale))
            if lot_scale > 1.0 + 1e-9:
                requested = round_buy_shares(requested, lot_rule)
            if requested < lot_rule.min_buy_shares:
                return
            buy_was_partial = False
            if eff_vol_cap and daily_volume_shares is not None:
                max_part_b = int(math.floor(max(0.0, float(daily_volume_shares)) * eff_max_part_rate))
                if requested > max_part_b:
                    volume_capped_count += 1
                    capped_b = round_buy_shares(max_part_b, lot_rule)
                    if capped_b < lot_rule.min_buy_shares:
                        return
                    buy_was_partial = capped_b < requested
                    requested = capped_b

            item_slippage = (
                max(0.0, float(slippage_override))
                if slippage_override is not None
                else resolve_slippage_rate(
                    plan.code, plan.asset_type, limit_pct, base_cfg.backtest
                )
            )
            fill_px = round(raw_price * (1.0 + item_slippage), 4)
            if fill_px <= 0.0:
                return

            affordable = max_affordable_shares(
                available_cash=cash,
                price=fill_px,
                asset_type=plan.asset_type,
                fee_config=fee_config,
                buffer_ratio=0.0,
                lot_rule=lot_rule,
            )
            buy_shares = round_buy_shares(min(requested, affordable), lot_rule)
            if buy_shares < lot_rule.min_buy_shares:
                return
            if buy_was_partial:
                partial_fill_count += 1

            gross = round(buy_shares * fill_px, 2)
            fees = calculate_fees(plan.asset_type, OrderSide.BUY, gross, fee_config)
            total_cost = round(gross + fees.total_fee, 2)
            step = max(1, lot_rule.buy_step)
            while buy_shares >= lot_rule.min_buy_shares and total_cost > cash + 1e-9:
                buy_shares -= step
                if buy_shares < lot_rule.min_buy_shares:
                    return
                gross = round(buy_shares * fill_px, 2)
                fees = calculate_fees(plan.asset_type, OrderSide.BUY, gross, fee_config)
                total_cost = round(gross + fees.total_fee, 2)

            safe_atr = max(0.0, _safe_float(entry_atr, 0.0))
            outcome = apply_fill(
                cash,
                positions.get(plan.code),
                account="backtest",
                trade_date=trade_date,
                code=plan.code,
                name=plan.name,
                asset_type=plan.asset_type,
                side=OrderSide.BUY,
                shares=buy_shares,
                price=fill_px,
                total_fee=fees.total_fee,
                entry_atr=safe_atr,
                enforce_lot_100=True,
            )
            cash = outcome.new_cash
            if outcome.new_position is not None:
                positions[plan.code] = outcome.new_position
                holding_lots.setdefault(plan.code, deque()).append([trade_date, int(buy_shares), 0.0])

            trades.append(
                TradeRecord(
                    account="backtest",
                    trade_date=trade_date,
                    code=plan.code,
                    name=plan.name,
                    asset_type=plan.asset_type,
                    side=OrderSide.BUY,
                    shares=buy_shares,
                    price=fill_px,
                    gross_amount=outcome.gross_amount,
                    commission=fees.commission,
                    stamp_duty=fees.stamp_duty,
                    transfer_fee=fees.transfer_fee,
                    total_fee=outcome.total_fee,
                    net_cash_flow=outcome.net_cash_flow,
                    note=note,
                )
            )

        def _record_hard_stop_cooldown(code: str, trigger_date: str, day_idx: int) -> None:
            cd_days = int(self.config.strategy.stop_loss_cooldown_days)
            if cd_days <= 0:
                return
            until_idx = min(len(calendar) - 1, day_idx + cd_days)
            stop_loss_cooldowns[code] = StopLossCooldown(
                account="backtest",
                code=code,
                trigger_date=trigger_date,
                cooldown_until=calendar[until_idx],
                reason="HARD_STOP",
            )

        pit_dates = sorted(pit_snapshots.keys()) if pit_snapshots else []
        pit_ptr = -1
        cached_pit_ptr = -2
        cached_pit_industries: dict[str, str] | None = industries or None
        enable_fund_filter = bool(
            getattr(getattr(self.config, "universe", None), "enable_fundamental_filter", True)
        )

        # Pre-align (n_days, n_items) matrices once to eliminate per-day dict lookups & Python loops
        n_days = len(calendar)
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

        cal_first = calendar[0]
        cal_last = calendar[-1]
        for j, (item, arr) in enumerate(zip(items, sym_arrs)):
            lo = bisect_left(arr.dates, cal_first)
            hi = bisect_right(arr.dates, cal_last)
            if lo < hi:
                sub_dates = arr.dates[lo:hi]
                c_indices = np.fromiter(map(cal_pos_map.get, sub_dates, repeat(-1)), dtype=np.intp, count=hi - lo)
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
                            code_v = 1 if st_up == "ST" else (2 if st_up == "SUSPENDED" else (3 if st_up == "DELISTED" else 4))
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
                        short_mask = (pos_idx_mat[:, j] >= 0) & ((pos_idx_mat[:, j] + 1) < min_listing_days)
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
                    end_t = bisect_left(calendar, pit_dates[s_idx + 1]) if (s_idx + 1) < n_snaps else n_days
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
                # Days before first pit_snapshot have active_pit_map is None (no PIT filter applied)

        valid_bar_mat = (pos_idx_mat >= 0) & (raw_close_mat > 0.0)
        enough_hist_mat = (pos_idx_mat + 1) >= min_history_bars
        eff_score_mat = np.where(valid_bar_mat & enough_hist_mat, score_mat, 0.0)
        last_known_close_arr = np.zeros(n_items, dtype=float)

        actions_by_date: dict[str, dict[str, CorporateAction]] = {}
        for _ca_code, _ca_map in prepared.corporate_actions.items():
            if _ca_code in item_map and _ca_map:
                for _ex_dt, _act in _ca_map.items():
                    actions_by_date.setdefault(_ex_dt, {})[_ca_code] = _act

        for cal_idx, t in enumerate(calendar):
            while pit_ptr + 1 < len(pit_dates) and pit_dates[pit_ptr + 1] <= t:
                pit_ptr += 1
            active_pit_map = (
                pit_snapshots[pit_dates[pit_ptr]]
                if (pit_snapshots and pit_ptr >= 0)
                else None
            )
            if pit_ptr != cached_pit_ptr:
                cached_pit_ptr = pit_ptr
                if active_pit_map is not None:
                    merged_ind = dict(industries)
                    for c_pit, r_pit in active_pit_map.items():
                        if r_pit.industry:
                            merged_ind[c_pit] = r_pit.industry
                    cached_pit_industries = merged_ind or None
                else:
                    cached_pit_industries = industries or None
            # 1. Unlock T+1 at start of day t
            for pos in positions.values():
                if pos.available_shares < pos.total_shares:
                    ref_date = pos.last_trade_date or pos.entry_date
                    if ref_date < t:
                        pos.available_shares = pos.total_shares

            # 1b. Auto-apply corporate actions on day t BEFORE next_open fills & mark-to-market
            day_actions = actions_by_date.get(t) or {}
            for code, ex_action in day_actions.items():
                cash_div = max(0.0, float(ex_action.cash_dividend_per_share))
                bonus_ratio = max(0.0, float(ex_action.bonus_shares_ratio))
                factor = 1.0 + bonus_ratio

                pos = positions.get(code)
                if pos is not None and pos.total_shares > 0:
                    dividend_cash = round(pos.total_shares * cash_div, 2)
                    if dividend_cash > 0.0:
                        cash = round(cash + dividend_cash, 2)
                    pos.total_shares = int(round(pos.total_shares * factor))
                    pos.available_shares = min(
                        pos.total_shares, int(round(pos.available_shares * factor))
                    )
                    pos.avg_cost = max(0.001, (pos.avg_cost - cash_div) / factor)
                    base_peak = pos.peak_price if pos.peak_price > 0.0 else pos.avg_cost
                    pos.peak_price = max(0.001, (base_peak - cash_div) / factor)
                    if pos.entry_atr > 0.0:
                        pos.entry_atr = pos.entry_atr / factor
                    lots_q = holding_lots.get(code)
                    if lots_q:
                        for lot in lots_q:
                            if cash_div > 0.0 and pos.asset_type == AssetType.STOCK:
                                lot[2] = float(lot[2]) + cash_div
                            if abs(factor - 1.0) > 1e-9:
                                lot[1] = int(round(int(lot[1]) * factor))
                                lot[2] = float(lot[2]) / factor

                c_idx = code_to_item_idx.get(code)
                if c_idx is not None and last_known_close_arr[c_idx] > 0.0:
                    ex_lkc = calc_ex_reference_price(float(last_known_close_arr[c_idx]), ex_action)
                    last_known_close_arr[c_idx] = ex_lkc
                    last_known_close[code] = ex_lkc
                else:
                    prev_lkc = last_known_close.get(code, 0.0)
                    if prev_lkc > 0.0:
                        last_known_close[code] = calc_ex_reference_price(prev_lkc, ex_action)

            # 1b2. P2-1: Optional delisting liquidation stress scenario (explicitly disclosed, never disguised as market fill)
            if eff_delist_haircut > 0.0 and positions:
                for d_code, d_pos in list(positions.items()):
                    if d_pos.total_shares <= 0:
                        continue
                    d_idx = code_to_item_idx.get(d_code)
                    d_delist_dt = delist_arr[d_idx] if d_idx is not None else ""
                    d_pit_st = _pit_status_on(d_code, t)
                    is_delisted_now = (d_pit_st == "DELISTED") or bool(d_delist_dt and t >= d_delist_dt)
                    if not is_delisted_now:
                        continue
                    ref_px = last_known_close.get(d_code, d_pos.avg_cost)
                    if eff_delist_haircut >= 1.0:
                        liq_px = 0.0
                        gross_liq = 0.0
                        comm_liq = 0.0
                        stamp_liq = 0.0
                        transfer_liq = 0.0
                        total_fee_liq = 0.0
                        net_liq = 0.0
                    else:
                        liq_px = round(max(0.001, ref_px * (1.0 - eff_delist_haircut)), 4)
                        gross_liq = round(d_pos.total_shares * liq_px, 2)
                        fees_liq = calculate_fees(d_pos.asset_type, OrderSide.SELL, gross_liq, fee_config)
                        comm_liq = fees_liq.commission
                        stamp_liq = fees_liq.stamp_duty
                        transfer_liq = fees_liq.transfer_fee
                        total_fee_liq = fees_liq.total_fee
                        net_liq = max(0.0, round(gross_liq - total_fee_liq, 2))
                    cash = round(cash + net_liq, 2)
                    positions.pop(d_code, None)
                    holding_lots.pop(d_code, None)
                    carried_sells.pop(d_code, None)
                    consecutive_suspended_days.pop(d_code, None)
                    delisted_forced_exit_count += 1
                    trades.append(
                        TradeRecord(
                            account="backtest",
                            trade_date=t,
                            code=d_code,
                            name=d_pos.name,
                            asset_type=d_pos.asset_type,
                            side=OrderSide.SELL,
                            shares=d_pos.total_shares,
                            price=liq_px,
                            gross_amount=gross_liq,
                            commission=comm_liq,
                            stamp_duty=stamp_liq,
                            transfer_fee=transfer_liq,
                            total_fee=total_fee_liq,
                            net_cash_flow=net_liq,
                            note=f"delist_stress_liquidation(haircut={eff_delist_haircut:.0%})",
                        )
                    )
                    risk_events.append(
                        RiskEventRecord.model_construct(
                            trade_date=t,
                            code=d_code,
                            rule_name="DELIST_STRESS_LIQUIDATION",
                            action_taken="FORCE_SELL",
                            ref_price=liq_px,
                            notional_amount=gross_liq,
                            detail=f"退市清算压力情景（折价 {eff_delist_haircut:.0%}，原末次收盘 {ref_px:.3f}）",
                        )
                    )

            # 1c. P1-1 / P2-1: Retry carried-over sell orders blocked by prior limit-down/suspension/volume-cap
            if carried_sells:
                for c_code, (c_plan, ttl_left, c_is_hard) in list(carried_sells.items()):
                    c_pos = positions.get(c_code)
                    if c_pos is None or c_pos.available_shares <= 0:
                        carried_sells.pop(c_code, None)
                        continue
                    arr_c = prepared.symbol_arrays.get(c_code)
                    pos_idx_c = arr_c.date_to_pos.get(t) if arr_c is not None else None
                    if arr_c is None or pos_idx_c is None:
                        if ttl_left <= 1:
                            carried_sells.pop(c_code, None)
                            carried_sell_expired_count += 1
                        else:
                            carried_sells[c_code] = (c_plan, ttl_left - 1, c_is_hard)
                        continue
                    ex_act_c = day_actions.get(c_code)
                    lot_sc_c = (1.0 + max(0.0, float(ex_act_c.bonus_shares_ratio))) if ex_act_c else 1.0
                    c_fill_px = (
                        float(arr_c.raw_vwap[pos_idx_c])
                        if fill_mode == "next_vwap"
                        else float(arr_c.raw_open_or_close[pos_idx_c])
                    )
                    sold_sh_c, desired_sh_c = execute_sell(
                        plan=c_plan,
                        trade_date=t,
                        raw_price=c_fill_px,
                        prev_raw_close=float(arr_c.prev_raw_close_ex[pos_idx_c]),
                        suspended=bool(arr_c.is_exec_suspended[pos_idx_c]),
                        note="carried_sell",
                        raw_high=float(arr_c.raw_high_for_open[pos_idx_c]),
                        lot_scale=lot_sc_c,
                        daily_volume_shares=float(arr_c.volume_shares[pos_idx_c]),
                    )
                    if sold_sh_c > 0:
                        carried_sell_filled_count += 1
                        if c_is_hard:
                            _record_hard_stop_cooldown(c_code, t, cal_idx)
                        rem_c = max(0, desired_sh_c - sold_sh_c)
                        if rem_c > 0 and c_code in positions and positions[c_code].available_shares > 0 and ttl_left > 1:
                            rem_plan_c = c_plan.model_copy(
                                update={
                                    "delta_shares": -min(rem_c, positions[c_code].available_shares),
                                    "target_shares": max(0, positions[c_code].total_shares - rem_c),
                                }
                            )
                            carried_sells[c_code] = (rem_plan_c, ttl_left - 1, c_is_hard)
                        else:
                            carried_sells.pop(c_code, None)
                    elif ttl_left <= 1:
                        carried_sells.pop(c_code, None)
                        carried_sell_expired_count += 1
                    else:
                        carried_sells[c_code] = (c_plan, ttl_left - 1, c_is_hard)

            # 2. If next_open or next_vwap mode, execute pending orders from day t-1 at day t's raw_open / raw_vwap
            if fill_mode in ("next_open", "next_vwap") and pending_orders:
                orders_to_fill = pending_orders
                pending_orders = []
                exec_note_prefix = "next_vwap" if fill_mode == "next_vwap" else "next_open"

                sell_plans = [
                    p for p in orders_to_fill if p.side == OrderSide.SELL and p.delta_shares < 0
                ]
                buy_plans = [
                    p for p in orders_to_fill if p.side == OrderSide.BUY and p.delta_shares > 0
                ]

                for plan in sell_plans:
                    arr = prepared.symbol_arrays.get(plan.code)
                    if arr is None:
                        continue
                    pos_idx = arr.date_to_pos.get(t)
                    if pos_idx is None:
                        _queue_carried_sell(plan, plan.code in pending_hard_stop_codes)
                        continue
                    exec_px = (
                        float(arr.raw_vwap[pos_idx])
                        if fill_mode == "next_vwap"
                        else float(arr.raw_open_or_close[pos_idx])
                    )
                    raw_high = float(arr.raw_high_for_open[pos_idx])
                    ref_prev_close = float(arr.prev_raw_close_ex[pos_idx])
                    ex_action = day_actions.get(plan.code)
                    lot_scale = (1.0 + max(0.0, float(ex_action.bonus_shares_ratio))) if ex_action else 1.0
                    sold_sh, desired_sh = execute_sell(
                        plan=plan,
                        trade_date=t,
                        raw_price=exec_px,
                        prev_raw_close=ref_prev_close,
                        suspended=bool(arr.is_exec_suspended[pos_idx]),
                        note=f"{exec_note_prefix}_sell",
                        raw_high=raw_high,
                        lot_scale=lot_scale,
                        daily_volume_shares=float(arr.volume_shares[pos_idx]),
                    )
                    if sold_sh > 0 and plan.code in pending_hard_stop_codes:
                        _record_hard_stop_cooldown(plan.code, t, cal_idx)
                    if sold_sh == 0:
                        _queue_carried_sell(plan, plan.code in pending_hard_stop_codes)
                    elif desired_sh > sold_sh:
                        _queue_carried_sell(
                            plan,
                            plan.code in pending_hard_stop_codes,
                            remaining_shares=desired_sh - sold_sh,
                            count_missed=False,
                        )

                pending_hard_stop_codes.clear()

                for plan in buy_plans:
                    arr = prepared.symbol_arrays.get(plan.code)
                    if arr is None:
                        continue
                    pos_idx = arr.date_to_pos.get(t)
                    if pos_idx is None:
                        continue
                    exec_px = (
                        float(arr.raw_vwap[pos_idx])
                        if fill_mode == "next_vwap"
                        else float(arr.raw_open_or_close[pos_idx])
                    )
                    raw_low = float(arr.raw_low_for_open[pos_idx])
                    ref_prev_close = float(arr.prev_raw_close_ex[pos_idx])
                    ex_action = day_actions.get(plan.code)
                    lot_scale = (1.0 + max(0.0, float(ex_action.bonus_shares_ratio))) if ex_action else 1.0
                    # Causal ATR at day t open comes from day t-1 close (adjusted for any split on day t)
                    causal_atr = float(arr.atr_raw[pos_idx - 1]) if pos_idx >= 1 else 0.0
                    if causal_atr > 0.0 and lot_scale > 1.0 + 1e-9:
                        causal_atr = causal_atr / lot_scale
                    execute_buy(
                        plan=plan,
                        trade_date=t,
                        raw_price=exec_px,
                        prev_raw_close=ref_prev_close,
                        suspended=bool(arr.is_exec_suspended[pos_idx]),
                        entry_atr=causal_atr,
                        note=f"{exec_note_prefix}_buy",
                        raw_low=raw_low,
                        lot_scale=lot_scale,
                        daily_volume_shares=float(arr.volume_shares[pos_idx]),
                    )

            # 2b. Optional intraday stop path approximation (if raw_low breaches stop level)
            if eff_intraday_stop and positions:
                for code, pos in list(positions.items()):
                    if pos.available_shares <= 0 or pos.avg_cost <= 0.0:
                        continue
                    arr = prepared.symbol_arrays.get(code)
                    if arr is None:
                        continue
                    pos_idx = arr.date_to_pos.get(t)
                    if pos_idx is None or arr.is_exec_suspended[pos_idx]:
                        continue
                    raw_open = float(arr.raw_open_or_close[pos_idx])
                    raw_high = float(arr.raw_high_for_open[pos_idx])
                    raw_low = float(arr.raw_low_for_open[pos_idx])
                    if raw_low <= 0.0:
                        continue

                    ex_action = day_actions.get(code)
                    lot_scale = (1.0 + max(0.0, float(ex_action.bonus_shares_ratio))) if ex_action else 1.0
                    causal_atr = float(arr.atr_raw[pos_idx - 1]) if pos_idx >= 1 else 0.0
                    if causal_atr > 0.0 and lot_scale > 1.0 + 1e-9:
                        causal_atr = causal_atr / lot_scale

                    hard_stop_px = compute_hard_stop_price(
                        avg_cost=pos.avg_cost,
                        entry_atr=pos.entry_atr,
                        current_atr=causal_atr,
                        hard_stop_pct=float(active_day_profile.hard_stop_pct),
                        hard_stop_min_pct=float(getattr(active_day_profile, "hard_stop_min_pct", 0.04)),
                        hard_stop_atr_mult=float(active_day_profile.hard_stop_atr_mult),
                    )

                    prior_peak = max(pos.peak_price, pos.avg_cost)
                    _, trail_stop_px = compute_trailing_stop_price(
                        avg_cost=pos.avg_cost,
                        peak_price=prior_peak,
                        current_price=prior_peak,
                        current_atr=causal_atr,
                        already_activated=pos.trailing_activated,
                        trailing_activate_pct=float(active_day_profile.trailing_activate_pct),
                        trailing_drawdown_pct=float(active_day_profile.trailing_drawdown_pct),
                        trailing_min_pct=float(getattr(active_day_profile, "trailing_min_pct", 0.035)),
                        trailing_atr_mult=float(active_day_profile.trailing_atr_mult),
                    )

                    hit_hard = hard_stop_px is not None and raw_low <= hard_stop_px
                    hit_trail = (not hit_hard) and (trail_stop_px is not None and raw_low <= trail_stop_px)
                    if not (hit_hard or hit_trail):
                        continue

                    stop_lvl = hard_stop_px if hit_hard else float(trail_stop_px)
                    rule_name = "INTRADAY_HARD_STOP" if hit_hard else "INTRADAY_TRAILING_STOP"
                    fill_base = raw_open if raw_open <= stop_lvl else max(raw_low, stop_lvl * (1.0 - extra_stop_slip))
                    ref_prev_close = float(arr.prev_raw_close_ex[pos_idx])
                    sell_plan = OrderPlan.model_construct(
                        code=code,
                        name=pos.name,
                        asset_type=pos.asset_type,
                        action=SignalAction.SELL,
                        side=OrderSide.SELL,
                        score=0.0,
                        current_shares=pos.total_shares,
                        available_shares=pos.available_shares,
                        target_shares=pos.total_shares - pos.available_shares,
                        delta_shares=-pos.available_shares,
                        ref_price=fill_base,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=0.0,
                        target_weight=0.0,
                        executable=True,
                        reasons=[],
                        warnings=[],
                        hard_stop_price=None,
                        trailing_stop_price=None,
                        next_buy_trigger_price=None,
                        next_sell_trigger_price=None,
                        suggested_limit_price=None,
                        bid1_price=None,
                        ask1_price=None,
                        spread_bps=None,
                        limit_price_note="",
                    )
                    sold_intra_sh, desired_intra_sh = execute_sell(
                        plan=sell_plan,
                        trade_date=t,
                        raw_price=fill_base,
                        prev_raw_close=ref_prev_close,
                        suspended=False,
                        note=rule_name.lower(),
                        raw_high=raw_high,
                        daily_volume_shares=float(arr.volume_shares[pos_idx]),
                    )
                    if sold_intra_sh > 0:
                        risk_events.append(
                            RiskEventRecord.model_construct(
                                trade_date=t,
                                code=code,
                                rule_name=rule_name,
                                action_taken="FORCE_SELL",
                                ref_price=round(fill_base, 4),
                                notional_amount=round(sold_intra_sh * fill_base, 2),
                                detail=f"盘中最低价 {raw_low:.3f} 击穿止损/止盈位 {stop_lvl:.3f}",
                            )
                        )
                        if hit_hard:
                            _record_hard_stop_cooldown(code, t, cal_idx)
                    if sold_intra_sh == 0:
                        _queue_carried_sell(sell_plan, hit_hard)
                    elif desired_intra_sh > sold_intra_sh:
                        _queue_carried_sell(
                            sell_plan,
                            hit_hard,
                            remaining_shares=desired_intra_sh - sold_intra_sh,
                            count_missed=False,
                        )

            # 3. Update latest prices and position peaks using day t raw_close (vectorized)
            rc_row = raw_close_mat[cal_idx]
            valid_bar_row = valid_bar_mat[cal_idx]
            last_known_close_arr[valid_bar_row] = rc_row[valid_bar_row]

            for code, pos in positions.items():
                c_idx = code_to_item_idx.get(code)
                if c_idx is not None:
                    rc = float(last_known_close_arr[c_idx])
                    if rc > 0.0:
                        last_known_close[code] = rc
                else:
                    rc = last_known_close.get(code, 0.0)
                if rc > pos.peak_price:
                    pos.peak_price = rc

            # 4. Refresh mark-to-market, evaluate drawdown guard & causal style regimes
            pre_mv = 0.0
            for code, pos in positions.items():
                mark_px = last_known_close.get(code, pos.avg_cost)
                mv = round(pos.total_shares * mark_px, 2)
                cost_basis = pos.total_shares * pos.avg_cost
                pos.last_price = mark_px
                pos.market_value = mv
                pos.unrealized_pnl = round(mv - cost_basis, 2)
                pos.unrealized_pnl_pct = (
                    (mark_px - pos.avg_cost) / pos.avg_cost if pos.avg_cost > 0.0 else 0.0
                )
                pre_mv += mv

            pre_mv = round(pre_mv, 2)
            pre_equity = round(cash + pre_mv, 2)
            pre_pnl = round(pre_equity - initial_capital, 2)

            dd_state = evaluate_drawdown_guard(
                current_equity=pre_equity,
                peak_equity=max(equity_peak, pre_equity),
                base_profile_name=profile_name,
                prev_level=prev_dd_level,
                config=base_cfg,
                halted_days=dd_halted_days,
                probation_anchor_drawdown=dd_probation_anchor,
            )
            if dd_state.active_level == "HALTED":
                dd_halted_days = 1 if prev_dd_level != "HALTED" else dd_halted_days + 1
            else:
                dd_halted_days = 0

            if dd_state.active_level == "HALTED" and prev_dd_level != "HALTED":
                risk_events.append(
                    RiskEventRecord.model_construct(
                        trade_date=t,
                        code="PORTFOLIO",
                        rule_name="DRAWDOWN_HALT",
                        action_taken="HALT",
                        ref_price=round(pre_equity, 2),
                        notional_amount=round(pre_mv, 2),
                        detail=dd_state.message or "触发账户回撤熔断",
                    )
                )

            prev_dd_level = dd_state.active_level
            dd_probation_anchor = dd_state.probation_anchor_drawdown
            if (
                dd_state.active_level != "NORMAL"
                and dd_state.effective_profile in base_cfg.profiles
            ):
                day_profile = base_cfg.profiles[dd_state.effective_profile]
            else:
                day_profile = profile
            active_day_profile = day_profile

            for pos in positions.values():
                if not pos.trailing_activated and pos.avg_cost > 0.0:
                    eff_peak = max(pos.peak_price, last_known_close.get(pos.code, 0.0))
                    if (
                        eff_peak > 0.0
                        and ((eff_peak - pos.avg_cost) / pos.avg_cost)
                        >= day_profile.trailing_activate_pct
                    ):
                        pos.trailing_activated = True

            # Fast O(log T) style regime evaluation from precomputed _BenchArrays + causal market breadth
            style_regimes: dict[str, RegimeStatus] = {}
            style_has_slice: dict[str, bool] = {}
            reg_exp_map = day_profile.regime_exposure
            reg_buy_map = day_profile.regime_buy_threshold
            neutral_exp = float(reg_exp_map.get(MarketRegime.NEUTRAL.value, 0.70))
            neutral_buy = float(reg_buy_map.get(MarketRegime.NEUTRAL.value, 64.0))
            day_b20 = breadth_b20_map.get(t)
            day_b60 = breadth_b60_map.get(t)
            day_b20_chg5 = breadth_b20_chg5_map.get(t)
            min_exp_prof = float(getattr(day_profile, "min_exposure", reg_exp_map.get("BEAR", 0.20)))
            max_exp_prof = float(getattr(day_profile, "max_exposure", reg_exp_map.get("BULL", 1.00)))
            bull_th_prof = float(reg_buy_map.get(MarketRegime.BULL.value, 60.0))
            bear_th_prof = float(reg_buy_map.get(MarketRegime.BEAR.value, 70.0))
            crash_th_prof = float(reg_buy_map.get(MarketRegime.CRASH.value, 999.0))
            crash_exp_prof = float(reg_exp_map.get(MarketRegime.CRASH.value, min_exp_prof))

            for bm_code, bm_arr in style_bm_items:
                bm_dates = bm_arr.dates
                if bm_dates:
                    bm_pos = bisect_right(bm_dates, t) - 1
                else:
                    bm_pos = -1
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

                regime = primary_regime.model_copy(
                    update={"max_total_exposure": round(blended_exp, 4)}
                )

            summary = AccountSummary.model_construct(
                account="backtest",
                label="回测账户",
                initial_capital=initial_capital,
                cash=round(cash, 2),
                market_value=pre_mv,
                total_equity=pre_equity,
                total_pnl=pre_pnl,
                total_pnl_pct=(pre_pnl / initial_capital) if initial_capital > 0.0 else 0.0,
                position_ratio=(pre_mv / pre_equity) if pre_equity > 0.0 else 0.0,
                total_shares=0.0,
                unit_nav=1.0,
                net_cash_flow=0.0,
                positions=list(positions.values()),
            )

            # Strictly causal rebalance schedule check (D1-7: pass next calendar date for holiday-week parity)
            next_cal_dt = calendar[cal_idx + 1] if (cal_idx + 1) < len(calendar) else None
            is_rebalance_day = resolve_rebalance_day_backtest(
                cal_idx=cal_idx,
                trade_date=t,
                last_rebal_idx=last_rebal_idx,
                frequency=rebal_freq,
                interval_days=rebal_interval,
                next_trade_date=next_cal_dt,
            )
            if is_rebalance_day:
                last_rebal_idx = cal_idx

            prev_5d_score = regime_score_history[-5] if len(regime_score_history) >= 5 else None
            held_eq_w = (
                sum(
                    p.market_value
                    for p_c, p in positions.items()
                    if p_c in item_map and item_map[p_c].use_market_regime
                ) / pre_equity
                if pre_equity > 0.0
                else 0.0
            )
            early_refill_triggered = should_trigger_right_side_refill(
                enabled=enable_early_refill,
                is_rebalance_day=is_rebalance_day,
                current_regime_score=float(regime.continuous_score),
                prev_5d_regime_score=prev_5d_score,
                target_equity_exposure=float(regime.max_total_exposure),
                held_equity_weight=held_eq_w,
                is_crash=(regime.regime == MarketRegime.CRASH),
                drawdown_halted=bool(dd_state.halt_new_buys),
                min_score_jump=refill_min_jump,
                min_gap=refill_min_gap,
            )
            regime_score_history.append(float(regime.continuous_score))

            position_held_days: dict[str, int] = {}
            for p_code, p_obj in positions.items():
                if p_obj.entry_date in cal_pos_map:
                    position_held_days[p_code] = max(0, cal_idx - cal_pos_map[p_obj.entry_date])
                else:
                    position_held_days[p_code] = 0

            bull_th = float(reg_buy_map.get(MarketRegime.BULL.value, 60.0))
            t_iso_dt = _parse_iso_date(t) if (enable_pretrade and min_listing_days > 0) else None
            t_iso_str = t[:10] if t_iso_dt is not None else ""
            hard_stop_pct_prof = float(day_profile.hard_stop_pct)
            hard_min_prof = float(getattr(day_profile, "hard_stop_min_pct", 0.04))
            hard_atr_mult_prof = float(day_profile.hard_stop_atr_mult)
            trail_act_pct_prof = float(day_profile.trailing_activate_pct)
            trail_dd_pct_prof = float(day_profile.trailing_drawdown_pct)
            trail_min_prof = float(getattr(day_profile, "trailing_min_pct", 0.035))
            trail_atr_mult_prof = float(day_profile.trailing_atr_mult)

            signals: list[Any] = []
            max_order_notionals: dict[str, float] = {}
            day_hard_stop_codes: set[str] = set()

            # Vectorized daily pretrade / tradability / buy-candidate masks
            if stop_loss_cooldowns:
                day_pretrade_ok = pretrade_static_ok_mat[cal_idx].copy()
                for cd_code, cd in stop_loss_cooldowns.items():
                    if t <= cd.cooldown_until:
                        cd_idx = code_to_item_idx.get(cd_code)
                        if cd_idx is not None:
                            day_pretrade_ok[cd_idx] = False
            else:
                day_pretrade_ok = pretrade_static_ok_mat[cal_idx]

            enough_hist_row = enough_hist_mat[cal_idx]
            eff_score_row = eff_score_mat[cal_idx]
            adv_row = adv20_mat[cal_idx]
            can_buy_row = base_buy_mat[cal_idx] & day_pretrade_ok & enough_hist_row & valid_bar_row

            # Per-benchmark threshold & crash arrays (tiny: len(unique_bms) ~ 1-6)
            if enable_composite_reg:
                bm_reg_objs: list[RegimeStatus] = [regime for _ in unique_bms]
            else:
                bm_reg_objs = [
                    style_regimes.get(b, regime) if style_has_slice.get(b, False) else regime
                    for b in unique_bms
                ]
            bm_is_crash_arr = np.array([r.regime == MarketRegime.CRASH for r in bm_reg_objs], dtype=bool)
            bm_buy_th_arr = np.array(
                [max(float(r.buy_threshold), 999.0) if r.regime == MarketRegime.CRASH else float(r.buy_threshold) for r in bm_reg_objs],
                dtype=float,
            )
            item_is_crash = np.where(item_use_regime_arr, bm_is_crash_arr[item_bm_idx_arr], False)
            item_buy_th = np.where(item_use_regime_arr, bm_buy_th_arr[item_bm_idx_arr], def_etf_buy_th)
            def_ma_ref_mat = ma60_filled_mat if def_scoring_mode == "trend_ma60" else ma20_filled_mat
            def_ma_ok = item_use_regime_arr | (adj_close_mat[cal_idx] >= def_ma_ref_mat[cal_idx])
            nonheld_buy_mask = can_buy_row & (~item_is_crash) & (eff_score_row >= item_buy_th) & def_ma_ok

            held_indices: list[int] = []
            held_idx_set: set[int] = set()
            for p_code in positions:
                p_idx = code_to_item_idx.get(p_code)
                if p_idx is not None and valid_bar_row[p_idx]:
                    held_indices.append(p_idx)
                    held_idx_set.add(p_idx)

            has_buy_sig = False
            allow_full_buy_scan = is_rebalance_day or early_refill_triggered
            if allow_full_buy_scan:
                buy_cand_indices = np.flatnonzero(nonheld_buy_mask)
                active_indices: list[int] = list(held_indices)
                for b_i in buy_cand_indices:
                    bi = int(b_i)
                    if bi not in held_idx_set:
                        active_indices.append(bi)
                active_idx_set = set(active_indices)
            elif enable_same_day_def:
                def_buy_indices = np.flatnonzero(nonheld_buy_mask & (~item_use_regime_arr))
                active_indices = list(held_indices)
                for b_i in def_buy_indices:
                    bi = int(b_i)
                    if bi not in held_idx_set:
                        active_indices.append(bi)
                active_idx_set = set(active_indices)
            else:
                active_indices = held_indices
                active_idx_set = held_idx_set

            # Build _FastSignal ONLY for held positions (+ buy candidates on rebalance/takeover/refill days)
            pos_row = pos_idx_mat[cal_idx]
            base_sell_row = base_sell_mat[cal_idx]
            pit_susp_row = pit_susp_mat[cal_idx]
            adj_row = adj_close_mat[cal_idx]
            ma20_row = ma20_filled_mat[cal_idx]
            def_ma_ref_row = def_ma_ref_mat[cal_idx]

            for item_idx in active_indices:
                item = items[item_idx]
                code = item.code
                pos_idx = int(pos_row[item_idx])
                arr = sym_arrs[item_idx]
                sym_regime = bm_reg_objs[int(item_bm_idx_arr[item_idx])]
                pretrade_can_buy = bool(day_pretrade_ok[item_idx])
                pretrade_blocked = not pretrade_can_buy
                if enable_pretrade and adv_ratio > 0.0:
                    adv_val = float(adv_row[item_idx])
                    if adv_val > 0.0:
                        max_order_notionals[code] = round(adv_val * adv_ratio, 2)

                raw_close = float(rc_row[item_idx])
                pos_obj = positions.get(code)

                if not enough_hist_row[item_idx]:
                    signals.append(
                        _FastSignal(
                            code=code,
                            name=item.name,
                            asset_type=item.asset_type,
                            trade_date=t,
                            price=round(raw_close, 4),
                            action=SignalAction.WAIT,
                            score=0.0,
                            breakdown=_FastBreakdown(),
                            risk=_FastRisk(
                                can_buy_today=False,
                                can_sell_today=True,
                                pretrade_blocked=pretrade_blocked,
                            ),
                            atr_raw=0.0,
                            use_market_regime=item.use_market_regime,
                            benchmark_code=sym_regime.benchmark_code,
                        )
                    )
                    continue

                total_score = float(eff_score_row[item_idx])
                safe_atr_raw = float(arr.atr_raw[pos_idx])
                can_buy_today = bool(can_buy_row[item_idx])
                can_sell_today = bool(base_sell_row[item_idx]) and (not bool(pit_susp_row[item_idx]))

                hard_stop_triggered = False
                trailing_stop_triggered = False
                time_stop_triggered = False
                trailing_activated = False
                hard_stop_price: float | None = None
                trailing_stop_price: float | None = None

                if pos_obj is not None and pos_obj.total_shares > 0:
                    if pos_obj.available_shares <= 0:
                        can_sell_today = False
                    trailing_activated = bool(pos_obj.trailing_activated)
                    avg_cost = float(pos_obj.avg_cost)
                    if avg_cost > 0.0 and raw_close > 0.0:
                        if enable_time_stop:
                            if pos_obj.entry_date in cal_pos_map:
                                held_days = max(0, cal_idx - cal_pos_map[pos_obj.entry_date])
                            else:
                                ed_dt = _parse_iso_date(pos_obj.entry_date)
                                td_dt = t_iso_dt or _parse_iso_date(t)
                                held_days = (td_dt - ed_dt).days if (td_dt and ed_dt) else 0
                        else:
                            held_days = 0
                        (
                            hard_stop_triggered,
                            trailing_stop_triggered,
                            time_stop_triggered,
                            trailing_activated,
                            hard_stop_price,
                            trailing_stop_price,
                        ) = evaluate_position_stops(
                            avg_cost=avg_cost,
                            peak_price=float(pos_obj.peak_price),
                            current_price=raw_close,
                            entry_atr=float(pos_obj.entry_atr),
                            current_atr=safe_atr_raw,
                            already_trailing_activated=trailing_activated,
                            hard_stop_pct=hard_stop_pct_prof,
                            hard_stop_min_pct=hard_min_prof,
                            hard_stop_atr_mult=hard_atr_mult_prof,
                            trailing_activate_pct=trail_act_pct_prof,
                            trailing_drawdown_pct=trail_dd_pct_prof,
                            trailing_min_pct=trail_min_prof,
                            trailing_atr_mult=trail_atr_mult_prof,
                            enable_time_stop=enable_time_stop,
                            held_days=held_days,
                            time_stop_days=time_stop_days,
                            time_stop_min_pnl=time_stop_min_pnl,
                            time_stop_max_score=time_stop_max_score,
                            current_score=total_score,
                        )
                    if trailing_activated:
                        pos_obj.trailing_activated = True

                action = decide_action(
                    total_score=total_score,
                    adj_close=float(adj_row[item_idx]),
                    ma20=float(ma20_row[item_idx]),
                    buy_threshold=float(item_buy_th[item_idx]),
                    sell_threshold=sell_threshold,
                    is_crash_blocked=bool(item_is_crash[item_idx]),
                    position=pos_obj,
                    risk_hard_stop=hard_stop_triggered,
                    risk_trailing_stop=trailing_stop_triggered,
                    risk_time_stop=time_stop_triggered,
                    can_buy_today=can_buy_today,
                    is_defensive=not item.use_market_regime,
                    ma_defensive_ok=(bool(adj_row[item_idx] >= def_ma_ref_row[item_idx]) if not item.use_market_regime else None),
                )

                if hard_stop_triggered:
                    day_hard_stop_codes.add(code)
                if action == SignalAction.BUY and can_buy_today and (
                    allow_full_buy_scan or (enable_same_day_def and not item.use_market_regime)
                ):
                    has_buy_sig = True

                signals.append(
                    _FastSignal(
                        code=code,
                        name=item.name,
                        asset_type=item.asset_type,
                        trade_date=t,
                        price=round(raw_close, 4),
                        action=action,
                        score=total_score,
                        breakdown=_FastBreakdown(),
                        risk=_FastRisk(
                            can_buy_today=can_buy_today,
                            can_sell_today=can_sell_today,
                            hard_stop_triggered=hard_stop_triggered,
                            trailing_stop_triggered=trailing_stop_triggered,
                            time_stop_triggered=time_stop_triggered,
                            trailing_activated=trailing_activated,
                            pretrade_blocked=pretrade_blocked,
                            hard_stop_price=hard_stop_price,
                            trailing_stop_price=trailing_stop_price,
                        ),
                        atr_raw=round(safe_atr_raw, 4),
                        use_market_regime=item.use_market_regime,
                        benchmark_code=sym_regime.benchmark_code,
                    )
                )

            # Defer PRETRADE_GATE risk attribution for excluded non-held blocked symbols to vectorized post-loop aggregation
            blocked_excl_mask = valid_bar_row & (~day_pretrade_ok)
            if np.any(blocked_excl_mask):
                if active_indices:
                    blocked_excl_mask = blocked_excl_mask.copy()
                    blocked_excl_mask[active_indices] = False
                b_idx_arr = np.flatnonzero(blocked_excl_mask)
                if len(b_idx_arr) > 0:
                    fast_pretrade_days.append(
                        (cal_idx, b_idx_arr, round(day_profile.max_single_weight * pre_equity, 2))
                    )

            eq_valid_bar_mask = valid_bar_row & item_use_regime_arr
            eq_valid_count_all = int(np.count_nonzero(eq_valid_bar_mask))
            valid_eq_count_pos = int(np.count_nonzero(eq_valid_bar_mask & (eff_score_row > 0.0)))
            has_eq_signals_day = eq_valid_count_all > 0

            rank_map_override: dict[str, int] | None = None
            if allow_full_buy_scan and eq_valid_count_all > 0 and active_indices:
                eq_v_idx = np.flatnonzero(eq_valid_bar_mask)
                eq_order = np.lexsort((code_tiebreak_arr[eq_v_idx], -eff_score_row[eq_v_idx]))
                sorted_eq_idx = eq_v_idx[eq_order]
                rank_arr = np.empty(n_items, dtype=np.int32)
                rank_arr[sorted_eq_idx] = np.arange(1, len(sorted_eq_idx) + 1, dtype=np.int32)
                rank_map_override = {
                    items[idx].code: int(rank_arr[idx])
                    for idx in active_indices
                    if item_use_regime_arr[idx]
                }
            elif allow_full_buy_scan:
                rank_map_override = {}

            corr_df: pd.DataFrame | None = None
            cov_df: pd.DataFrame | None = None
            pos_in_all = prepared.all_cal_idx.get(t)
            need_corr = (
                enable_corr_pen
                and (not dd_state.halt_new_buys)
                and has_buy_sig
                and pos_in_all is not None
            )
            need_cov = (
                enable_vol_tgt
                and (bool(positions) or has_buy_sig)
                and pos_in_all is not None
            )
            if need_corr or need_cov:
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
                local_cols = sorted(
                    code_to_col[c]
                    for c in local_focus
                    if c in code_to_col
                )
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

            orders = allocate_orders(
                signals=signals,
                summary=summary,
                regime=regime,
                config=eff_config,
                fee_config=fee_config,
                profile=day_profile,
                style_regimes=style_regimes,
                corr_matrix=corr_df,
                drawdown_guard=dd_state,
                cov_matrix=cov_df,
                industries=cached_pit_industries,
                max_order_notionals=max_order_notionals or None,
                risk_events=risk_events,
                executable_only=True,
                is_rebalance_day=is_rebalance_day,
                early_refill_triggered=early_refill_triggered,
                position_held_days=position_held_days,
                rank_map_override=rank_map_override,
                valid_eq_count_override=valid_eq_count_pos,
                equity_ranked_count_override=eq_valid_count_all,
                has_equity_signals_override=has_eq_signals_day,
            )

            # 5. Queue executable orders for day t+1 open/vwap
            # P2-1 Priority: cancel stale non-hard-stop carried sells on signal reversal (BUY/HOLD)
            if carried_sells and signals:
                sig_action_map = {s.code: s.action for s in signals}
                for c_code, (_, _, c_is_hard) in list(carried_sells.items()):
                    if not c_is_hard and sig_action_map.get(c_code) in (SignalAction.BUY, SignalAction.HOLD):
                        carried_sells.pop(c_code, None)

            pending_orders = [
                p
                for p in orders
                if p.executable and p.side is not None and p.delta_shares != 0
            ]
            pending_hard_stop_codes = {
                p.code
                for p in pending_orders
                if p.side == OrderSide.SELL and p.code in day_hard_stop_codes
            }

            # 6. End-of-day mark-to-market & long-suspension tracking
            post_mv = 0.0
            for code, p in positions.items():
                c_idx = code_to_item_idx.get(code)
                arr_p = prepared.symbol_arrays.get(code)
                p_pos_idx = arr_p.date_to_pos.get(t) if arr_p is not None else None
                is_susp_eod = (
                    (p_pos_idx is None)
                    or bool(arr_p is not None and arr_p.is_exec_suspended[p_pos_idx])
                    or (_pit_status_on(code, t) == "SUSPENDED")
                )
                if is_susp_eod:
                    consecutive_suspended_days[code] = consecutive_suspended_days.get(code, 0) + 1
                    if consecutive_suspended_days[code] >= eff_long_susp_days:
                        long_suspended_position_days += 1
                else:
                    consecutive_suspended_days[code] = 0
                if c_idx is not None and last_known_close_arr[c_idx] > 0.0:
                    mk_px = float(last_known_close_arr[c_idx])
                else:
                    mk_px = last_known_close.get(code, p.avg_cost)
                post_mv += p.total_shares * mk_px
            for stale_c in list(consecutive_suspended_days.keys()):
                if stale_c not in positions:
                    consecutive_suspended_days.pop(stale_c, None)
            post_mv = round(post_mv, 2)
            equity = round(cash + post_mv, 2)
            nav = equity / initial_capital
            pos_ratio = (post_mv / equity) if equity > 0.0 else 0.0
            if equity > equity_peak:
                equity_peak = equity
            drawdown = ((equity_peak - equity) / equity_peak) if equity_peak > 0.0 else 0.0
            drawdown = min(1.0, max(0.0, drawdown))

            equity_curve.append(
                {
                    "trade_date": t,
                    "equity": equity,
                    "nav": round(nav, 6),
                    "cash": round(cash, 2),
                    "position_ratio": round(pos_ratio, 6),
                    "benchmark_nav": round(bench_nav.get(t, 1.0), 6),
                    "buy_hold_nav": round(bh_nav.get(t, 1.0), 6),
                    "ma20_nav": round(ma20_nav.get(t, 1.0), 6),
                    "drawdown": round(drawdown, 6),
                    "regime": regime.regime.value,
                    "regime_exposure": round(float(regime.max_total_exposure), 4),
                    "breadth_ma20": round(float(day_b20), 4) if day_b20 is not None else None,
                    "breadth_ma60": round(float(day_b60), 4) if day_b60 is not None else None,
                    "is_rebalance_day": bool(is_rebalance_day),
                    "effective_profile": dd_state.effective_profile,
                }
            )

        # Overall comparison returns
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

    def _resolve_profile(
        self,
        profile_name: str,
        profile_override: RiskProfile | None,
    ) -> RiskProfile:
        if profile_override is not None:
            return profile_override
        if profile_name in self.config.profiles:
            return self.config.profiles[profile_name]
        raise KeyError(f"Unknown risk profile: {profile_name}")

    def run(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None = None,
        initial_capital: float = 100000.0,
        fill_mode: str = "next_open",
        profile_name: str = "aggressive",
        fee_config: FeeConfig | None = None,
        profile_override: RiskProfile | None = None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        enable_intraday_stop: bool | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        security_status_history: list[SecurityStatusRecord] | None = None,
        dataset_hash: str | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
        enable_dividend_tax: bool | None = None,
        enable_pending_sell_carryover: bool | None = None,
        pending_sell_ttl_days: int | None = None,
    ) -> BacktestResult:
        """Run a causal day-by-day backtest and compute full metrics & comparison curves."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        profile = self._resolve_profile(profile_name, profile_override)
        effective_fees = fee_config or self.config.get_account_config("paper").fees
        prepared = self._prepare_data(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            start_date=start_date,
            end_date=end_date,
            style_benchmark_dfs=style_benchmark_dfs,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        return self._run_prepared(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode=fill_mode,
            profile_name=profile_name,
            profile=profile,
            fee_config=effective_fees,
            scoring_mode=scoring_mode,
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=enable_intraday_stop,
            pit_snapshots=pit_snapshots,
            security_status_history=security_status_history,
            dataset_hash=dataset_hash,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
            enable_dividend_tax=enable_dividend_tax,
            enable_pending_sell_carryover=enable_pending_sell_carryover,
            pending_sell_ttl_days=pending_sell_ttl_days,
        )

    def _run_prepared_with(self, params: _PreparedRunParams, **overrides: Any) -> BacktestResult:
        eff = replace(params, **overrides) if overrides else params
        return self._run_prepared(
            items=eff.items,
            prepared=eff.prepared,
            start_date=eff.start_date,
            end_date=eff.end_date,
            initial_capital=eff.initial_capital,
            fill_mode=eff.fill_mode,
            profile_name=eff.profile_name,
            profile=eff.profile,
            fee_config=eff.fee_config,
            scoring_mode=eff.scoring_mode,
            instruments_by_code=eff.instruments_by_code,
            enable_intraday_stop=eff.enable_intraday_stop,
            pit_snapshots=eff.pit_snapshots,
            pit_financials=eff.pit_financials,
            earnings_forecasts=eff.earnings_forecasts,
        )

    def compare_scoring_modes(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None = None,
        initial_capital: float = 100000.0,
        fill_mode: str = "next_open",
        profile_name: str = "aggressive",
        fee_config: FeeConfig | None = None,
        profile_override: RiskProfile | None = None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        enable_intraday_stop: bool | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
    ) -> tuple[BacktestResult, BacktestResult]:
        """Run alpha_static_pit and alpha_ml backtests sharing one data preparation pass."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        profile = self._resolve_profile(profile_name, profile_override)
        effective_fees = fee_config or self.config.get_account_config("paper").fees
        prepared = self._prepare_data(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            start_date=start_date,
            end_date=end_date,
            style_benchmark_dfs=style_benchmark_dfs,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        base_params = _PreparedRunParams(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode=fill_mode,
            profile_name=profile_name,
            profile=profile,
            fee_config=effective_fees,
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=enable_intraday_stop,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
        )
        res_pit, res_ml = _run_parallel_backtests(
            lambda s_mode: self._run_prepared_with(base_params, scoring_mode=s_mode),
            [("alpha_static_pit",), ("alpha_ml",)],
            max_workers=2,
        )
        return res_pit, res_ml

    def compare_fill_modes(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None = None,
        initial_capital: float = 100000.0,
        profile_name: str = "aggressive",
        fee_config: FeeConfig | None = None,
        profile_override: RiskProfile | None = None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        enable_intraday_stop: bool | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
    ) -> tuple[BacktestResult, BacktestResult]:
        """Run next_open and next_vwap backtests sharing one data preparation and score pass."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        profile = self._resolve_profile(profile_name, profile_override)
        effective_fees = fee_config or self.config.get_account_config("paper").fees
        eff_mode = scoring_mode or self.config.strategy.scoring_mode
        prepared = self._prepare_data(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            start_date=start_date,
            end_date=end_date,
            style_benchmark_dfs=style_benchmark_dfs,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        # Pre-warm shared score cache once before parallel execution
        if prepared.calendar:
            self._get_or_compute_scores(
                prepared,
                items,
                eff_mode,
                instruments_by_code=instruments_by_code,
                pit_snapshots=pit_snapshots,
                security_status_history=self._default_security_status_history,
                dataset_hash=self._default_dataset_hash,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
            )

        base_params = _PreparedRunParams(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode="next_open",
            profile_name=profile_name,
            profile=profile,
            fee_config=effective_fees,
            scoring_mode=eff_mode,
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=enable_intraday_stop,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
        )
        res_open, res_vwap = _run_parallel_backtests(
            lambda f_mode: self._run_prepared_with(base_params, fill_mode=f_mode),
            [("next_open",), ("next_vwap",)],
            max_workers=2,
        )
        return res_open, res_vwap

    def compare_execution_modes(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None = None,
        initial_capital: float = 100000.0,
        profile_name: str = "aggressive",
        fee_config: FeeConfig | None = None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
    ) -> ExecutionGapComparison:
        """Compare next_open vs next_vwap fills with and without intraday stop path simulation."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        profile = self._resolve_profile(profile_name, None)
        eff_fees = fee_config or self.config.get_account_config("paper").fees
        eff_mode = scoring_mode or self.config.strategy.scoring_mode
        prepared = self._prepare_data(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            start_date=start_date,
            end_date=end_date,
            style_benchmark_dfs=style_benchmark_dfs,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        # Pre-warm shared score cache once before running 4 variants in parallel
        if prepared.calendar:
            self._get_or_compute_scores(
                prepared,
                items,
                eff_mode,
                instruments_by_code=instruments_by_code,
                pit_snapshots=pit_snapshots,
                security_status_history=self._default_security_status_history,
                dataset_hash=self._default_dataset_hash,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
            )
        variants = [
            ("next_open (次日开盘)", "next_open", False),
            ("next_open + 盘中止损", "next_open", True),
            ("next_vwap (次日均价)", "next_vwap", False),
            ("next_vwap + 盘中止损", "next_vwap", True),
        ]

        base_params = _PreparedRunParams(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode="next_open",
            profile_name=profile_name,
            profile=profile,
            fee_config=eff_fees,
            scoring_mode=eff_mode,
            instruments_by_code=instruments_by_code,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
        )
        variant_results = _run_parallel_backtests(
            lambda f_mode, intra_stop: self._run_prepared_with(
                base_params,
                fill_mode=f_mode,
                enable_intraday_stop=intra_stop,
            ),
            [(f_mode, intra_stop) for _, f_mode, intra_stop in variants],
            max_workers=min(4, os.cpu_count() or 4),
        )

        rows: list[ExecutionGapRow] = []
        results_by_key: dict[tuple[str, bool], BacktestResult] = {}
        for (label, f_mode, intra_stop), res in zip(variants, variant_results):
            results_by_key[(f_mode, intra_stop)] = res
            rows.append(
                ExecutionGapRow(
                    variant=label,
                    fill_mode=f_mode,
                    intraday_stop=intra_stop,
                    total_return=res.metrics.total_return,
                    annual_return=res.metrics.annual_return,
                    sharpe_ratio=res.metrics.sharpe_ratio,
                    max_drawdown=res.metrics.max_drawdown,
                    excess_return=res.metrics.excess_return,
                    trade_count=res.metrics.trade_count,
                    total_fees=res.metrics.total_fees,
                )
            )

        res_o = results_by_key[("next_open", False)]
        res_os = results_by_key[("next_open", True)]
        res_v = results_by_key[("next_vwap", False)]
        decay = round(res_v.metrics.total_return - res_o.metrics.total_return, 6)
        stop_drag = round(res_os.metrics.total_return - res_o.metrics.total_return, 6)
        survives = all(r.excess_return > 0.0 for r in rows)
        summary = (
            f"次日均价(next_vwap)相对次日开盘(next_open)收益差 {decay:+.2%}；开启盘中止损路径近似影响 {stop_drag:+.2%}；"
            f"4种因果执行假设下历史样本内基准超额"
            f"{'均保持为正（仅反映执行敏感性，不代表样本外稳健性）' if survives else '存在转负场景，需警惕次日执行滑点与过拟合风险'}。"
        )
        return ExecutionGapComparison(
            start_date=res_o.start_date,
            end_date=res_o.end_date,
            profile_name=profile_name,
            scoring_mode=eff_mode,
            rows=rows,
            next_open_vs_next_vwap_return_decay=decay,
            intraday_stop_return_drag=stop_drag,
            excess_survives=survives,
            summary=summary,
            next_open_result=res_o,
            next_vwap_result=res_v,
        )

    def run_parameter_sensitivity(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None = None,
        initial_capital: float = 100000.0,
        fill_mode: str = "next_open",
        profile_name: str = "aggressive",
        fee_config: FeeConfig | None = None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Run a compact 3x2 sensitivity grid over buy threshold offsets and hard stop offsets."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        base_profile = self._resolve_profile(profile_name, None)
        effective_fees = fee_config or self.config.get_account_config("paper").fees
        eff_mode = scoring_mode or self.config.strategy.scoring_mode
        prepared = self._prepare_data(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            start_date=start_date,
            end_date=end_date,
            style_benchmark_dfs=style_benchmark_dfs,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        # Pre-warm shared score cache once before parallel grid execution
        if prepared.calendar:
            self._get_or_compute_scores(
                prepared,
                items,
                eff_mode,
                instruments_by_code=instruments_by_code,
                pit_snapshots=pit_snapshots,
                security_status_history=self._default_security_status_history,
                dataset_hash=self._default_dataset_hash,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
            )

        use_hyst = bool(getattr(self.config.strategy, "enable_rank_hysteresis", False))
        base_exit_pct = getattr(self.config.strategy, "exit_rank_pct", None)
        base_exit_k = int(getattr(self.config.strategy, "exit_rank_top_k", 0))
        grid_specs: list[tuple[float, float, RiskProfile, AppConfig | None]] = []
        for buy_offset, exit_mult in ((-4.0, 0.85), (0.0, 1.0), (4.0, 1.15)):
            shifted_thresholds: dict[str, float] = {}
            for regime_key, base_val in base_profile.regime_buy_threshold.items():
                if base_val >= 900.0:
                    shifted_thresholds[regime_key] = float(base_val)
                else:
                    shifted_thresholds[regime_key] = round(
                        max(40.0, min(95.0, float(base_val) + buy_offset)),
                        2,
                    )
            cfg_ov: AppConfig | None = None
            if use_hyst and abs(exit_mult - 1.0) > 1e-6:
                if base_exit_pct is not None and float(base_exit_pct) > 0.0:
                    new_pct = round(max(0.02, min(0.50, float(base_exit_pct) * exit_mult)), 4)
                    cfg_ov = self.config.model_copy(
                        update={"strategy": self.config.strategy.model_copy(update={"exit_rank_pct": new_pct})}
                    )
                elif base_exit_k > 0:
                    new_k = max(5, int(round(base_exit_k * exit_mult)))
                    cfg_ov = self.config.model_copy(
                        update={"strategy": self.config.strategy.model_copy(update={"exit_rank_top_k": new_k})}
                    )

            for stop_offset in (-0.02, 0.02):
                new_stop_pct = round(
                    max(0.02, min(0.30, float(base_profile.hard_stop_pct) + stop_offset)),
                    4,
                )
                profile_copy = base_profile.model_copy(
                    update={
                        "hard_stop_pct": new_stop_pct,
                        "regime_buy_threshold": shifted_thresholds,
                    }
                )
                grid_specs.append((buy_offset, new_stop_pct, profile_copy, cfg_ov))

        def _run_grid_point(prof_copy: RiskProfile, cfg_ov: AppConfig | None) -> BacktestResult:
            return self._run_prepared(
                items=items,
                prepared=prepared,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                fill_mode=fill_mode,
                profile_name=profile_name,
                profile=prof_copy,
                fee_config=effective_fees,
                scoring_mode=eff_mode,
                instruments_by_code=instruments_by_code,
                pit_snapshots=pit_snapshots,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
                config_override=cfg_ov,
            )

        grid_results = _run_parallel_backtests(
            _run_grid_point,
            [(prof, cfg_ov) for _, _, prof, cfg_ov in grid_specs],
            max_workers=min(len(grid_specs), os.cpu_count() or 4),
        )
        raw_runs: list[tuple[float, float, BacktestResult]] = [
            (buy_offset, new_stop_pct, res)
            for (buy_offset, new_stop_pct, _, _), res in zip(grid_specs, grid_results)
        ]

        trial_count = max(1, len(raw_runs))
        sharpe_vals = [
            float(r.metrics.sharpe_ratio)
            for _, _, r in raw_runs
            if math.isfinite(float(r.metrics.sharpe_ratio))
        ]
        sr_std = float(np.std(sharpe_vals, ddof=1)) if len(sharpe_vals) >= 2 else 0.45
        if not math.isfinite(sr_std) or sr_std <= 1e-6:
            sr_std = 0.45
        in_sample_warning = (
            f"参数敏感性网格属于样本内多重检验（共 {trial_count} 组参数），"
            "请结合 DSR 与样本外走步检验评估过拟合风险，切勿直接按最优行挑参。"
        )

        rows: list[dict[str, Any]] = []
        for buy_offset, new_stop_pct, res in raw_runs:
            n_obs, skew, kurt = compute_return_moments(res.equity_curve)
            dsr = compute_deflated_sharpe_ratio(
                observed_sharpe=float(res.metrics.sharpe_ratio),
                n_obs=n_obs,
                skew=skew,
                kurtosis=kurt,
                trial_count=trial_count,
                sr_std_across_trials=sr_std,
            )
            rows.append(
                {
                    "buy_offset": buy_offset,
                    "stop_pct": new_stop_pct,
                    "total_return": res.metrics.total_return,
                    "annual_return": res.metrics.annual_return,
                    "max_drawdown": res.metrics.max_drawdown,
                    "sharpe_ratio": res.metrics.sharpe_ratio,
                    "trade_count": res.metrics.trade_count,
                    "dsr": dsr,
                    "in_sample_warning": in_sample_warning,
                }
            )
        return rows

    def run_layered_attribution_backtest(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None = None,
        initial_capital: float = 100000.0,
        fill_mode: str = "next_open",
        profile_name: str = "aggressive",
        fee_config: FeeConfig | None = None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        enable_intraday_stop: bool | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
    ) -> LayeredBacktestResult:
        """Three-layer attribution backtest: L1 Signal -> L2 Risk Overlay -> L3 Execution Net (P2-1)."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        profile = self._resolve_profile(profile_name, None)
        effective_fees = fee_config or self.config.get_account_config("paper").fees
        eff_mode = scoring_mode or self.config.strategy.scoring_mode
        prepared = self._prepare_data(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            start_date=start_date,
            end_date=end_date,
            style_benchmark_dfs=style_benchmark_dfs,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        if prepared.calendar:
            self._get_or_compute_scores(
                prepared,
                items,
                eff_mode,
                instruments_by_code=instruments_by_code,
                pit_snapshots=pit_snapshots,
                security_status_history=self._default_security_status_history,
                dataset_hash=self._default_dataset_hash,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
            )

        zero_fees = FeeConfig(
            stock_commission_rate=0.0,
            stock_min_commission=0.0,
            stock_stamp_duty_rate=0.0,
            stock_transfer_fee_rate=0.0,
            etf_commission_rate=0.0,
            etf_min_commission=0.0,
        )

        # Layer 1: Signal-only (no regime/dd-guard/stops/vol-targeting/corr-penalty, zero cost)
        l1_strat = self.config.strategy.model_copy(
            update={
                "enable_pretrade_gate": False,
                "enable_drawdown_guard": False,
                "enable_correlation_penalty": False,
                "enable_vol_targeting": False,
                "enable_time_stop": False,
                "enable_continuous_regime": False,
                "enable_composite_regime_benchmark": False,
                "enable_style_bucket_caps": False,
                "no_average_down_pnl": -1.0,
                "min_swap_score_delta": 0.0,
            }
        )
        l1_cfg = self.config.model_copy(
            update={
                "strategy": l1_strat,
            }
        )
        l1_profile = profile.model_copy(
            update={
                "regime_exposure": {"BULL": 1.0, "NEUTRAL": 1.0, "BEAR": 1.0, "CRASH": 1.0},
                "regime_buy_threshold": {"BULL": 50.0, "NEUTRAL": 50.0, "BEAR": 50.0, "CRASH": 50.0},
                "min_exposure": 1.0,
                "max_exposure": 1.0,
                "hard_stop_pct": 0.99,
                "hard_stop_min_pct": 0.99,
                "trailing_activate_pct": 9.99,
                "trailing_drawdown_pct": 0.99,
                "max_industry_weight": 1.0,
                "max_single_weight": max(
                    profile.max_single_weight,
                    round(1.0 / max(1, int(getattr(self.config.strategy, "max_holdings", 5))), 4),
                ),
            }
        )

        res_l1 = self._run_prepared(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode="next_open",
            profile_name=profile_name,
            profile=l1_profile,
            fee_config=zero_fees,
            scoring_mode=eff_mode,
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=False,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
            enable_dividend_tax=False,
            enable_pending_sell_carryover=False,
            slippage_override=0.0,
            config_override=l1_cfg,
        )
        res_l2 = self._run_prepared(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode="next_open",
            profile_name=profile_name,
            profile=profile,
            fee_config=zero_fees,
            scoring_mode=eff_mode,
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=False,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
            enable_dividend_tax=False,
            enable_pending_sell_carryover=False,
            slippage_override=0.0,
        )
        res_l3 = self._run_prepared(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode=fill_mode,
            profile_name=profile_name,
            profile=profile,
            fee_config=effective_fees,
            scoring_mode=eff_mode,
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=enable_intraday_stop,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
        )

        def _to_layer(layer_id: str, label: str, res: BacktestResult) -> LayeredBacktestLayer:
            m = res.metrics
            return LayeredBacktestLayer(
                layer_id=layer_id,
                label=label,
                total_return=m.total_return,
                annual_return=m.annual_return,
                max_drawdown=m.max_drawdown,
                sharpe_ratio=m.sharpe_ratio,
                calmar_ratio=m.calmar_ratio,
                excess_return=m.excess_return,
                annual_turnover=m.annual_turnover,
                trade_count=m.trade_count,
                total_fees=m.total_fees,
            )

        layers = [
            _to_layer("L1_SIGNAL", "Layer 1 · 纯信号层 (无风控/零成本)", res_l1),
            _to_layer("L2_RISK_OVERLAY", "Layer 2 · 信号+风控层 (零成本次日开盘)", res_l2),
            _to_layer("L3_EXECUTION_NET", f"Layer 3 · 执行净值层 ({fill_mode}+真实成本)", res_l3),
        ]
        risk_ret_delta = round(res_l2.metrics.total_return - res_l1.metrics.total_return, 6)
        risk_mdd_delta = round(res_l2.metrics.max_drawdown - res_l1.metrics.max_drawdown, 6)
        exec_drag = round(res_l3.metrics.total_return - res_l2.metrics.total_return, 6)
        l1_l2_gate = evaluate_l1_l2_gate(
            layers=layers,
            risk_attribution=res_l3.risk_attribution,
            fill_mode=fill_mode,
            initial_capital=initial_capital,
        )
        summary = (
            f"风控叠加层相对纯信号：收益变化 {risk_ret_delta:+.2%}，最大回撤变化 {risk_mdd_delta:+.2%}；"
            f"执行与成本层 ({fill_mode}) 相对零成本风控层拖累 {exec_drag:+.2%}。"
        )
        return LayeredBacktestResult(
            start_date=res_l3.start_date,
            end_date=res_l3.end_date,
            profile_name=profile_name,
            scoring_mode=eff_mode,
            fill_mode=fill_mode,
            layers=layers,
            risk_overlay_return_delta=risk_ret_delta,
            risk_overlay_mdd_delta=risk_mdd_delta,
            execution_drag_return=exec_drag,
            risk_attribution=res_l3.risk_attribution,
            l1_l2_gate=l1_l2_gate,
            summary=summary,
        )

    def _scale_backtest_slippage_config(self, multiplier: float) -> AppConfig:
        """Return a copied AppConfig with all differentiated slippage rates scaled by multiplier."""
        m = max(0.0, float(multiplier))
        bt = self.config.backtest
        scaled_bt = bt.model_copy(
            update={
                "slippage_rate": round(max(0.0, float(bt.slippage_rate) * m), 6),
                "etf_slippage_rate": round(max(0.0, float(bt.etf_slippage_rate) * m), 6),
                "main_board_slippage_rate": round(max(0.0, float(bt.main_board_slippage_rate) * m), 6),
                "growth_board_slippage_rate": round(max(0.0, float(bt.growth_board_slippage_rate) * m), 6),
            }
        )
        return self.config.model_copy(update={"backtest": scaled_bt})

    def run_slippage_stress_curve(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None = None,
        initial_capital: float = 100000.0,
        fill_mode: str = "next_open",
        profile_name: str = "aggressive",
        fee_config: FeeConfig | None = None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
        multipliers: tuple[float, ...] = (0.5, 1.0, 1.5, 2.0, 3.0),
    ) -> list[SlippageStressPoint]:
        """Run slippage multiplier stress curve sharing one data preparation and score pass."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        profile = self._resolve_profile(profile_name, None)
        eff_fees = fee_config or self.config.get_account_config("paper").fees
        eff_mode = scoring_mode or self.config.strategy.scoring_mode
        prepared = self._prepare_data(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            start_date=start_date,
            end_date=end_date,
            style_benchmark_dfs=style_benchmark_dfs,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        if prepared.calendar:
            self._get_or_compute_scores(
                prepared,
                items,
                eff_mode,
                instruments_by_code=instruments_by_code,
                pit_snapshots=pit_snapshots,
                security_status_history=self._default_security_status_history,
                dataset_hash=self._default_dataset_hash,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
            )

        def _run_mult(mult: float) -> SlippageStressPoint:
            cfg_ov = self._scale_backtest_slippage_config(mult)
            res = self._run_prepared(
                items=items,
                prepared=prepared,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                fill_mode=fill_mode,
                profile_name=profile_name,
                profile=profile,
                fee_config=eff_fees,
                scoring_mode=eff_mode,
                instruments_by_code=instruments_by_code,
                enable_intraday_stop=False,
                pit_snapshots=pit_snapshots,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
                config_override=cfg_ov,
            )
            m = res.metrics
            return SlippageStressPoint(
                multiplier=round(float(mult), 4),
                total_return=m.total_return,
                annual_return=m.annual_return,
                max_drawdown=m.max_drawdown,
                sharpe_ratio=m.sharpe_ratio,
                calmar_ratio=m.calmar_ratio,
                excess_return=m.excess_return,
                annual_turnover=m.annual_turnover,
                trade_count=m.trade_count,
                total_fees=m.total_fees,
            )

        mult_list = sorted({round(float(x), 4) for x in multipliers if float(x) >= 0.0})
        return _run_parallel_backtests(
            _run_mult,
            [(m,) for m in mult_list],
            max_workers=min(max(1, len(mult_list)), os.cpu_count() or 4),
        )

    def run_l3_robustness_audit(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None = None,
        initial_capital: float = 100000.0,
        fill_mode: str = "next_open",
        profile_name: str = "aggressive",
        fee_config: FeeConfig | None = None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
        slippage_multipliers: tuple[float, ...] = (0.5, 1.0, 1.5, 2.0, 3.0),
    ) -> L3RobustnessResult:
        """Unified L3 robustness audit sharing one data preparation and score pass."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        if fill_mode not in ("next_open", "next_vwap"):
            raise ValueError(f"Unsupported fill_mode: {fill_mode!r}; expected 'next_open' or 'next_vwap'")

        base_profile = self._resolve_profile(profile_name, None)
        eff_fees = fee_config or self.config.get_account_config("paper").fees
        eff_mode = scoring_mode or self.config.strategy.scoring_mode
        prepared = self._prepare_data(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            start_date=start_date,
            end_date=end_date,
            style_benchmark_dfs=style_benchmark_dfs,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        if prepared.calendar:
            self._get_or_compute_scores(
                prepared,
                items,
                eff_mode,
                instruments_by_code=instruments_by_code,
                pit_snapshots=pit_snapshots,
                security_status_history=self._default_security_status_history,
                dataset_hash=self._default_dataset_hash,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
            )

        variants = [
            ("next_open (次日开盘)", "next_open", False),
            ("next_open + 盘中止损", "next_open", True),
            ("next_vwap (次日均价)", "next_vwap", False),
            ("next_vwap + 盘中止损", "next_vwap", True),
        ]
        mult_list = sorted({round(float(x), 4) for x in slippage_multipliers if float(x) >= 0.0})
        extra_mults = [m for m in mult_list if abs(m - 1.0) > 1e-6]

        use_hyst = bool(getattr(self.config.strategy, "enable_rank_hysteresis", False))
        base_exit_pct = getattr(self.config.strategy, "exit_rank_pct", None)
        base_exit_k = int(getattr(self.config.strategy, "exit_rank_top_k", 0))
        grid_specs: list[tuple[float, float, RiskProfile, AppConfig | None]] = []
        for buy_offset, exit_mult in ((-4.0, 0.85), (0.0, 1.0), (4.0, 1.15)):
            shifted_thresholds: dict[str, float] = {}
            for regime_key, base_val in base_profile.regime_buy_threshold.items():
                if base_val >= 900.0:
                    shifted_thresholds[regime_key] = float(base_val)
                else:
                    shifted_thresholds[regime_key] = round(
                        max(40.0, min(95.0, float(base_val) + buy_offset)),
                        2,
                    )
            cfg_ov: AppConfig | None = None
            if use_hyst and abs(exit_mult - 1.0) > 1e-6:
                if base_exit_pct is not None and float(base_exit_pct) > 0.0:
                    new_pct = round(max(0.02, min(0.50, float(base_exit_pct) * exit_mult)), 4)
                    cfg_ov = self.config.model_copy(
                        update={"strategy": self.config.strategy.model_copy(update={"exit_rank_pct": new_pct})}
                    )
                elif base_exit_k > 0:
                    new_k = max(5, int(round(base_exit_k * exit_mult)))
                    cfg_ov = self.config.model_copy(
                        update={"strategy": self.config.strategy.model_copy(update={"exit_rank_top_k": new_k})}
                    )
            for stop_offset in (-0.02, 0.02):
                new_stop_pct = round(
                    max(0.02, min(0.30, float(base_profile.hard_stop_pct) + stop_offset)),
                    4,
                )
                profile_copy = base_profile.model_copy(
                    update={
                        "hard_stop_pct": new_stop_pct,
                        "regime_buy_threshold": shifted_thresholds,
                    }
                )
                grid_specs.append((buy_offset, new_stop_pct, profile_copy, cfg_ov))

        def _run_one(
            f_mode: str,
            intra_stop: bool,
            prof: RiskProfile,
            cfg_ov: AppConfig | None = None,
        ) -> BacktestResult:
            return self._run_prepared(
                items=items,
                prepared=prepared,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                fill_mode=f_mode,
                profile_name=profile_name,
                profile=prof,
                fee_config=eff_fees,
                scoring_mode=eff_mode,
                instruments_by_code=instruments_by_code,
                enable_intraday_stop=intra_stop,
                pit_snapshots=pit_snapshots,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
                config_override=cfg_ov,
            )

        all_tasks: list[tuple[str, bool, RiskProfile, AppConfig | None]] = (
            [(f_mode, intra_stop, base_profile, None) for _, f_mode, intra_stop in variants]
            + [(fill_mode, False, base_profile, self._scale_backtest_slippage_config(m)) for m in extra_mults]
            + [(fill_mode, False, prof_copy, cfg_ov) for _, _, prof_copy, cfg_ov in grid_specs]
        )
        max_workers = min(len(all_tasks), os.cpu_count() or 4)
        all_results = _run_parallel_backtests(_run_one, all_tasks, max_workers=max(1, max_workers))
        n_var = len(variants)
        n_slip = len(extra_mults)
        variant_results = all_results[:n_var]
        slip_results_map: dict[float, BacktestResult] = {
            m: res for m, res in zip(extra_mults, all_results[n_var : n_var + n_slip])
        }
        raw_grid_runs = [
            (buy_off, stop_pct, res)
            for (buy_off, stop_pct, _, _), res in zip(grid_specs, all_results[n_var + n_slip :])
        ]

        gap_rows: list[ExecutionGapRow] = []
        results_by_key: dict[tuple[str, bool], BacktestResult] = {}
        for (label, f_mode, intra_stop), res in zip(variants, variant_results):
            results_by_key[(f_mode, intra_stop)] = res
            gap_rows.append(
                ExecutionGapRow(
                    variant=label,
                    fill_mode=f_mode,
                    intraday_stop=intra_stop,
                    total_return=res.metrics.total_return,
                    annual_return=res.metrics.annual_return,
                    sharpe_ratio=res.metrics.sharpe_ratio,
                    max_drawdown=res.metrics.max_drawdown,
                    excess_return=res.metrics.excess_return,
                    trade_count=res.metrics.trade_count,
                    total_fees=res.metrics.total_fees,
                )
            )

        res_o = results_by_key[("next_open", False)]
        res_os = results_by_key[("next_open", True)]
        res_v = results_by_key[("next_vwap", False)]
        res_primary = results_by_key[(fill_mode, False)]
        decay = round(res_v.metrics.total_return - res_o.metrics.total_return, 6)
        stop_drag = round(res_os.metrics.total_return - res_o.metrics.total_return, 6)
        survives = all(r.excess_return > 0.0 for r in gap_rows)
        gap_summary = (
            f"次日均价(next_vwap)相对次日开盘(next_open)收益差 {decay:+.2%}；开启盘中止损路径近似影响 {stop_drag:+.2%}；"
            f"4种因果执行假设下历史样本内基准超额"
            f"{'均保持为正（仅反映执行敏感性，不代表样本外稳健性）' if survives else '存在转负场景，需警惕次日执行滑点与过拟合风险'}。"
        )
        execution_gap = ExecutionGapComparison(
            start_date=res_o.start_date,
            end_date=res_o.end_date,
            profile_name=profile_name,
            scoring_mode=eff_mode,
            rows=gap_rows,
            next_open_vs_next_vwap_return_decay=decay,
            intraday_stop_return_drag=stop_drag,
            excess_survives=survives,
            summary=gap_summary,
            next_open_result=res_o,
            next_vwap_result=res_v,
        )

        slip_results_map[1.0] = res_primary
        slippage_curve: list[SlippageStressPoint] = []
        for mult in mult_list:
            s_res = slip_results_map.get(mult)
            if s_res is None:
                continue
            sm = s_res.metrics
            slippage_curve.append(
                SlippageStressPoint(
                    multiplier=mult,
                    total_return=sm.total_return,
                    annual_return=sm.annual_return,
                    max_drawdown=sm.max_drawdown,
                    sharpe_ratio=sm.sharpe_ratio,
                    calmar_ratio=sm.calmar_ratio,
                    excess_return=sm.excess_return,
                    annual_turnover=sm.annual_turnover,
                    trade_count=sm.trade_count,
                    total_fees=sm.total_fees,
                )
            )
        breakeven_mult = compute_breakeven_slippage_mult(slippage_curve)

        trial_count = max(1, len(raw_grid_runs))
        sharpe_vals = [
            float(r.metrics.sharpe_ratio)
            for _, _, r in raw_grid_runs
            if math.isfinite(float(r.metrics.sharpe_ratio))
        ]
        sr_std = float(np.std(sharpe_vals, ddof=1)) if len(sharpe_vals) >= 2 else 0.45
        if not math.isfinite(sr_std) or sr_std <= 1e-6:
            sr_std = 0.45
        in_sample_warning = (
            f"参数敏感性网格属于样本内多重检验（共 {trial_count} 组参数），"
            "请结合 DSR 与样本外走步检验评估过拟合风险，切勿直接按最优行挑参。"
        )
        sensitivity_rows: list[dict[str, Any]] = []
        for buy_offset, new_stop_pct, g_res in raw_grid_runs:
            n_obs, skew, kurt = compute_return_moments(g_res.equity_curve)
            dsr = compute_deflated_sharpe_ratio(
                observed_sharpe=float(g_res.metrics.sharpe_ratio),
                n_obs=n_obs,
                skew=skew,
                kurtosis=kurt,
                trial_count=trial_count,
                sr_std_across_trials=sr_std,
            )
            sensitivity_rows.append(
                {
                    "buy_offset": buy_offset,
                    "stop_pct": new_stop_pct,
                    "total_return": g_res.metrics.total_return,
                    "annual_return": g_res.metrics.annual_return,
                    "max_drawdown": g_res.metrics.max_drawdown,
                    "sharpe_ratio": g_res.metrics.sharpe_ratio,
                    "trade_count": g_res.metrics.trade_count,
                    "dsr": dsr,
                    "in_sample_warning": in_sample_warning,
                }
            )

        stress_scenarios = list(res_primary.stress_scenarios)
        l3_gate = evaluate_l3_gate(
            execution_gap=execution_gap,
            slippage_curve=slippage_curve,
            sensitivity_rows=sensitivity_rows,
            stress_scenarios=stress_scenarios,
            fill_mode=fill_mode,
            annual_turnover=res_primary.metrics.annual_turnover,
        )
        return L3RobustnessResult(
            start_date=res_primary.start_date,
            end_date=res_primary.end_date,
            profile_name=profile_name,
            scoring_mode=eff_mode,
            fill_mode=fill_mode,
            execution_gap=execution_gap,
            slippage_curve=slippage_curve,
            breakeven_slippage_mult=breakeven_mult,
            sensitivity_rows=sensitivity_rows,
            stress_scenarios=stress_scenarios,
            l3_gate=l3_gate,
            summary=l3_gate.summary,
        )
