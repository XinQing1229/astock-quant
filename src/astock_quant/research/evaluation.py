"""策略评估系统核心引擎（阶段一：CSCV/PBO 与容量冲击模型；阶段二：多策略协同与模拟盘漂移衰减监控）。

纯只读研究模块：不修改账本、不修改配置，默认统一基于 next_open 因果回测。
"""

from __future__ import annotations

import math
import os
from typing import Any

import numpy as np
import pandas as pd

from astock_quant.backtest.engine import BacktestEngine, _run_parallel_backtests
from astock_quant.config import AppConfig, FeeConfig, RiskProfile
from astock_quant.core.stats import compute_cscv_pbo
from astock_quant.models import (
    BacktestResult,
    CapacityBottleneckSymbol,
    CapacityEstimationResult,
    CapacityTierPoint,
    CorporateAction,
    CSCVPBOResult,
    CSCVTrialSummary,
    EvaluationGateCheck,
    ExecutionShortfallReport,
    InstrumentMeta,
    MultiStrategyEvaluationResult,
    PaperDriftMonitorResult,
    PortfolioAllocationSuggestion,
    RollingDecayPoint,
    StrategyMarginalAlphaRow,
    UniverseSnapshotRow,
    WatchlistItem,
)

DEFAULT_CAPACITY_TIERS: tuple[float, ...] = (
    200_000.0,
    500_000.0,
    1_000_000.0,
    3_000_000.0,
    5_000_000.0,
    10_000_000.0,
    30_000_000.0,
    50_000_000.0,
)


def _equity_curve_to_return_series(equity_curve: list[dict[str, Any]]) -> pd.Series:
    """Extract strictly dated daily return series from a BacktestResult equity_curve."""
    if not equity_curve or len(equity_curve) < 2:
        return pd.Series(dtype=float)
    dates: list[str] = []
    vals: list[float] = []
    for pt in equity_curve:
        dt = str(pt.get("trade_date", "") or "")
        eq = float(pt.get("equity", 0.0) or 0.0)
        if dt and eq > 0.0:
            dates.append(dt)
            vals.append(eq)
    if len(vals) < 2:
        return pd.Series(dtype=float)
    s = pd.Series(vals, index=dates, dtype=float)
    s = s[~s.index.duplicated(keep="last")].sort_index()
    rets = s.pct_change().dropna()
    return rets[np.isfinite(rets)]


def _compute_series_perf(
    rets: np.ndarray,
    *,
    risk_free_annual: float = 0.02,
) -> tuple[float, float, float, float]:
    """Return (annual_return, annual_vol, sharpe_ratio, max_drawdown) from daily returns."""
    arr = np.asarray(rets, dtype=float)
    arr = arr[np.isfinite(arr)]
    n = len(arr)
    if n < 2:
        return 0.0, 0.0, 0.0, 0.0
    nav = np.cumprod(1.0 + arr)
    total_ret = float(nav[-1] - 1.0)
    years = max(1.0 / 252.0, n / 252.0)
    ann_ret = float((1.0 + total_ret) ** (1.0 / years) - 1.0) if (1.0 + total_ret) > 0.0 else -1.0
    daily_std = float(np.std(arr, ddof=1))
    ann_vol = daily_std * math.sqrt(252.0)
    rf_daily = float(risk_free_annual) / 252.0
    sharpe = (
        ((float(np.mean(arr)) - rf_daily) / daily_std) * math.sqrt(252.0)
        if daily_std > 1e-12
        else 0.0
    )
    peak = np.maximum.accumulate(np.concatenate(([1.0], nav)))
    dd = (peak[1:] - nav) / np.where(peak[1:] > 0.0, peak[1:], 1.0)
    max_dd = float(np.max(dd)) if len(dd) > 0 else 0.0
    return round(ann_ret, 6), round(ann_vol, 6), round(sharpe, 4), round(max(0.0, max_dd), 6)


# =============================================================================
# Phase 1.1: CSCV / PBO (Combinatorially Symmetric Cross-Validation)
# =============================================================================


def evaluate_cscv_pbo_from_trials(
    trial_runs: list[tuple[str, str, dict[str, Any], BacktestResult]],
    *,
    profile_name: str = "",
    scoring_mode: str = "",
    fill_mode: str = "next_open",
    n_splits: int = 8,
    max_combinations: int = 1000,
    risk_free_annual: float = 0.02,
) -> CSCVPBOResult:
    """Compute CSCV / PBO overfitting probability and fail-closed gate from trial BacktestResults."""
    if not trial_runs:
        return CSCVPBOResult(
            profile_name=profile_name,
            scoring_mode=scoring_mode,
            fill_mode=fill_mode,
            sufficient_data=False,
            passed=False,
            tier="INSUFFICIENT_DATA",
            summary="未提供任何候选参数回测结果，无法执行 CSCV/PBO 检验。",
        )

    trial_summaries: list[CSCVTrialSummary] = []
    ret_series_map: dict[str, pd.Series] = {}
    start_date = ""
    end_date = ""

    for tid, label, params, res in trial_runs:
        if not start_date and res.start_date:
            start_date = res.start_date
        if not end_date and res.end_date:
            end_date = res.end_date
        m = res.metrics
        trial_summaries.append(
            CSCVTrialSummary(
                trial_id=tid,
                label=label,
                params=dict(params),
                total_return=m.total_return,
                annual_return=m.annual_return,
                sharpe_ratio=m.sharpe_ratio,
                max_drawdown=m.max_drawdown,
                trade_count=m.trade_count,
            )
        )
        s = _equity_curve_to_return_series(res.equity_curve)
        if not s.empty:
            ret_series_map[tid] = s

    if len(ret_series_map) < 2:
        return CSCVPBOResult(
            start_date=start_date,
            end_date=end_date,
            profile_name=profile_name,
            scoring_mode=scoring_mode,
            fill_mode=fill_mode,
            sufficient_data=False,
            n_trials=len(ret_series_map),
            passed=False,
            tier="INSUFFICIENT_DATA",
            trials=trial_summaries,
            summary="有效收益序列不足 2 组，无法执行 CSCV/PBO 检验。",
        )

    ret_df = pd.DataFrame(ret_series_map).dropna(how="any").sort_index()
    if not ret_df.empty:
        start_date = str(ret_df.index[0])
        end_date = str(ret_df.index[-1])

    stats = compute_cscv_pbo(
        ret_df.to_numpy(dtype=float),
        n_splits=n_splits,
        max_combinations=max_combinations,
        risk_free_annual=risk_free_annual,
    )

    if not stats["sufficient_data"]:
        return CSCVPBOResult(
            start_date=start_date,
            end_date=end_date,
            profile_name=profile_name,
            scoring_mode=scoring_mode,
            fill_mode=fill_mode,
            sufficient_data=False,
            n_obs=int(stats["n_obs"]),
            n_trials=int(stats["n_trials"]),
            passed=False,
            tier="INSUFFICIENT_DATA",
            trials=trial_summaries,
            summary=f"数据样本不足，CSCV/PBO 门禁未通过：{stats['reason']}",
        )

    pbo = float(stats["pbo"])
    prob_loss = float(stats["oos_prob_loss"])
    rank_corr = float(stats["is_oos_rank_corr"])
    oos_sr = float(stats["oos_mean_sharpe"])

    checks = [
        EvaluationGateCheck(
            name="PBO 过拟合概率",
            passed=pbo <= 0.50,
            actual=f"{pbo:.1%}",
            threshold="≤ 50.0%（优秀 ≤ 25.0%）",
            detail="样本内最优配置在样本外跌破中位数的概率",
        ),
        EvaluationGateCheck(
            name="样本外亏损概率 P(SR_OOS≤0)",
            passed=prob_loss <= 0.35,
            actual=f"{prob_loss:.1%}",
            threshold="≤ 35.0%（优秀 ≤ 15.0%）",
            detail="样本内最优配置在样本外夏普非正的比例",
        ),
        EvaluationGateCheck(
            name="样本外均值夏普",
            passed=oos_sr > 0.0,
            actual=f"{oos_sr:+.2f}",
            threshold="> 0.00（优秀 ≥ 0.60）",
            detail="跨所有对称划分的样本外选中策略平均夏普",
        ),
        EvaluationGateCheck(
            name="IS/OOS 排序相关性",
            passed=rank_corr >= 0.0,
            actual=f"{rank_corr:+.3f}",
            threshold="≥ 0.000（优秀 ≥ 0.250）",
            detail="样本内与样本外配置排名的平均 Spearman 相关性",
        ),
    ]
    all_passed = all(c.passed for c in checks)
    if all_passed and pbo <= 0.25 and prob_loss <= 0.15 and oos_sr >= 0.60:
        tier = "EXCELLENT"
    elif all_passed:
        tier = "PASS"
    else:
        tier = "FAIL"

    summary = (
        f"CSCV/PBO ({stats['n_trials']} 组配置 × {stats['n_splits']} 子块 / {stats['n_combinations']} 种对称划分)："
        f"PBO={pbo:.1%}，OOS亏损概率={prob_loss:.1%}，IS均值夏普={stats['is_mean_sharpe']:+.2f} → "
        f"OOS均值夏普={oos_sr:+.2f}（衰减 {stats['sharpe_degradation']:+.2f}），判定：{tier}。"
    )

    return CSCVPBOResult(
        start_date=start_date,
        end_date=end_date,
        profile_name=profile_name,
        scoring_mode=scoring_mode,
        fill_mode=fill_mode,
        sufficient_data=True,
        n_obs=int(stats["n_obs"]),
        n_trials=int(stats["n_trials"]),
        n_splits=int(stats["n_splits"]),
        n_combinations=int(stats["n_combinations"]),
        pbo=pbo,
        oos_prob_loss=prob_loss,
        is_oos_rank_corr=rank_corr,
        is_mean_sharpe=float(stats["is_mean_sharpe"]),
        oos_mean_sharpe=oos_sr,
        sharpe_degradation=float(stats["sharpe_degradation"]),
        logit_mean=float(stats["logit_mean"]),
        logit_median=float(stats["logit_median"]),
        logit_p10=float(stats["logit_p10"]),
        logit_p90=float(stats["logit_p90"]),
        passed=all_passed,
        tier=tier,
        checks=checks,
        trials=trial_summaries,
        summary=summary,
    )


def run_cscv_pbo_backtest(
    engine: BacktestEngine,
    *,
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
    n_splits: int = 8,
    max_combinations: int = 1000,
) -> CSCVPBOResult:
    """Run a 3x3 parameter perturbation grid sharing one prepared cache and evaluate CSCV/PBO."""
    if end_date and start_date > end_date:
        raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
    if fill_mode not in ("next_open", "next_vwap"):
        raise ValueError(f"Unsupported fill_mode: {fill_mode!r}; expected 'next_open' or 'next_vwap'")

    base_profile = engine._resolve_profile(profile_name, None)
    eff_fees = fee_config or engine.config.get_account_config("paper").fees
    eff_mode = scoring_mode or engine.config.strategy.scoring_mode

    prepared = engine._prepare_data(
        items=items,
        bars_by_code=bars_by_code,
        benchmark_df=benchmark_df,
        start_date=start_date,
        end_date=end_date,
        style_benchmark_dfs=style_benchmark_dfs,
        corporate_actions_by_code=corporate_actions_by_code,
    )
    if prepared.calendar:
        engine._get_or_compute_scores(
            prepared,
            items,
            eff_mode,
            instruments_by_code=instruments_by_code,
            pit_snapshots=pit_snapshots,
            security_status_history=engine._default_security_status_history,
            dataset_hash=engine._default_dataset_hash,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
        )

    use_hyst = bool(getattr(engine.config.strategy, "enable_rank_hysteresis", False))
    base_exit_pct = getattr(engine.config.strategy, "exit_rank_pct", None)
    base_exit_k = int(getattr(engine.config.strategy, "exit_rank_top_k", 0))

    grid_specs: list[tuple[str, str, dict[str, Any], RiskProfile, AppConfig | None]] = []
    trial_idx = 0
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
                cfg_ov = engine.config.model_copy(
                    update={"strategy": engine.config.strategy.model_copy(update={"exit_rank_pct": new_pct})}
                )
            elif base_exit_k > 0:
                new_k = max(5, int(round(base_exit_k * exit_mult)))
                cfg_ov = engine.config.model_copy(
                    update={"strategy": engine.config.strategy.model_copy(update={"exit_rank_top_k": new_k})}
                )

        for stop_offset in (-0.02, 0.0, 0.02):
            trial_idx += 1
            new_stop = round(
                max(0.02, min(0.30, float(base_profile.hard_stop_pct) + stop_offset)),
                4,
            )
            prof_copy = base_profile.model_copy(
                update={
                    "hard_stop_pct": new_stop,
                    "regime_buy_threshold": shifted_thresholds,
                }
            )
            tid = f"T{trial_idx}"
            label = f"buy{buy_offset:+.0f} / stop={new_stop:.0%}"
            params = {
                "buy_offset": buy_offset,
                "stop_pct": new_stop,
                "exit_mult": exit_mult,
            }
            grid_specs.append((tid, label, params, prof_copy, cfg_ov))

    def _run_trial(prof: RiskProfile, cfg_ov: AppConfig | None) -> BacktestResult:
        return engine._run_prepared(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode=fill_mode,
            profile_name=profile_name,
            profile=prof,
            fee_config=eff_fees,
            scoring_mode=eff_mode,
            instruments_by_code=instruments_by_code,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
            config_override=cfg_ov,
        )

    results = _run_parallel_backtests(
        _run_trial,
        [(prof, cfg_ov) for _, _, _, prof, cfg_ov in grid_specs],
        max_workers=min(len(grid_specs), os.cpu_count() or 4),
    )

    trial_runs = [
        (tid, label, params, res)
        for (tid, label, params, _, _), res in zip(grid_specs, results)
    ]
    return evaluate_cscv_pbo_from_trials(
        trial_runs,
        profile_name=profile_name,
        scoring_mode=eff_mode,
        fill_mode=fill_mode,
        n_splits=n_splits,
        max_combinations=max_combinations,
    )


# =============================================================================
# Phase 1.2: Market Impact & Capacity Ceiling Estimation
# =============================================================================


def _build_symbol_liquidity_lookup(
    bars_by_code: dict[str, pd.DataFrame],
    traded_codes: set[str],
) -> dict[str, dict[str, tuple[float, float]]]:
    """Build causal per-(code, trade_date) lookup of (adv20_rmb, daily_vol20)."""
    lookup: dict[str, dict[str, tuple[float, float]]] = {}
    for code in traded_codes:
        df = bars_by_code.get(code)
        if df is None or df.empty:
            continue
        work = df.sort_values("trade_date", kind="mergesort").drop_duplicates(
            subset=["trade_date"], keep="last"
        )
        dates = work["trade_date"].astype(str).tolist()
        if "amount" in work.columns:
            amt = pd.to_numeric(work["amount"], errors="coerce").fillna(0.0)
        else:
            amt = pd.Series(np.zeros(len(work), dtype=float))
        adv20 = amt.rolling(window=20, min_periods=1).mean().to_numpy(dtype=float)

        price_col = "adj_close" if "adj_close" in work.columns else "raw_close"
        px = pd.to_numeric(work[price_col], errors="coerce")
        vol20 = px.pct_change().rolling(window=20, min_periods=5).std().fillna(0.025).to_numpy(dtype=float)

        code_map: dict[str, tuple[float, float]] = {}
        for i, d in enumerate(dates):
            a_val = float(adv20[i]) if math.isfinite(float(adv20[i])) else 0.0
            v_val = float(vol20[i]) if math.isfinite(float(vol20[i])) else 0.025
            code_map[d] = (max(0.0, a_val), max(0.008, min(0.12, v_val)))
        lookup[code] = code_map
    return lookup


def estimate_strategy_capacity(
    result: BacktestResult,
    bars_by_code: dict[str, pd.DataFrame],
    *,
    capital_tiers: tuple[float, ...] | list[float] | None = None,
    impact_coeff: float = 0.5,
    max_adv_participation_limit: float = 0.10,
    min_sharpe_retention: float = 0.70,
) -> CapacityEstimationResult:
    """Estimate market impact drag & capital capacity ceiling using the square-root impact model.

    One-way impact rate for order notional Q on symbol with 20d ADV A and daily vol sigma:
        impact = Y * sigma * sqrt(Q / A)
    Incremental impact above `base_capital` is deducted from annualized return & excess return
    to avoid double-counting baseline slippage already baked into the backtest.
    """
    base_cap = max(1.0, float(result.initial_capital))
    coeff = max(0.0, float(impact_coeff))
    part_limit = max(0.005, min(0.50, float(max_adv_participation_limit)))
    m = result.metrics

    raw_tiers = list(capital_tiers) if capital_tiers else list(DEFAULT_CAPACITY_TIERS)
    if all(abs(c - base_cap) > 1.0 for c in raw_tiers):
        raw_tiers.append(base_cap)
    tiers_sorted = sorted({float(c) for c in raw_tiers if float(c) > 0.0})

    n_days = max(1, len(result.equity_curve))
    years = max(1.0 / 252.0, n_days / 252.0)
    ann_vol = float(m.annual_volatility) if float(m.annual_volatility) > 1e-6 else 0.15

    if not result.trades:
        tier_pts = [
            CapacityTierPoint(
                capital=cap,
                capital_wan=round(cap / 10000.0, 2),
                net_annual_return=m.annual_return,
                net_sharpe=m.sharpe_ratio,
                net_excess_return=m.excess_return,
                sharpe_retention=1.0 if m.sharpe_ratio > 0 else 0.0,
                within_safe_bounds=m.excess_return > 0,
            )
            for cap in tiers_sorted
        ]
        return CapacityEstimationResult(
            start_date=result.start_date,
            end_date=result.end_date,
            profile_name=result.profile_name,
            scoring_mode=result.scoring_mode,
            fill_mode=result.fill_mode,
            base_capital=base_cap,
            impact_coeff=coeff,
            max_adv_participation_limit=part_limit,
            base_annual_return=m.annual_return,
            base_sharpe=m.sharpe_ratio,
            base_excess_return=m.excess_return,
            base_annual_turnover=m.annual_turnover,
            trade_count=0,
            breakeven_capacity=None,
            recommended_safe_capacity=None,
            tiers=tier_pts,
            bottleneck_symbols=[],
            summary="回测区间内无成交记录，无法估算冲击成本与策略容量。",
        )

    traded_codes = {tr.code for tr in result.trades}
    liq_lookup = _build_symbol_liquidity_lookup(bars_by_code, traded_codes)

    # Extract per-trade (code, name, base_notional, adv20, daily_vol)
    trade_rows: list[tuple[str, str, float, float, float]] = []
    for tr in result.trades:
        notional = abs(float(tr.gross_amount))
        if notional <= 0.0:
            continue
        code_map = liq_lookup.get(tr.code, {})
        adv20, vol20 = code_map.get(tr.trade_date, (0.0, 0.025))
        if adv20 <= 0.0 and code_map:
            # Fallback to symbol median ADV if exact trade date missing
            adv_vals = [v[0] for v in code_map.values() if v[0] > 0.0]
            if adv_vals:
                adv20 = float(np.median(adv_vals))
        trade_rows.append((tr.code, tr.name, notional, adv20, vol20))

    if not trade_rows:
        return CapacityEstimationResult(
            start_date=result.start_date,
            end_date=result.end_date,
            profile_name=result.profile_name,
            scoring_mode=result.scoring_mode,
            fill_mode=result.fill_mode,
            base_capital=base_cap,
            impact_coeff=coeff,
            max_adv_participation_limit=part_limit,
            base_annual_return=m.annual_return,
            base_sharpe=m.sharpe_ratio,
            base_excess_return=m.excess_return,
            base_annual_turnover=m.annual_turnover,
            trade_count=0,
            summary="无有效成交金额记录，无法估算冲击成本。",
        )

    notionals = np.array([r[2] for r in trade_rows], dtype=float)
    advs = np.array([r[3] for r in trade_rows], dtype=float)
    vols = np.array([r[4] for r in trade_rows], dtype=float)
    # Conservative fallback for symbols with zero recorded ADV
    safe_advs = np.where(advs > 1.0, advs, np.maximum(notionals * 5.0, 5_000_000.0))

    def _eval_scale(capital: float) -> tuple[float, float, float, float, float]:
        scale = capital / base_cap
        q = notionals * scale
        part = q / safe_advs
        imp_rate = np.minimum(0.15, coeff * vols * np.sqrt(np.maximum(0.0, part)))
        total_imp_rmb = float(np.sum(q * imp_rate))
        ann_drag = (total_imp_rmb / capital) / years
        avg_part = float(np.mean(part))
        max_part = float(np.max(part))
        over_cap = float(np.mean(part > part_limit))
        avg_imp_bps = float(np.sum(q * imp_rate) / max(1.0, float(np.sum(q)))) * 10000.0
        return avg_part, max_part, over_cap, avg_imp_bps, ann_drag

    _, _, _, _, base_drag = _eval_scale(base_cap)

    tier_points: list[CapacityTierPoint] = []
    for cap in tiers_sorted:
        avg_part, max_part, over_cap, avg_imp_bps, ann_drag = _eval_scale(cap)
        extra_drag = max(0.0, ann_drag - base_drag)
        net_ann_ret = float(m.annual_return) - extra_drag
        net_excess = float(m.excess_return) - extra_drag
        net_sharpe = float(m.sharpe_ratio) - (extra_drag / ann_vol)
        if m.sharpe_ratio > 1e-6:
            sr_ret = max(0.0, net_sharpe / float(m.sharpe_ratio))
        else:
            sr_ret = 1.0 if net_sharpe >= float(m.sharpe_ratio) else 0.0

        within_safe = (
            (net_excess > 0.0)
            and (sr_ret >= min_sharpe_retention)
            and (over_cap <= 0.05)
            and (avg_part <= part_limit * 0.5)
        )
        tier_points.append(
            CapacityTierPoint(
                capital=round(cap, 2),
                capital_wan=round(cap / 10000.0, 2),
                avg_adv_participation=round(avg_part, 6),
                max_adv_participation=round(max_part, 6),
                pct_trades_over_cap=round(over_cap, 4),
                avg_impact_bps=round(avg_imp_bps, 2),
                annual_impact_drag=round(ann_drag, 6),
                net_annual_return=round(net_ann_ret, 6),
                net_sharpe=round(net_sharpe, 4),
                net_excess_return=round(net_excess, 6),
                sharpe_retention=round(sr_ret, 4),
                within_safe_bounds=within_safe,
            )
        )

    # Breakeven capacity (where net_excess_return crosses 0)
    breakeven_cap: float | None = None
    if m.excess_return <= 0.0:
        breakeven_cap = 0.0
    else:
        for i in range(1, len(tier_points)):
            prev_pt = tier_points[i - 1]
            curr_pt = tier_points[i]
            if prev_pt.net_excess_return > 0.0 and curr_pt.net_excess_return <= 0.0:
                denom = prev_pt.net_excess_return - curr_pt.net_excess_return
                frac = prev_pt.net_excess_return / denom if denom > 1e-12 else 0.0
                breakeven_cap = round(prev_pt.capital + frac * (curr_pt.capital - prev_pt.capital), 2)
                break
        if breakeven_cap is None and tier_points and tier_points[-1].net_excess_return > 0.0:
            breakeven_cap = tier_points[-1].capital

    safe_tiers = [pt for pt in tier_points if pt.within_safe_bounds]
    safe_cap = safe_tiers[-1].capital if safe_tiers else 0.0

    # Bottleneck symbols evaluated at reference scale (min(500万, max tier) or base_cap if larger)
    ref_cap = max(base_cap, min(5_000_000.0, tiers_sorted[-1]))
    ref_scale = ref_cap / base_cap
    sym_stats: dict[str, list[tuple[str, float, float, float]]] = {}
    for code, name, notional, adv20, vol20 in trade_rows:
        eff_adv = adv20 if adv20 > 1.0 else max(notional * 5.0, 5_000_000.0)
        sym_stats.setdefault(code, []).append((name, notional, eff_adv, vol20))

    bottlenecks: list[CapacityBottleneckSymbol] = []
    for code, rows_s in sym_stats.items():
        name = rows_s[0][0]
        n_arr = np.array([r[1] for r in rows_s], dtype=float)
        a_arr = np.array([r[2] for r in rows_s], dtype=float)
        v_arr = np.array([r[3] for r in rows_s], dtype=float)
        q_ref = n_arr * ref_scale
        part_ref = q_ref / a_arr
        imp_ref = np.minimum(0.15, coeff * v_arr * np.sqrt(np.maximum(0.0, part_ref))) * 10000.0
        bottlenecks.append(
            CapacityBottleneckSymbol(
                code=code,
                name=name,
                trade_count=len(rows_s),
                avg_adv20=round(float(np.mean(a_arr)), 2),
                avg_order_notional=round(float(np.mean(n_arr)), 2),
                max_participation_at_ref=round(float(np.max(part_ref)), 6),
                avg_impact_bps_at_ref=round(float(np.mean(imp_ref)), 2),
            )
        )
    bottlenecks.sort(key=lambda b: (-b.avg_impact_bps_at_ref, -b.max_participation_at_ref))
    bottlenecks = bottlenecks[:8]

    be_str = f"{breakeven_cap / 10000.0:,.1f} 万元" if breakeven_cap is not None else "N/A"
    safe_str = f"{safe_cap / 10000.0:,.1f} 万元" if safe_cap > 0.0 else "未达安全容量门槛（基准超额为负或冲击超限）"
    summary = (
        f"基于平方根冲击模型 (Y={coeff:.2f}, ADV参与率上限={part_limit:.0%}, {len(trade_rows)} 笔成交)："
        f"推荐安全容量 {safe_str}，超额归零盈亏平衡容量约 {be_str}。"
    )

    return CapacityEstimationResult(
        start_date=result.start_date,
        end_date=result.end_date,
        profile_name=result.profile_name,
        scoring_mode=result.scoring_mode,
        fill_mode=result.fill_mode,
        base_capital=base_cap,
        impact_coeff=coeff,
        max_adv_participation_limit=part_limit,
        base_annual_return=m.annual_return,
        base_sharpe=m.sharpe_ratio,
        base_excess_return=m.excess_return,
        base_annual_turnover=m.annual_turnover,
        trade_count=len(trade_rows),
        breakeven_capacity=breakeven_cap,
        recommended_safe_capacity=safe_cap,
        tiers=tier_points,
        bottleneck_symbols=bottlenecks,
        summary=summary,
    )


# =============================================================================
# Phase 2.1: Multi-Strategy Correlation, Tail Correlation & Marginal Alpha
# =============================================================================


def _ols_marginal_alpha(
    y: np.ndarray,
    x_others: np.ndarray,
) -> tuple[float, float, float]:
    """Regress daily return y on [1, x_others] via OLS. Returns (ann_alpha, t_stat, r2)."""
    n = len(y)
    k = x_others.shape[1] if x_others.ndim == 2 else 0
    if n <= k + 3 or k == 0:
        return 0.0, 0.0, 0.0
    design = np.column_stack([np.ones(n, dtype=float), x_others])
    try:
        beta, _, _, _ = np.linalg.lstsq(design, y, rcond=None)
    except np.linalg.LinAlgError:
        return 0.0, 0.0, 0.0
    y_hat = design @ beta
    resid = y - y_hat
    ss_res = float(np.sum(resid * resid))
    ss_tot = float(np.sum((y - float(np.mean(y))) ** 2))
    r2 = max(0.0, min(1.0, 1.0 - ss_res / ss_tot)) if ss_tot > 1e-18 else 0.0

    dof = max(1, n - design.shape[1])
    sigma2 = ss_res / float(dof)
    xtx = design.T @ design
    # Tiny ridge guard for near-collinear strategies
    xtx_reg = xtx + np.eye(design.shape[1], dtype=float) * 1e-12
    try:
        cov_beta = sigma2 * np.linalg.inv(xtx_reg)
        se_alpha = math.sqrt(max(0.0, float(cov_beta[0, 0])))
    except np.linalg.LinAlgError:
        se_alpha = 0.0

    alpha_daily = float(beta[0])
    t_stat = (alpha_daily / se_alpha) if se_alpha > 1e-12 else 0.0
    return round(alpha_daily * 252.0, 6), round(t_stat, 4), round(r2, 4)


def _optimize_max_sharpe_weights(
    ret_matrix: np.ndarray,
    *,
    risk_free_annual: float = 0.02,
) -> np.ndarray:
    """Deterministic long-only max-Sharpe simplex search (works cleanly for 2..12 strategies)."""
    n_strat = ret_matrix.shape[1]
    if n_strat == 1:
        return np.array([1.0], dtype=float)

    rf_daily = float(risk_free_annual) / 252.0
    mu = np.mean(ret_matrix - rf_daily, axis=0)
    cov = np.cov(ret_matrix, rowvar=False, ddof=1)
    if cov.ndim == 0:
        cov = np.array([[float(cov)]], dtype=float)

    def _sr(w: np.ndarray) -> float:
        port_var = float(w @ cov @ w)
        if port_var <= 1e-16:
            return -1e9
        return float((w @ mu) / math.sqrt(port_var))

    candidates: list[np.ndarray] = [np.full(n_strat, 1.0 / n_strat, dtype=float)]
    # Add corners & inverse-vol
    stds = np.sqrt(np.maximum(np.diag(cov), 1e-12))
    inv_vol = (1.0 / stds) / np.sum(1.0 / stds)
    candidates.append(inv_vol)
    for i in range(n_strat):
        e = np.zeros(n_strat, dtype=float)
        e[i] = 1.0
        candidates.append(e)

    if n_strat == 2:
        for w0 in np.linspace(0.0, 1.0, 101):
            candidates.append(np.array([w0, 1.0 - w0], dtype=float))
    else:
        rng = np.random.default_rng(42)
        draws = rng.dirichlet(np.ones(n_strat, dtype=float), size=2000)
        candidates.extend(draws)

    best_w = candidates[0]
    best_sr = _sr(best_w)
    for w in candidates[1:]:
        val = _sr(w)
        if val > best_sr:
            best_sr = val
            best_w = w
    return best_w / float(np.sum(best_w))


def evaluate_multi_strategy_portfolio(
    strategy_results: dict[str, BacktestResult],
    *,
    labels: dict[str, str] | None = None,
    risk_free_annual: float = 0.02,
) -> MultiStrategyEvaluationResult:
    """Evaluate pairwise correlation, stress correlation, marginal alpha & portfolio allocations."""
    keys = list(strategy_results.keys())
    if len(keys) < 2:
        return MultiStrategyEvaluationResult(
            strategy_keys=keys,
            summary="至少需要 2 个策略的回测结果才能执行多策略相关性与边际 Alpha 评估。",
        )

    first_res = strategy_results[keys[0]]
    series_map = {k: _equity_curve_to_return_series(strategy_results[k].equity_curve) for k in keys}
    valid_keys = [k for k in keys if not series_map[k].empty]
    if len(valid_keys) < 2:
        return MultiStrategyEvaluationResult(
            fill_mode=first_res.fill_mode,
            profile_name=first_res.profile_name,
            strategy_keys=valid_keys,
            summary="有效收益曲线不足 2 个策略，无法完成多策略协同分析。",
        )

    ret_df = pd.DataFrame({k: series_map[k] for k in valid_keys}).dropna(how="any").sort_index()
    n_days = len(ret_df)
    if n_days < 15:
        return MultiStrategyEvaluationResult(
            start_date=str(ret_df.index[0]) if n_days > 0 else "",
            end_date=str(ret_df.index[-1]) if n_days > 0 else "",
            fill_mode=first_res.fill_mode,
            profile_name=first_res.profile_name,
            aligned_days=n_days,
            strategy_keys=valid_keys,
            summary=f"多策略对齐交易日不足（当前 {n_days} 天，至少需要 15 天）。",
        )

    start_date = str(ret_df.index[0])
    end_date = str(ret_df.index[-1])
    mat = ret_df.to_numpy(dtype=float)
    n_strat = len(valid_keys)

    # Full-sample correlation matrix
    corr_df = ret_df.corr().fillna(0.0)
    corr_dict: dict[str, dict[str, float]] = {
        r: {c: round(float(corr_df.loc[r, c]), 4) for c in valid_keys}
        for r in valid_keys
    }

    # Stress/tail correlation: bottom 25% of equal-weight daily returns (at least 10 days)
    ew_rets = np.mean(mat, axis=1)
    q25 = float(np.percentile(ew_rets, 25))
    stress_mask = ew_rets <= q25
    if int(np.sum(stress_mask)) < 10:
        worst_idx = np.argsort(ew_rets)[: min(10, n_days)]
        stress_mask = np.zeros(n_days, dtype=bool)
        stress_mask[worst_idx] = True
    stress_df = ret_df.iloc[np.flatnonzero(stress_mask)].corr().fillna(0.0)
    stress_corr_dict: dict[str, dict[str, float]] = {
        r: {c: round(float(stress_df.loc[r, c]), 4) for c in valid_keys}
        for r in valid_keys
    }

    _, _, ew_all_sharpe, _ = _compute_series_perf(ew_rets, risk_free_annual=risk_free_annual)

    strat_rows: list[StrategyMarginalAlphaRow] = []
    indiv_vols: dict[str, float] = {}
    for idx, k in enumerate(valid_keys):
        y = mat[:, idx]
        others_idx = [j for j in range(n_strat) if j != idx]
        x_others = mat[:, others_idx]
        ann_ret, ann_vol, sr, mdd = _compute_series_perf(y, risk_free_annual=risk_free_annual)
        indiv_vols[k] = ann_vol

        other_corrs = [corr_dict[k][valid_keys[j]] for j in others_idx]
        other_stress_corrs = [stress_corr_dict[k][valid_keys[j]] for j in others_idx]
        avg_corr = float(np.mean(other_corrs)) if other_corrs else 0.0
        avg_stress_corr = float(np.mean(other_stress_corrs)) if other_stress_corrs else 0.0

        m_alpha, m_t, m_r2 = _ols_marginal_alpha(y, x_others)
        ew_without = np.mean(x_others, axis=1)
        _, _, sr_without, _ = _compute_series_perf(ew_without, risk_free_annual=risk_free_annual)
        delta_sr = round(ew_all_sharpe - sr_without, 4)

        if delta_sr > 0.02 or (m_alpha > 0.01 and m_t >= 1.5):
            verdict = "ADDITIVE"
        elif avg_corr >= 0.85 and delta_sr <= 0.0:
            verdict = "REDUNDANT"
        else:
            verdict = "NEUTRAL"

        strat_rows.append(
            StrategyMarginalAlphaRow(
                strategy_key=k,
                label=(labels or {}).get(k, k),
                annual_return=ann_ret,
                annual_volatility=ann_vol,
                sharpe_ratio=sr,
                max_drawdown=mdd,
                excess_return=strategy_results[k].metrics.excess_return,
                avg_pairwise_corr=round(avg_corr, 4),
                avg_stress_corr=round(avg_stress_corr, 4),
                marginal_alpha_annual=m_alpha,
                marginal_alpha_t_stat=m_t,
                marginal_r2=m_r2,
                marginal_sharpe_delta=delta_sr,
                synergy_verdict=verdict,
            )
        )

    # Portfolio allocation suggestions
    w_eq = np.full(n_strat, 1.0 / n_strat, dtype=float)
    vols_arr = np.array([max(1e-6, indiv_vols[k]) for k in valid_keys], dtype=float)
    w_iv = (1.0 / vols_arr) / float(np.sum(1.0 / vols_arr))
    w_ms = _optimize_max_sharpe_weights(mat, risk_free_annual=risk_free_annual)

    allocations: list[PortfolioAllocationSuggestion] = []
    for scheme, label, w in (
        ("equal_weight", "等权配置 (Equal Weight)", w_eq),
        ("inverse_volatility", "逆波动率配置 (Inverse Volatility)", w_iv),
        ("max_sharpe", "最大夏普配置 (Max Sharpe Long-Only)", w_ms),
    ):
        p_rets = mat @ w
        p_ret, p_vol, p_sr, p_mdd = _compute_series_perf(p_rets, risk_free_annual=risk_free_annual)
        weighted_vol = float(np.sum(w * vols_arr))
        div_ratio = round(weighted_vol / p_vol, 4) if p_vol > 1e-6 else 1.0
        allocations.append(
            PortfolioAllocationSuggestion(
                scheme=scheme,
                label=label,
                weights={k: round(float(w[i]), 4) for i, k in enumerate(valid_keys)},
                annual_return=p_ret,
                annual_volatility=p_vol,
                sharpe_ratio=p_sr,
                max_drawdown=p_mdd,
                diversification_ratio=div_ratio,
            )
        )

    additive_keys = [r.strategy_key for r in strat_rows if r.synergy_verdict == "ADDITIVE"]
    redundant_keys = [r.strategy_key for r in strat_rows if r.synergy_verdict == "REDUNDANT"]
    best_alloc = max(allocations, key=lambda a: a.sharpe_ratio)
    summary = (
        f"多策略协同分析（{n_strat} 个策略，对齐 {n_days} 交易日）："
        f"增量贡献策略 {additive_keys or ['无']}，冗余预警 {redundant_keys or ['无']}；"
        f"最优建议方案为 {best_alloc.label}（组合夏普 {best_alloc.sharpe_ratio:.2f}，分散化比率 {best_alloc.diversification_ratio:.2f}x）。"
    )

    return MultiStrategyEvaluationResult(
        start_date=start_date,
        end_date=end_date,
        fill_mode=first_res.fill_mode,
        profile_name=first_res.profile_name,
        aligned_days=n_days,
        strategy_keys=valid_keys,
        correlation_matrix=corr_dict,
        stress_correlation_matrix=stress_corr_dict,
        strategies=strat_rows,
        allocations=allocations,
        summary=summary,
    )


# =============================================================================
# Phase 2.2: Paper-vs-Backtest Drift & Alpha Decay Monitor
# =============================================================================


def evaluate_paper_drift_and_decay(
    *,
    account: str,
    strategy_key: str,
    profile_name: str,
    fill_mode: str,
    paper_nav_df: pd.DataFrame,
    shadow_backtest: BacktestResult,
    shortfall_report: ExecutionShortfallReport | None = None,
    assumed_slippage_bps: float = 10.0,
    risk_free_annual: float = 0.02,
) -> PaperDriftMonitorResult:
    """Compare paper account realized NAV against shadow next_open backtest over aligned dates."""
    if paper_nav_df is None or paper_nav_df.empty or not shadow_backtest.equity_curve:
        return PaperDriftMonitorResult(
            account=account,
            strategy_key=strategy_key,
            profile_name=profile_name,
            fill_mode=fill_mode,
            assumed_slippage_bps=round(float(assumed_slippage_bps), 2),
            status="INSUFFICIENT_DATA",
            summary=f"模拟盘账户 {account} 缺少净值记录或影子回测曲线为空，无法评估实盘漂移与衰减。",
        )

    p_work = paper_nav_df.copy()
    p_work["trade_date"] = p_work["trade_date"].astype(str)
    p_work = p_work.sort_values("trade_date").drop_duplicates(subset=["trade_date"], keep="last")
    nav_col = "unit_nav" if "unit_nav" in p_work.columns else "total_equity"
    p_series = pd.Series(
        pd.to_numeric(p_work[nav_col], errors="coerce").to_numpy(dtype=float),
        index=p_work["trade_date"].tolist(),
    ).dropna()
    p_series = p_series[p_series > 0.0]

    bt_dates = [str(pt.get("trade_date", "")) for pt in shadow_backtest.equity_curve]
    bt_vals = [float(pt.get("nav", pt.get("equity", 0.0)) or 0.0) for pt in shadow_backtest.equity_curve]
    bt_series = pd.Series(bt_vals, index=bt_dates, dtype=float)
    bt_series = bt_series[~bt_series.index.duplicated(keep="last")].sort_index()
    bt_series = bt_series[bt_series > 0.0]

    aligned = pd.DataFrame({"paper": p_series, "backtest": bt_series}).dropna(how="any").sort_index()
    n_days = len(aligned)
    if n_days < 2:
        return PaperDriftMonitorResult(
            account=account,
            strategy_key=strategy_key,
            profile_name=profile_name,
            fill_mode=fill_mode,
            aligned_days=n_days,
            assumed_slippage_bps=round(float(assumed_slippage_bps), 2),
            status="INSUFFICIENT_DATA",
            summary=f"模拟盘账户 {account} 与影子回测对齐交易日不足（仅 {n_days} 天）。",
        )

    start_date = str(aligned.index[0])
    end_date = str(aligned.index[-1])
    p_norm = aligned["paper"] / float(aligned["paper"].iloc[0])
    bt_norm = aligned["backtest"] / float(aligned["backtest"].iloc[0])

    paper_total_ret = float(p_norm.iloc[-1] - 1.0)
    bt_total_ret = float(bt_norm.iloc[-1] - 1.0)
    cum_drift = paper_total_ret - bt_total_ret

    p_rets = p_norm.pct_change().dropna().to_numpy(dtype=float)
    bt_rets = bt_norm.pct_change().dropna().to_numpy(dtype=float)
    drift_rets = p_rets - bt_rets

    ann_drift = float(np.mean(drift_rets)) * 252.0 if len(drift_rets) > 0 else 0.0
    te_ann = float(np.std(drift_rets, ddof=1)) * math.sqrt(252.0) if len(drift_rets) >= 2 else 0.0
    drift_ir = (ann_drift / te_ann) if te_ann > 1e-12 else 0.0

    _, _, paper_sr, paper_mdd = _compute_series_perf(p_rets, risk_free_annual=risk_free_annual)
    _, _, bt_sr, bt_mdd = _compute_series_perf(bt_rets, risk_free_annual=risk_free_annual)
    sharpe_gap = paper_sr - bt_sr

    w_slip = float(shortfall_report.weighted_slippage_bps) if shortfall_report is not None else 0.0
    fill_rate = float(shortfall_report.fill_rate) if shortfall_report is not None else 0.0
    slip_dev = w_slip - float(assumed_slippage_bps)

    # Rolling 20d / 60d paper Sharpe & drift series
    rf_daily = float(risk_free_annual) / 252.0
    rolling_pts: list[RollingDecayPoint] = []
    r20_vals: list[float] = []
    ret_dates = list(aligned.index[1:])
    cum_p_curve = p_norm.to_numpy(dtype=float)[1:] - 1.0
    cum_bt_curve = bt_norm.to_numpy(dtype=float)[1:] - 1.0

    for i, dt in enumerate(ret_dates):
        r20_sr: float | None = None
        r60_sr: float | None = None
        r20_drift: float | None = None
        if i + 1 >= 20:
            win20 = p_rets[i - 19 : i + 1]
            sd20 = float(np.std(win20, ddof=1))
            r20_sr = round(((float(np.mean(win20)) - rf_daily) / sd20) * math.sqrt(252.0), 4) if sd20 > 1e-12 else 0.0
            r20_vals.append(r20_sr)
            r20_drift = round(float(np.sum(drift_rets[i - 19 : i + 1])), 6)
        if i + 1 >= 60:
            win60 = p_rets[i - 59 : i + 1]
            sd60 = float(np.std(win60, ddof=1))
            r60_sr = round(((float(np.mean(win60)) - rf_daily) / sd60) * math.sqrt(252.0), 4) if sd60 > 1e-12 else 0.0
        rolling_pts.append(
            RollingDecayPoint(
                trade_date=str(dt),
                rolling_20d_sharpe=r20_sr,
                rolling_60d_sharpe=r60_sr,
                rolling_20d_drift=r20_drift,
                cumulative_drift=round(float(cum_p_curve[i] - cum_bt_curve[i]), 6),
            )
        )

    latest_r20 = rolling_pts[-1].rolling_20d_sharpe if rolling_pts else None
    latest_r60 = rolling_pts[-1].rolling_60d_sharpe if rolling_pts else None

    decay_slope = 0.0
    if len(r20_vals) >= 10:
        x_idx = np.arange(len(r20_vals), dtype=float)
        slope_per_day = float(np.polyfit(x_idx, np.array(r20_vals, dtype=float), 1)[0])
        if math.isfinite(slope_per_day):
            decay_slope = round(slope_per_day * 21.0, 4)

    checks = [
        EvaluationGateCheck(
            name="对齐交易日样本量",
            passed=n_days >= 10,
            actual=f"{n_days} 天",
            threshold="≥ 10 天",
            detail="模拟盘净值与影子回测的重合交易日数",
        ),
        EvaluationGateCheck(
            name="累计收益漂移 (Paper - Backtest)",
            passed=cum_drift >= -0.05,
            actual=f"{cum_drift:+.2%}",
            threshold="≥ -5.0%（预警 < -10.0%）",
            detail="实盘/模拟盘相对同期因果回测的累计收益偏离",
        ),
        EvaluationGateCheck(
            name="年化跟踪误差",
            passed=te_ann <= 0.15,
            actual=f"{te_ann:.2%}",
            threshold="≤ 15.0%",
            detail="模拟盘与影子回测日收益差的年化波动率",
        ),
        EvaluationGateCheck(
            name="滑点偏差",
            passed=(shortfall_report is None or shortfall_report.signal_order_count == 0 or abs(slip_dev) <= 10.0),
            actual=f"{slip_dev:+.2f} bps" if (shortfall_report and shortfall_report.signal_order_count > 0) else "无信号成交对比",
            threshold="|偏差| ≤ 10.0 bps",
            detail=f"实际加权滑点 {w_slip:+.2f} bps vs 回测假设 {assumed_slippage_bps:.1f} bps",
        ),
    ]

    if n_days < 10:
        status = "INSUFFICIENT_DATA"
    elif (
        cum_drift < -0.10
        or (shortfall_report is not None and shortfall_report.signal_order_count > 0 and abs(slip_dev) > 20.0)
        or (latest_r20 is not None and latest_r20 < -1.5 and cum_drift < -0.05)
    ):
        status = "DECAY_ALERT"
    elif not all(c.passed for c in checks):
        status = "WATCH"
    else:
        status = "HEALTHY"

    summary = (
        f"账户 {account} ({strategy_key} | {start_date}~{end_date}, {n_days} 天)："
        f"模拟盘收益 {paper_total_ret:+.2%} vs 影子回测 {bt_total_ret:+.2%}（漂移 {cum_drift:+.2%}，年化TE {te_ann:.2%}）；"
        f"夏普 {paper_sr:.2f} vs {bt_sr:.2f}；监控状态：{status}。"
    )

    return PaperDriftMonitorResult(
        account=account,
        strategy_key=strategy_key,
        profile_name=profile_name,
        fill_mode=fill_mode,
        start_date=start_date,
        end_date=end_date,
        aligned_days=n_days,
        paper_total_return=round(paper_total_ret, 6),
        backtest_total_return=round(bt_total_ret, 6),
        cumulative_return_drift=round(cum_drift, 6),
        annualized_drift=round(ann_drift, 6),
        tracking_error_annual=round(te_ann, 6),
        drift_information_ratio=round(drift_ir, 4),
        paper_sharpe=paper_sr,
        backtest_sharpe=bt_sr,
        sharpe_gap=round(sharpe_gap, 4),
        paper_max_drawdown=paper_mdd,
        backtest_max_drawdown=bt_mdd,
        weighted_slippage_bps=round(w_slip, 2),
        assumed_slippage_bps=round(float(assumed_slippage_bps), 2),
        slippage_deviation_bps=round(slip_dev, 2),
        fill_rate=round(fill_rate, 4),
        rolling_20d_sharpe_latest=latest_r20,
        rolling_60d_sharpe_latest=latest_r60,
        decay_slope_per_month=decay_slope,
        status=status,
        checks=checks,
        rolling_series=rolling_pts,
        summary=summary,
    )
