"""ETF 轮动策略（`etf_quant`）配置桥接与主研究/回测系统适配层。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from datetime import date, timedelta
import math
import os
from typing import Any, Callable

import numpy as np
import pandas as pd

from astock_quant.config import AppConfig
from astock_quant.models import (
    AssetType,
    BacktestMetrics,
    BacktestResult,
    ExecutionGapComparison,
    ExecutionGapRow,
    OrderSide,
    StressScenarioPerformance,
    TradeRecord,
    WalkForwardResult,
    WalkForwardWindowResult,
    YearlyPerformance,
)
from etf_quant.backtest import (
    BacktestResult as EtfBacktestResult,
    GateReport,
    PeriodMetrics,
    evaluate_gates,
    run_backtest as run_etf_engine_backtest,
)
from etf_quant.config import EtfStrategyConfig, load_etf_config
from etf_quant.data import (
    DEFAULT_SPLICE_MAP,
    MarketDataBundle,
    collect_all_pool_codes,
    load_etf_data_from_sqlite,
    splice_index_history,
)
from etf_quant.experiments import ExperimentVariant, build_ablation_variants


ETF_SWEEP_PRESETS: list[dict[str, str]] = [
    {
        "id": "core_sat_ratio",
        "label": "Core / Satellite 配比全扫描 (12组 + 动态inv_vol)",
    },
    {
        "id": "core_cap",
        "label": "Core 单资产权重上限扫描 (40% ~ 无上限)",
    },
    {"id": "E-01", "label": "E-01 顶层 Core/Satellite 配比消融"},
    {"id": "E-02", "label": "E-02 Core A股底仓标的对比 (沪深300 / 红利 / 各半)"},
    {"id": "E-03", "label": "E-03 Core 跨境扩容对照"},
    {"id": "E-04", "label": "E-04 Core 定权与窗口对照 (IVW / ERC)"},
    {"id": "E-05", "label": "E-05 Core 调仓频率与死区对照"},
    {"id": "E-06", "label": "E-06 Satellite 候选池对比 (P1 ~ P4)"},
    {"id": "E-07", "label": "E-07 Satellite 动量因子与窗口对比"},
    {"id": "E-08", "label": "E-08 Satellite 趋势过滤与防御方式对照"},
    {"id": "E-09", "label": "E-09 Satellite Top-K / 频率 / 防抖对照"},
    {"id": "E-10", "label": "E-10 QDII 溢价保护阈值对照"},
    {"id": "E-11", "label": "E-11 组合风控护栏消融 (ATR / 目标波 / 回撤降档)"},
    {"id": "E-12", "label": "E-12 交易成本与执行方式压测"},
]


def _shift_date_str(date_str: str | None, delta_days: int) -> str | None:
    if not date_str:
        return None
    try:
        d = date.fromisoformat(str(date_str)[:10])
        return (d + timedelta(days=delta_days)).isoformat()
    except ValueError:
        return date_str


def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def build_etf_config_from_app_config(
    app_cfg: AppConfig | None = None,
    *,
    db_path: str | None = None,
    overrides: dict[str, Any] | None = None,
) -> EtfStrategyConfig:
    """Construct `EtfStrategyConfig` from frozen `etf_config_snapshot` (or `config/etf_strategy.yaml` fallback) overlaid with AppConfig & ad-hoc overrides."""
    snapshot = (
        app_cfg.strategy.etf_config_snapshot
        if (
            app_cfg is not None
            and isinstance(app_cfg.strategy.etf_config_snapshot, dict)
            and app_cfg.strategy.etf_config_snapshot
        )
        else None
    )
    cfg = (
        EtfStrategyConfig.model_validate(deepcopy(snapshot))
        if snapshot is not None
        else load_etf_config()
    )
    if db_path:
        cfg.meta.db_path = str(db_path)
    elif app_cfg is not None and app_cfg.database.path:
        cfg.meta.db_path = str(app_cfg.database.path)

    if app_cfg is not None:
        st = app_cfg.strategy
        if st.etf_engine_version:
            cfg.meta.engine_version = str(st.etf_engine_version).strip()
        cfg.portfolio.allocation_mode = st.etf_allocation_mode
        cfg.portfolio.core_weight = float(st.etf_core_weight)
        cfg.portfolio.satellite_weight = float(st.etf_satellite_weight)
        cfg.portfolio.dynamic_vol_window = int(st.etf_dynamic_vol_window)
        cfg.portfolio.max_premium_rate = float(st.etf_max_premium_rate)
        cfg.portfolio.holding_high_premium_rotate_rate = float(
            st.etf_holding_high_premium_rotate_rate
        )
        cfg.portfolio.min_trade_amount = float(st.etf_min_trade_amount)
        cfg.portfolio.cash_buffer_ratio = float(st.cash_buffer_ratio)

        cfg.core.weighting_method = st.etf_core_weighting_method
        cfg.core.vol_window = int(st.etf_core_vol_window)
        c_cap_val = float(st.etf_core_max_asset_weight)
        cfg.core.max_asset_weight = None if c_cap_val >= 0.999 else c_cap_val
        cfg.core.rebalance_freq = st.etf_core_rebalance_freq
        cfg.core.drift_deadband = float(st.etf_core_drift_deadband)

        cfg.satellite.pool_name = st.etf_satellite_pool_name
        cfg.satellite.score_method = st.etf_satellite_score_method
        cfg.satellite.lookback_days = int(st.etf_satellite_lookback_days)
        vfw = float(st.etf_satellite_volume_factor_weight)
        cfg.satellite.volume_factor = "vol_weighted_ret" if vfw > 0.0 else "none"
        cfg.satellite.volume_factor_weight = vfw
        cfg.satellite.trend_filter = st.etf_satellite_trend_filter
        cfg.satellite.ma_window = int(st.etf_satellite_ma_window)
        vp_raw = st.etf_satellite_vol_percentile_cap
        cfg.satellite.vol_percentile_cap = (
            None if (vp_raw is None or float(vp_raw) >= 0.999) else float(vp_raw)
        )
        cfg.satellite.top_k = int(st.etf_satellite_top_k)
        cfg.satellite.weighting_method = st.etf_satellite_weighting_method
        cfg.satellite.rebalance_freq = st.etf_satellite_rebalance_freq
        cfg.satellite.exit_rank = int(st.etf_satellite_exit_rank)

        cfg.execution.slippage_rate = float(st.etf_slippage_rate)
        cfg.execution.exempt_min5 = bool(st.etf_exempt_min5)

    if overrides:
        _apply_etf_overrides_inplace(cfg, overrides)

    # Normalize & toggle engines consistently
    cw = max(0.0, float(cfg.portfolio.core_weight))
    sw = max(0.0, float(cfg.portfolio.satellite_weight))
    tot = cw + sw
    if tot > 0.0:
        cfg.portfolio.core_weight = round(cw / tot, 6)
        cfg.portfolio.satellite_weight = round(sw / tot, 6)
    cfg.core.enabled = cfg.portfolio.core_weight > 0.0
    cfg.satellite.enabled = cfg.portfolio.satellite_weight > 0.0
    return cfg


def _apply_etf_overrides_inplace(cfg: EtfStrategyConfig, overrides: dict[str, Any]) -> None:
    """Apply flat UI/API override keys onto EtfStrategyConfig."""
    ov = {k: v for k, v in overrides.items() if v is not None and v != ""}
    if not ov:
        return

    def _pick(*names: str) -> Any:
        for n in names:
            if n in ov:
                return ov[n]
        return None

    eng_ver = _pick("engine_version", "etf_engine_version")
    if eng_ver is not None:
        cfg.meta.engine_version = str(eng_ver).strip()

    alloc = _pick("allocation_mode", "etf_allocation_mode")
    if alloc in ("static", "inv_vol"):
        cfg.portfolio.allocation_mode = alloc

    cw = _pick("core_weight", "etf_core_weight")
    sw = _pick("satellite_weight", "etf_satellite_weight")
    if cw is not None and sw is None:
        cw_f = max(0.0, min(1.0, float(cw)))
        cfg.portfolio.core_weight = cw_f
        cfg.portfolio.satellite_weight = round(1.0 - cw_f, 6)
    elif sw is not None and cw is None:
        sw_f = max(0.0, min(1.0, float(sw)))
        cfg.portfolio.satellite_weight = sw_f
        cfg.portfolio.core_weight = round(1.0 - sw_f, 6)
    elif cw is not None and sw is not None:
        cfg.portfolio.core_weight = max(0.0, float(cw))
        cfg.portfolio.satellite_weight = max(0.0, float(sw))

    dwin = _pick("dynamic_vol_window", "etf_dynamic_vol_window")
    if dwin is not None:
        cfg.portfolio.dynamic_vol_window = max(10, int(dwin))

    c_wm = _pick("core_weighting_method", "etf_core_weighting_method")
    if c_wm in ("inv_var", "ivw", "erc"):
        cfg.core.weighting_method = c_wm
    c_vw = _pick("core_vol_window", "etf_core_vol_window")
    if c_vw is not None:
        cfg.core.vol_window = max(10, int(c_vw))
    c_cap = _pick("core_max_asset_weight", "etf_core_max_asset_weight")
    if c_cap is not None:
        val = float(c_cap)
        cfg.core.max_asset_weight = None if val >= 0.999 else max(0.20, min(1.0, val))
    c_freq = _pick("core_rebalance_freq", "etf_core_rebalance_freq")
    if c_freq in ("monthly", "quarterly"):
        cfg.core.rebalance_freq = c_freq
    c_db = _pick("core_drift_deadband", "etf_core_drift_deadband")
    if c_db is not None:
        cfg.core.drift_deadband = max(0.0, min(0.5, float(c_db)))

    s_pool = _pick("satellite_pool_name", "etf_satellite_pool_name")
    if s_pool in cfg.pools:
        cfg.satellite.pool_name = str(s_pool)
    s_sc = _pick("satellite_score_method", "etf_satellite_score_method")
    if s_sc in ("slope_r2", "sharpe", "sortino", "composite_20_60", "raw_momentum"):
        cfg.satellite.score_method = s_sc
    s_lb = _pick("satellite_lookback_days", "etf_satellite_lookback_days")
    if s_lb is not None:
        cfg.satellite.lookback_days = max(5, int(s_lb))
    s_vfw = _pick("satellite_volume_factor_weight", "etf_satellite_volume_factor_weight")
    if s_vfw is not None:
        cfg.satellite.volume_factor_weight = max(0.0, min(1.0, float(s_vfw)))
    s_tf = _pick("satellite_trend_filter", "etf_satellite_trend_filter")
    if s_tf in ("score_and_ma", "score_only", "none"):
        cfg.satellite.trend_filter = s_tf
    s_ma = _pick("satellite_ma_window", "etf_satellite_ma_window")
    if s_ma is not None:
        cfg.satellite.ma_window = max(5, int(s_ma))
    s_vp = _pick("satellite_vol_percentile_cap", "etf_satellite_vol_percentile_cap")
    if s_vp is not None:
        vp_val = float(s_vp)
        cfg.satellite.vol_percentile_cap = None if vp_val >= 0.999 else max(0.50, min(1.0, vp_val))
    s_topk = _pick("satellite_top_k", "etf_satellite_top_k")
    if s_topk is not None:
        cfg.satellite.top_k = max(1, min(5, int(s_topk)))
    s_wm = _pick("satellite_weighting_method", "etf_satellite_weighting_method")
    if s_wm in ("ivw", "equal"):
        cfg.satellite.weighting_method = s_wm
    s_freq = _pick("satellite_rebalance_freq", "etf_satellite_rebalance_freq")
    if s_freq in ("weekly", "biweekly", "monthly", "daily_trigger", "every_2d"):
        cfg.satellite.rebalance_freq = s_freq
    s_er = _pick("satellite_exit_rank", "etf_satellite_exit_rank")
    if s_er is not None:
        cfg.satellite.exit_rank = max(1, int(s_er))

    prem = _pick("max_premium_rate", "etf_max_premium_rate")
    if prem is not None:
        cfg.portfolio.max_premium_rate = max(0.0, float(prem))
    rot = _pick("holding_high_premium_rotate_rate", "etf_holding_high_premium_rotate_rate")
    if rot is not None:
        cfg.portfolio.holding_high_premium_rotate_rate = max(0.01, float(rot))
    min_amt = _pick("min_trade_amount", "etf_min_trade_amount")
    if min_amt is not None:
        cfg.portfolio.min_trade_amount = max(0.0, float(min_amt))
    slip = _pick("slippage_rate", "etf_slippage_rate")
    if slip is not None:
        cfg.execution.slippage_rate = max(0.0, min(0.05, float(slip)))
    ex5 = _pick("exempt_min5", "etf_exempt_min5")
    if ex5 is not None:
        cfg.execution.exempt_min5 = bool(ex5)
    fmode = _pick("fill_price_mode", "fill_mode")
    if fmode in ("next_open", "same_close_approx"):
        cfg.execution.fill_price_mode = fmode


def summarize_etf_config(cfg: EtfStrategyConfig) -> dict[str, Any]:
    """Return compact dict of key ETF parameters for UI display and experiment tracking."""
    return {
        "version": cfg.meta.version,
        "engine_version": cfg.meta.engine_version,
        "core_codes": list(cfg.core.active_codes()),
        "satellite_pool_codes": list(cfg.satellite_pool_codes()),
        "allocation_mode": cfg.portfolio.allocation_mode,
        "core_weight": round(float(cfg.portfolio.core_weight), 4),
        "satellite_weight": round(float(cfg.portfolio.satellite_weight), 4),
        "dynamic_vol_window": int(cfg.portfolio.dynamic_vol_window),
        "core_weighting_method": cfg.core.weighting_method,
        "core_vol_window": int(cfg.core.vol_window),
        "core_max_asset_weight": cfg.core.max_asset_weight,
        "core_rebalance_freq": cfg.core.rebalance_freq,
        "core_drift_deadband": float(cfg.core.drift_deadband),
        "satellite_pool_name": cfg.satellite.pool_name,
        "satellite_score_method": cfg.satellite.score_method,
        "satellite_lookback_days": int(cfg.satellite.lookback_days),
        "satellite_volume_factor_weight": float(cfg.satellite.volume_factor_weight),
        "satellite_trend_filter": cfg.satellite.trend_filter,
        "satellite_ma_window": int(cfg.satellite.ma_window),
        "satellite_vol_percentile_cap": cfg.satellite.vol_percentile_cap,
        "satellite_top_k": int(cfg.satellite.top_k),
        "satellite_weighting_method": cfg.satellite.weighting_method,
        "satellite_rebalance_freq": cfg.satellite.rebalance_freq,
        "satellite_exit_rank": int(cfg.satellite.exit_rank),
        "max_premium_rate": float(cfg.portfolio.max_premium_rate),
        "holding_high_premium_rotate_rate": cfg.portfolio.holding_high_premium_rotate_rate,
        "min_trade_amount": float(cfg.portfolio.min_trade_amount),
        "slippage_rate": float(cfg.execution.slippage_rate),
        "exempt_min5": bool(cfg.execution.exempt_min5),
        "fill_price_mode": cfg.execution.fill_price_mode,
    }


def _load_etf_bundle(
    cfg: EtfStrategyConfig,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    use_splice: bool = False,
) -> MarketDataBundle:
    """Load ETF daily bar bundle with ~400d warmup prior to `start_date`."""
    eff_start = start_date or cfg.meta.start_date
    warmup_start = _shift_date_str(eff_start, -400) or "2014-01-01"
    codes = collect_all_pool_codes(cfg)
    if cfg.meta.benchmark_code and cfg.meta.benchmark_code not in codes:
        codes.append(cfg.meta.benchmark_code)
    bundle = load_etf_data_from_sqlite(
        cfg.meta.db_path,
        codes=codes,
        start_date=warmup_start,
        end_date=end_date or cfg.meta.end_date,
    )
    if use_splice:
        bundle = splice_index_history(
            bundle,
            db_path=cfg.meta.db_path,
            splice_map=DEFAULT_SPLICE_MAP,
            annual_fee_drag=0.005,
        )
    return bundle


def _map_fill_mode(fill_mode: str | None) -> str:
    m = str(fill_mode or "next_open").strip().lower()
    if m in ("same_close_approx", "next_vwap", "close", "same_close"):
        return "same_close_approx"
    return "next_open"


def _compute_avg_holding_days(trades: list[Any]) -> float:
    """Estimate average holding period in calendar days via FIFO lot matching."""
    lots: dict[str, list[tuple[date, int]]] = {}
    durations: list[int] = []
    for t in trades:
        try:
            td = date.fromisoformat(str(t.trade_date)[:10])
        except ValueError:
            continue
        sh = int(t.shares)
        if sh <= 0:
            continue
        if str(t.side).upper() == "BUY":
            lots.setdefault(t.code, []).append((td, sh))
        elif str(t.side).upper() == "SELL":
            q = lots.get(t.code, [])
            rem = sh
            while rem > 0 and q:
                bd, bsh = q[0]
                used = min(rem, bsh)
                durations.append(max(1, (td - bd).days))
                rem -= used
                if used >= bsh:
                    q.pop(0)
                else:
                    q[0] = (bd, bsh - used)
    return float(np.mean(durations)) if durations else 0.0


def _convert_period_metrics(
    pm: PeriodMetrics,
    *,
    nav_series: pd.Series,
    bm_series: pd.Series | None,
    initial_capital: float,
    trades: list[Any],
) -> BacktestMetrics:
    sub_nav = nav_series.loc[
        (nav_series.index >= pm.start_date) & (nav_series.index <= pm.end_date)
    ].dropna()
    final_equity = float(sub_nav.iloc[-1]) if len(sub_nav) else initial_capital
    start_equity = float(sub_nav.iloc[0]) if len(sub_nav) else initial_capital

    bm_ret = 0.0
    if bm_series is not None and len(sub_nav) >= 2:
        aligned_bm = bm_series.reindex(sub_nav.index).ffill().bfill().dropna()
        if len(aligned_bm) >= 2 and float(aligned_bm.iloc[0]) > 0:
            bm_ret = float(aligned_bm.iloc[-1] / aligned_bm.iloc[0] - 1.0)

    # Daily win rate fallback when span has < 2 calendar years
    if len(pm.yearly_returns) >= 2:
        win_rate = float(pm.positive_year_ratio)
    elif len(sub_nav) >= 2:
        drets = sub_nav.pct_change().dropna()
        win_rate = float((drets > 0).mean()) if len(drets) else 0.0
    else:
        win_rate = 0.0

    # Max drawdown recovery days
    max_rec_days = 0
    if len(sub_nav) >= 2:
        peak_val = float(sub_nav.iloc[0])
        dd_start_idx = 0
        in_dd = False
        for i, val in enumerate(sub_nav.to_numpy(dtype=float)):
            if val >= peak_val - 1e-12:
                if in_dd:
                    max_rec_days = max(max_rec_days, i - dd_start_idx)
                    in_dd = False
                peak_val = val
                dd_start_idx = i
            else:
                in_dd = True
        if in_dd:
            max_rec_days = max(max_rec_days, len(sub_nav) - 1 - dd_start_idx)

    # Alpha / Beta / IR vs benchmark
    alpha_val = 0.0
    beta_val = 0.0
    ir_val = 0.0
    if bm_series is not None and len(sub_nav) >= 10:
        aligned_bm = bm_series.reindex(sub_nav.index).ffill().bfill()
        p_rets = sub_nav.pct_change().dropna()
        b_rets = aligned_bm.pct_change().dropna()
        common = p_rets.index.intersection(b_rets.index)
        if len(common) >= 10:
            pr = p_rets.loc[common].to_numpy(dtype=float)
            br = b_rets.loc[common].to_numpy(dtype=float)
            b_var = float(np.var(br, ddof=1))
            if b_var > 1e-12:
                cov = float(np.cov(pr, br, ddof=1)[0, 1])
                beta_val = cov / b_var
                alpha_val = (float(np.mean(pr)) - beta_val * float(np.mean(br))) * 252.0
            diff = pr - br
            diff_std = float(np.std(diff, ddof=1))
            if diff_std > 1e-12:
                ir_val = (float(np.mean(diff)) / diff_std) * math.sqrt(252.0)

    total_fees = float(pm.total_commission + pm.total_slippage)
    fee_drag = total_fees / start_equity if start_equity > 0 else 0.0
    sub_trades = [t for t in trades if pm.start_date <= t.trade_date <= pm.end_date]

    return BacktestMetrics(
        total_return=_safe_float(pm.total_return),
        annual_return=_safe_float(pm.cagr),
        max_drawdown=_safe_float(pm.max_drawdown),
        sharpe_ratio=_safe_float(pm.sharpe),
        calmar_ratio=_safe_float(pm.calmar),
        win_rate=_safe_float(win_rate),
        profit_loss_ratio=None,
        avg_holding_days=_safe_float(_compute_avg_holding_days(sub_trades)),
        trade_count=int(pm.trade_count),
        total_fees=_safe_float(total_fees),
        fee_drag_pct=_safe_float(fee_drag),
        benchmark_return=_safe_float(bm_ret),
        excess_return=_safe_float(pm.total_return - bm_ret),
        buy_and_hold_return=_safe_float(bm_ret),
        ma20_baseline_return=0.0,
        final_equity=_safe_float(final_equity),
        sortino_ratio=_safe_float(pm.sortino),
        annual_volatility=_safe_float(pm.annual_vol),
        information_ratio=_safe_float(ir_val),
        alpha=_safe_float(alpha_val),
        beta=_safe_float(beta_val),
        annual_turnover=_safe_float(pm.annual_turnover),
        max_drawdown_recovery_days=int(max_rec_days),
        benchmark_return_type="total_return",
        price_excess_return=_safe_float(pm.total_return - bm_ret),
        valuation_assumption_note=(
            f"ETF双引擎独立回测口径（复权总收益，免印花税，万2.5佣金"
            f"{'免5' if False else ''}）"
        ),
    )


def _serialize_gate_report(gate: GateReport) -> dict[str, Any]:
    return {
        "passed": bool(gate.passed),
        "passed_count": sum(1 for c in gate.checks if c.passed),
        "total_count": len(gate.checks),
        "checks": [
            {
                "name": c.name,
                "passed": bool(c.passed),
                "actual": c.actual,
                "threshold": c.threshold,
            }
            for c in gate.checks
        ],
    }


def _convert_etf_result_to_backtest_result(
    etf_res: EtfBacktestResult,
    *,
    bundle: MarketDataBundle,
    fill_mode_label: str,
    profile_name: str,
    stress_res: EtfBacktestResult | None = None,
    gate: GateReport | None = None,
    use_splice: bool = False,
) -> BacktestResult:
    cfg = etf_res.config
    init_cap = float(cfg.execution.initial_capital)
    bm_code = cfg.meta.benchmark_code
    bm_series: pd.Series | None = (
        bundle.adj_close[bm_code] if bm_code in bundle.adj_close.columns else None
    )

    full_metrics = _convert_period_metrics(
        etf_res.full_metrics,
        nav_series=etf_res.nav_series,
        bm_series=bm_series,
        initial_capital=init_cap,
        trades=etf_res.trades,
    )
    is_metrics = (
        _convert_period_metrics(
            etf_res.is_metrics,
            nav_series=etf_res.nav_series,
            bm_series=bm_series,
            initial_capital=init_cap,
            trades=etf_res.trades,
        )
        if etf_res.is_metrics is not None
        else None
    )
    oos_metrics = (
        _convert_period_metrics(
            etf_res.oos_metrics,
            nav_series=etf_res.nav_series,
            bm_series=bm_series,
            initial_capital=init_cap,
            trades=etf_res.trades,
        )
        if etf_res.oos_metrics is not None
        else None
    )

    # Equity curve with negative drawdown matching chartOptions.ts (yAxis max: 0)
    nav = etf_res.nav_series.dropna()
    dd = etf_res.drawdown_series.reindex(nav.index).fillna(0.0)
    if bm_series is not None and len(nav) > 0:
        bm_aligned = bm_series.reindex(nav.index).ffill().bfill()
        bm0 = float(bm_aligned.iloc[0]) if len(bm_aligned) and float(bm_aligned.iloc[0]) > 0 else 1.0
        bm_norm = (bm_aligned / bm0) * init_cap
    else:
        bm_norm = pd.Series(init_cap, index=nav.index)

    wh = etf_res.weights_history
    cash_col = wh["CASH"] if "CASH" in wh.columns else pd.Series(0.0, index=nav.index)
    etf_cols = [c for c in wh.columns if c != "CASH"]
    avg_cash = float(cash_col.mean()) if len(cash_col) else 0.0
    avg_invested = max(0.0, min(1.0, 1.0 - avg_cash))
    max_single_w = float(wh[etf_cols].max().max()) if (etf_cols and not wh.empty) else 0.0

    equity_curve: list[dict[str, Any]] = []
    for dt_str in nav.index:
        eq_val = _safe_float(nav.loc[dt_str], init_cap)
        bm_val = _safe_float(bm_norm.loc[dt_str], init_cap)
        dd_val = -abs(_safe_float(dd.loc[dt_str], 0.0))
        pos_ratio = max(0.0, min(1.0, 1.0 - _safe_float(cash_col.loc[dt_str], 0.0))) if dt_str in cash_col.index else avg_invested
        equity_curve.append(
            {
                "trade_date": str(dt_str),
                "equity": round(eq_val, 2),
                "benchmark": round(bm_val, 2),
                "benchmark_equity": round(bm_val, 2),
                "drawdown": round(dd_val, 6),
                "position_ratio": round(pos_ratio, 4),
            }
        )

    # Trade records
    trade_records: list[TradeRecord] = []
    for idx, t in enumerate(etf_res.trades, start=1):
        side_enum = OrderSide.BUY if str(t.side).upper() == "BUY" else OrderSide.SELL
        gross = _safe_float(t.gross_amount)
        comm = _safe_float(t.commission)
        net_cf = -(gross + comm) if side_enum == OrderSide.BUY else (gross - comm)
        trade_records.append(
            TradeRecord(
                id=idx,
                account="backtest",
                trade_date=str(t.trade_date),
                code=str(t.code),
                name=cfg.instrument_name(str(t.code)),
                asset_type=AssetType.ETF,
                side=side_enum,
                shares=int(t.shares),
                price=_safe_float(t.fill_price),
                gross_amount=round(gross, 2),
                commission=round(comm, 2),
                stamp_duty=0.0,
                transfer_fee=0.0,
                total_fee=round(comm, 2),
                net_cash_flow=round(net_cf, 2),
                note=str(t.reason or ""),
            )
        )

    stress_scenarios: list[StressScenarioPerformance] = [
        StressScenarioPerformance(
            scenario_id="base_execution",
            name=f"基准执行 ({cfg.execution.slippage_rate * 10000:.0f}bps · {'免5' if cfg.execution.exempt_min5 else '不免5'})",
            start_date=etf_res.full_metrics.start_date,
            end_date=etf_res.full_metrics.end_date,
            trading_days=etf_res.full_metrics.trading_days,
            total_return=full_metrics.total_return,
            benchmark_return=full_metrics.benchmark_return,
            excess_return=full_metrics.excess_return,
            max_drawdown=full_metrics.max_drawdown,
            sharpe_ratio=full_metrics.sharpe_ratio,
            avg_position_ratio=round(avg_invested, 4),
        )
    ]
    if stress_res is not None:
        sm = stress_res.full_metrics
        stress_scenarios.append(
            StressScenarioPerformance(
                scenario_id="stress_10bps",
                name="悲观滑点压测 (10bps · 不免5)",
                start_date=sm.start_date,
                end_date=sm.end_date,
                trading_days=sm.trading_days,
                total_return=_safe_float(sm.total_return),
                benchmark_return=full_metrics.benchmark_return,
                excess_return=_safe_float(sm.total_return - full_metrics.benchmark_return),
                max_drawdown=_safe_float(sm.max_drawdown),
                sharpe_ratio=_safe_float(sm.sharpe),
                avg_position_ratio=round(avg_invested, 4),
            )
        )

    etf_summary: dict[str, Any] = {
        "config": summarize_etf_config(cfg),
        "avg_invested": round(avg_invested, 4),
        "avg_cash": round(avg_cash, 4),
        "max_single_weight": round(max_single_w, 4),
        "positive_year_ratio": round(float(etf_res.full_metrics.positive_year_ratio), 4),
        "worst_year_return": round(float(etf_res.full_metrics.worst_year_return), 4),
        "total_commission": round(float(etf_res.full_metrics.total_commission), 2),
        "total_slippage": round(float(etf_res.full_metrics.total_slippage), 2),
        "use_splice": bool(use_splice),
        "stress_10bps_sharpe": round(float(stress_res.full_metrics.sharpe), 4)
        if stress_res is not None
        else None,
        "stress_10bps_cagr": round(float(stress_res.full_metrics.cagr), 4)
        if stress_res is not None
        else None,
    }

    bias_note = (
        f"ETF 双引擎独立回测（Core {cfg.portfolio.core_weight:.0%} / Satellite {cfg.portfolio.satellite_weight:.0%}，"
        f"模式={cfg.portfolio.allocation_mode}，撮合={cfg.execution.fill_price_mode}，"
        f"单边滑点={cfg.execution.slippage_rate * 10000:.1f}bps，"
        f"{'免5' if cfg.execution.exempt_min5 else '万2.5不免5'}，免印花税"
        f"{'，口径B指数拼接' if use_splice else ''}）。"
    )

    return BacktestResult(
        start_date=etf_res.full_metrics.start_date,
        end_date=etf_res.full_metrics.end_date,
        initial_capital=init_cap,
        fill_mode=fill_mode_label,
        profile_name=profile_name or "aggressive",
        scoring_mode="etf_rotation",
        metrics=full_metrics,
        equity_curve=equity_curve,
        trades=trade_records,
        in_sample_metrics=is_metrics,
        out_of_sample_metrics=oos_metrics,
        stress_scenarios=stress_scenarios,
        execution_bias_note=bias_note,
        etf_gate=_serialize_gate_report(gate) if gate is not None else None,
        etf_summary=etf_summary,
        yearly_returns={str(k): round(float(v), 6) for k, v in etf_res.full_metrics.yearly_returns.items()},
    )


def run_etf_backtest_adapter(
    svc: Any,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    initial_capital: float | None = None,
    fill_mode: str = "next_open",
    profile_name: str | None = None,
    etf_overrides: dict[str, Any] | None = None,
    use_splice: bool = False,
    with_stress: bool = True,
) -> BacktestResult:
    """Run `etf_quant` dual-engine backtest and return main-system `BacktestResult`."""
    etf_cfg = build_etf_config_from_app_config(
        svc.config,
        db_path=str(svc.db.db_path),
        overrides=etf_overrides,
    )
    if initial_capital is not None and float(initial_capital) > 0:
        etf_cfg.execution.initial_capital = float(initial_capital)
    mapped_fill = _map_fill_mode(fill_mode)
    etf_cfg.execution.fill_price_mode = mapped_fill  # type: ignore[assignment]

    eff_start = start_date or etf_cfg.meta.start_date
    eff_end = end_date or etf_cfg.meta.end_date
    bundle = _load_etf_bundle(
        etf_cfg,
        start_date=eff_start,
        end_date=eff_end,
        use_splice=use_splice,
    )
    if with_stress:
        s_cfg = deepcopy(etf_cfg)
        s_cfg.execution.slippage_rate = max(0.0010, float(s_cfg.execution.slippage_rate))
        s_cfg.execution.exempt_min5 = False
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_base = pool.submit(
                run_etf_engine_backtest, etf_cfg, bundle, start_date=eff_start, end_date=eff_end
            )
            f_stress = pool.submit(
                run_etf_engine_backtest, s_cfg, bundle, start_date=eff_start, end_date=eff_end
            )
            etf_res = f_base.result()
            stress_res = f_stress.result()
    else:
        etf_res = run_etf_engine_backtest(etf_cfg, bundle, start_date=eff_start, end_date=eff_end)
        stress_res = None

    gate = evaluate_gates(etf_res, stress_result=stress_res)
    return _convert_etf_result_to_backtest_result(
        etf_res,
        bundle=bundle,
        fill_mode_label=mapped_fill,
        profile_name=profile_name or svc.config.strategy.active_profile or "aggressive",
        stress_res=stress_res,
        gate=gate,
        use_splice=use_splice,
    )


def compare_etf_execution_modes_adapter(
    svc: Any,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    initial_capital: float | None = None,
    profile_name: str | None = None,
    etf_overrides: dict[str, Any] | None = None,
    use_splice: bool = False,
    progress_cb: Callable[[int, str], None] | None = None,
) -> ExecutionGapComparison:
    """Run canonical 4-variant ETF execution & cost stress comparison (E-12)."""
    base_cfg = build_etf_config_from_app_config(
        svc.config,
        db_path=str(svc.db.db_path),
        overrides=etf_overrides,
    )
    if initial_capital is not None and float(initial_capital) > 0:
        base_cfg.execution.initial_capital = float(initial_capital)
    eff_start = start_date or base_cfg.meta.start_date
    eff_end = end_date or base_cfg.meta.end_date
    bundle = _load_etf_bundle(
        base_cfg,
        start_date=eff_start,
        end_date=eff_end,
        use_splice=use_splice,
    )

    combos = [
        ("next_open", False, 0.0004, "次日开盘 · 4bps · 不免5 (实盘基准)"),
        ("next_open", True, 0.0004, "次日开盘 · 4bps · 免5"),
        ("next_open", False, 0.0010, "次日开盘 · 10bps 悲观滑点 · 不免5"),
        ("same_close_approx", False, 0.0004, "14:50 尾盘近似 · 4bps · 不免5"),
    ]
    rows_by_idx: dict[int, ExecutionGapRow] = {}
    bm_code = base_cfg.meta.benchmark_code
    bm_series = bundle.adj_close[bm_code] if bm_code in bundle.adj_close.columns else None
    base_ret = 0.0
    close_ret = 0.0
    stress_sharpe = 0.0

    def _run_one_compare(idx: int, fmode: str, ex5: bool, slip: float, label: str) -> tuple[int, ExecutionGapRow, float, float]:
        c = deepcopy(base_cfg)
        c.execution.fill_price_mode = fmode  # type: ignore[assignment]
        c.execution.exempt_min5 = ex5
        c.execution.slippage_rate = slip
        res = run_etf_engine_backtest(c, bundle, start_date=eff_start, end_date=eff_end)
        fm = res.full_metrics

        bm_ret = 0.0
        if bm_series is not None and len(res.nav_series) >= 2:
            abm = bm_series.reindex(res.nav_series.index).ffill().bfill().dropna()
            if len(abm) >= 2 and float(abm.iloc[0]) > 0:
                bm_ret = float(abm.iloc[-1] / abm.iloc[0] - 1.0)

        row = ExecutionGapRow(
            variant=label,
            fill_mode=fmode,
            intraday_stop=False,
            total_return=_safe_float(fm.total_return),
            annual_return=_safe_float(fm.cagr),
            sharpe_ratio=_safe_float(fm.sharpe),
            max_drawdown=_safe_float(fm.max_drawdown),
            excess_return=_safe_float(fm.total_return - bm_ret),
            trade_count=int(fm.trade_count),
            total_fees=_safe_float(fm.total_commission + fm.total_slippage),
        )
        return idx, row, float(fm.total_return), float(fm.sharpe)

    done_cnt = 0
    with ThreadPoolExecutor(max_workers=min(4, len(combos))) as pool:
        futs = [
            pool.submit(_run_one_compare, idx, fmode, ex5, slip, label)
            for idx, (fmode, ex5, slip, label) in enumerate(combos, start=1)
        ]
        for fut in as_completed(futs):
            idx, row, tot_ret, shp = fut.result()
            rows_by_idx[idx] = row
            if idx == 1:
                base_ret = tot_ret
            elif idx == 3:
                stress_sharpe = shp
            elif idx == 4:
                close_ret = tot_ret
            done_cnt += 1
            if progress_cb:
                progress_cb(15 + int(75 * done_cnt / len(combos)), f"compared_{done_cnt}_of_{len(combos)}")

    rows = [rows_by_idx[i] for i in range(1, len(combos) + 1)]

    decay = close_ret - base_ret
    survives = stress_sharpe >= 0.70 and (rows[0].excess_return > 0.0 if rows else False)
    summary = (
        f"ETF 双引擎 ({base_cfg.portfolio.core_weight:.0%}/{base_cfg.portfolio.satellite_weight:.0%}) "
        f"4 变体执行与成本压测完成：10bps 悲观滑点夏普={stress_sharpe:.2f}"
        f"（{'通过 >=0.70 压测门禁' if stress_sharpe >= 0.70 else '低于 0.70 门禁'}），"
        f"尾盘近似较次日开盘累计收益差 {decay:+.2%}。"
    )
    return ExecutionGapComparison(
        start_date=str(eff_start or ""),
        end_date=str(eff_end or bundle.dates[-1]),
        profile_name=profile_name or "aggressive",
        scoring_mode="etf_rotation",
        rows=rows,
        next_open_vs_next_vwap_return_decay=_safe_float(decay),
        intraday_stop_return_drag=0.0,
        excess_survives=survives,
        summary=summary,
    )


def _build_etf_sweep_variants(
    preset: str,
) -> list[tuple[str, str, dict[str, Any], Callable[[EtfStrategyConfig], EtfStrategyConfig]]]:
    """Build preset sweep variants returning (variant_name, label, overrides_dict, mutator)."""
    key = str(preset or "core_sat_ratio").strip()

    if key == "core_sat_ratio":
        specs: list[tuple[str, str, str, float, float, int]] = [
            ("100_0", "100/0 (纯Core)", "static", 1.00, 0.00, 60),
            ("80_20", "80/20", "static", 0.80, 0.20, 60),
            ("75_25", "75/25", "static", 0.75, 0.25, 60),
            ("70_30", "70/30", "static", 0.70, 0.30, 60),
            ("65_35", "65/35", "static", 0.65, 0.35, 60),
            ("60_40", "60/40 (v1.5基线)", "static", 0.60, 0.40, 60),
            ("55_45", "55/45", "static", 0.55, 0.45, 60),
            ("50_50", "50/50", "static", 0.50, 0.50, 60),
            ("40_60", "40/60", "static", 0.40, 0.60, 60),
            ("0_100", "0/100 (纯Satellite)", "static", 0.00, 1.00, 60),
            ("dyn_inv_vol_60", "动态 inv_vol (60日)", "inv_vol", 0.50, 0.50, 60),
            ("dyn_inv_vol_120", "动态 inv_vol (120日)", "inv_vol", 0.50, 0.50, 120),
        ]
        out = []
        for vname, label, mode, cw, sw, dwin in specs:
            ov = {
                "allocation_mode": mode,
                "core_weight": cw,
                "satellite_weight": sw,
                "dynamic_vol_window": dwin,
            }

            def _mut(
                c: EtfStrategyConfig,
                m: str = mode,
                c_w: float = cw,
                s_w: float = sw,
                dw: int = dwin,
            ) -> EtfStrategyConfig:
                x = deepcopy(c)
                x.core.enabled = c_w > 0
                x.satellite.enabled = s_w > 0
                x.portfolio.allocation_mode = m  # type: ignore[assignment]
                x.portfolio.core_weight = c_w
                x.portfolio.satellite_weight = s_w
                x.portfolio.dynamic_vol_window = dw
                return x

            out.append((vname, label, ov, _mut))
        return out

    if key == "core_cap":
        cap_specs: list[tuple[str, str, float | None]] = [
            ("cap_40", "Core单标上限 40%", 0.40),
            ("cap_45", "Core单标上限 45%", 0.45),
            ("cap_50", "Core单标上限 50%", 0.50),
            ("cap_55", "Core单标上限 55% (基线)", 0.55),
            ("cap_60", "Core单标上限 60%", 0.60),
            ("cap_none", "Core无单标上限 (100%)", None),
        ]
        out = []
        for vname, label, cap in cap_specs:
            ov = {"core_max_asset_weight": 1.0 if cap is None else cap}

            def _mut_cap(c: EtfStrategyConfig, cp: float | None = cap) -> EtfStrategyConfig:
                x = deepcopy(c)
                x.core.max_asset_weight = cp
                return x

            out.append((vname, label, ov, _mut_cap))
        return out

    # Fallback to canonical E-01 .. E-12 ablation registry
    ablation_vars: list[ExperimentVariant] = build_ablation_variants(key.upper())
    return [(v.variant_name, v.description, {}, v.mutate) for v in ablation_vars]


def run_etf_sensitivity_adapter(
    svc: Any,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    initial_capital: float | None = None,
    fill_mode: str = "next_open",
    sweep_preset: str = "core_sat_ratio",
    etf_overrides: dict[str, Any] | None = None,
    use_splice: bool = False,
    with_stress: bool = True,
    progress_cb: Callable[[int, str], None] | None = None,
) -> list[dict[str, Any]]:
    """Run ETF parameter sweep / ablation suite and return UI-ready comparison matrix."""
    base_cfg = build_etf_config_from_app_config(
        svc.config,
        db_path=str(svc.db.db_path),
        overrides=etf_overrides,
    )
    if initial_capital is not None and float(initial_capital) > 0:
        base_cfg.execution.initial_capital = float(initial_capital)
    base_cfg.execution.fill_price_mode = _map_fill_mode(fill_mode)  # type: ignore[assignment]

    eff_start = start_date or base_cfg.meta.start_date
    eff_end = end_date or base_cfg.meta.end_date
    bundle = _load_etf_bundle(
        base_cfg,
        start_date=eff_start,
        end_date=eff_end,
        use_splice=use_splice,
    )
    variants = _build_etf_sweep_variants(sweep_preset)
    n_total = max(1, len(variants))

    def _run_one_variant(
        idx: int,
        vname: str,
        label: str,
        var_overrides: dict[str, Any],
        mutator: Callable[[EtfStrategyConfig], EtfStrategyConfig],
    ) -> tuple[int, str, dict[str, Any]]:
        cfg = mutator(base_cfg)
        res = run_etf_engine_backtest(cfg, bundle, start_date=eff_start, end_date=eff_end)
        stress_res: EtfBacktestResult | None = None
        if with_stress:
            sc = deepcopy(cfg)
            sc.execution.slippage_rate = max(0.0010, float(sc.execution.slippage_rate))
            sc.execution.exempt_min5 = False
            stress_res = run_etf_engine_backtest(sc, bundle, start_date=eff_start, end_date=eff_end)
        gate = evaluate_gates(res, stress_result=stress_res)

        fm = res.full_metrics
        ism = res.is_metrics
        oosm = res.oos_metrics
        sm = stress_res.full_metrics if stress_res is not None else None

        wh = res.weights_history
        avg_cash = float(wh["CASH"].mean()) if "CASH" in wh.columns else 0.0
        etf_cols = [col for col in wh.columns if col != "CASH"]
        max_single_w = float(wh[etf_cols].max().max()) if (etf_cols and not wh.empty) else 0.0
        merged_overrides = {**(etf_overrides or {}), **var_overrides}

        return (
            idx,
            vname,
            {
                "name": vname,
                "label": label,
                "total_return": _safe_float(fm.total_return),
                "annual_return": _safe_float(fm.cagr),
                "annual_volatility": _safe_float(fm.annual_vol),
                "max_drawdown": _safe_float(fm.max_drawdown),
                "sharpe_ratio": _safe_float(fm.sharpe),
                "sortino_ratio": _safe_float(fm.sortino),
                "calmar_ratio": _safe_float(fm.calmar),
                "win_rate": _safe_float(fm.positive_year_ratio),
                "worst_year_return": _safe_float(fm.worst_year_return),
                "annual_turnover": _safe_float(fm.annual_turnover),
                "is_annual_return": _safe_float(ism.cagr) if ism else None,
                "is_sharpe": _safe_float(ism.sharpe) if ism else None,
                "is_max_drawdown": _safe_float(ism.max_drawdown) if ism else None,
                "oos_annual_return": _safe_float(oosm.cagr) if oosm else None,
                "oos_sharpe": _safe_float(oosm.sharpe) if oosm else None,
                "oos_max_drawdown": _safe_float(oosm.max_drawdown) if oosm else None,
                "stress_sharpe": _safe_float(sm.sharpe) if sm else None,
                "avg_invested": round(max(0.0, min(1.0, 1.0 - avg_cash)), 4),
                "max_single_weight": round(max_single_w, 4),
                "gate_passed": bool(gate.passed),
                "gate_score": f"{sum(1 for c in gate.checks if c.passed)}/{len(gate.checks)}",
                "failed_gates": [c.name for c in gate.checks if not c.passed],
                "etf_overrides": merged_overrides,
            },
        )

    # Pre-warm bundle caches on main thread before spawning worker threads
    bundle.is_week_rebalance_day(0, base_cfg.satellite.rebalance_weekday)
    if base_cfg.satellite.vol_window:
        bundle.get_clean_rolling_vol_prefix(0, base_cfg.meta.benchmark_code, base_cfg.satellite.vol_window)

    workers = min(6, max(2, os.cpu_count() or 4), n_total)
    results_by_idx: dict[int, dict[str, Any]] = {}
    done_cnt = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [
            pool.submit(_run_one_variant, idx, vname, label, var_overrides, mutator)
            for idx, (vname, label, var_overrides, mutator) in enumerate(variants)
        ]
        for fut in as_completed(futs):
            idx, vname, row = fut.result()
            results_by_idx[idx] = row
            done_cnt += 1
            if progress_cb:
                pct = 12 + int(84 * done_cnt / n_total)
                progress_cb(pct, f"completed_{vname} ({done_cnt}/{n_total})")

    return [results_by_idx[i] for i in range(len(variants))]


def run_etf_walk_forward_adapter(
    svc: Any,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    train_days: int = 252,
    test_days: int = 126,
    step_days: int = 126,
    window_mode: str = "expanding",
    initial_capital: float | None = None,
    fill_mode: str = "next_open",
    profile_name: str | None = None,
    etf_overrides: dict[str, Any] | None = None,
    use_splice: bool = False,
    progress_cb: Callable[[int, str], None] | None = None,
) -> WalkForwardResult:
    """Run rolling/expanding Walk-Forward OOS validation using `etf_quant`."""
    etf_cfg = build_etf_config_from_app_config(
        svc.config,
        db_path=str(svc.db.db_path),
        overrides=etf_overrides,
    )
    if initial_capital is not None and float(initial_capital) > 0:
        etf_cfg.execution.initial_capital = float(initial_capital)
    mapped_fill = _map_fill_mode(fill_mode)
    etf_cfg.execution.fill_price_mode = mapped_fill  # type: ignore[assignment]

    eff_start = start_date or etf_cfg.meta.start_date
    eff_end = end_date or etf_cfg.meta.end_date
    bundle = _load_etf_bundle(
        etf_cfg,
        start_date=eff_start,
        end_date=eff_end,
        use_splice=use_splice,
    )

    eval_dates = [
        d
        for d in bundle.dates
        if (not eff_start or d >= eff_start) and (not eff_end or d <= eff_end)
    ]
    tr_days = max(60, int(train_days))
    te_days = max(20, int(test_days))
    st_days = max(20, int(step_days))
    if len(eval_dates) < tr_days + te_days:
        raise ValueError(
            f"可用交易日不足（{len(eval_dates)} 天 < train {tr_days} + test {te_days}），请扩大回测区间或缩短窗口。"
        )

    bm_code = etf_cfg.meta.benchmark_code
    bm_series = bundle.adj_close[bm_code] if bm_code in bundle.adj_close.columns else None
    init_cap = float(etf_cfg.execution.initial_capital)

    # Generate consecutive OOS windows
    window_slices: list[tuple[str, str, str, str]] = []
    pos = tr_days
    while pos + 20 <= len(eval_dates):
        tr_start_idx = 0 if window_mode == "expanding" else max(0, pos - tr_days)
        tr_end_idx = pos - 1
        te_start_idx = pos
        te_end_idx = min(len(eval_dates) - 1, pos + te_days - 1)
        window_slices.append(
            (
                eval_dates[tr_start_idx],
                eval_dates[tr_end_idx],
                eval_dates[te_start_idx],
                eval_dates[te_end_idx],
            )
        )
        if te_end_idx >= len(eval_dates) - 1:
            break
        pos += st_days

    windows: list[WalkForwardWindowResult] = []
    stitched_nav_parts: list[pd.Series] = []
    stitched_bm_parts: list[pd.Series] = []
    all_window_trades: list[Any] = []
    cur_equity = init_cap
    cur_bm_equity = init_cap

    for idx, (tr_s, tr_e, te_s, te_e) in enumerate(window_slices, start=1):
        if progress_cb:
            progress_cb(
                12 + int(80 * (idx - 1) / max(1, len(window_slices))),
                f"walk_forward_window_{idx}/{len(window_slices)}",
            )
        w_cfg = deepcopy(etf_cfg)
        w_cfg.execution.initial_capital = cur_equity
        w_res = run_etf_engine_backtest(w_cfg, bundle, start_date=te_s, end_date=te_e)
        fm = w_res.full_metrics
        nav = w_res.nav_series.dropna()

        bm_ret = 0.0
        if bm_series is not None and len(nav) >= 2:
            abm = bm_series.reindex(nav.index).ffill().bfill().dropna()
            if len(abm) >= 2 and float(abm.iloc[0]) > 0:
                bm_ret = float(abm.iloc[-1] / abm.iloc[0] - 1.0)
                bm_norm = (abm / float(abm.iloc[0])) * cur_bm_equity
                cur_bm_equity = float(bm_norm.iloc[-1])
                stitched_bm_parts.append(bm_norm)

        if len(nav) >= 2:
            cur_equity = float(nav.iloc[-1])
            stitched_nav_parts.append(nav)
        all_window_trades.extend(w_res.trades)

        drets = nav.pct_change().dropna()
        w_win_rate = float((drets > 0).mean()) if len(drets) else 0.0
        windows.append(
            WalkForwardWindowResult(
                window_index=idx,
                train_start=tr_s,
                train_end=tr_e,
                test_start=te_s,
                test_end=te_e,
                trading_days=int(fm.trading_days),
                total_return=_safe_float(fm.total_return),
                annual_return=_safe_float(fm.cagr),
                sharpe_ratio=_safe_float(fm.sharpe),
                calmar_ratio=_safe_float(fm.calmar),
                max_drawdown=_safe_float(fm.max_drawdown),
                win_rate=_safe_float(w_win_rate),
                benchmark_return=_safe_float(bm_ret),
                excess_return=_safe_float(fm.total_return - bm_ret),
                trade_count=int(fm.trade_count),
                dominant_regime="etf_dual_engine",
            )
        )

    # Stitch OOS equity series (dedup boundary dates keeping latest)
    if stitched_nav_parts:
        stitched_nav = pd.concat(stitched_nav_parts)
        stitched_nav = stitched_nav[~stitched_nav.index.duplicated(keep="last")].sort_index()
    else:
        stitched_nav = pd.Series([init_cap], index=[eval_dates[0]])

    if stitched_bm_parts:
        stitched_bm = pd.concat(stitched_bm_parts)
        stitched_bm = stitched_bm[~stitched_bm.index.duplicated(keep="last")].sort_index()
    else:
        stitched_bm = pd.Series(init_cap, index=stitched_nav.index)

    from etf_quant.backtest import compute_period_metrics

    stitched_pm = compute_period_metrics(
        stitched_nav,
        all_window_trades,
        label="WalkForward-OOS",
        risk_free_rate=etf_cfg.execution.risk_free_rate,
    )
    stitched_metrics = _convert_period_metrics(
        stitched_pm,
        nav_series=stitched_nav,
        bm_series=bm_series,
        initial_capital=init_cap,
        trades=all_window_trades,
    )

    peak = stitched_nav.cummax()
    dd_ser = (peak - stitched_nav) / peak.replace(0.0, np.nan)
    stitched_curve = [
        {
            "trade_date": str(dt_str),
            "equity": round(_safe_float(stitched_nav.loc[dt_str], init_cap), 2),
            "benchmark": round(_safe_float(stitched_bm.reindex(stitched_nav.index).ffill().bfill().loc[dt_str], init_cap), 2),
            "drawdown": round(-abs(_safe_float(dd_ser.loc[dt_str], 0.0)), 6),
        }
        for dt_str in stitched_nav.index
    ]

    pos_rate = (
        sum(1 for w in windows if w.total_return > 0.0) / len(windows) if windows else 0.0
    )
    med_sharpe = float(np.median([w.sharpe_ratio for w in windows])) if windows else 0.0
    med_calmar = float(np.median([w.calmar_ratio for w in windows])) if windows else 0.0

    # Yearly breakdown from stitched nav
    yearly_breakdown: list[YearlyPerformance] = []
    for yr, yr_ret in stitched_pm.yearly_returns.items():
        yr_nav = stitched_nav[[str(d).startswith(yr) for d in stitched_nav.index]]
        if len(yr_nav) < 2:
            continue
        yr_pm = compute_period_metrics(
            yr_nav,
            all_window_trades,
            label=yr,
            risk_free_rate=etf_cfg.execution.risk_free_rate,
        )
        yr_bm_ret = 0.0
        if bm_series is not None:
            abm = bm_series.reindex(yr_nav.index).ffill().bfill().dropna()
            if len(abm) >= 2 and float(abm.iloc[0]) > 0:
                yr_bm_ret = float(abm.iloc[-1] / abm.iloc[0] - 1.0)
        drets = yr_nav.pct_change().dropna()
        yearly_breakdown.append(
            YearlyPerformance(
                year=yr,
                trading_days=len(yr_nav),
                total_return=_safe_float(yr_ret),
                annual_return=_safe_float(yr_pm.cagr),
                max_drawdown=_safe_float(yr_pm.max_drawdown),
                sharpe_ratio=_safe_float(yr_pm.sharpe),
                calmar_ratio=_safe_float(yr_pm.calmar),
                win_rate=_safe_float(float((drets > 0).mean()) if len(drets) else 0.0),
                benchmark_return=_safe_float(yr_bm_ret),
                excess_return=_safe_float(yr_ret - yr_bm_ret),
            )
        )

    return WalkForwardResult(
        start_date=str(eval_dates[0]),
        end_date=str(eval_dates[-1]),
        window_mode=window_mode,
        train_days=tr_days,
        test_days=te_days,
        step_days=st_days,
        fill_mode=mapped_fill,
        intraday_stop=False,
        profile_name=profile_name or "aggressive",
        scoring_mode="etf_rotation",
        initial_capital=init_cap,
        windows=windows,
        yearly_breakdown=yearly_breakdown,
        stitched_metrics=stitched_metrics,
        stitched_equity_curve=stitched_curve,
        oos_positive_window_rate=_safe_float(pos_rate),
        oos_median_sharpe=_safe_float(med_sharpe),
        oos_median_calmar=_safe_float(med_calmar),
    )
