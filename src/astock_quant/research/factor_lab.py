from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from astock_quant.config import AppConfig, FeeConfig
from astock_quant.data.symbol import (
    calc_limit_prices,
    infer_price_tick,
    resolve_slippage_rate,
)
from astock_quant.models import (
    FactorLabResult,
    FactorMetricRow,
    FactorZooRow,
    InstrumentMeta,
    L0GateCheck,
    L0GateResult,
    LongOnlyHeadBucket,
    OrderSide,
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.portfolio.fees import calculate_fees
from astock_quant.strategy.alpha_engine import AlphaEngine, PanelSpec, build_panel
from astock_quant.strategy.models import ALPHA_MODEL_REGISTRY
from astock_quant.strategy.factors import (
    FACTOR_REGISTRY,
    compute_factor_panels,
    normalize_cross_section_panel,
)

CORE_FACTORS: tuple[str, ...] = (
    "trend_quality_score",
    "tail_stability_score",
    "volume_price_score",
    "pullback_score",
)
EVAL_FACTORS: tuple[str, ...] = CORE_FACTORS + ("total_score",)
_TERTILE_LABELS: tuple[str, str, str] = ("Q1_low", "Q2_mid", "Q3_high")
_TYPICAL_LOT_NOTIONAL_RMB = 25_000.0


def _spearman_corr(x: pd.Series, y: pd.Series) -> float | None:
    """Compute Spearman rank correlation using pure pandas/numpy (no scipy dependency)."""
    x_num = pd.to_numeric(x, errors="coerce")
    y_num = pd.to_numeric(y, errors="coerce")
    valid = x_num.notna() & y_num.notna() & np.isfinite(x_num) & np.isfinite(y_num)
    if int(valid.sum()) < 2:
        return None
    xv = x_num.loc[valid]
    yv = y_num.loc[valid]
    if xv.nunique() < 2 or yv.nunique() < 2:
        return None
    corr = float(xv.rank(method="average").corr(yv.rank(method="average"), method="pearson"))
    return corr if math.isfinite(corr) else None


def _newey_west_stats(series: list[float], max_lags: int) -> tuple[float, float, float, float, int]:
    """Compute (mean, nw_std, icir_nw, t_stat_nw, used_lags) with Bartlett HAC kernel."""
    t_obs = len(series)
    if t_obs == 0:
        return 0.0, 0.0, 0.0, 0.0, 0
    arr = np.asarray(series, dtype=float)
    mean = float(np.mean(arr))
    if t_obs == 1:
        return mean, 0.0, 0.0, 0.0, 0

    lags = max(0, min(int(max_lags), t_obs - 2))
    centered = arr - mean
    gamma0 = float(np.dot(centered, centered) / float(t_obs))
    omega = gamma0
    for k in range(1, lags + 1):
        weight = 1.0 - float(k) / float(lags + 1)
        gamma_k = float(np.dot(centered[k:], centered[:-k]) / float(t_obs))
        omega += 2.0 * weight * gamma_k

    if not math.isfinite(omega) or omega <= 0.0:
        omega = gamma0

    adj_var = max(0.0, omega * (float(t_obs) / float(t_obs - 1)))
    nw_std = math.sqrt(adj_var)
    if nw_std <= 1e-12:
        return mean, 0.0, 0.0, 0.0, lags
    se_nw = nw_std / math.sqrt(float(t_obs))
    t_stat = mean / se_nw if se_nw > 1e-12 else 0.0
    icir_nw = mean / nw_std
    return mean, nw_std, icir_nw, t_stat, lags


def _norm_two_sided_pvalue(t_stat: float) -> float:
    return float(max(0.0, min(1.0, math.erfc(abs(float(t_stat)) / math.sqrt(2.0)))))


def _bh_fdr_q_values(p_values: list[float]) -> list[float]:
    """Benjamini-Hochberg FDR q-values for multiple-testing control."""
    m = len(p_values)
    if m == 0:
        return []
    indexed = sorted(enumerate(p_values), key=lambda x: x[1])
    q_raw = [0.0] * m
    prev = 1.0
    for rank_rev in range(m, 0, -1):
        orig_idx, p_val = indexed[rank_rev - 1]
        q = min(prev, (p_val * float(m)) / float(rank_rev))
        q_raw[orig_idx] = min(1.0, max(0.0, q))
        prev = q_raw[orig_idx]
    return [round(v, 4) for v in q_raw]


def _compute_tertile_returns(
    obs_df: pd.DataFrame,
    fwd_col: str,
    score_col: str = "total_score",
) -> tuple[dict[str, float], bool]:
    """Compute cross-sectional Q1/Q2/Q3/spread mean forward returns."""
    valid = obs_df[["trade_date", score_col, fwd_col]].dropna()
    if len(valid) < 3:
        return (
            {
                "Q1_low": 0.0,
                "Q2_mid": 0.0,
                "Q3_high": 0.0,
                "spread_high_minus_low": 0.0,
            },
            True,
        )

    date_buckets: dict[str, list[float]] = {label: [] for label in _TERTILE_LABELS}
    for _, grp in valid.groupby("trade_date", sort=True):
        if len(grp) < 3:
            continue
        ranks = grp[score_col].rank(method="first")
        bins = pd.qcut(ranks, 3, labels=list(_TERTILE_LABELS))
        for label in _TERTILE_LABELS:
            sub = grp.loc[bins == label, fwd_col]
            if not sub.empty:
                date_buckets[label].append(float(sub.mean()))

    if all(date_buckets[label] for label in _TERTILE_LABELS):
        q1 = float(np.mean(date_buckets["Q1_low"]))
        q2 = float(np.mean(date_buckets["Q2_mid"]))
        q3 = float(np.mean(date_buckets["Q3_high"]))
        return (
            {
                "Q1_low": round(q1, 6),
                "Q2_mid": round(q2, 6),
                "Q3_high": round(q3, 6),
                "spread_high_minus_low": round(q3 - q1, 6),
            },
            False,
        )

    return (
        {
            "Q1_low": 0.0,
            "Q2_mid": 0.0,
            "Q3_high": 0.0,
            "spread_high_minus_low": 0.0,
        },
        True,
    )


def _round_trip_cost_rate(
    item: WatchlistItem,
    fee_config: FeeConfig,
    config: AppConfig,
) -> float:
    slip = resolve_slippage_rate(item.code, item.asset_type, item.limit_pct, config.backtest)
    buy_fee = calculate_fees(
        item.asset_type,
        OrderSide.BUY,
        _TYPICAL_LOT_NOTIONAL_RMB,
        fee_config,
    ).total_fee
    sell_fee = calculate_fees(
        item.asset_type,
        OrderSide.SELL,
        _TYPICAL_LOT_NOTIONAL_RMB,
        fee_config,
    ).total_fee
    explicit_rate = (buy_fee + sell_fee) / _TYPICAL_LOT_NOTIONAL_RMB
    return min(0.25, max(0.0, 2.0 * slip + explicit_rate))


def _compute_tradable_layer_summary(
    obs_df: pd.DataFrame,
    *,
    score_col: str,
    gross_col: str,
    net_col: str,
    tradable_col: str,
    top_k: int,
) -> dict[str, float]:
    """Compute cross-sectional tradable gross/net tertiles, Top-10%, and Top-K returns."""
    all_rows = obs_df[["trade_date", score_col, tradable_col]].dropna()
    tradable_ratio = float(all_rows[tradable_col].astype(bool).mean()) if not all_rows.empty else 0.0

    valid_mask = obs_df[tradable_col].fillna(False).astype(bool)
    valid = obs_df.loc[valid_mask, ["trade_date", score_col, gross_col, net_col]].dropna()
    if valid.empty:
        return {
            "Q1_low_net": 0.0,
            "Q2_mid_net": 0.0,
            "Q3_high_net": 0.0,
            "spread_net": 0.0,
            "top_10pct_gross": 0.0,
            "top_10pct_net": 0.0,
            "top_k_gross": 0.0,
            "top_k_net": 0.0,
            "tradable_ratio": round(tradable_ratio, 4),
        }

    buckets_net: dict[str, list[float]] = {label: [] for label in _TERTILE_LABELS}
    top10_gross_list: list[float] = []
    top10_net_list: list[float] = []
    topk_gross_list: list[float] = []
    topk_net_list: list[float] = []

    for _, grp in valid.groupby("trade_date", sort=True):
        n = len(grp)
        if n >= 3:
            ranks = grp[score_col].rank(method="first")
            bins = pd.qcut(ranks, 3, labels=list(_TERTILE_LABELS))
            for label in _TERTILE_LABELS:
                sub = grp.loc[bins == label, net_col]
                if not sub.empty:
                    buckets_net[label].append(float(sub.mean()))
        ordered = grp.sort_values(score_col, ascending=False)
        n_top10 = max(1, int(math.ceil(n * 0.10)))
        top10_gross_list.append(float(ordered.iloc[:n_top10][gross_col].mean()))
        top10_net_list.append(float(ordered.iloc[:n_top10][net_col].mean()))
        n_topk = max(1, min(int(top_k), n))
        topk_gross_list.append(float(ordered.iloc[:n_topk][gross_col].mean()))
        topk_net_list.append(float(ordered.iloc[:n_topk][net_col].mean()))

    q1 = float(np.mean(buckets_net["Q1_low"])) if buckets_net["Q1_low"] else 0.0
    q2 = float(np.mean(buckets_net["Q2_mid"])) if buckets_net["Q2_mid"] else 0.0
    q3 = float(np.mean(buckets_net["Q3_high"])) if buckets_net["Q3_high"] else 0.0
    return {
        "Q1_low_net": round(q1, 6),
        "Q2_mid_net": round(q2, 6),
        "Q3_high_net": round(q3, 6),
        "spread_net": round(q3 - q1, 6),
        "top_10pct_gross": round(float(np.mean(top10_gross_list)) if top10_gross_list else 0.0, 6),
        "top_10pct_net": round(float(np.mean(top10_net_list)) if top10_net_list else 0.0, 6),
        "top_k_gross": round(float(np.mean(topk_gross_list)) if topk_gross_list else 0.0, 6),
        "top_k_net": round(float(np.mean(topk_net_list)) if topk_net_list else 0.0, 6),
        "tradable_ratio": round(tradable_ratio, 4),
    }


def _compute_long_only_head_buckets(
    obs_df: pd.DataFrame,
    *,
    score_col: str,
    gross_col: str,
    net_col: str,
    tradable_col: str,
    horizon: int,
    top_k: int,
    adjust_for_turnover: bool = False,
    hysteresis_exit_pct: float | None = None,
) -> list[LongOnlyHeadBucket]:
    """Compute Top 1% / Top 2% / Top-K net excess vs equal-weight tradable pool with HAC t-stat (L0)."""
    valid_mask = obs_df[tradable_col].fillna(False).astype(bool)
    cols = [c for c in ("trade_date", "code", score_col, gross_col, net_col) if c in obs_df.columns]
    valid = obs_df.loc[valid_mask, cols].dropna(subset=["trade_date", score_col, gross_col, net_col])

    bucket_specs: tuple[tuple[str, float | None], ...] = (
        ("top_1pct", 0.01),
        ("top_2pct", 0.02),
        ("top_k", None),
    )
    if valid.empty:
        return [
            LongOnlyHeadBucket(bucket=bname, horizon=int(horizon))
            for bname, _ in bucket_specs
        ]

    pool_ew_series: dict[str, list[float]] = {b: [] for b, _ in bucket_specs}
    head_gross_series: dict[str, list[float]] = {b: [] for b, _ in bucket_specs}
    head_raw_net_series: dict[str, list[float]] = {b: [] for b, _ in bucket_specs}
    head_codes_hist: dict[str, list[set[str]]] = {b: [] for b, _ in bucket_specs}
    held_sets: dict[str, set[str]] = {b: set() for b, _ in bucket_specs}
    counts_series: dict[str, list[int]] = {b: [] for b, _ in bucket_specs}

    has_code = "code" in valid.columns
    use_hyst = has_code and hysteresis_exit_pct is not None and float(hysteresis_exit_pct) > 0.0
    sort_cols = [score_col, "code"] if has_code else [score_col]
    sort_asc = [False, True] if has_code else [False]

    for _, grp in valid.groupby("trade_date", sort=True):
        n = len(grp)
        if n < 2:
            continue
        pool_ew = float(grp[gross_col].mean())
        ordered = grp.sort_values(sort_cols, ascending=sort_asc, kind="mergesort")
        ordered_codes = ordered["code"].astype(str).tolist() if has_code else []
        for bname, pct in bucket_specs:
            k = max(1, int(math.ceil(n * pct))) if pct is not None else max(1, min(int(top_k), n))
            if use_hyst:
                k_out = max(k + 1, int(math.ceil(n * float(hysteresis_exit_pct))))  # type: ignore[arg-type]
                keep_zone = set(ordered_codes[:k_out])
                curr_held = {c for c in held_sets[bname] if c in keep_zone}
                for c in ordered_codes:
                    if len(curr_held) >= k:
                        break
                    curr_held.add(c)
                held_sets[bname] = curr_held
                head_slice = ordered.loc[ordered["code"].astype(str).isin(curr_held)]
            else:
                head_slice = ordered.iloc[:k]
            hg = float(head_slice[gross_col].mean())
            hn = float(head_slice[net_col].mean())
            pool_ew_series[bname].append(pool_ew)
            head_gross_series[bname].append(hg)
            head_raw_net_series[bname].append(hn)
            counts_series[bname].append(len(head_slice))
            if adjust_for_turnover and has_code:
                head_codes_hist[bname].append(set(head_slice["code"].astype(str).tolist()))

    head_net_series: dict[str, list[float]] = {b: [] for b, _ in bucket_specs}
    excess_gross_series: dict[str, list[float]] = {b: [] for b, _ in bucket_specs}
    excess_net_series: dict[str, list[float]] = {b: [] for b, _ in bucket_specs}
    h_lag = max(1, int(horizon))
    for bname, _ in bucket_specs:
        n_days = len(head_gross_series[bname])
        if adjust_for_turnover and has_code and n_days > h_lag:
            codes_seq = head_codes_hist[bname]
            turnovers: list[float] = []
            for idx in range(h_lag, n_days):
                curr_c = codes_seq[idx]
                prev_c = codes_seq[idx - h_lag]
                if curr_c:
                    turnovers.append(1.0 - float(len(curr_c & prev_c)) / float(len(curr_c)))
            mean_to = float(np.mean(turnovers)) if turnovers else 1.0
            for idx in range(n_days):
                hg = head_gross_series[bname][idx]
                raw_hn = head_raw_net_series[bname][idx]
                pool_ew = pool_ew_series[bname][idx]
                if idx >= h_lag and codes_seq[idx]:
                    to_rate = 1.0 - float(len(codes_seq[idx] & codes_seq[idx - h_lag])) / float(len(codes_seq[idx]))
                else:
                    to_rate = mean_to
                # Apply realistic holding-period turnover cost instead of 100% full churn every slice
                hn_adj = hg - max(0.0, hg - raw_hn) * to_rate
                head_net_series[bname].append(hn_adj)
                excess_gross_series[bname].append(hg - pool_ew)
                excess_net_series[bname].append(hn_adj - pool_ew)
        else:
            for idx in range(n_days):
                hg = head_gross_series[bname][idx]
                hn = head_raw_net_series[bname][idx]
                pool_ew = pool_ew_series[bname][idx]
                head_net_series[bname].append(hn)
                excess_gross_series[bname].append(hg - pool_ew)
                excess_net_series[bname].append(hn - pool_ew)

    ann_scale = 252.0 / float(max(1, int(horizon)))
    out: list[LongOnlyHeadBucket] = []
    for bname, _ in bucket_specs:
        ex_net = excess_net_series[bname]
        if not ex_net:
            out.append(LongOnlyHeadBucket(bucket=bname, horizon=int(horizon)))
            continue
        mean_ex_net, _, _, t_nw, _ = _newey_west_stats(ex_net, max_lags=max(0, int(horizon) - 1))
        win_rate = float(np.mean([1.0 if v > 0.0 else 0.0 for v in ex_net]))
        out.append(
            LongOnlyHeadBucket(
                bucket=bname,
                horizon=int(horizon),
                avg_count=round(float(np.mean(counts_series[bname])), 1),
                sample_days=len(ex_net),
                pool_ew_gross=round(float(np.mean(pool_ew_series[bname])), 6),
                head_gross=round(float(np.mean(head_gross_series[bname])), 6),
                head_net=round(float(np.mean(head_net_series[bname])), 6),
                excess_gross=round(float(np.mean(excess_gross_series[bname])), 6),
                excess_net=round(mean_ex_net, 6),
                excess_ann=round(mean_ex_net * ann_scale, 4),
                t_stat_nw=round(t_nw, 3),
                excess_win_rate=round(win_rate, 4),
            )
        )
    return out


def evaluate_l0_gate(
    factor_metrics: list[FactorMetricRow],
    long_only_head: list[LongOnlyHeadBucket],
    *,
    primary_horizon: int = 10,
    data_audit_error_count: int | None = None,
    avg_cross_section: float = 0.0,
) -> L0GateResult:
    """Evaluate Fail-Closed L0 gate (Data Audit + RankIC/NW + Neutralized IC + Long-Only Head Excess)."""
    total_row = next(
        (m for m in factor_metrics if m.factor == "total_score" and m.horizon == primary_horizon),
        None,
    )
    if total_row is None:
        total_row = next((m for m in factor_metrics if m.factor == "total_score"), None)
    eff_horizon = int(total_row.horizon) if total_row is not None else int(primary_horizon)
    head_bucket_used = "top_2pct" if avg_cross_section >= 50.0 else "top_k"

    checks: list[L0GateCheck] = []
    block_reasons: list[str] = []

    data_audit_checked = data_audit_error_count is not None
    err_cnt = int(data_audit_error_count) if data_audit_error_count is not None else 0
    if data_audit_checked:
        audit_ok = err_cnt == 0
        checks.append(
            L0GateCheck(
                name="data_audit",
                passed=audit_ok,
                actual=f"{err_cnt} ERROR",
                threshold="0 ERROR",
                detail="数据质量巡检零 ERROR 门禁",
            )
        )
        if not audit_ok:
            block_reasons.append(f"数据质量巡检存在 {err_cnt} 项 ERROR 级异常")

    if total_row is None or total_row.insufficient_cross_section or total_row.sample_days <= 0:
        checks.append(
            L0GateCheck(
                name="cross_section_sample",
                passed=False,
                actual="样本不足",
                threshold="每日有效截面 >= 4 且存在有效前瞻样本",
                detail="无法计算统计显著性",
            )
        )
        block_reasons.append("有效截面样本不足，无法判定 L0 统计显著性")
        return L0GateResult(
            passed=False,
            tier="INSUFFICIENT_DATA",
            primary_horizon=eff_horizon,
            head_bucket_used=head_bucket_used,
            data_audit_checked=data_audit_checked,
            data_audit_error_count=err_cnt,
            checks=checks,
            block_reasons=block_reasons,
            summary="L0 阻断 (INSUFFICIENT_DATA)：" + "；".join(block_reasons),
        )

    ic_ok = (
        total_row.mean_rank_ic >= 0.03
        and total_row.icir >= 0.35
        and total_row.t_stat_nw >= 2.0
    )
    ic_excellent = (
        total_row.mean_rank_ic >= 0.045
        and total_row.icir >= 0.50
        and total_row.t_stat_nw >= 2.0
    )
    checks.append(
        L0GateCheck(
            name="rank_ic_and_nw",
            passed=ic_ok,
            actual=(
                f"IC={total_row.mean_rank_ic:+.4f}, "
                f"ICIR={total_row.icir:+.3f} (NW={total_row.icir_nw:+.3f}), "
                f"t_NW={total_row.t_stat_nw:+.2f}"
            ),
            threshold="IC>=+0.0300, ICIR>=+0.350, t_NW>=+2.00",
            detail=f"{eff_horizon}D 总分截面 RankIC 与 Newey-West 显著性",
        )
    )
    if not ic_ok:
        block_reasons.append(
            f"{eff_horizon}D RankIC/NW 未达标 (IC={total_row.mean_rank_ic:+.4f}, "
            f"ICIR={total_row.icir:+.3f}, t_NW={total_row.t_stat_nw:+.2f})"
        )

    if total_row.neutralized_mean_rank_ic is not None:
        neut_ok = total_row.neutralized_mean_rank_ic > 0.0
        neut_t_str = (
            f"{total_row.neutralized_t_stat_nw:+.2f}"
            if total_row.neutralized_t_stat_nw is not None
            else "-"
        )
        checks.append(
            L0GateCheck(
                name="neutralized_ic",
                passed=neut_ok,
                actual=f"纯净IC={total_row.neutralized_mean_rank_ic:+.4f} (t_NW={neut_t_str})",
                threshold="纯净IC > 0.0000",
                detail=f"{eff_horizon}D 行业与流动性中性化后纯净 Alpha 方向",
            )
        )
        if not neut_ok:
            block_reasons.append(
                f"{eff_horizon}D 行业/市值中性化后纯净 RankIC={total_row.neutralized_mean_rank_ic:+.4f} <= 0"
            )

    head_row = next(
        (b for b in long_only_head if b.bucket == head_bucket_used and b.horizon == eff_horizon),
        None,
    )
    head_excellent = False
    if head_row is None or head_row.sample_days <= 0:
        checks.append(
            L0GateCheck(
                name="long_only_head_excess",
                passed=False,
                actual=f"{head_bucket_used}: 无有效可交易样本",
                threshold="扣费净超额 > 0% 且 t_NW >= +2.00",
                detail="纯多头头部组相对等权池扣费净超额",
            )
        )
        block_reasons.append(f"纯多头头部组 ({head_bucket_used}) 无有效可交易样本")
    else:
        if head_row.sample_days >= 1250:
            head_ok = head_row.excess_net > 0.0 and head_row.t_stat_nw >= 2.0
            head_threshold_str = "净超额 > 0.00% 且 t_NW >= +2.00"
        else:
            head_ok = (
                head_row.excess_net > 0.0
                and head_row.excess_win_rate >= 0.50
                and head_row.t_stat_nw > 0.0
            )
            head_threshold_str = "短窗口(<5年): 净超额 > 0.00%、胜率 >= 50.0% 且 t_NW > 0 (全周期>=5年需 t_NW >= +2.00)"
        head_excellent = head_row.excess_ann >= 0.08 and head_row.t_stat_nw >= 2.0
        checks.append(
            L0GateCheck(
                name="long_only_head_excess",
                passed=head_ok,
                actual=(
                    f"{head_row.bucket}: 净超额={head_row.excess_net:+.2%} "
                    f"(年化{head_row.excess_ann:+.1%}), t_NW={head_row.t_stat_nw:+.2f}, "
                    f"胜率={head_row.excess_win_rate:.1%}"
                ),
                threshold=head_threshold_str,
                detail=f"{eff_horizon}D 纯多头头部组相对等权可交易池扣费净超额（防空头端假 Alpha）",
            )
        )
        if not head_ok:
            block_reasons.append(
                f"{eff_horizon}D 纯多头头部组 ({head_row.bucket}) 扣费净超额未达标 "
                f"(净超额={head_row.excess_net:+.2%}, t_NW={head_row.t_stat_nw:+.2f})"
            )

    passed = all(c.passed for c in checks)
    if passed and ic_excellent and head_excellent:
        tier = "EXCELLENT"
    elif passed:
        tier = "PASS"
    else:
        tier = "FAIL"

    if passed:
        head_desc = (
            f"{head_row.bucket} 扣费净超额={head_row.excess_net:+.2%} "
            f"(年化{head_row.excess_ann:+.1%}, t_NW={head_row.t_stat_nw:+.2f})"
            if head_row is not None
            else "-"
        )
        summary = (
            f"L0 门禁通过 ({tier})：{eff_horizon}D RankIC={total_row.mean_rank_ic:+.4f} "
            f"(ICIR_NW={total_row.icir_nw:+.3f}, t_NW={total_row.t_stat_nw:+.2f})，{head_desc}"
        )
    else:
        summary = "L0 门禁阻断 (FAIL)：" + "；".join(block_reasons)

    return L0GateResult(
        passed=passed,
        tier=tier,
        primary_horizon=eff_horizon,
        head_bucket_used=head_bucket_used,
        data_audit_checked=data_audit_checked,
        data_audit_error_count=err_cnt,
        checks=checks,
        block_reasons=block_reasons,
        summary=summary,
    )


def _residualize_cross_section(
    grp: pd.DataFrame,
    factor_cols: tuple[str, ...],
) -> pd.DataFrame:
    """Neutralize factors cross-sectionally against log_adv20 and industry dummies via OLS."""
    n = len(grp)
    if n < 4:
        return pd.DataFrame(index=grp.index)

    adv = pd.to_numeric(grp["log_adv20"], errors="coerce").to_numpy(dtype=float)
    adv_valid = np.isfinite(adv)
    cols: list[np.ndarray] = [np.ones(n, dtype=float)]
    if int(np.sum(adv_valid)) >= max(3, n // 2):
        med_adv = float(np.nanmedian(adv))
        adv_clean = np.where(adv_valid, adv, med_adv)
        std_adv = float(np.std(adv_clean))
        if std_adv > 1e-8:
            cols.append((adv_clean - float(np.mean(adv_clean))) / std_adv)

    inds = grp["industry"].fillna("").astype(str).str.strip().tolist()
    non_empty_inds = sorted({ind for ind in inds if ind})
    if len(non_empty_inds) >= 2 and n >= len(non_empty_inds) + 3:
        for ind in non_empty_inds[1:]:
            cols.append(np.array([1.0 if v == ind else 0.0 for v in inds], dtype=float))

    if len(cols) <= 1:
        res = grp[list(factor_cols)].copy()
        for f in factor_cols:
            res[f] = res[f] - float(res[f].mean())
        res.columns = [f"{f}_neutral" for f in factor_cols]
        return res

    x_mat = np.column_stack(cols)
    y_mat = grp[list(factor_cols)].to_numpy(dtype=float)
    beta, _, _, _ = np.linalg.lstsq(x_mat, y_mat, rcond=None)
    resid = y_mat - x_mat @ beta
    return pd.DataFrame(resid, index=grp.index, columns=[f"{f}_neutral" for f in factor_cols])


def _compute_neutralized_obs(obs_df: pd.DataFrame) -> pd.DataFrame:
    parts: list[pd.DataFrame] = []
    for _, grp in obs_df.groupby("trade_date", sort=True):
        parts.append(_residualize_cross_section(grp, EVAL_FACTORS))
    if not parts:
        return obs_df
    neutral_df = pd.concat(parts, axis=0).reindex(obs_df.index)
    return pd.concat([obs_df, neutral_df], axis=1)


def _compute_factor_turnover(obs_df: pd.DataFrame, top_k: int) -> dict[str, dict[str, float]]:
    """Estimate daily rank autocorrelation and Top-K / Top-10% portfolio turnover per factor."""
    out: dict[str, dict[str, float]] = {}
    dates_sorted = sorted(obs_df["trade_date"].astype(str).unique().tolist())
    if len(dates_sorted) < 2:
        for f in EVAL_FACTORS:
            out[f] = {
                "rank_autocorr_1d": 0.0,
                "top_k_daily_turnover": 0.0,
                "top_10pct_daily_turnover": 0.0,
                "est_annual_turnover": 0.0,
            }
        return out

    by_date = {str(dt): grp.set_index("code") for dt, grp in obs_df.groupby("trade_date", sort=True)}
    for f in EVAL_FACTORS:
        corrs: list[float] = []
        topk_turnovers: list[float] = []
        top10_turnovers: list[float] = []
        prev_topk: set[str] | None = None
        prev_top10: set[str] | None = None

        for idx, dt in enumerate(dates_sorted):
            g = by_date[dt]
            s = pd.to_numeric(g[f], errors="coerce").dropna()
            if s.empty:
                prev_topk = None
                prev_top10 = None
                continue
            ordered_codes = s.sort_values(ascending=False).index.tolist()
            n_k = max(1, min(int(top_k), len(ordered_codes)))
            n_10 = max(1, int(math.ceil(len(ordered_codes) * 0.10)))
            curr_topk = set(ordered_codes[:n_k])
            curr_top10 = set(ordered_codes[:n_10])

            if prev_topk and curr_topk:
                topk_turnovers.append(1.0 - float(len(curr_topk & prev_topk)) / float(len(curr_topk)))
            if prev_top10 and curr_top10:
                top10_turnovers.append(1.0 - float(len(curr_top10 & prev_top10)) / float(len(curr_top10)))

            if idx > 0:
                prev_dt = dates_sorted[idx - 1]
                prev_g = by_date.get(prev_dt)
                if prev_g is not None:
                    common = s.index.intersection(prev_g.index)
                    if len(common) >= 4:
                        c = _spearman_corr(prev_g.loc[common, f], s.loc[common])
                        if c is not None:
                            corrs.append(c)

            prev_topk = curr_topk
            prev_top10 = curr_top10

        mean_tk = float(np.mean(topk_turnovers)) if topk_turnovers else 0.0
        mean_t10 = float(np.mean(top10_turnovers)) if top10_turnovers else 0.0
        out[f] = {
            "rank_autocorr_1d": round(float(np.mean(corrs)) if corrs else 0.0, 4),
            "top_k_daily_turnover": round(mean_tk, 4),
            "top_10pct_daily_turnover": round(mean_t10, 4),
            "est_annual_turnover": round(mean_tk * 252.0, 2),
        }
    return out


def _evaluate_zoo_and_barra(
    *,
    active_items: list[WatchlistItem],
    bars_by_code: dict[str, pd.DataFrame],
    primary_bench_df: pd.DataFrame | None,
    instruments_by_code: dict[str, InstrumentMeta],
    panel_total_scores: pd.DataFrame,
    start_date: str | None,
    end_date: str | None,
    top_k: int,
    min_cross_section: int,
    include_zoo: bool,
    config: AppConfig | None = None,
    pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
    pit_financials: list[dict[str, object]] | None = None,
    corporate_actions_by_code: dict[str, dict[str, Any]] | None = None,
    earnings_forecasts: list[Any] | None = None,
) -> tuple[list[FactorZooRow], dict[str, float], list[str]]:
    """Compute Barra CNE5 Top-K portfolio exposures and optionally scan all Zoo factors."""
    eq_items = [it for it in active_items if it.use_market_regime]
    if not eq_items:
        return [], {}, []

    built = build_panel(
        PanelSpec(
            items=eq_items,
            bars_by_code=bars_by_code,
            benchmark_df=primary_bench_df,
            instruments_by_code=instruments_by_code or None,
            config=config,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
            corporate_actions_by_code=corporate_actions_by_code,
            earnings_forecasts=earnings_forecasts,
        )
    )
    inputs = built.inputs
    valid_mask = built.valid_mask
    log_adv20 = built.log_adv20
    degraded_warnings = list(built.degraded_warnings)
    if inputs.close.empty:
        return [], {}, degraded_warnings

    all_dates = [str(d) for d in inputs.close.index]
    eval_dates = [
        d for d in all_dates if (not start_date or d >= start_date) and (not end_date or d <= end_date)
    ]
    if len(eval_dates) < 10:
        return [], {}, degraded_warnings

    ind_map = {c: m.industry for c, m in instruments_by_code.items() if m.industry}
    barra_names = ["barra_beta60", "barra_rstr120", "barra_hsigma60", "barra_cmra120", "barra_liq20"]
    scan_names = FACTOR_REGISTRY.all_names() if include_zoo else barra_names
    raw_panels = compute_factor_panels(inputs, names=scan_names)

    # 1. Barra CNE5 Top-K portfolio exposures (sampled every 5 trading days)
    barra_exposures: dict[str, float] = {}
    wk_dates = eval_dates[::5]
    eq_cols = [it.code for it in eq_items]
    aligned_scores = panel_total_scores.reindex(index=eval_dates, columns=eq_cols)
    for b_name in barra_names:
        if b_name not in raw_panels:
            continue
        b_z = normalize_cross_section_panel(
            raw_panels[b_name],
            valid_mask=valid_mask,
            log_adv20=None,
            industry_map=None,
            neutralize_strength=0.0,
        )
        exps: list[float] = []
        for dt in wk_dates:
            if dt not in aligned_scores.index or dt not in b_z.index:
                continue
            sc = aligned_scores.loc[dt].dropna()
            sc = sc[sc > 0.0]
            if len(sc) < 3:
                continue
            topk_codes = sc.nlargest(min(top_k, len(sc))).index
            vals = b_z.loc[dt, topk_codes].dropna()
            if not vals.empty:
                exps.append(float(vals.mean()))
        if exps:
            barra_exposures[b_name] = round(float(np.mean(exps)), 3)

    if not include_zoo:
        return [], barra_exposures, degraded_warnings

    # 2. Full Zoo factor screening at horizon=10 on weekly non-overlapping/overlapping grid
    horizon = 10
    fwd10 = (inputs.close.shift(-horizon) / inputs.close.replace(0.0, np.nan)) - 1.0
    fwd5_open = (inputs.open_.shift(-6) / inputs.open_.shift(-1).replace(0.0, np.nan)) - 1.0

    zoo_rows_raw: list[dict[str, object]] = []
    p_vals: list[float] = []
    for spec in FACTOR_REGISTRY.list_specs():
        raw_p = raw_panels.get(spec.name)
        if raw_p is None:
            continue
        # Raw cross-sectional IC on weekly dates (fast & clean)
        p_sub = raw_p.reindex(index=wk_dates).where(valid_mask.reindex(index=wk_dates))
        f_sub = fwd10.reindex(index=wk_dates)
        mask_r = p_sub.notna() & f_sub.notna()
        cnt_r = mask_r.sum(axis=1)
        raw_ics = (
            p_sub.where(mask_r).rank(axis=1).corrwith(f_sub.where(mask_r).rank(axis=1), axis=1)
        ).where(cnt_r >= min_cross_section).dropna().tolist()

        # Industry + log_adv20 neutralized IC
        neut_p = normalize_cross_section_panel(
            raw_p.reindex(index=wk_dates),
            valid_mask=valid_mask.reindex(index=wk_dates),
            log_adv20=log_adv20.reindex(index=wk_dates),
            industry_map=ind_map,
            neutralize_strength=1.0,
        )
        mask_n = neut_p.notna() & f_sub.notna()
        cnt_n = mask_n.sum(axis=1)
        neut_ics = (
            neut_p.where(mask_n).rank(axis=1).corrwith(f_sub.where(mask_n).rank(axis=1), axis=1)
        ).where(cnt_n >= min_cross_section).dropna().tolist()

        m_raw, _, _, t_raw, _ = _newey_west_stats(raw_ics, max_lags=1)
        m_neut, _, _, t_neut, _ = _newey_west_stats(neut_ics, max_lags=1)

        q_spreads: list[float] = []
        top_ex: list[float] = []
        retentions: list[float] = []
        prev_top: set[str] | None = None
        for dt in wk_dates:
            if dt not in neut_p.index or dt not in fwd5_open.index:
                continue
            s = neut_p.loc[dt].dropna()
            r = fwd5_open.loc[dt].reindex(s.index).dropna()
            s = s.reindex(r.index)
            if len(s) < max(6, min_cross_section):
                continue
            n_q = max(1, len(s) // 5)
            q_spreads.append(float(r.loc[s.nlargest(n_q).index].mean() - r.loc[s.nsmallest(n_q).index].mean()))
            tk = set(s.nlargest(min(top_k, len(s))).index.tolist())
            top_ex.append(float(r.loc[list(tk)].mean() - r.mean()))
            if prev_top is not None and tk:
                retentions.append(float(len(tk & prev_top)) / float(len(tk)))
            prev_top = tk

        p_val = _norm_two_sided_pvalue(t_neut if neut_ics else t_raw)
        p_vals.append(p_val)
        zoo_rows_raw.append(
            {
                "factor": spec.name,
                "source": spec.source,
                "family": spec.family,
                "status": spec.status,
                "horizon": horizon,
                "mean_rank_ic": round(m_raw, 4),
                "t_stat_nw": round(t_raw, 2),
                "neutralized_mean_rank_ic": round(m_neut, 4),
                "neutralized_t_stat_nw": round(t_neut, 2),
                "q5_minus_q1_ann": round(float(np.mean(q_spreads)) * 48.0 if q_spreads else 0.0, 4),
                "top_k_excess_ann": round(float(np.mean(top_ex)) * 48.0 if top_ex else 0.0, 4),
                "weekly_retention": round(float(np.mean(retentions)) if retentions else 0.0, 3),
                "description": spec.description,
            }
        )

    q_vals = _bh_fdr_q_values(p_vals)
    zoo_rows: list[FactorZooRow] = []
    for row_d, q_val in zip(zoo_rows_raw, q_vals):
        zoo_rows.append(FactorZooRow(**row_d, fdr_q_value=q_val))  # type: ignore[arg-type]
    zoo_rows.sort(key=lambda r: r.neutralized_t_stat_nw, reverse=True)
    return zoo_rows, barra_exposures, degraded_warnings


def run_factor_research(
    items: list[WatchlistItem],
    bars_by_code: dict[str, pd.DataFrame],
    benchmark_dfs: dict[str, pd.DataFrame],
    config: AppConfig,
    start_date: str | None = None,
    end_date: str | None = None,
    scoring_mode: str | None = None,
    horizons: tuple[int, ...] = (5, 10, 20),
    *,
    instruments_by_code: dict[str, InstrumentMeta] | None = None,
    fee_config: FeeConfig | None = None,
    min_cross_section: int = 4,
    top_k: int | None = None,
    decay_lags: tuple[int, ...] = (1, 3, 5, 10, 20),
    include_zoo: bool = False,
    pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
    pit_financials: list[dict[str, object]] | None = None,
    corporate_actions_by_code: dict[str, dict[str, Any]] | None = None,
    earnings_forecasts: list[Any] | None = None,
    data_audit_error_count: int | None = None,
) -> FactorLabResult:
    """Evaluate AlphaEngine factor families + optional classic Zoo scan with Newey-West HAC & FDR."""
    req_mode = scoring_mode or config.strategy.scoring_mode
    if ALPHA_MODEL_REGISTRY.has(req_mode) and ALPHA_MODEL_REGISTRY.get_spec(req_mode).supports_factor_lab:
        eff_scoring_mode = req_mode
    else:
        eff_scoring_mode = "alpha_static_pit"
    eff_config = config.resolve_effective_config(eff_scoring_mode)
    active_items = [it for it in items if it.enabled]
    min_bars = max(1, int(eff_config.strategy.min_history_bars))
    eff_fee_cfg = fee_config or FeeConfig()
    eff_top_k = max(1, int(top_k if top_k is not None else getattr(eff_config.strategy, "max_positions", 8)))
    all_fwd_lags = tuple(sorted(set(horizons) | set(decay_lags)))
    inst_map: dict[str, InstrumentMeta] = instruments_by_code or {}

    primary_bm_code = eff_config.market.benchmark_code
    primary_bench_df = benchmark_dfs.get(primary_bm_code)
    if (primary_bench_df is None or primary_bench_df.empty) and benchmark_dfs:
        primary_bench_df = next(iter(benchmark_dfs.values()))

    alpha_engine = AlphaEngine(eff_config)
    panel = alpha_engine.compute_panel_scores(
        items=active_items,
        bars_by_code=bars_by_code,
        benchmark_df=primary_bench_df,
        instruments_by_code=inst_map,
        scoring_mode=eff_scoring_mode,
        compute_barra=False,
        pit_snapshots=pit_snapshots,
        pit_financials=pit_financials,
        corporate_actions_by_code=corporate_actions_by_code,
        earnings_forecasts=earnings_forecasts,
    )

    records: list[dict[str, object]] = []
    for item in active_items:
        raw_df = bars_by_code.get(item.code)
        if raw_df is None or raw_df.empty or len(raw_df) < min_bars:
            continue

        df = raw_df.sort_values("trade_date").drop_duplicates("trade_date", keep="last").reset_index(drop=True)
        dates = df["trade_date"].astype(str).tolist()
        adj_closes = pd.to_numeric(df["adj_close"], errors="coerce").to_numpy(dtype=float)
        adj_opens = pd.to_numeric(df["adj_open"], errors="coerce").to_numpy(dtype=float)
        raw_closes = pd.to_numeric(df["raw_close"], errors="coerce").to_numpy(dtype=float)
        raw_opens = pd.to_numeric(df["raw_open"], errors="coerce").to_numpy(dtype=float)
        volumes = pd.to_numeric(df["volume"], errors="coerce").to_numpy(dtype=float)
        is_susp_arr = (
            df["is_suspended"].fillna(False).to_numpy(dtype=bool)
            if "is_suspended" in df.columns
            else np.zeros(len(df), dtype=bool)
        )
        amounts_s = pd.to_numeric(df.get("amount", pd.Series(0.0, index=df.index)), errors="coerce")
        adv20_arr = amounts_s.rolling(window=20, min_periods=5).mean().to_numpy(dtype=float)

        tq_s = panel.family_scores["trend_quality"].get(item.code, pd.Series(dtype=float)).reindex(dates).to_numpy(dtype=float)
        ts_s = panel.family_scores["tail_stability"].get(item.code, pd.Series(dtype=float)).reindex(dates).to_numpy(dtype=float)
        vp_s = panel.family_scores["volume_price_alpha"].get(item.code, pd.Series(dtype=float)).reindex(dates).to_numpy(dtype=float)
        pb_s = panel.family_scores["pullback_control"].get(item.code, pd.Series(dtype=float)).reindex(dates).to_numpy(dtype=float)
        tot_s = panel.total_scores.get(item.code, pd.Series(dtype=float)).reindex(dates).to_numpy(dtype=float)

        meta = inst_map.get(item.code)
        industry = meta.industry.strip() if (meta and meta.industry) else ""
        tick = meta.price_tick if (meta and meta.price_tick > 0) else infer_price_tick(item.asset_type)
        rt_cost = _round_trip_cost_rate(item, eff_fee_cfg, config)

        n_rows = len(df)
        for t in range(min_bars - 1, n_rows):
            td = dates[t]
            if start_date and td < start_date:
                continue
            if end_date and td > end_date:
                continue

            tot_val = float(tot_s[t]) if t < len(tot_s) and math.isfinite(tot_s[t]) else 0.0
            if tot_val <= 0.0:
                continue

            adv_val = float(adv20_arr[t]) if t < len(adv20_arr) and math.isfinite(adv20_arr[t]) else 0.0
            entry: dict[str, object] = {
                "code": item.code,
                "trade_date": td,
                "industry": industry,
                "log_adv20": math.log(max(adv_val, 1.0)) if adv_val > 0.0 else np.nan,
                "trend_quality_score": float(tq_s[t]) if math.isfinite(tq_s[t]) else 50.0,
                "tail_stability_score": float(ts_s[t]) if math.isfinite(ts_s[t]) else 50.0,
                "volume_price_score": float(vp_s[t]) if math.isfinite(vp_s[t]) else 50.0,
                "pullback_score": float(pb_s[t]) if math.isfinite(pb_s[t]) else 50.0,
                "total_score": tot_val,
            }

            c_t = float(adj_closes[t])
            for h in all_fwd_lags:
                fwd_val = np.nan
                if h > 0 and (t + h) < n_rows and c_t > 0.0 and math.isfinite(c_t):
                    c_th = float(adj_closes[t + h])
                    if c_th > 0.0 and math.isfinite(c_th):
                        fwd_val = (c_th / c_t) - 1.0
                entry[f"fwd_{h}"] = fwd_val

            entry_idx = t + 1
            can_enter_next_open = False
            o_entry = np.nan
            if entry_idx < n_rows:
                susp_in = bool(is_susp_arr[entry_idx]) or not (
                    math.isfinite(volumes[entry_idx]) and volumes[entry_idx] > 0.0
                )
                prev_rc = float(raw_closes[t])
                open_rc = float(raw_opens[entry_idx])
                up_px, _ = calc_limit_prices(prev_rc, item.limit_pct, item.asset_type)
                limit_up_open = up_px > 0.0 and open_rc >= up_px - tick - 1e-9
                o_entry = float(adj_opens[entry_idx])
                if not susp_in and not limit_up_open and math.isfinite(o_entry) and o_entry > 0.0:
                    can_enter_next_open = True

            for h in horizons:
                t_gross = np.nan
                t_net = np.nan
                t_ok: object = np.nan
                if h > 0 and (entry_idx + h) < n_rows:
                    t_ok = False
                    if can_enter_next_open:
                        exit_idx = None
                        for shift in range(4):
                            cand = entry_idx + h + shift
                            if cand >= n_rows:
                                break
                            susp_out = bool(is_susp_arr[cand]) or not (
                                math.isfinite(volumes[cand]) and volumes[cand] > 0.0
                            )
                            if susp_out:
                                continue
                            prev_out_rc = float(raw_closes[cand - 1])
                            open_out_rc = float(raw_opens[cand])
                            _, down_px = calc_limit_prices(prev_out_rc, item.limit_pct, item.asset_type)
                            limit_down_out = down_px > 0.0 and open_out_rc <= down_px + tick - 1e-9
                            if limit_down_out:
                                continue
                            if math.isfinite(adj_opens[cand]) and adj_opens[cand] > 0.0:
                                exit_idx = cand
                                break
                        if exit_idx is not None:
                            raw_gross = (float(adj_opens[exit_idx]) / o_entry) - 1.0
                            if math.isfinite(raw_gross):
                                t_gross = raw_gross
                                t_net = ((1.0 + raw_gross) * (1.0 - rt_cost)) - 1.0
                                t_ok = True
                entry[f"trad_gross_{h}"] = t_gross
                entry[f"trad_net_{h}"] = t_net
                entry[f"trad_ok_{h}"] = t_ok

            records.append(entry)

    if not records:
        primary_h = 10 if 10 in horizons else (int(horizons[0]) if horizons else 10)
        empty_l0 = evaluate_l0_gate(
            [],
            [],
            primary_horizon=primary_h,
            data_audit_error_count=data_audit_error_count,
            avg_cross_section=0.0,
        )
        return FactorLabResult(
            start_date=start_date or "",
            end_date=end_date or "",
            scoring_mode=eff_scoring_mode,
            symbol_count=len(active_items),
            sample_days=0,
            l0_gate=empty_l0,
            verdict=empty_l0.summary,
            notes=["样本期内无满足最小历史长度的有效评分观测"],
        )

    obs_df = pd.DataFrame(records).sort_values(["trade_date", "code"], kind="mergesort").reset_index(drop=True)
    obs_df = _compute_neutralized_obs(obs_df)
    notes: list[str] = []

    factor_metrics: list[FactorMetricRow] = []
    insufficient_any = False
    for factor in EVAL_FACTORS:
        n_col = f"{factor}_neutral"
        for h in horizons:
            fwd_col = f"fwd_{h}"
            valid = obs_df[["trade_date", factor, fwd_col]].dropna()
            daily_ics: list[float] = []
            if not valid.empty:
                for _, grp in valid.groupby("trade_date", sort=True):
                    if len(grp) >= min_cross_section:
                        ic = _spearman_corr(grp[factor], grp[fwd_col])
                        if ic is not None:
                            daily_ics.append(ic)

            neut_daily_ics: list[float] = []
            if n_col in obs_df.columns:
                n_valid = obs_df[["trade_date", n_col, fwd_col]].dropna()
                if not n_valid.empty:
                    for _, grp in n_valid.groupby("trade_date", sort=True):
                        if len(grp) >= min_cross_section:
                            nic = _spearman_corr(grp[n_col], grp[fwd_col])
                            if nic is not None:
                                neut_daily_ics.append(nic)

            if daily_ics:
                n_days = len(daily_ics)
                mean_ic = float(np.mean(daily_ics))
                ic_std = float(np.std(daily_ics, ddof=1)) if n_days >= 2 else 0.0
                icir = (mean_ic / ic_std) if ic_std > 1e-12 else 0.0
                pos_rate = float(np.mean([1.0 if v > 0.0 else 0.0 for v in daily_ics]))
                _, _, icir_nw, t_nw, used_lags = _newey_west_stats(daily_ics, max_lags=max(0, h - 1))

                n_mean: float | None = None
                n_t_nw: float | None = None
                n_icir_nw: float | None = None
                if neut_daily_ics:
                    nm, _, n_icir, n_t, _ = _newey_west_stats(neut_daily_ics, max_lags=max(0, h - 1))
                    n_mean = round(nm, 6)
                    n_t_nw = round(n_t, 3)
                    n_icir_nw = round(n_icir, 4)

                factor_metrics.append(
                    FactorMetricRow(
                        factor=factor,
                        horizon=int(h),
                        mean_rank_ic=round(mean_ic, 6),
                        ic_std=round(ic_std, 6),
                        icir=round(icir, 4),
                        ic_positive_rate=round(pos_rate, 4),
                        sample_days=n_days,
                        t_stat_nw=round(t_nw, 3),
                        icir_nw=round(icir_nw, 4),
                        nw_lags=used_lags,
                        valid_cross_section_days=n_days,
                        insufficient_cross_section=False,
                        neutralized_mean_rank_ic=n_mean,
                        neutralized_t_stat_nw=n_t_nw,
                        neutralized_icir_nw=n_icir_nw,
                    )
                )
            else:
                insufficient_any = True
                factor_metrics.append(
                    FactorMetricRow(
                        factor=factor,
                        horizon=int(h),
                        mean_rank_ic=0.0,
                        ic_std=0.0,
                        icir=0.0,
                        ic_positive_rate=0.0,
                        sample_days=0,
                        t_stat_nw=0.0,
                        icir_nw=0.0,
                        nw_lags=0,
                        valid_cross_section_days=0,
                        insufficient_cross_section=True,
                        neutralized_mean_rank_ic=None,
                        neutralized_t_stat_nw=None,
                        neutralized_icir_nw=None,
                    )
                )

    if insufficient_any:
        notes.append(
            f"部分因子/周期有效截面日数不足（每日需 >= {min_cross_section} 只标的），"
            "已按统计规范禁止静默回退全样本 Pooled IC，请扩大自选池后重新检验。"
        )

    factor_correlation: dict[str, dict[str, float]] = {}
    for f1 in CORE_FACTORS:
        factor_correlation[f1] = {}
        for f2 in CORE_FACTORS:
            if f1 == f2:
                factor_correlation[f1][f2] = 1.0
            else:
                c = _spearman_corr(obs_df[f1], obs_df[f2])
                factor_correlation[f1][f2] = round(c, 4) if c is not None else 0.0

    quantile_returns: dict[int, dict[str, float]] = {}
    tradable_quantile_returns: dict[int, dict[str, float]] = {}
    long_only_head: list[LongOnlyHeadBucket] = []
    used_sparse_tertile = False
    for h in horizons:
        q_dict, sparse_flag = _compute_tertile_returns(obs_df, f"fwd_{h}")
        quantile_returns[int(h)] = q_dict
        if sparse_flag:
            used_sparse_tertile = True
        tradable_quantile_returns[int(h)] = _compute_tradable_layer_summary(
            obs_df,
            score_col="total_score",
            gross_col=f"trad_gross_{h}",
            net_col=f"trad_net_{h}",
            tradable_col=f"trad_ok_{h}",
            top_k=eff_top_k,
        )
        hyst_exit_pct = (
            float(getattr(eff_config.strategy, "exit_rank_pct", None) or 0.20)
            if bool(getattr(eff_config.strategy, "enable_rank_hysteresis", True))
            else None
        )
        long_only_head.extend(
            _compute_long_only_head_buckets(
                obs_df,
                score_col="total_score",
                gross_col=f"trad_gross_{h}",
                net_col=f"trad_net_{h}",
                tradable_col=f"trad_ok_{h}",
                horizon=int(h),
                top_k=eff_top_k,
                adjust_for_turnover=True,
                hysteresis_exit_pct=hyst_exit_pct,
            )
        )

    if used_sparse_tertile:
        notes.append("部分日期截面标的数量 < 3，已跳过稀疏截面分位计算")

    factor_quantile_summary: dict[str, dict[int, dict[str, float]]] = {}
    for factor in EVAL_FACTORS:
        factor_quantile_summary[factor] = {}
        for h in horizons:
            gq, _ = _compute_tertile_returns(obs_df, f"fwd_{h}", score_col=factor)
            tq = _compute_tradable_layer_summary(
                obs_df,
                score_col=factor,
                gross_col=f"trad_gross_{h}",
                net_col=f"trad_net_{h}",
                tradable_col=f"trad_ok_{h}",
                top_k=eff_top_k,
            )
            factor_quantile_summary[factor][int(h)] = {
                "Q1_gross": gq["Q1_low"],
                "Q3_gross": gq["Q3_high"],
                "spread_gross": gq["spread_high_minus_low"],
                "Q1_net": tq["Q1_low_net"],
                "Q3_net": tq["Q3_high_net"],
                "spread_net": tq["spread_net"],
                "top_10pct_net": tq["top_10pct_net"],
            }

    ic_decay: dict[str, dict[int, float]] = {}
    for factor in EVAL_FACTORS:
        ic_decay[factor] = {}
        for lag in decay_lags:
            fcol = f"fwd_{lag}"
            if fcol not in obs_df.columns:
                continue
            valid = obs_df[["trade_date", factor, fcol]].dropna()
            lag_ics: list[float] = []
            for _, grp in valid.groupby("trade_date", sort=True):
                if len(grp) >= min_cross_section:
                    ic = _spearman_corr(grp[factor], grp[fcol])
                    if ic is not None:
                        lag_ics.append(ic)
            ic_decay[factor][int(lag)] = round(float(np.mean(lag_ics)) if lag_ics else 0.0, 6)

    factor_turnover = _compute_factor_turnover(obs_df, top_k=eff_top_k)

    zoo_metrics, barra_exposures, panel_degraded_warnings = _evaluate_zoo_and_barra(
        active_items=active_items,
        bars_by_code=bars_by_code,
        primary_bench_df=primary_bench_df,
        instruments_by_code=inst_map,
        panel_total_scores=panel.total_scores,
        start_date=start_date,
        end_date=end_date,
        top_k=eff_top_k,
        min_cross_section=min_cross_section,
        include_zoo=include_zoo,
        config=eff_config,
        pit_snapshots=pit_snapshots,
        pit_financials=pit_financials,
        corporate_actions_by_code=corporate_actions_by_code,
        earnings_forecasts=earnings_forecasts,
    )
    for w_msg in panel_degraded_warnings:
        if w_msg not in notes:
            notes.append(w_msg)

    total_10d = next((m for m in factor_metrics if m.factor == "total_score" and m.horizon == 10), None)
    if total_10d is None and factor_metrics:
        total_10d = next((m for m in factor_metrics if m.factor == "total_score"), factor_metrics[-1])
    if total_10d is None or total_10d.insufficient_cross_section:
        verdict = "截面样本不足（需>=4只且建议300-500池子），暂无法判定统计显著性"
    else:
        tq_h = tradable_quantile_returns.get(total_10d.horizon, {})
        spread_net = float(tq_h.get("spread_net", 0.0))
        top_net = float(tq_h.get("top_10pct_net", 0.0))
        neut_ic = total_10d.neutralized_mean_rank_ic
        neut_t = total_10d.neutralized_t_stat_nw
        if (
            total_10d.t_stat_nw >= 1.96
            and spread_net > 0.0
            and (neut_ic is None or neut_ic > 0.0)
        ):
            verdict = (
                f"AlphaEngine 通过检验：{total_10d.horizon}D RankIC={total_10d.mean_rank_ic:+.4f} "
                f"(t_NW={total_10d.t_stat_nw:+.2f}), 中性化IC={neut_ic:+.4f} (t_NW={neut_t:+.2f}), "
                f"扣费Q3-Q1={spread_net:+.2%}, Top10%净收益={top_net:+.2%}"
            )
        else:
            verdict = (
                f"提示：当前区间 {total_10d.horizon}D t_NW={total_10d.t_stat_nw:+.2f}, "
                f"中性化IC={f'{neut_ic:+.4f}' if neut_ic is not None else '-'}, "
                f"扣费多空差={spread_net:+.2%}，请结合周频 Walk-Forward 验证评估"
            )

    avg_cross_section = float(obs_df.groupby("trade_date")["code"].nunique().mean())
    primary_h = 10 if 10 in horizons else (int(horizons[0]) if horizons else 10)
    l0_gate = evaluate_l0_gate(
        factor_metrics,
        long_only_head,
        primary_horizon=primary_h,
        data_audit_error_count=data_audit_error_count,
        avg_cross_section=avg_cross_section,
    )

    res_start = start_date or str(obs_df["trade_date"].min())
    res_end = end_date or str(obs_df["trade_date"].max())
    return FactorLabResult(
        start_date=res_start,
        end_date=res_end,
        scoring_mode=eff_scoring_mode,
        symbol_count=int(obs_df["code"].nunique()),
        sample_days=int(obs_df["trade_date"].nunique()),
        factor_metrics=factor_metrics,
        factor_correlation=factor_correlation,
        quantile_returns=quantile_returns,
        tradable_quantile_returns=tradable_quantile_returns,
        factor_quantile_summary=factor_quantile_summary,
        ic_decay=ic_decay,
        factor_turnover=factor_turnover,
        zoo_metrics=zoo_metrics,
        barra_exposures=barra_exposures,
        long_only_head=long_only_head,
        l0_gate=l0_gate,
        verdict=verdict,
        notes=notes,
    )
