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
from astock_quant.data.symbol import normalize_code
from astock_quant.models import (
    CorporateAction,
    InstrumentMeta,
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
    initial_capital: float = 200000.0,
    fill_mode: str = "close",
    profile_name: str | None = None,
    fee_config: FeeConfig | None = None,
    style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
    corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
    scoring_mode: str | None = None,
    instruments_by_code: dict[str, InstrumentMeta] | None = None,
    enable_intraday_stop: bool | None = None,
    pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
    pit_financials: list[dict[str, object]] | None = None,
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
        for _, r in prepared.bench_df.iterrows():
            px = float(r.get("adj_close") or r.get("raw_close") or 0.0)
            if px > 0.0:
                bench_series[str(r["trade_date"])] = px

    windows: list[WalkForwardWindowResult] = []
    stitched_curve: list[dict[str, Any]] = []
    stitched_trades: list[TradeRecord] = []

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

    return WalkForwardResult(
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
    )
