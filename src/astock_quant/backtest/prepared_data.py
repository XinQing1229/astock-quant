from __future__ import annotations

import inspect
import logging
import math
import multiprocessing
import os
import sys
import threading
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from astock_quant.backtest.metrics import compute_backtest_metrics
from astock_quant.config import FeeConfig, RiskProfile
from astock_quant.core.utils import safe_bool as _safe_bool, safe_float as _safe_float
from astock_quant.data.corporate_actions import (
    calc_ex_reference_price,
    infer_corporate_actions_from_bars,
    merge_corporate_actions,
)
from astock_quant.models import (
    AssetType,
    CorporateAction,
    InstrumentMeta,
    MarketRegime,
    OrderSide,
    SecurityStatusRecord,
    SignalAction,
    TradeRecord,
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.strategy.indicators import compute_indicators
from astock_quant.strategy.risk_rules import evaluate_limit_tradability

logger = logging.getLogger(__name__)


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
        except (OSError, RuntimeError, ValueError, BrokenProcessPool) as exc:
            logger.debug("Fork pool execution fell back to serial mode: %s", exc)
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
    trades: list[TradeRecord],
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
