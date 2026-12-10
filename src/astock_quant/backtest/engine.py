from __future__ import annotations

import inspect
import math
from bisect import bisect_right
from collections import deque
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd

from astock_quant.backtest.metrics import (
    compute_backtest_metrics,
    compute_regime_breakdown,
    compute_risk_attribution,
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
    default_style_benchmark,
    infer_price_tick,
    normalize_code,
    resolve_pit_limit_pct,
    resolve_slippage_rate,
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
    MarketRegime,
    OrderPlan,
    OrderSide,
    Position,
    RegimeStatus,
    RiskEventRecord,
    SecurityStatusRecord,
    SignalAction,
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
from astock_quant.strategy.rebalance import resolve_rebalance_day_backtest
from astock_quant.strategy.regime import (
    compute_continuous_regime_score,
    compute_market_breadth_series,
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
    if col not in df.columns or n == 0:
        return np.full(n, np.nan, dtype=float)
    s = df[col]
    if pd.api.types.is_numeric_dtype(s.dtype):
        return s.to_numpy(dtype=float, copy=False)
    return pd.to_numeric(s, errors="coerce").to_numpy(dtype=float, copy=False)


def _to_bool_array(df: pd.DataFrame, col: str) -> np.ndarray:
    n = len(df)
    if col not in df.columns or n == 0:
        return np.zeros(n, dtype=bool)
    vals = df[col].to_numpy()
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
    atr_raw: np.ndarray
    is_exec_suspended: np.ndarray
    is_risk_suspended: np.ndarray
    adv20: np.ndarray
    price_anomaly: np.ndarray
    prev_ref_close: np.ndarray
    prev_raw_close_ex: np.ndarray


@dataclass(slots=True)
class _BenchArrays:
    dates: list[str]
    close: np.ndarray
    ma20: np.ndarray
    ma60: np.ndarray
    ma20_slope5: np.ndarray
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
            atr_raw=empty_f,
            is_exec_suspended=empty_b,
            is_risk_suspended=empty_b,
            adv20=empty_f,
            price_anomaly=empty_b,
            prev_ref_close=empty_f,
            prev_raw_close_ex=empty_f,
        )

    rc_raw = _to_float_array(df, "raw_close")
    ac_raw = _to_float_array(df, "adj_close")
    ro_raw = _to_float_array(df, "raw_open")
    rh_raw = _to_float_array(df, "raw_high")
    rl_raw = _to_float_array(df, "raw_low")
    ao_raw = _to_float_array(df, "adj_open")
    vol_raw = _to_float_array(df, "volume")
    ma20_raw = _to_float_array(df, "ma20")
    atr_raw_raw = _to_float_array(df, "atr_raw")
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
    atr_raw = np.where(np.isfinite(atr_raw_raw) & (atr_raw_raw > 0.0), atr_raw_raw, 0.0)

    volume = np.where(np.isfinite(vol_raw), vol_raw, 0.0)
    is_exec_suspended = susp_bool | (volume <= 0.0)
    is_risk_suspended = susp_bool | ((volume <= 0.0) & (raw_high_for_risk == raw_low_for_risk))

    # Exact causal ADV20 matching pretrade_gate.py:151-194
    adv20 = np.zeros(n, dtype=float)
    cols = df.columns
    if "amount" in cols:
        amt_raw = _to_float_array(df, "amount")
        has_ohlcv_susp = ("volume" in cols) and ("raw_high" in cols) and ("raw_low" in cols)
        rh_zero = np.where(np.isfinite(rh_raw), rh_raw, 0.0)
        rl_zero = np.where(np.isfinite(rl_raw), rl_raw, 0.0)
        win: deque[tuple[bool, float]] = deque(maxlen=20)
        win_sum = 0.0
        win_valid = 0
        for i in range(n):
            skip = bool(susp_bool[i])
            if not skip and has_ohlcv_susp:
                if volume[i] <= 0.0 and rh_zero[i] == rl_zero[i]:
                    skip = True
            if not skip:
                af = float(amt_raw[i])
                is_fin = math.isfinite(af)
                if len(win) == 20:
                    old_fin, old_val = win[0]
                    if old_fin:
                        win_sum -= old_val
                        win_valid -= 1
                win.append((is_fin, af if is_fin else 0.0))
                if is_fin:
                    win_sum += af
                    win_valid += 1
            if win_valid > 0:
                adv20[i] = max(0.0, win_sum / win_valid)

    # Exact causal price_anomaly and ex-rights reference closes
    price_anomaly = np.zeros(n, dtype=bool)
    prev_ref_close = np.zeros(n, dtype=float)
    prev_raw_close_ex = np.zeros(n, dtype=float)
    limit_guard = float(limit_pct) + 0.02

    for i in range(1, n):
        ex_act = ca_map.get(dates[i]) if ca_map else None
        prev_rc_0 = float(raw_close[i - 1])
        if ex_act is not None:
            ex_px = calc_ex_reference_price(prev_rc_0, ex_act) if prev_rc_0 > 0.0 else 0.0
            prev_ref_close[i] = ex_px
            prev_raw_close_ex[i] = ex_px
        else:
            prev_ref_close[i] = prev_rc_0
            prev_raw_close_ex[i] = prev_rc_0
            c_c = float(raw_close[i])
            if prev_rc_0 > 0.0 and c_c > 0.0 and abs(c_c / prev_rc_0 - 1.0) > limit_guard:
                price_anomaly[i] = True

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
        atr_raw=atr_raw,
        is_exec_suspended=is_exec_suspended,
        is_risk_suspended=is_risk_suspended,
        adv20=adv20,
        price_anomaly=price_anomaly,
        prev_ref_close=prev_ref_close,
        prev_raw_close_ex=prev_raw_close_ex,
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
            ma20_slope5=empty_f,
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
    slope5_raw = _to_float_array(df, "ma20_slope5")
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
        ma20_slope5=ma20_slope5,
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


class BacktestEngine:
    """Strictly causal day-by-day A-share backtesting engine (zero lookahead)."""

    def __init__(
        self,
        config: AppConfig,
        *,
        security_status_history: list[SecurityStatusRecord] | None = None,
        dataset_hash: str | None = None,
    ) -> None:
        self.config = config
        self._default_security_status_history = list(security_status_history) if security_status_history else None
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
            ind_df = _prepare_indicator_df(raw_df)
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

            inferred_ca = _infer_actions_map(item.code, ind_df)
            explicit_ca = normalized_ca_lookup.get(item.code)
            ca_map = _merge_actions_map(inferred_ca, explicit_ca)
            corporate_actions[item.code] = ca_map
            symbol_arrays[item.code] = _build_symbol_arrays(
                df=ind_df,
                dates=dates,
                date_to_pos=d2p,
                ca_map=ca_map,
                limit_pct=item.limit_pct,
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
        item_codes = [item.code for item in items]
        return_matrix = np.full((len(all_cal), len(item_codes)), np.nan, dtype=float)

        for col_idx, code in enumerate(item_codes):
            arr = symbol_arrays[code]
            dates = arr.dates
            if len(dates) < 2:
                continue
            adj = arr.adj_close
            for r_idx in range(1, len(dates)):
                c_idx = all_cal_idx.get(dates[r_idx])
                if c_idx is not None and adj[r_idx] > 0.0 and adj[r_idx - 1] > 0.0:
                    return_matrix[c_idx, col_idx] = (adj[r_idx] / adj[r_idx - 1]) - 1.0

        preindexed_risk_bars = index_bars_for_risk_attribution(symbol_dfs)
        regime_codes = [it.code for it in items if it.use_market_regime]
        breadth_span = max(1, int(getattr(self.config.strategy, "regime_breadth_ema_span", 3)))
        breadth_df = compute_market_breadth_series(symbol_dfs, regime_codes, ema_span=breadth_span)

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
    ) -> dict[str, np.ndarray]:
        cfg = eff_config or self.config.resolve_effective_config(scoring_mode)
        w = cfg.strategy.weights
        pit_key = (
            (len(pit_snapshots), max(pit_snapshots.keys()))
            if pit_snapshots
            else None
        )
        status_key = len(security_status_history) if security_status_history else 0
        pit_fin_key = len(pit_financials) if pit_financials else 0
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
            pit_fin_key,
        )
        cached = prepared.score_cache.get(cache_key)
        if cached is not None:
            return cached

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
        )

        scores_by_code: dict[str, np.ndarray] = {}
        for item in items:
            arr = prepared.symbol_arrays[item.code]
            n = len(arr.dates)
            if n == 0 or panel.total_scores.empty or item.code not in panel.total_scores.columns:
                scores_by_code[item.code] = np.zeros(n, dtype=float)
                continue
            aligned = (
                panel.total_scores[item.code]
                .reindex(arr.dates)
                .fillna(0.0)
                .to_numpy(dtype=float)
            )
            scores_by_code[item.code] = aligned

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

        # 2. Equal-weight Buy & Hold NAV using adj_close daily returns
        n_items = len(items)
        bh_nav: dict[str, float] = {calendar[0]: 1.0}
        sym_arrays_list = [prepared.symbol_arrays[item.code] for item in items]

        prev_adj_close = np.zeros(n_items, dtype=float)
        has_prev_adj = np.zeros(n_items, dtype=bool)
        first_day = calendar[0]
        for j, arr in enumerate(sym_arrays_list):
            if not arr.dates:
                continue
            pos = bisect_right(arr.dates, first_day) - 1
            if pos >= 0:
                px = float(arr.adj_close[pos])
                if px > 0.0:
                    prev_adj_close[j] = px
                    has_prev_adj[j] = True

        # Pre-align daily positions for O(1) array indexing across calendar[1:]
        cur_bh = 1.0
        for idx in range(1, n_days):
            d = calendar[idx]
            ret_sum = 0.0
            ret_cnt = 0
            for j, arr in enumerate(sym_arrays_list):
                pos_idx = arr.date_to_pos.get(d)
                if pos_idx is not None:
                    px = float(arr.adj_close[pos_idx])
                    if px > 0.0:
                        if has_prev_adj[j]:
                            ret_sum += (px / float(prev_adj_close[j])) - 1.0
                            ret_cnt += 1
                        prev_adj_close[j] = px
                        has_prev_adj[j] = True
                elif has_prev_adj[j]:
                    ret_cnt += 1

            avg_ret = (ret_sum / float(ret_cnt)) if ret_cnt > 0 else 0.0
            cur_bh *= max(0.0, 1.0 + avg_ret)
            bh_nav[d] = cur_bh

        # 3. Equal-weight MA20 trend baseline (strictly causal, matching fill_mode + cost)
        active_items = [item for item in items if len(prepared.symbol_arrays[item.code].dates) > 0]
        n_act = len(active_items)
        if n_act == 0:
            return bench_nav, bh_nav, {d: 1.0 for d in calendar}

        ma20_nav: dict[str, float] = {calendar[0]: 1.0}
        act_arrays = [prepared.symbol_arrays[item.code] for item in active_items]
        item_nav = np.ones(n_act, dtype=float)
        in_pos = np.zeros(n_act, dtype=bool)
        prev_signal = np.zeros(n_act, dtype=bool)
        ma_prev_close = np.zeros(n_act, dtype=float)

        buy_cost_arr = np.empty(n_act, dtype=float)
        sell_cost_arr = np.empty(n_act, dtype=float)
        for j, item in enumerate(active_items):
            item_slip = resolve_slippage_rate(
                item.code, item.asset_type, item.limit_pct, self.config.backtest
            )
            buy_cost_arr[j] = max(
                0.0, 1.0 - _one_way_cost_rate(item.asset_type, OrderSide.BUY, fee_config, item_slip)
            )
            sell_cost_arr[j] = max(
                0.0, 1.0 - _one_way_cost_rate(item.asset_type, OrderSide.SELL, fee_config, item_slip)
            )
            arr = act_arrays[j]
            pos = bisect_right(arr.dates, first_day) - 1
            if pos >= 0:
                adj_c = float(arr.adj_close[pos])
                ma20_val = float(arr.ma20[pos])
                if adj_c > 0.0:
                    ma_prev_close[j] = adj_c
                if adj_c > 0.0 and math.isfinite(ma20_val) and ma20_val > 0.0:
                    prev_signal[j] = adj_c > ma20_val

        # Pre-align (n_days, n_act) matrices for vectorized daily stepping
        has_bar_mat = np.zeros((n_days, n_act), dtype=bool)
        adj_c_mat = np.zeros((n_days, n_act), dtype=float)
        adj_o_mat = np.zeros((n_days, n_act), dtype=float)
        ma20_mat = np.full((n_days, n_act), np.nan, dtype=float)
        susp_mat = np.zeros((n_days, n_act), dtype=bool)
        cal_map = {d: i for i, d in enumerate(calendar)}

        for j, arr in enumerate(act_arrays):
            ac_v = arr.adj_close
            ao_v = arr.adj_open_or_close
            m20_v = arr.ma20
            su_v = arr.is_exec_suspended
            for pos_idx, dt in enumerate(arr.dates):
                c_i = cal_map.get(dt)
                if c_i is not None:
                    has_bar_mat[c_i, j] = True
                    adj_c_mat[c_i, j] = ac_v[pos_idx]
                    adj_o_mat[c_i, j] = ao_v[pos_idx]
                    ma20_mat[c_i, j] = m20_v[pos_idx]
                    susp_mat[c_i, j] = su_v[pos_idx]

        is_next_open = fill_mode == "next_open"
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
    ) -> BacktestResult:
        if fill_mode not in ("close", "next_open"):
            raise ValueError(f"Unsupported fill_mode: {fill_mode!r}")
        if initial_capital <= 0.0:
            raise ValueError(f"initial_capital must be positive, got {initial_capital}")

        eff_scoring_mode = scoring_mode or self.config.strategy.scoring_mode
        eff_config = self.config.resolve_effective_config(eff_scoring_mode)
        eff_status_history = (
            security_status_history
            if security_status_history is not None
            else self._default_security_status_history
        )
        eff_dataset_hash = dataset_hash if dataset_hash is not None else self._default_dataset_hash
        status_records_by_code: dict[str, list[SecurityStatusRecord]] = {}
        if eff_status_history:
            for rec in eff_status_history:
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
                    "close 模式假设 14:30 决策可按当日收盘价成交，存在尾盘执行滑点与同bar乐观偏差，请结合 next_open 结果评估。"
                    if fill_mode == "close"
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
        def_etf_buy_th = float(getattr(strat, "defensive_etf_buy_threshold", 60.0))
        last_rebal_idx: int | None = None
        breadth_b20_map: dict[str, float] = {}
        breadth_b60_map: dict[str, float] = {}
        if not prepared.breadth_df.empty:
            for b_dt, b_row in prepared.breadth_df.iterrows():
                if pd.notna(b_row["breadth_ma20"]):
                    breadth_b20_map[str(b_dt)] = float(b_row["breadth_ma20"])
                if pd.notna(b_row["breadth_ma60"]):
                    breadth_b60_map[str(b_dt)] = float(b_row["breadth_ma60"])

        is_st_arr: list[bool] = []
        delist_arr: list[str] = []
        min_list_ok_arr: list[str | None] = []
        base_can_buy_arr: list[np.ndarray] = []
        base_can_sell_arr: list[np.ndarray] = []

        for item, arr in zip(items, sym_arrs):
            inst_meta = inst_map.get(item.code)
            is_st_arr.append(
                bool(inst_meta is not None and inst_meta.is_st) or ("ST" in item.name.upper())
            )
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
                sym_is_st = is_st_arr[-1]
                margin = eff_tick + 0.015
                for i in range(1, n_sym):
                    pit_st = _pit_status_on(item.code, arr.dates[i])
                    if pit_st == "SUSPENDED":
                        b_buy[i] = False
                        b_sell[i] = False
                        continue
                    if not b_buy[i]:
                        continue
                    rc_v = float(rc_arr[i])
                    pr_v = float(pr_arr[i])
                    if rc_v <= 0.0 or pr_v <= 0.0:
                        continue
                    eff_st = (pit_st == "ST") if pit_st is not None else sym_is_st
                    lim_pct = resolve_pit_limit_pct(
                        item.code,
                        item.asset_type,
                        arr.dates[i],
                        name=item.name,
                        is_st=eff_st,
                    )
                    if rc_v >= pr_v * (1.0 + lim_pct) - margin or rc_v <= pr_v * (1.0 - lim_pct) + margin:
                        hit_up, hit_down, _, _ = evaluate_limit_tradability(
                            raw_close=rc_v,
                            prev_ref_close=pr_v,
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
        trades: list[TradeRecord] = []
        risk_events: list[RiskEventRecord] = []
        stop_loss_cooldowns: dict[str, StopLossCooldown] = {}
        pending_orders: list[OrderPlan] = []
        pending_hard_stop_codes: set[str] = set()
        last_known_close: dict[str, float] = {}
        equity_curve: list[dict[str, Any]] = []
        equity_peak = float(initial_capital)
        prev_dd_level = "NORMAL"
        dd_halted_days = 0
        dd_probation_anchor: float | None = None
        active_day_profile: RiskProfile = profile
        eff_intraday_stop = (
            bool(getattr(self.config.backtest, "enable_intraday_stop_sim", False))
            if enable_intraday_stop is None
            else bool(enable_intraday_stop)
        )
        extra_stop_slip = max(
            0.0, float(getattr(self.config.backtest, "intraday_stop_extra_slippage", 0.003))
        )

        def execute_sell(
            plan: OrderPlan,
            trade_date: str,
            raw_price: float,
            prev_raw_close: float,
            suspended: bool,
            note: str,
            raw_high: float | None = None,
            lot_scale: float = 1.0,
        ) -> bool:
            nonlocal cash
            if suspended or raw_price <= 0.0:
                return False
            pos = positions.get(plan.code)
            if pos is None or pos.available_shares <= 0:
                return False
            item = item_map.get(plan.code)
            meta = inst_map.get(plan.code)
            pit_st = _pit_status_on(plan.code, trade_date)
            if pit_st == "SUSPENDED":
                return False
            eff_is_st = (pit_st == "ST") if pit_st is not None else bool(meta is not None and meta.is_st)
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
                return False
            if raw_high is not None and _is_limit_down(
                raw_high,
                prev_raw_close,
                limit_pct,
                asset_type=plan.asset_type,
                price_tick=tick,
            ):
                return False

            requested = int(round(abs(int(plan.delta_shares)) * lot_scale))
            if plan.target_shares == 0 and lot_scale > 1.0 + 1e-9:
                requested = pos.available_shares
            sell_shares = min(requested, pos.available_shares)
            if sell_shares <= 0:
                return False

            item_slippage = resolve_slippage_rate(
                plan.code, plan.asset_type, limit_pct, self.config.backtest
            )
            fill_px = round(raw_price * (1.0 - item_slippage), 4)
            if fill_px <= 0.0:
                return False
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
            if outcome.new_position is None:
                positions.pop(plan.code, None)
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
                    note=note,
                )
            )
            return True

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
        ) -> None:
            nonlocal cash
            if suspended or raw_price <= 0.0:
                return
            item = item_map.get(plan.code)
            meta = inst_map.get(plan.code)
            pit_st = _pit_status_on(plan.code, trade_date)
            if pit_st in ("SUSPENDED", "DELISTED"):
                return
            eff_is_st = (pit_st == "ST") if pit_st is not None else bool(meta is not None and meta.is_st)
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

            requested = int(round(int(plan.delta_shares) * lot_scale))
            if lot_scale > 1.0 + 1e-9:
                requested = (requested // 100) * 100
            if requested < 100:
                return

            item_slippage = resolve_slippage_rate(
                plan.code, plan.asset_type, limit_pct, self.config.backtest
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
            )
            buy_shares = (min(requested, affordable) // 100) * 100
            if buy_shares < 100:
                return

            gross = round(buy_shares * fill_px, 2)
            fees = calculate_fees(plan.asset_type, OrderSide.BUY, gross, fee_config)
            total_cost = round(gross + fees.total_fee, 2)
            while buy_shares >= 100 and total_cost > cash + 1e-9:
                buy_shares -= 100
                if buy_shares < 100:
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
        enable_fund_filter = bool(
            getattr(getattr(self.config, "universe", None), "enable_fundamental_filter", True)
        )

        for cal_idx, t in enumerate(calendar):
            while pit_ptr + 1 < len(pit_dates) and pit_dates[pit_ptr + 1] <= t:
                pit_ptr += 1
            active_pit_map = (
                pit_snapshots[pit_dates[pit_ptr]]
                if (pit_snapshots and pit_ptr >= 0)
                else None
            )
            # 1. Unlock T+1 at start of day t
            for pos in positions.values():
                if pos.available_shares < pos.total_shares:
                    ref_date = pos.last_trade_date or pos.entry_date
                    if ref_date < t:
                        pos.available_shares = pos.total_shares

            # 1b. Auto-apply corporate actions on day t BEFORE next_open fills & mark-to-market
            day_actions: dict[str, CorporateAction] = {}
            for code in item_map:
                ex_action = prepared.corporate_actions.get(code, {}).get(t)
                if ex_action is None:
                    continue
                day_actions[code] = ex_action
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

                prev_lkc = last_known_close.get(code, 0.0)
                if prev_lkc > 0.0:
                    last_known_close[code] = calc_ex_reference_price(prev_lkc, ex_action)

            # 2. If next_open mode, execute pending orders from day t-1 at day t's raw_open
            if fill_mode == "next_open" and pending_orders:
                orders_to_fill = pending_orders
                pending_orders = []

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
                        continue
                    raw_open = float(arr.raw_open_or_close[pos_idx])
                    raw_high = float(arr.raw_high_for_open[pos_idx])
                    ref_prev_close = float(arr.prev_raw_close_ex[pos_idx])
                    ex_action = day_actions.get(plan.code)
                    lot_scale = (1.0 + max(0.0, float(ex_action.bonus_shares_ratio))) if ex_action else 1.0
                    sold = execute_sell(
                        plan=plan,
                        trade_date=t,
                        raw_price=raw_open,
                        prev_raw_close=ref_prev_close,
                        suspended=bool(arr.is_exec_suspended[pos_idx]),
                        note="next_open_sell",
                        raw_high=raw_high,
                        lot_scale=lot_scale,
                    )
                    if sold and plan.code in pending_hard_stop_codes:
                        _record_hard_stop_cooldown(plan.code, t, cal_idx)

                pending_hard_stop_codes.clear()

                for plan in buy_plans:
                    arr = prepared.symbol_arrays.get(plan.code)
                    if arr is None:
                        continue
                    pos_idx = arr.date_to_pos.get(t)
                    if pos_idx is None:
                        continue
                    raw_open = float(arr.raw_open_or_close[pos_idx])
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
                        raw_price=raw_open,
                        prev_raw_close=ref_prev_close,
                        suspended=bool(arr.is_exec_suspended[pos_idx]),
                        entry_atr=causal_atr,
                        note="next_open_buy",
                        raw_low=raw_low,
                        lot_scale=lot_scale,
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
                    sold = execute_sell(
                        plan=sell_plan,
                        trade_date=t,
                        raw_price=fill_base,
                        prev_raw_close=ref_prev_close,
                        suspended=False,
                        note=rule_name.lower(),
                        raw_high=raw_high,
                    )
                    if sold:
                        risk_events.append(
                            RiskEventRecord.model_construct(
                                trade_date=t,
                                code=code,
                                rule_name=rule_name,
                                action_taken="FORCE_SELL",
                                ref_price=round(fill_base, 4),
                                notional_amount=round(sell_plan.available_shares * fill_base, 2),
                                detail=f"盘中最低价 {raw_low:.3f} 击穿止损/止盈位 {stop_lvl:.3f}",
                            )
                        )
                        if hit_hard:
                            _record_hard_stop_cooldown(code, t, cal_idx)

            # 3. Update latest prices and position peaks using day t raw_close
            day_entries: list[tuple[int, int]] = []
            for item_idx in range(n_items):
                arr = sym_arrs[item_idx]
                pos_idx = arr.date_to_pos.get(t)
                if pos_idx is None:
                    continue
                day_entries.append((item_idx, pos_idx))
                rc = float(arr.raw_close[pos_idx])
                if rc > 0.0:
                    last_known_close[items[item_idx].code] = rc

            for code, pos in positions.items():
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
                config=self.config,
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
                and dd_state.effective_profile in self.config.profiles
            ):
                day_profile = self.config.profiles[dd_state.effective_profile]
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
                    bm_sl = float(bm_arr.ma20_slope5[bm_pos])
                    bm_r10 = float(bm_arr.ret_10d[bm_pos])
                    bm_r20 = float(bm_arr.ret_20d[bm_pos])
                    bm_vr = float(bm_arr.vol_20d_ratio[bm_pos])
                    if enable_continuous_reg and bm_arr.indicators_ready[bm_pos]:
                        cont_sc, _, _ = compute_continuous_regime_score(
                            close=bm_c,
                            ma20=bm_m20,
                            ma60=bm_m60,
                            ma20_slope5=bm_sl,
                            ret_10d=bm_r10,
                            ret_20d=bm_r20,
                            breadth_ma20=day_b20,
                            breadth_ma60=day_b60,
                            vol_ratio_20_120=bm_vr,
                        )
                        is_bear_al = (bm_c < bm_m20) and (bm_m20 < bm_m60)
                        b_crash_ok = (day_b20 is None) or (day_b20 < 0.16)
                        if is_bear_al and (bm_r10 < -0.07 or bm_r20 < -0.12) and b_crash_ok:
                            reg_enum = MarketRegime.CRASH
                            reg_exp = crash_exp_prof
                            reg_buy = crash_th_prof
                        else:
                            reg_exp = round(min_exp_prof + cont_sc * max(0.0, max_exp_prof - min_exp_prof), 4)
                            if cont_sc >= 0.65:
                                reg_enum = MarketRegime.BULL
                            elif cont_sc >= 0.35:
                                reg_enum = MarketRegime.NEUTRAL
                            else:
                                reg_enum = MarketRegime.BEAR
                            reg_buy = round(bear_th_prof - cont_sc * max(0.0, bear_th_prof - bull_th_prof), 1)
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
            has_buy_sig = False

            for item_idx, pos_idx in day_entries:
                item = items[item_idx]
                code = item.code
                arr = sym_arrs[item_idx]

                sym_bm_code = item_bm_list[item_idx]
                if style_has_slice.get(sym_bm_code, False):
                    sym_regime = style_regimes.get(sym_bm_code, regime)
                else:
                    sym_regime = regime

                pretrade_can_buy = True
                if active_pit_map is not None and item.use_market_regime:
                    pit_row = active_pit_map.get(code)
                    if pit_row is None:
                        pretrade_can_buy = False
                    else:
                        if block_st and pit_row.is_st:
                            pretrade_can_buy = False
                        if enable_fund_filter and pit_row.fundamental_risk:
                            pretrade_can_buy = False
                elif enable_fund_filter and item.use_market_regime:
                    inst_meta_f = inst_map.get(code)
                    if inst_meta_f is not None and inst_meta_f.fundamental_risk:
                        pretrade_can_buy = False
                pit_st_today = _pit_status_on(code, t)
                if enable_pretrade:
                    eff_is_st_today = (
                        (pit_st_today == "ST") if pit_st_today is not None else is_st_arr[item_idx]
                    )
                    eff_is_delisted_today = (pit_st_today == "DELISTED") or bool(
                        delist_arr[item_idx] and t >= delist_arr[item_idx]
                    )
                    if (block_st and (eff_is_st_today or eff_is_delisted_today)) or (
                        pit_st_today == "SUSPENDED"
                    ):
                        pretrade_can_buy = False
                    if min_listing_days > 0:
                        ml_ok = min_list_ok_arr[item_idx]
                        if ml_ok is not None and t_iso_dt is not None:
                            if t_iso_str < ml_ok:
                                pretrade_can_buy = False
                        elif (pos_idx + 1) < min_listing_days:
                            pretrade_can_buy = False
                    if enable_anomaly and (code not in day_actions) and arr.price_anomaly[pos_idx]:
                        pretrade_can_buy = False
                    adv_val = float(arr.adv20[pos_idx])
                    if min_adv > 0.0 and adv_val < min_adv:
                        pretrade_can_buy = False
                    if adv_val > 0.0 and adv_ratio > 0.0:
                        max_order_notionals[code] = round(adv_val * adv_ratio, 2)
                    cd = stop_loss_cooldowns.get(code)
                    if cd is not None and t <= cd.cooldown_until:
                        pretrade_can_buy = False

                pretrade_blocked = not pretrade_can_buy
                raw_close = float(arr.raw_close[pos_idx])
                if raw_close <= 0.0:
                    continue
                pos_obj = positions.get(code)

                if (pos_idx + 1) < min_history_bars:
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

                total_score = float(score_arrs[item_idx][pos_idx])
                safe_atr_raw = float(arr.atr_raw[pos_idx])
                can_buy_today = bool(base_can_buy_arr[item_idx][pos_idx]) and pretrade_can_buy
                can_sell_today = bool(base_can_sell_arr[item_idx][pos_idx]) and (pit_st_today != "SUSPENDED")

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

                if item.use_market_regime:
                    is_crash_blocked = sym_regime.regime == MarketRegime.CRASH
                    buy_threshold = float(sym_regime.buy_threshold)
                    if is_crash_blocked:
                        buy_threshold = max(buy_threshold, 999.0)
                else:
                    is_crash_blocked = False
                    buy_threshold = def_etf_buy_th

                adj_close = float(arr.adj_close[pos_idx])
                ma20 = float(arr.ma20_filled[pos_idx])
                action = decide_action(
                    total_score=total_score,
                    adj_close=adj_close,
                    ma20=ma20,
                    buy_threshold=buy_threshold,
                    sell_threshold=sell_threshold,
                    is_crash_blocked=is_crash_blocked,
                    position=pos_obj,
                    risk_hard_stop=hard_stop_triggered,
                    risk_trailing_stop=trailing_stop_triggered,
                    risk_time_stop=time_stop_triggered,
                    can_buy_today=can_buy_today,
                    is_defensive=not item.use_market_regime,
                )

                if hard_stop_triggered:
                    day_hard_stop_codes.add(code)
                if action == SignalAction.BUY and can_buy_today:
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
                valid_eq_count = sum(
                    1 for s in signals if s.use_market_regime and float(s.score) > 0.0
                )
                local_top_k = resolve_local_cov_top_k(eff_config, valid_eq_count)
                ranked_sig_codes = [s.code for s in sorted(signals, key=lambda s: (-s.score, s.code))]
                local_focus = set(positions.keys()) | (
                    set(ranked_sig_codes[:local_top_k]) if local_top_k > 0 else set()
                )
                local_cols = [
                    code_to_col[c]
                    for c in prepared.item_codes
                    if c in local_focus and c in code_to_col
                ]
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
                industries=(
                    {
                        **industries,
                        **{c: r.industry for c, r in active_pit_map.items() if r.industry},
                    }
                    if active_pit_map is not None
                    else industries
                )
                or None,
                max_order_notionals=max_order_notionals or None,
                risk_events=risk_events,
                executable_only=True,
                is_rebalance_day=is_rebalance_day,
                position_held_days=position_held_days,
            )

            # 5. Execute at day t close or queue for day t+1 open
            if fill_mode == "close":
                sell_plans = [
                    p
                    for p in orders
                    if p.executable and p.side == OrderSide.SELL and p.delta_shares < 0
                ]
                buy_plans = [
                    p
                    for p in orders
                    if p.executable and p.side == OrderSide.BUY and p.delta_shares > 0
                ]

                for plan in sell_plans:
                    arr = prepared.symbol_arrays.get(plan.code)
                    if arr is None:
                        continue
                    pos_idx = arr.date_to_pos.get(t)
                    if pos_idx is None:
                        continue
                    sold = execute_sell(
                        plan=plan,
                        trade_date=t,
                        raw_price=float(arr.raw_close[pos_idx]),
                        prev_raw_close=float(arr.prev_raw_close_ex[pos_idx]),
                        suspended=bool(arr.is_exec_suspended[pos_idx]),
                        note="close_sell",
                    )
                    if sold and plan.code in day_hard_stop_codes:
                        _record_hard_stop_cooldown(plan.code, t, cal_idx)

                for plan in buy_plans:
                    arr = prepared.symbol_arrays.get(plan.code)
                    if arr is None:
                        continue
                    pos_idx = arr.date_to_pos.get(t)
                    if pos_idx is None:
                        continue
                    execute_buy(
                        plan=plan,
                        trade_date=t,
                        raw_price=float(arr.raw_close[pos_idx]),
                        prev_raw_close=float(arr.prev_raw_close_ex[pos_idx]),
                        suspended=bool(arr.is_exec_suspended[pos_idx]),
                        entry_atr=float(arr.atr_raw[pos_idx]),
                        note="close_buy",
                    )
            else:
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

            # 6. End-of-day mark-to-market
            post_mv = round(
                sum(
                    p.total_shares * last_known_close.get(code, p.avg_cost)
                    for code, p in positions.items()
                ),
                2,
            )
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
        )

        in_sample_metrics: BacktestMetrics | None = None
        out_of_sample_metrics: BacktestMetrics | None = None
        if len(equity_curve) >= 60:
            split_idx = int(len(equity_curve) * 0.6)
            is_curve = equity_curve[:split_idx]
            oos_curve = equity_curve[split_idx:]
            split_date = is_curve[-1]["trade_date"]
            boundary_pt = equity_curve[split_idx - 1]

            is_trades = [tr for tr in trades if tr.trade_date <= split_date]
            oos_trades = [tr for tr in trades if tr.trade_date > split_date]

            is_bench_ret = (
                (is_curve[-1]["benchmark_nav"] / is_curve[0]["benchmark_nav"]) - 1.0
                if is_curve[0]["benchmark_nav"] > 0.0
                else 0.0
            )
            is_bh_ret = (
                (is_curve[-1]["buy_hold_nav"] / is_curve[0]["buy_hold_nav"]) - 1.0
                if is_curve[0]["buy_hold_nav"] > 0.0
                else 0.0
            )
            is_ma20_ret = (
                (is_curve[-1]["ma20_nav"] / is_curve[0]["ma20_nav"]) - 1.0
                if is_curve[0]["ma20_nav"] > 0.0
                else 0.0
            )
            in_sample_metrics = compute_backtest_metrics(
                equity_curve=is_curve,
                trades=is_trades,
                initial_capital=initial_capital,
                benchmark_return=is_bench_ret,
                buy_and_hold_return=is_bh_ret,
                ma20_baseline_return=is_ma20_ret,
                corporate_actions_by_code=prepared.corporate_actions,
            )

            oos_init_cap = float(boundary_pt["equity"])
            oos_bench_ret = (
                (oos_curve[-1]["benchmark_nav"] / boundary_pt["benchmark_nav"]) - 1.0
                if boundary_pt["benchmark_nav"] > 0.0
                else 0.0
            )
            oos_bh_ret = (
                (oos_curve[-1]["buy_hold_nav"] / boundary_pt["buy_hold_nav"]) - 1.0
                if boundary_pt["buy_hold_nav"] > 0.0
                else 0.0
            )
            oos_ma20_ret = (
                (oos_curve[-1]["ma20_nav"] / boundary_pt["ma20_nav"]) - 1.0
                if boundary_pt["ma20_nav"] > 0.0
                else 0.0
            )
            out_of_sample_metrics = compute_backtest_metrics(
                equity_curve=oos_curve,
                trades=oos_trades,
                initial_capital=oos_init_cap,
                benchmark_return=oos_bench_ret,
                buy_and_hold_return=oos_bh_ret,
                ma20_baseline_return=oos_ma20_ret,
                corporate_actions_by_code=prepared.corporate_actions,
            )

        regime_breakdown = compute_regime_breakdown(equity_curve)
        risk_attribution = compute_risk_attribution(
            events=risk_events,
            bars_by_code=prepared.symbol_dfs,
            calendar=calendar,
            horizon_days=10,
            preindexed_bars=prepared.preindexed_risk_bars or None,
        )

        execution_bias_note = (
            "close 模式假设 14:30 决策可按当日收盘价成交，存在尾盘执行滑点与同bar乐观偏差，请结合 next_open 结果评估。"
            if fill_mode == "close"
            else ""
        )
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
        initial_capital: float = 200000.0,
        fill_mode: str = "close",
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
        )

    def compare_scoring_modes(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None = None,
        initial_capital: float = 200000.0,
        fill_mode: str = "close",
        profile_name: str = "aggressive",
        fee_config: FeeConfig | None = None,
        profile_override: RiskProfile | None = None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        enable_intraday_stop: bool | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
    ) -> tuple[BacktestResult, BacktestResult]:
        """Run alpha_static and alpha_icir backtests sharing one data preparation pass."""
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
        res_static = self._run_prepared(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode=fill_mode,
            profile_name=profile_name,
            profile=profile,
            fee_config=effective_fees,
            scoring_mode="alpha_static",
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=enable_intraday_stop,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
        )
        res_icir = self._run_prepared(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode=fill_mode,
            profile_name=profile_name,
            profile=profile,
            fee_config=effective_fees,
            scoring_mode="alpha_icir",
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=enable_intraday_stop,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
        )
        return res_static, res_icir

    def compare_fill_modes(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None = None,
        initial_capital: float = 200000.0,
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
    ) -> tuple[BacktestResult, BacktestResult]:
        """Run close and next_open backtests sharing one data preparation and score pass."""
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
        res_close = self._run_prepared(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode="close",
            profile_name=profile_name,
            profile=profile,
            fee_config=effective_fees,
            scoring_mode=scoring_mode,
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=enable_intraday_stop,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
        )
        res_open = self._run_prepared(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode="next_open",
            profile_name=profile_name,
            profile=profile,
            fee_config=effective_fees,
            scoring_mode=scoring_mode,
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=enable_intraday_stop,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
        )
        return res_close, res_open

    def compare_execution_modes(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None = None,
        initial_capital: float = 200000.0,
        profile_name: str = "aggressive",
        fee_config: FeeConfig | None = None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
    ) -> ExecutionGapComparison:
        """Compare close vs next_open fills with and without intraday stop path simulation."""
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
        variants = [
            ("close (尾盘成交)", "close", False),
            ("close + 盘中止损", "close", True),
            ("next_open (次日开盘)", "next_open", False),
            ("next_open + 盘中止损", "next_open", True),
        ]
        rows: list[ExecutionGapRow] = []
        results_by_key: dict[tuple[str, bool], BacktestResult] = {}
        for label, f_mode, intra_stop in variants:
            res = self._run_prepared(
                items=items,
                prepared=prepared,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                fill_mode=f_mode,
                profile_name=profile_name,
                profile=profile,
                fee_config=eff_fees,
                scoring_mode=eff_mode,
                instruments_by_code=instruments_by_code,
                enable_intraday_stop=intra_stop,
                pit_snapshots=pit_snapshots,
                pit_financials=pit_financials,
            )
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

        res_c = results_by_key[("close", False)]
        res_cs = results_by_key[("close", True)]
        res_o = results_by_key[("next_open", False)]
        decay = round(res_o.metrics.total_return - res_c.metrics.total_return, 6)
        stop_drag = round(res_cs.metrics.total_return - res_c.metrics.total_return, 6)
        survives = all(r.excess_return > 0.0 for r in rows)
        summary = (
            f"次日开盘相对尾盘收益衰减 {decay:+.2%}；开启盘中止损路径近似影响 {stop_drag:+.2%}；"
            f"4种执行假设下历史样本内基准超额"
            f"{'均保持为正（仅反映执行敏感性，不代表样本外稳健性）' if survives else '存在转负场景，需警惕尾盘执行滑点与过拟合风险'}。"
        )
        return ExecutionGapComparison(
            start_date=res_c.start_date,
            end_date=res_c.end_date,
            profile_name=profile_name,
            scoring_mode=eff_mode,
            rows=rows,
            close_vs_next_open_return_decay=decay,
            intraday_stop_return_drag=stop_drag,
            excess_survives=survives,
            summary=summary,
            close_result=res_c,
            next_open_result=res_o,
        )

    def run_parameter_sensitivity(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None = None,
        initial_capital: float = 200000.0,
        fill_mode: str = "close",
        profile_name: str = "aggressive",
        fee_config: FeeConfig | None = None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
    ) -> list[dict[str, Any]]:
        """Run a compact 3x2 sensitivity grid over buy threshold offsets and hard stop offsets."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        base_profile = self._resolve_profile(profile_name, None)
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

        raw_runs: list[tuple[float, float, BacktestResult]] = []
        for buy_offset in (-4.0, 0.0, 4.0):
            shifted_thresholds: dict[str, float] = {}
            for regime_key, base_val in base_profile.regime_buy_threshold.items():
                if base_val >= 900.0:
                    shifted_thresholds[regime_key] = float(base_val)
                else:
                    shifted_thresholds[regime_key] = round(
                        max(40.0, min(95.0, float(base_val) + buy_offset)),
                        2,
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
                res = self._run_prepared(
                    items=items,
                    prepared=prepared,
                    start_date=start_date,
                    end_date=end_date,
                    initial_capital=initial_capital,
                    fill_mode=fill_mode,
                    profile_name=profile_name,
                    profile=profile_copy,
                    fee_config=effective_fees,
                    scoring_mode=scoring_mode,
                    instruments_by_code=instruments_by_code,
                    pit_snapshots=pit_snapshots,
                    pit_financials=pit_financials,
                )
                raw_runs.append((buy_offset, new_stop_pct, res))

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
