from __future__ import annotations

import statistics
from dataclasses import replace
from typing import Any

import pandas as pd

from astock_quant.backtest.engine import BacktestEngine
from astock_quant.backtest.metrics import (
    compute_backtest_metrics,
    compute_regime_breakdown,
    compute_stress_scenarios,
)
from astock_quant.config import AppConfig, FeeConfig
from astock_quant.core.stats import (
    compute_deflated_sharpe_ratio,
    compute_moving_block_bootstrap_sharpe,
    compute_return_moments,
)
from astock_quant.data.symbol import normalize_code
from astock_quant.models import (
    BootstrapSharpeStats,
    CorporateAction,
    InstrumentMeta,
    L4GateCheck,
    L4GateResult,
    TradeRecord,
    UniverseSnapshotRow,
    WalkForwardResult,
    WalkForwardWindowResult,
    WatchlistItem,
    YearlyPerformance,
)


def run_walk_forward_validation(
    items: list[WatchlistItem],
    bars_by_code: dict[str, pd.DataFrame],
    benchmark_df: pd.DataFrame,
    config: AppConfig,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    train_days: int = 252,
    test_days: int = 126,
    step_days: int = 126,
    window_mode: str = "expanding",
    initial_capital: float = 100000.0,
    fill_mode: str = "next_open",
    profile_name: str | None = None,
    fee_config: FeeConfig | None = None,
    style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
    corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
    scoring_mode: str | None = None,
    instruments_by_code: dict[str, InstrumentMeta] | None = None,
    enable_intraday_stop: bool | None = None,
    pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
    pit_financials: list[dict[str, object]] | None = None,
    earnings_forecasts: list[Any] | None = None,
    trial_count: int = 1,
) -> WalkForwardResult:
    """Run rolling or expanding Walk-Forward OOS backtests and stitch curves & yearly stats."""
    if window_mode not in ("expanding", "rolling"):
        raise ValueError(f"Unsupported window_mode: {window_mode!r}; expected 'expanding' or 'rolling'")
    if train_days < 20 or test_days < 5 or step_days < 5:
        raise ValueError("train_days >= 20, test_days >= 5, and step_days >= 5 are required")

    eff_start = start_date or config.backtest.default_start_date
    eff_profile = profile_name or config.strategy.active_profile
    eff_scoring = scoring_mode or config.strategy.scoring_mode
    eff_fees = fee_config or config.get_account_config("paper").fees

    engine = BacktestEngine(config)
    profile_obj = engine._resolve_profile(eff_profile, None)
    prepared = engine._prepare_data(
        items=items,
        bars_by_code=bars_by_code,
        benchmark_df=benchmark_df,
        start_date=eff_start,
        end_date=end_date,
        style_benchmark_dfs=style_benchmark_dfs,
        corporate_actions_by_code=corporate_actions_by_code,
    )

    calendar = prepared.calendar
    total_days = len(calendar)
    if total_days < train_days + 5:
        raise ValueError(
            f"有效交易日仅 {total_days} 天，不足以切分训练窗口({train_days}天)与样本外测试窗口"
        )

    eff_intra_stop = (
        bool(getattr(config.backtest, "enable_intraday_stop_sim", False))
        if enable_intraday_stop is None
        else bool(enable_intraday_stop)
    )

    # Pre-extract benchmark full-span adj_close for exact cross-window yearly/overall benchmark return
    bench_series: dict[str, float] = {}
    if not prepared.bench_df.empty:
        bdf = prepared.bench_df
        td_col = bdf["trade_date"].astype(str).tolist()
        adj_col = bdf["adj_close"].tolist() if "adj_close" in bdf.columns else [None] * len(td_col)
        raw_col = bdf["raw_close"].tolist() if "raw_close" in bdf.columns else [None] * len(td_col)
        for td, ac, rc in zip(td_col, adj_col, raw_col):
            px = float(ac or rc or 0.0)
            if px > 0.0:
                bench_series[td] = px

    # Compute initial in-sample reference Sharpe on calendar[:train_days] for OOS/IS decay guard
    is_sharpe_ratio: float | None = None
    windows: list[WalkForwardWindowResult] = []
    stitched_curve: list[dict[str, Any]] = []
    stitched_trades: list[TradeRecord] = []

    if step_days == test_days:
        # Non-overlapping sequential OOS folds: run a single strictly causal continuous
        # backtest over the full calendar so portfolio state (positions, rank hysteresis,
        # alpha EMA, vol-targeting, drawdown guard) carries over seamlessly across fold
        # boundaries without artificial 100%-cash liquidation every `test_days`.
        full_res = engine._run_prepared(
            items=items,
            prepared=prepared,
            start_date=calendar[0],
            end_date=calendar[-1],
            initial_capital=initial_capital,
            fill_mode=fill_mode,
            profile_name=eff_profile,
            profile=profile_obj,
            fee_config=eff_fees,
            scoring_mode=eff_scoring,
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=eff_intra_stop,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
        )
        pt_by_date: dict[str, dict[str, Any]] = {
            str(pt["trade_date"]): pt for pt in full_res.equity_curve
        }
        is_cal = calendar[:train_days]
        if len(is_cal) >= 20:
            is_pts = [pt_by_date[d] for d in is_cal if d in pt_by_date]
            is_date_set = set(is_cal)
            is_trades = [t for t in full_res.trades if str(t.trade_date) in is_date_set]
            if len(is_pts) >= 20 and is_trades:
                is_bench = (
                    (float(is_pts[-1]["benchmark_nav"]) / float(is_pts[0]["benchmark_nav"])) - 1.0
                    if float(is_pts[0]["benchmark_nav"]) > 0.0
                    else 0.0
                )
                is_m = compute_backtest_metrics(
                    equity_curve=is_pts,
                    trades=is_trades,
                    initial_capital=initial_capital,
                    benchmark_return=is_bench,
                    corporate_actions_by_code=prepared.corporate_actions,
                )
                if is_m.trade_count > 0:
                    is_sharpe_ratio = float(is_m.sharpe_ratio)

        # Anchor OOS curve re-basing on the last IS bar (calendar[train_days - 1])
        anchor_pt = pt_by_date.get(calendar[train_days - 1])
        if anchor_pt is None and train_days < total_days:
            anchor_pt = pt_by_date.get(calendar[train_days])
        base_eq = float(anchor_pt["equity"]) if anchor_pt and float(anchor_pt["equity"]) > 0 else float(initial_capital)
        base_bench = float(anchor_pt["benchmark_nav"]) if anchor_pt and float(anchor_pt["benchmark_nav"]) > 0 else 1.0
        base_bh = float(anchor_pt["buy_hold_nav"]) if anchor_pt and float(anchor_pt["buy_hold_nav"]) > 0 else 1.0
        base_ma20 = float(anchor_pt["ma20_nav"]) if anchor_pt and float(anchor_pt["ma20_nav"]) > 0 else 1.0
        oos_scale = float(initial_capital) / base_eq
        stitched_peak = float(initial_capital)

        idx = train_days
        win_no = 1
        while idx < total_days:
            test_end_idx = min(total_days, idx + test_days)
            train_start_idx = 0 if window_mode == "expanding" else max(0, idx - train_days)
            train_start_dt = calendar[train_start_idx]
            train_end_dt = calendar[idx - 1]
            fold_cal = calendar[idx:test_end_idx]
            if len(fold_cal) < 2:
                break

            fold_date_set = set(fold_cal)
            prev_pt = pt_by_date.get(calendar[idx - 1]) if idx > 0 else None
            fold_init_eq = (
                round(float(prev_pt["equity"]) * oos_scale, 2)
                if prev_pt is not None and float(prev_pt["equity"]) > 0
                else float(initial_capital)
            )
            fold_base_bench = (
                float(prev_pt["benchmark_nav"]) / base_bench
                if prev_pt is not None and float(prev_pt["benchmark_nav"]) > 0
                else 1.0
            )
            fold_base_bh = (
                float(prev_pt["buy_hold_nav"]) / base_bh
                if prev_pt is not None and float(prev_pt["buy_hold_nav"]) > 0
                else 1.0
            )
            fold_base_ma20 = (
                float(prev_pt["ma20_nav"]) / base_ma20
                if prev_pt is not None and float(prev_pt["ma20_nav"]) > 0
                else 1.0
            )

            fold_pts: list[dict[str, Any]] = []
            regime_counts: dict[str, int] = {}
            for d in fold_cal:
                pt = pt_by_date.get(d)
                if pt is None:
                    continue
                cur_eq = round(float(pt["equity"]) * oos_scale, 2)
                cur_nav = cur_eq / float(initial_capital)
                cur_bench = float(pt["benchmark_nav"]) / base_bench
                cur_bh = float(pt["buy_hold_nav"]) / base_bh
                cur_ma20 = float(pt["ma20_nav"]) / base_ma20

                if cur_eq > stitched_peak:
                    stitched_peak = cur_eq
                dd = min(1.0, max(0.0, (stitched_peak - cur_eq) / stitched_peak)) if stitched_peak > 0 else 0.0

                reg = str(pt.get("regime", "NEUTRAL"))
                regime_counts[reg] = regime_counts.get(reg, 0) + 1

                entry = {
                    "trade_date": str(pt["trade_date"]),
                    "equity": cur_eq,
                    "nav": round(cur_nav, 6),
                    "cash": round(float(pt["cash"]) * oos_scale, 2),
                    "position_ratio": float(pt["position_ratio"]),
                    "benchmark_nav": round(cur_bench, 6),
                    "buy_hold_nav": round(cur_bh, 6),
                    "ma20_nav": round(cur_ma20, 6),
                    "drawdown": round(dd, 6),
                    "regime": reg,
                    "effective_profile": pt.get("effective_profile", eff_profile),
                    "window_index": win_no,
                }
                stitched_curve.append(entry)
                fold_pts.append(entry)

            fold_trades: list[TradeRecord] = []
            for tr in full_res.trades:
                if str(tr.trade_date) not in fold_date_set:
                    continue
                if abs(oos_scale - 1.0) > 1e-9:
                    scaled_tr = tr.model_copy(
                        update={
                            "gross_amount": round(tr.gross_amount * oos_scale, 2),
                            "commission": round(tr.commission * oos_scale, 2),
                            "stamp_duty": round(tr.stamp_duty * oos_scale, 2),
                            "transfer_fee": round(tr.transfer_fee * oos_scale, 2),
                            "total_fee": round(tr.total_fee * oos_scale, 2),
                            "net_cash_flow": round(tr.net_cash_flow * oos_scale, 2),
                        }
                    )
                else:
                    scaled_tr = tr
                fold_trades.append(scaled_tr)
                stitched_trades.append(scaled_tr)

            if fold_pts:
                fold_bench = (
                    (float(fold_pts[-1]["benchmark_nav"]) / fold_base_bench) - 1.0
                    if fold_base_bench > 0
                    else 0.0
                )
                fold_bh = (
                    (float(fold_pts[-1]["buy_hold_nav"]) / fold_base_bh) - 1.0
                    if fold_base_bh > 0
                    else 0.0
                )
                fold_ma20 = (
                    (float(fold_pts[-1]["ma20_nav"]) / fold_base_ma20) - 1.0
                    if fold_base_ma20 > 0
                    else 0.0
                )
                fm = compute_backtest_metrics(
                    equity_curve=fold_pts,
                    trades=fold_trades,
                    initial_capital=fold_init_eq,
                    benchmark_return=fold_bench,
                    buy_and_hold_return=fold_bh,
                    ma20_baseline_return=fold_ma20,
                    corporate_actions_by_code=prepared.corporate_actions,
                )
            else:
                fm = compute_backtest_metrics([], [], initial_capital=fold_init_eq)

            dom_regime = max(regime_counts.items(), key=lambda kv: kv[1])[0] if regime_counts else ""
            windows.append(
                WalkForwardWindowResult(
                    window_index=win_no,
                    train_start=train_start_dt,
                    train_end=train_end_dt,
                    test_start=fold_cal[0],
                    test_end=fold_cal[-1],
                    trading_days=len(fold_cal),
                    total_return=fm.total_return,
                    annual_return=fm.annual_return,
                    sharpe_ratio=fm.sharpe_ratio,
                    calmar_ratio=fm.calmar_ratio,
                    max_drawdown=fm.max_drawdown,
                    win_rate=fm.win_rate,
                    benchmark_return=fm.benchmark_return,
                    excess_return=fm.excess_return,
                    trade_count=fm.trade_count,
                    dominant_regime=dom_regime,
                )
            )

            win_no += 1
            idx += step_days
    else:
        is_cal = calendar[:train_days]
        if len(is_cal) >= 20:
            is_prepared = replace(prepared, calendar=is_cal)
            is_res = engine._run_prepared(
                items=items,
                prepared=is_prepared,
                start_date=is_cal[0],
                end_date=is_cal[-1],
                initial_capital=initial_capital,
                fill_mode=fill_mode,
                profile_name=eff_profile,
                profile=profile_obj,
                fee_config=eff_fees,
                scoring_mode=eff_scoring,
                instruments_by_code=instruments_by_code,
                enable_intraday_stop=eff_intra_stop,
                pit_snapshots=pit_snapshots,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
            )
            if is_res.metrics.trade_count > 0:
                is_sharpe_ratio = float(is_res.metrics.sharpe_ratio)

        running_equity = float(initial_capital)
        running_bench = 1.0
        running_bh = 1.0
        running_ma20 = 1.0
        stitched_peak = float(initial_capital)

        idx = train_days
        win_no = 1
        while idx < total_days:
            test_end_idx = min(total_days, idx + test_days)
            train_start_idx = 0 if window_mode == "expanding" else max(0, idx - train_days)
            train_start_dt = calendar[train_start_idx]
            train_end_dt = calendar[idx - 1]
            fold_cal = calendar[idx:test_end_idx]
            if len(fold_cal) < 2:
                break

            fold_prepared = replace(prepared, calendar=fold_cal)
            fold_res = engine._run_prepared(
                items=items,
                prepared=fold_prepared,
                start_date=fold_cal[0],
                end_date=fold_cal[-1],
                initial_capital=initial_capital,
                fill_mode=fill_mode,
                profile_name=eff_profile,
                profile=profile_obj,
                fee_config=eff_fees,
                scoring_mode=eff_scoring,
                instruments_by_code=instruments_by_code,
                enable_intraday_stop=eff_intra_stop,
                pit_snapshots=pit_snapshots,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
            )

            # Stitch equity & benchmark curves multiplicatively across OOS folds
            scale_eq = running_equity / float(initial_capital)
            regime_counts: dict[str, int] = {}
            last_pt_eq = running_equity
            last_pt_bench = running_bench
            last_pt_bh = running_bh
            last_pt_ma20 = running_ma20

            for pt in fold_res.equity_curve:
                cur_eq = round(float(pt["equity"]) * scale_eq, 2)
                cur_nav = cur_eq / float(initial_capital)
                cur_bench = float(pt["benchmark_nav"]) * running_bench
                cur_bh = float(pt["buy_hold_nav"]) * running_bh
                cur_ma20 = float(pt["ma20_nav"]) * running_ma20

                if cur_eq > stitched_peak:
                    stitched_peak = cur_eq
                dd = min(1.0, max(0.0, (stitched_peak - cur_eq) / stitched_peak)) if stitched_peak > 0 else 0.0

                reg = str(pt.get("regime", "NEUTRAL"))
                regime_counts[reg] = regime_counts.get(reg, 0) + 1

                stitched_curve.append(
                    {
                        "trade_date": str(pt["trade_date"]),
                        "equity": cur_eq,
                        "nav": round(cur_nav, 6),
                        "cash": round(float(pt["cash"]) * scale_eq, 2),
                        "position_ratio": float(pt["position_ratio"]),
                        "benchmark_nav": round(cur_bench, 6),
                        "buy_hold_nav": round(cur_bh, 6),
                        "ma20_nav": round(cur_ma20, 6),
                        "drawdown": round(dd, 6),
                        "regime": reg,
                        "effective_profile": pt.get("effective_profile", eff_profile),
                        "window_index": win_no,
                    }
                )
                last_pt_eq = cur_eq
                last_pt_bench = cur_bench
                last_pt_bh = cur_bh
                last_pt_ma20 = cur_ma20

            running_equity = last_pt_eq
            running_bench = last_pt_bench
            running_bh = last_pt_bh
            running_ma20 = last_pt_ma20

            # Scale trade sizes/cashflows proportionally for stitched trade log metrics compatibility
            if abs(scale_eq - 1.0) > 1e-9:
                for tr in fold_res.trades:
                    stitched_trades.append(
                        tr.model_copy(
                            update={
                                "gross_amount": round(tr.gross_amount * scale_eq, 2),
                                "commission": round(tr.commission * scale_eq, 2),
                                "stamp_duty": round(tr.stamp_duty * scale_eq, 2),
                                "transfer_fee": round(tr.transfer_fee * scale_eq, 2),
                                "total_fee": round(tr.total_fee * scale_eq, 2),
                                "net_cash_flow": round(tr.net_cash_flow * scale_eq, 2),
                            }
                        )
                    )
            else:
                stitched_trades.extend(fold_res.trades)

            dom_regime = max(regime_counts.items(), key=lambda kv: kv[1])[0] if regime_counts else ""
            windows.append(
                WalkForwardWindowResult(
                    window_index=win_no,
                    train_start=train_start_dt,
                    train_end=train_end_dt,
                    test_start=fold_cal[0],
                    test_end=fold_cal[-1],
                    trading_days=len(fold_cal),
                    total_return=fold_res.metrics.total_return,
                    annual_return=fold_res.metrics.annual_return,
                    sharpe_ratio=fold_res.metrics.sharpe_ratio,
                    calmar_ratio=fold_res.metrics.calmar_ratio,
                    max_drawdown=fold_res.metrics.max_drawdown,
                    win_rate=fold_res.metrics.win_rate,
                    benchmark_return=fold_res.metrics.benchmark_return,
                    excess_return=fold_res.metrics.excess_return,
                    trade_count=fold_res.metrics.trade_count,
                    dominant_regime=dom_regime,
                )
            )

            win_no += 1
            idx += step_days

    if not stitched_curve:
        empty_m = compute_backtest_metrics([], [], initial_capital=initial_capital)
        return WalkForwardResult(
            start_date=eff_start,
            end_date=end_date or calendar[-1],
            window_mode=window_mode,
            train_days=train_days,
            test_days=test_days,
            step_days=step_days,
            fill_mode=fill_mode,
            intraday_stop=eff_intra_stop,
            profile_name=eff_profile,
            scoring_mode=eff_scoring,
            initial_capital=initial_capital,
            stitched_metrics=empty_m,
        )

    first_pt = stitched_curve[0]
    last_pt = stitched_curve[-1]
    overall_bench = (
        (last_pt["benchmark_nav"] / first_pt["benchmark_nav"]) - 1.0
        if first_pt["benchmark_nav"] > 0.0
        else 0.0
    )
    overall_bh = (
        (last_pt["buy_hold_nav"] / first_pt["buy_hold_nav"]) - 1.0
        if first_pt["buy_hold_nav"] > 0.0
        else 0.0
    )
    overall_ma20 = (
        (last_pt["ma20_nav"] / first_pt["ma20_nav"]) - 1.0
        if first_pt["ma20_nav"] > 0.0
        else 0.0
    )
    stitched_metrics = compute_backtest_metrics(
        equity_curve=stitched_curve,
        trades=stitched_trades,
        initial_capital=initial_capital,
        benchmark_return=overall_bench,
        buy_and_hold_return=overall_bh,
        ma20_baseline_return=overall_ma20,
        corporate_actions_by_code=prepared.corporate_actions,
    )

    # Yearly OOS breakdown
    yearly_breakdown: list[YearlyPerformance] = []
    years = sorted({str(pt["trade_date"])[:4] for pt in stitched_curve})
    for yr in years:
        yr_pts = [pt for pt in stitched_curve if str(pt["trade_date"]).startswith(yr)]
        if not yr_pts:
            continue
        first_idx = stitched_curve.index(yr_pts[0])
        prev_pt = stitched_curve[first_idx - 1] if first_idx > 0 else None
        yr_init_cap = float(prev_pt["equity"]) if prev_pt is not None else float(initial_capital)
        base_bench = float(prev_pt["benchmark_nav"]) if prev_pt is not None else float(yr_pts[0]["benchmark_nav"])
        base_bh = float(prev_pt["buy_hold_nav"]) if prev_pt is not None else float(yr_pts[0]["buy_hold_nav"])
        base_ma20 = float(prev_pt["ma20_nav"]) if prev_pt is not None else float(yr_pts[0]["ma20_nav"])

        yr_bench = (yr_pts[-1]["benchmark_nav"] / base_bench) - 1.0 if base_bench > 0 else 0.0
        yr_bh = (yr_pts[-1]["buy_hold_nav"] / base_bh) - 1.0 if base_bh > 0 else 0.0
        yr_ma20 = (yr_pts[-1]["ma20_nav"] / base_ma20) - 1.0 if base_ma20 > 0 else 0.0
        yr_trades = [t for t in stitched_trades if str(t.trade_date).startswith(yr)]
        ym = compute_backtest_metrics(
            equity_curve=yr_pts,
            trades=yr_trades,
            initial_capital=yr_init_cap,
            benchmark_return=yr_bench,
            buy_and_hold_return=yr_bh,
            ma20_baseline_return=yr_ma20,
            corporate_actions_by_code=prepared.corporate_actions,
        )
        yearly_breakdown.append(
            YearlyPerformance(
                year=yr,
                trading_days=len(yr_pts),
                total_return=ym.total_return,
                annual_return=ym.annual_return,
                max_drawdown=ym.max_drawdown,
                sharpe_ratio=ym.sharpe_ratio,
                calmar_ratio=ym.calmar_ratio,
                win_rate=ym.win_rate,
                benchmark_return=ym.benchmark_return,
                excess_return=ym.excess_return,
            )
        )

    regime_breakdown = compute_regime_breakdown(stitched_curve)
    stress_scenarios = compute_stress_scenarios(stitched_curve)
    pos_rate = (
        float(sum(1 for w in windows if w.total_return > 0.0) / len(windows))
        if windows
        else 0.0
    )
    med_sharpe = statistics.median([w.sharpe_ratio for w in windows]) if windows else 0.0
    med_calmar = statistics.median([w.calmar_ratio for w in windows]) if windows else 0.0

    eff_trials = max(1, int(trial_count))
    n_obs, skew, kurt = compute_return_moments(stitched_curve)
    dsr_val = compute_deflated_sharpe_ratio(
        observed_sharpe=float(stitched_metrics.sharpe_ratio),
        n_obs=n_obs,
        skew=skew,
        kurtosis=kurt,
        trial_count=eff_trials,
    )
    bs_raw = compute_moving_block_bootstrap_sharpe(stitched_curve)
    bootstrap_stats = BootstrapSharpeStats(**bs_raw)

    wf_res = WalkForwardResult(
        start_date=stitched_curve[0]["trade_date"],
        end_date=stitched_curve[-1]["trade_date"],
        window_mode=window_mode,
        train_days=train_days,
        test_days=test_days,
        step_days=step_days,
        fill_mode=fill_mode,
        intraday_stop=eff_intra_stop,
        profile_name=eff_profile,
        scoring_mode=eff_scoring,
        initial_capital=initial_capital,
        windows=windows,
        yearly_breakdown=yearly_breakdown,
        regime_breakdown=regime_breakdown,
        stress_scenarios=stress_scenarios,
        stitched_metrics=stitched_metrics,
        stitched_equity_curve=stitched_curve,
        oos_positive_window_rate=round(pos_rate, 4),
        oos_median_sharpe=round(float(med_sharpe), 3),
        oos_median_calmar=round(float(med_calmar), 3),
        dsr=dsr_val,
        trial_count=eff_trials,
        bootstrap_sharpe=bootstrap_stats,
        is_sharpe_ratio=is_sharpe_ratio,
    )
    wf_res.l4_gate = evaluate_l4_gate(
        wf_res,
        dsr=dsr_val,
        trial_count=eff_trials,
        bootstrap_sharpe=bootstrap_stats,
        is_sharpe_ratio=is_sharpe_ratio,
    )
    return wf_res


def evaluate_l4_gate(
    wf: WalkForwardResult | None,
    *,
    dsr: float | None = None,
    trial_count: int | None = None,
    bootstrap_sharpe: BootstrapSharpeStats | None = None,
    is_sharpe_ratio: float | None = None,
    min_windows: int = 3,
    min_oos_days: int = 200,
    min_positive_window_rate: float = 0.55,
    min_median_sharpe: float = 0.70,
    min_stitched_sharpe: float = 0.65,
    min_stitched_calmar: float = 0.50,
    min_dsr: float = 0.65,
    min_bootstrap_prob_positive: float = 0.90,
    min_oos_is_retention: float = 0.50,
) -> L4GateResult:
    """Evaluate Fail-Closed L4 gate (Walk-Forward OOS stability, DSR & Moving Block Bootstrap)."""
    if wf is None:
        return L4GateResult(
            passed=False,
            tier="INSUFFICIENT_DATA",
            checks=[
                L4GateCheck(
                    name="oos_sample",
                    passed=False,
                    actual="缺少 Walk-Forward 样本外结果",
                    threshold=f"OOS 窗口数 >= {min_windows} 且有效交易日 >= {min_oos_days}",
                    detail="样本不足，无法判定 L4 样本外门禁",
                )
            ],
            block_reasons=["缺少 Walk-Forward 样本外结果，无法判定 L4 门禁"],
            summary="L4 门禁阻断 (INSUFFICIENT_DATA)：缺少 Walk-Forward 样本外结果",
        )

    n_windows = len(wf.windows)
    n_oos_days = len(wf.stitched_equity_curve)
    eff_trials = max(1, int(trial_count if trial_count is not None else wf.trial_count))
    eff_dsr = dsr if dsr is not None else wf.dsr
    eff_bs = bootstrap_sharpe if bootstrap_sharpe is not None else wf.bootstrap_sharpe
    eff_is_sr = is_sharpe_ratio if is_sharpe_ratio is not None else wf.is_sharpe_ratio

    if n_windows < min_windows or n_oos_days < min_oos_days or wf.stitched_metrics.trade_count == 0:
        return L4GateResult(
            passed=False,
            tier="INSUFFICIENT_DATA",
            window_mode=wf.window_mode,
            fill_mode=wf.fill_mode,
            dsr=eff_dsr,
            trial_count=eff_trials,
            checks=[
                L4GateCheck(
                    name="oos_sample",
                    passed=False,
                    actual=f"OOS窗口={n_windows}, 有效交易日={n_oos_days}, 交易笔数={wf.stitched_metrics.trade_count}",
                    threshold=f"OOS窗口 >= {min_windows}, 有效交易日 >= {min_oos_days}, 交易笔数 > 0",
                    detail="Walk-Forward 样本外覆盖充分性检验",
                )
            ],
            block_reasons=[
                f"Walk-Forward 样本不足 (窗口={n_windows} < {min_windows} 或 OOS交易日={n_oos_days} < {min_oos_days})"
            ],
            summary=f"L4 门禁阻断 (INSUFFICIENT_DATA)：OOS 窗口={n_windows} / 交易日={n_oos_days} 不足",
        )

    if eff_dsr is None:
        n_obs, skew, kurt = compute_return_moments(wf.stitched_equity_curve)
        eff_dsr = compute_deflated_sharpe_ratio(
            observed_sharpe=float(wf.stitched_metrics.sharpe_ratio),
            n_obs=n_obs,
            skew=skew,
            kurtosis=kurt,
            trial_count=eff_trials,
        )
    if eff_bs is None:
        eff_bs = BootstrapSharpeStats(**compute_moving_block_bootstrap_sharpe(wf.stitched_equity_curve))

    checks: list[L4GateCheck] = []
    block_reasons: list[str] = []

    pos_rate = float(wf.oos_positive_window_rate)
    med_sr = float(wf.oos_median_sharpe)
    win_ok = (pos_rate >= min_positive_window_rate) and (med_sr >= min_median_sharpe)
    win_excellent = (pos_rate >= 0.65) and (med_sr >= 0.90)
    checks.append(
        L4GateCheck(
            name="oos_window_consistency",
            passed=win_ok,
            actual=f"窗口数={n_windows}, 正收益胜率={pos_rate:.1%}, 窗口中位Sharpe={med_sr:.2f}",
            threshold=f"正收益窗口胜率 >= {min_positive_window_rate:.0%} 且中位Sharpe >= {min_median_sharpe:.2f}",
            detail="跨周期多窗口样本外收益稳定性检验",
        )
    )
    if not win_ok:
        block_reasons.append(f"多窗口一致性未达标 (正收益胜率={pos_rate:.1%}, 中位Sharpe={med_sr:.2f})")

    m = wf.stitched_metrics
    stitched_ok = (
        float(m.sharpe_ratio) >= min_stitched_sharpe
        and float(m.calmar_ratio) >= min_stitched_calmar
        and float(m.excess_return) > 0.0
    )
    stitched_excellent = (
        stitched_ok
        and float(m.sharpe_ratio) >= 0.90
        and float(m.calmar_ratio) >= 0.80
    )
    checks.append(
        L4GateCheck(
            name="stitched_oos_quality",
            passed=stitched_ok,
            actual=f"拼接OOS Sharpe={m.sharpe_ratio:.2f}, Calmar={m.calmar_ratio:.2f}, 基准超额={m.excess_return:+.2%}, MaxDD={m.max_drawdown:.2%}",
            threshold=f"Sharpe >= {min_stitched_sharpe:.2f}, Calmar >= {min_stitched_calmar:.2f}, 超额 > 0",
            detail="拼接样本外净值风险调整质量检验",
        )
    )
    if not stitched_ok:
        block_reasons.append(f"拼接OOS质量未达标 (Sharpe={m.sharpe_ratio:.2f}, Calmar={m.calmar_ratio:.2f}, 超额={m.excess_return:+.2%})")

    dsr_ok = float(eff_dsr) >= min_dsr
    dsr_excellent = float(eff_dsr) >= 0.85
    checks.append(
        L4GateCheck(
            name="dsr_multiple_testing",
            passed=dsr_ok,
            actual=f"DSR={eff_dsr:.4f} (dataset_hash隔离试验次数 m={eff_trials})",
            threshold=f"DSR >= {min_dsr:.2f} (优秀 >= 0.85)",
            detail="Bailey & Lopez de Prado 多重检验校正夏普比率",
        )
    )
    if not dsr_ok:
        block_reasons.append(f"DSR 过拟合校正未通过 (DSR={eff_dsr:.4f} < {min_dsr:.2f}, m={eff_trials})")

    bs_prob = float(eff_bs.prob_positive)
    bs_ok = bs_prob >= min_bootstrap_prob_positive
    bs_excellent = (bs_prob >= 0.95) and (float(eff_bs.ci_low_95) > 0.0)
    checks.append(
        L4GateCheck(
            name="bootstrap_sharpe_significance",
            passed=bs_ok,
            actual=f"P(Sharpe>0)={bs_prob:.1%}, 95%CI=[{eff_bs.ci_low_95:+.2f}, {eff_bs.ci_high_95:+.2f}] (block={eff_bs.block_size}D, B={eff_bs.n_bootstrap})",
            threshold=f"P(Sharpe>0) >= {min_bootstrap_prob_positive:.0%} (优秀 >= 95% 且下界 > 0)",
            detail="Moving Block Bootstrap 样本外夏普统计显著性检验",
        )
    )
    if not bs_ok:
        block_reasons.append(f"Bootstrap 夏普显著性不足 (P(Sharpe>0)={bs_prob:.1%} < {min_bootstrap_prob_positive:.0%})")

    retention: float | None = None
    if eff_is_sr is None or float(eff_is_sr) <= 0.10:
        decay_ok = True
        decay_excellent = False
        checks.append(
            L4GateCheck(
                name="oos_is_decay_guard",
                passed=True,
                actual=f"首段样本内Sharpe={eff_is_sr:.2f}（非有效正基准，跳过衰减阻断）" if eff_is_sr is not None else "未提供样本内基准Sharpe（跳过衰减阻断）",
                threshold=f"OOS/IS Sharpe 保留率 >= {min_oos_is_retention:.0%} (衰减 <= 50%)",
                detail="样本外相对样本内夏普衰减防线",
            )
        )
    else:
        retention = round(float(m.sharpe_ratio) / float(eff_is_sr), 4)
        decay_ok = retention >= min_oos_is_retention
        decay_excellent = retention >= 0.65
        checks.append(
            L4GateCheck(
                name="oos_is_decay_guard",
                passed=decay_ok,
                actual=f"OOS Sharpe={m.sharpe_ratio:.2f} / IS Sharpe={eff_is_sr:.2f} (保留率={retention:.1%})",
                threshold=f"OOS/IS Sharpe 保留率 >= {min_oos_is_retention:.0%} (优秀 >= 65%)",
                detail="样本外相对样本内夏普衰减防线（衰减不超过 50%）",
            )
        )
        if not decay_ok:
            block_reasons.append(f"OOS 相对 IS 夏普衰减超限 (保留率={retention:.1%} < {min_oos_is_retention:.0%})")

    passed = all(c.passed for c in checks)
    if passed and win_excellent and stitched_excellent and dsr_excellent and bs_excellent and decay_excellent:
        tier = "EXCELLENT"
    elif passed:
        tier = "PASS"
    else:
        tier = "FAIL"

    if passed:
        summary = f"L4 门禁通过 ({tier})：OOS 窗口胜率={pos_rate:.1%}、中位Sharpe={med_sr:.2f}、拼接Sharpe={m.sharpe_ratio:.2f}、DSR={eff_dsr:.3f}、P(Sharpe>0)={bs_prob:.1%}"
    else:
        summary = "L4 门禁阻断 (FAIL)：" + "；".join(block_reasons)

    return L4GateResult(
        passed=passed,
        tier=tier,
        window_mode=wf.window_mode,
        fill_mode=wf.fill_mode,
        dsr=eff_dsr,
        trial_count=eff_trials,
        oos_to_is_sharpe_ratio=retention,
        checks=checks,
        block_reasons=block_reasons,
        summary=summary,
    )
