"""Core（大类风险平价）+ Satellite（动量轮动）+ DualEngineCombiner（顶层合并与风控）。"""

from __future__ import annotations

from dataclasses import dataclass, field
import math

import numpy as np
import pandas as pd

from etf_quant.config import EtfStrategyConfig
from etf_quant.data import MarketDataBundle
from etf_quant.indicators import (
    TRADING_DAYS_PER_YEAR,
    annualized_volatility,
    annualized_volatility_arr,
    atr_pct,
    ewma_volatility_arr,
    ewma_yang_zhang_volatility_arr,
    momentum_score,
    momentum_score_arr,
    solve_erc_weights,
    solve_inv_var_weights,
    solve_ivw_weights,
    volatility_percentile,
    volatility_percentile_from_rvol,
    volume_price_flow_arr,
    volume_price_flow_factor,
)


def _is_period_end(dates: list[str], idx: int, freq: str) -> bool:
    """判断 idx 是否为当月/当季最后一个交易日（次日即为新周期首日）。"""
    if idx < 0 or idx >= len(dates):
        return False
    cur = pd.Timestamp(dates[idx])
    if idx == len(dates) - 1:
        # On the latest available trading day (e.g. live signal), check if next business day crosses period
        nxt = cur + pd.tseries.offsets.BDay(1)
    else:
        nxt = pd.Timestamp(dates[idx + 1])

    if freq == "monthly":
        return (cur.year, cur.month) != (nxt.year, nxt.month)
    if freq == "quarterly":
        return (cur.year, (cur.month - 1) // 3) != (nxt.year, (nxt.month - 1) // 3)
    raise ValueError(f"Unsupported period freq: {freq}")


def _is_week_rebalance_day(dates: list[str], idx: int, target_weekday: int = 4) -> bool:
    """判断 idx 是否为本周计划算信号日（支持节假日顺延至本周最后一个交易日）。"""
    if idx < 0 or idx >= len(dates):
        return False
    cur = pd.Timestamp(dates[idx])
    if idx == len(dates) - 1:
        return cur.weekday() >= target_weekday
    nxt = pd.Timestamp(dates[idx + 1])
    # Same ISO week?
    same_week = cur.isocalendar()[:2] == nxt.isocalendar()[:2]
    if not same_week:
        return True
    # Trigger on exact target_weekday only if next day is still same week and target_weekday < 4
    if target_weekday < 4 and cur.weekday() == target_weekday:
        return True
    return False


@dataclass
class EngineDecision:
    weights: dict[str, float]
    rebalanced: bool
    reason: str
    diagnostics: dict[str, object] = field(default_factory=dict)


class CoreRiskParityEngine:
    """子引擎 A：大类资产风险平价 / 波动率倒数定权。"""

    def __init__(self, cfg: EtfStrategyConfig) -> None:
        self.cfg = cfg
        self.core_cfg = cfg.core
        self._last_weights: dict[str, float] = {}

    def reset(self) -> None:
        self._last_weights = {}

    def _risk_budgets(self, eligible_codes: list[str]) -> dict[str, float]:
        budgets = {c: 1.0 for c in eligible_codes}
        if self.core_cfg.cn_equity_mode == "split_50_50":
            c1 = self.core_cfg.cn_hs300_code
            c2 = self.core_cfg.cn_dividend_code
            if c1 in budgets and c2 in budgets:
                budgets[c1] = 0.5
                budgets[c2] = 0.5
        return budgets

    def _estimate_core_vol(self, data: MarketDataBundle, date_idx: int, code: str) -> float | None:
        clean_c = data.get_clean_close_prefix(date_idx, code)
        if clean_c is None:
            return None
        return annualized_volatility_arr(clean_c, self.core_cfg.vol_window)

    def _core_diagnostics(self, vols: dict[str, float]) -> dict[str, object]:
        return {"vols": vols}

    def compute_target_weights(
        self,
        data: MarketDataBundle,
        date_idx: int,
        current_core_weights: dict[str, float] | None = None,
        force: bool = False,
        min_effective_deadband: float | None = None,
    ) -> EngineDecision:
        if not self.core_cfg.enabled:
            return EngineDecision(weights={}, rebalanced=False, reason="core_disabled")

        is_first = not self._last_weights
        is_sched = data.is_period_end(date_idx, self.core_cfg.rebalance_freq)
        if not (force or is_first or is_sched):
            return EngineDecision(
                weights=dict(self._last_weights),
                rebalanced=False,
                reason="hold_between_periods",
            )

        min_days = max(self.cfg.portfolio.min_listing_days, self.core_cfg.vol_window + 1)
        candidates = [
            c
            for c in self.core_cfg.active_codes()
            if data.is_eligible_pit(date_idx, c, min_listing_days=min_days)
        ]
        if not candidates:
            return EngineDecision(
                weights=dict(self._last_weights),
                rebalanced=False,
                reason="no_eligible_core_assets",
            )

        budgets = self._risk_budgets(candidates)
        caps: dict[str, float] = {}
        if self.core_cfg.max_asset_weight is not None:
            for c in candidates:
                caps[c] = float(self.core_cfg.max_asset_weight)
        if self.core_cfg.bond_weight_cap is not None and self.core_cfg.bond_code in candidates:
            b_cap = float(self.core_cfg.bond_weight_cap)
            caps[self.core_cfg.bond_code] = (
                min(caps[self.core_cfg.bond_code], b_cap)
                if self.core_cfg.bond_code in caps
                else b_cap
            )

        vols: dict[str, float] = {}
        for code in candidates:
            vol = self._estimate_core_vol(data, date_idx, code)
            if vol is not None and math.isfinite(vol) and vol > 0.0:
                vols[code] = vol

        valid_codes = [c for c in candidates if c in vols]
        if not valid_codes:
            return EngineDecision(
                weights=dict(self._last_weights),
                rebalanced=False,
                reason="insufficient_vol_history",
            )

        if self.core_cfg.weighting_method == "erc":
            hist_slice = data.adj_close.iloc[: date_idx + 1]
            rets = (
                hist_slice[valid_codes]
                .iloc[-(self.core_cfg.vol_window + 1) :]
                .pct_change()
                .dropna(how="any")
            )
            target = solve_erc_weights(rets, caps=caps, risk_budgets=budgets)
        elif self.core_cfg.weighting_method == "inv_var":
            target = solve_inv_var_weights(vols, caps=caps, risk_budgets=budgets)
        else:
            target = solve_ivw_weights(vols, caps=caps, risk_budgets=budgets)

        # Drift deadband check (only when already holding and not forced)
        eff_deadband = max(
            float(self.core_cfg.drift_deadband),
            float(min_effective_deadband or 0.0),
        )
        if not force and not is_first and current_core_weights:
            all_keys = set(target.keys()) | set(current_core_weights.keys())
            max_drift = max(
                abs(target.get(k, 0.0) - current_core_weights.get(k, 0.0)) for k in all_keys
            )
            if max_drift < eff_deadband:
                return EngineDecision(
                    weights=dict(self._last_weights),
                    rebalanced=False,
                    reason=f"within_deadband(max_drift={max_drift:.4f}<{eff_deadband:.4f})",
                    diagnostics={
                        "vols": vols,
                        "candidate_target": target,
                        "effective_deadband": eff_deadband,
                    },
                )

        self._last_weights = dict(target)
        return EngineDecision(
            weights=dict(target),
            rebalanced=True,
            reason="initial_build" if is_first else "scheduled_rebalance",
            diagnostics=self._core_diagnostics(vols),
        )


@dataclass
class SatelliteState:
    held_risk_codes: list[str] = field(default_factory=list)
    entry_idx_by_code: dict[str, int] = field(default_factory=dict)
    entry_price_by_code: dict[str, float] = field(default_factory=dict)
    entry_atr_by_code: dict[str, float] = field(default_factory=dict)
    last_rebalance_idx: int | None = None
    last_weights: dict[str, float] = field(default_factory=dict)
    week_counter: int = 0


class SatelliteMomentumEngine:
    """子引擎 B：动量轮动 + 绝对趋势避险 + 高相关去重 + 防抖与日频触发式控制。"""

    def __init__(self, cfg: EtfStrategyConfig) -> None:
        self.cfg = cfg
        self.sat_cfg = cfg.satellite
        self.state = SatelliteState()

    def reset(self) -> None:
        self.state = SatelliteState()

    def _defensive_target_code(
        self,
        data: MarketDataBundle,
        date_idx: int,
    ) -> str | None:
        """确定空仓/防御资金去处（默认直接留作现金；可选 bond_trend 切国债趋势）。"""
        min_days = self.cfg.portfolio.min_listing_days
        bond_code = self.sat_cfg.bond_etf_code

        if self.sat_cfg.defensive_mode == "bond_trend" and data.is_eligible_pit(
            date_idx, bond_code, min_listing_days=max(min_days, self.sat_cfg.ma_window)
        ):
            clean_c = data.get_clean_close_prefix(date_idx, bond_code)
            if clean_c is not None and len(clean_c) >= self.sat_cfg.ma_window:
                ma_val = float(np.mean(clean_c[-self.sat_cfg.ma_window :]))
                if float(clean_c[-1]) > ma_val:
                    return bond_code

        return None

    def _evaluate_pool(
        self,
        data: MarketDataBundle,
        date_idx: int,
        min_adv20: float | None = None,
    ) -> tuple[dict[str, float], dict[str, bool], dict[str, bool], dict[str, float]]:
        """计算池内每只 PIT 合格 ETF 的得分、趋势通过标记、新开仓风控标记与波动率。"""
        pool_codes = self.cfg.satellite_pool_codes()
        min_days = max(
            self.cfg.portfolio.min_listing_days,
            self.sat_cfg.lookback_days + 1,
            self.sat_cfg.ma_window,
            61 if self.sat_cfg.score_method == "composite_20_60" else 0,
        )
        adv_floor = self.sat_cfg.min_adv20_backtest if min_adv20 is None else float(min_adv20)
        amt_np = data._amount_np
        code_to_idx = data._code_to_idx

        raw_mom: dict[str, float] = {}
        raw_vp: dict[str, float] = {}
        trend_ok: dict[str, bool] = {}
        entry_ok: dict[str, bool] = {}
        vols: dict[str, float] = {}

        score_method = self.sat_cfg.score_method
        lookback = self.sat_cfg.lookback_days
        vol_win = self.sat_cfg.vol_window
        ma_win = self.sat_cfg.ma_window
        tf_mode = self.sat_cfg.trend_filter
        max_5d_cap = self.sat_cfg.max_5d_return_cap
        vp_cap = self.sat_cfg.vol_percentile_cap
        vol_factor_mode = self.sat_cfg.volume_factor

        for code in pool_codes:
            if not data.is_eligible_pit(date_idx, code, min_listing_days=min_days):
                continue
            clean_c = data.get_clean_close_prefix(date_idx, code)
            if clean_c is None or len(clean_c) == 0:
                continue
            sc = momentum_score_arr(
                clean_c,
                method=score_method,
                lookback_days=lookback,
            )
            if sc is None or not math.isfinite(sc):
                continue
            raw_mom[code] = sc

            vol = annualized_volatility_arr(clean_c, vol_win)
            if vol is not None:
                vols[code] = vol

            # Trend filter
            if tf_mode == "none":
                t_ok = True
            elif tf_mode == "score_only":
                t_ok = sc > 0.0
            else:
                ma_val = float(np.mean(clean_c[-ma_win:]))
                t_ok = (sc > 0.0) and (float(clean_c[-1]) > ma_val)

            # Liquidity gate for new entries
            liq_ok = True
            if adv_floor > 0.0:
                col_i = code_to_idx.get(code)
                if col_i is not None:
                    start_i = max(0, date_idx - 19)
                    adv_slice = amt_np[start_i : date_idx + 1, col_i]
                    adv20 = float(np.nanmean(adv_slice)) if len(adv_slice) > 0 else 0.0
                    liq_ok = math.isfinite(adv20) and adv20 >= adv_floor

            # New-entry extra overheat / vol-spike brakes
            e_ok = t_ok and liq_ok
            if e_ok and max_5d_cap is not None and len(clean_c) >= 6:
                ret_5d = float(clean_c[-1]) / float(clean_c[-6]) - 1.0
                if ret_5d > max_5d_cap:
                    e_ok = False
            if e_ok and vp_cap is not None:
                rvol_prefix = data.get_clean_rolling_vol_prefix(date_idx, code, vol_win)
                vp = volatility_percentile_from_rvol(
                    rvol_prefix,
                    n_clean_prices=len(clean_c),
                    vol_window=vol_win,
                )
                if vp is not None and vp > vp_cap:
                    e_ok = False

            # Optional volume-price confirmation factor
            if vol_factor_mode != "none":
                ca_pair = data.get_clean_ca_prefix(date_idx, code)
                if ca_pair is not None:
                    vf = volume_price_flow_arr(
                        ca_pair[0],
                        ca_pair[1],
                        window=lookback,
                        mode=vol_factor_mode,
                    )
                    if vf is not None and math.isfinite(vf):
                        raw_vp[code] = vf

            trend_ok[code] = t_ok
            entry_ok[code] = e_ok

        # Blend momentum with volume-price factor via cross-sectional Z-score when enabled
        scores: dict[str, float] = dict(raw_mom)
        if (
            self.sat_cfg.volume_factor != "none"
            and self.sat_cfg.volume_factor_weight > 0.0
            and len(raw_mom) >= 3
            and len(raw_vp) >= 3
        ):
            common = [c for c in raw_mom if c in raw_vp]
            if len(common) >= 3:
                m_arr = np.array([raw_mom[c] for c in common], dtype=float)
                v_arr = np.array([raw_vp[c] for c in common], dtype=float)
                m_sd = float(np.std(m_arr))
                v_sd = float(np.std(v_arr))
                if m_sd > 1e-8 and v_sd > 1e-8:
                    m_mu = float(np.mean(m_arr))
                    v_mu = float(np.mean(v_arr))
                    w_v = float(self.sat_cfg.volume_factor_weight)
                    w_m = 1.0 - w_v
                    for c in common:
                        scores[c] = w_m * ((raw_mom[c] - m_mu) / m_sd) + w_v * ((raw_vp[c] - v_mu) / v_sd)

        return scores, trend_ok, entry_ok, vols

    def _is_too_correlated(
        self,
        data: MarketDataBundle,
        date_idx: int,
        candidate: str,
        selected: list[str],
    ) -> bool:
        if not selected or self.sat_cfg.corr_threshold >= 1.0:
            return False
        window = self.sat_cfg.corr_lookback
        c_idx = data._code_to_idx.get(candidate)
        if c_idx is None:
            return False
        sel_indices = [data._code_to_idx[s] for s in selected if s in data._code_to_idx]
        if not sel_indices:
            return False
        col_indices = [c_idx, *sel_indices]
        sub = data._adj_close_np[max(0, date_idx - window) : date_idx + 1, col_indices]
        if len(sub) < 2:
            return False
        # Exact match with pandas sub.pct_change().dropna(how="any")
        prev = sub[:-1]
        nxt = sub[1:]
        valid = np.all((~np.isnan(prev)) & (~np.isnan(nxt)) & (prev != 0.0), axis=1)
        n_valid = int(np.sum(valid))
        if n_valid < max(15, window // 3):
            return False
        rets = nxt[valid] / prev[valid] - 1.0
        cand_r = rets[:, 0]
        cand_c = cand_r - float(np.mean(cand_r))
        cand_norm = math.sqrt(float(np.dot(cand_c, cand_c)))
        if cand_norm <= 1e-15:
            return False
        thresh = self.sat_cfg.corr_threshold
        for j in range(1, rets.shape[1]):
            other_r = rets[:, j]
            other_c = other_r - float(np.mean(other_r))
            other_norm = math.sqrt(float(np.dot(other_c, other_c)))
            if other_norm <= 1e-15:
                continue
            corr = float(np.dot(cand_c, other_c)) / (cand_norm * other_norm)
            if math.isfinite(corr) and corr > thresh:
                return True
        return False

    def _is_atr_stopped(self, data: MarketDataBundle, date_idx: int, code: str) -> bool:
        mult = self.cfg.portfolio.atr_stop_mult
        if mult is None:
            return False
        entry_px = self.state.entry_price_by_code.get(code)
        entry_atr = self.state.entry_atr_by_code.get(code)
        col_i = data._code_to_idx.get(code)
        if not entry_px or not entry_atr or col_i is None:
            return False
        cur_px = float(data._adj_close_np[date_idx, col_i])
        if not math.isfinite(cur_px):
            return False
        return (cur_px / entry_px - 1.0) <= -(mult * entry_atr)

    def _check_schedule_only(self, data: MarketDataBundle, date_idx: int) -> tuple[bool, str]:
        """Fast schedule check for non-daily_trigger modes before evaluating pool factors."""
        if self.state.last_rebalance_idx is None:
            return True, "initial_build"
        if self.cfg.portfolio.atr_stop_mult is not None:
            for code in self.state.held_risk_codes:
                if self._is_atr_stopped(data, date_idx, code):
                    return True, f"atr_stop({code})"
        freq = self.sat_cfg.rebalance_freq
        if freq == "every_2d":
            if date_idx - self.state.last_rebalance_idx >= 2:
                return True, "every_2d_schedule"
            return False, "hold_every_2d"
        if freq == "weekly":
            if data.is_week_rebalance_day(date_idx, self.sat_cfg.rebalance_weekday):
                return True, "weekly_schedule"
            return False, "hold_weekly"
        if freq == "biweekly":
            if data.is_week_rebalance_day(date_idx, self.sat_cfg.rebalance_weekday):
                self.state.week_counter += 1
                if self.state.week_counter % 2 == 1:
                    return True, "biweekly_schedule"
            return False, "hold_biweekly"
        if freq == "monthly":
            if data.is_period_end(date_idx, "monthly"):
                return True, "monthly_schedule"
            return False, "hold_monthly"
        raise ValueError(f"Unsupported satellite rebalance_freq: {freq}")

    def _should_evaluate_today(
        self,
        data: MarketDataBundle,
        date_idx: int,
        trend_ok: dict[str, bool],
        entry_ok: dict[str, bool],
    ) -> tuple[bool, str]:
        if self.state.last_rebalance_idx is None:
            return True, "initial_build"

        # Optional wide ATR stop check on any trading day
        if self.cfg.portfolio.atr_stop_mult is not None:
            for code in self.state.held_risk_codes:
                if self._is_atr_stopped(data, date_idx, code):
                    return True, f"atr_stop({code})"

        freq = self.sat_cfg.rebalance_freq
        if freq == "daily_trigger":
            # 1) Immediate risk-off if any held asset breaks trend
            broken = [c for c in self.state.held_risk_codes if not trend_ok.get(c, False)]
            if broken:
                return True, f"daily_trend_break({','.join(broken)})"
            # 2) Symmetric re-entry if holding fewer than top_k and eligible assets exist
            if (
                self.sat_cfg.symmetric_reentry
                and len(self.state.held_risk_codes) < self.sat_cfg.top_k
                and any(entry_ok.values())
            ):
                return True, "daily_symmetric_reentry"
            # 3) Normal rotation check (respecting min_holding_days inside selection)
            return True, "daily_trigger_check"

        return self._check_schedule_only(data, date_idx)

    def compute_target_weights(
        self,
        data: MarketDataBundle,
        date_idx: int,
        force: bool = False,
        min_adv20: float | None = None,
    ) -> EngineDecision:
        if not self.sat_cfg.enabled:
            return EngineDecision(weights={}, rebalanced=False, reason="satellite_disabled")

        # P0-1 short-circuit: skip expensive pool factor computation on non-rebalance days
        if not force and self.sat_cfg.rebalance_freq != "daily_trigger":
            should_eval, reason = self._check_schedule_only(data, date_idx)
            if not should_eval:
                return EngineDecision(
                    weights=dict(self.state.last_weights),
                    rebalanced=False,
                    reason=reason,
                    diagnostics={},
                )
            scores, trend_ok, entry_ok, vols = self._evaluate_pool(
                data, date_idx, min_adv20=min_adv20
            )
        else:
            scores, trend_ok, entry_ok, vols = self._evaluate_pool(
                data, date_idx, min_adv20=min_adv20
            )
            should_eval, reason = (
                (True, "forced")
                if force
                else self._should_evaluate_today(data, date_idx, trend_ok, entry_ok)
            )
            if not should_eval:
                return EngineDecision(
                    weights=dict(self.state.last_weights),
                    rebalanced=False,
                    reason=reason,
                    diagnostics={"scores": scores},
                )

        # Rank all trend-passing assets descending by score
        ranked_trend = sorted(
            [c for c, ok in trend_ok.items() if ok],
            key=lambda c: scores[c],
            reverse=True,
        )
        rank_map = {c: i + 1 for i, c in enumerate(ranked_trend)}
        top_k = self.sat_cfg.top_k

        # Step 1: Decide which existing risk holdings to retain
        retained: list[str] = []
        for code in self.state.held_risk_codes:
            if not trend_ok.get(code, False):
                continue
            if self._is_atr_stopped(data, date_idx, code):
                continue

            held_days = date_idx - self.state.entry_idx_by_code.get(code, date_idx)
            # Enforce min_holding_days unless trend broke (already checked above)
            if held_days < self.sat_cfg.min_holding_days:
                retained.append(code)
                continue

            r = rank_map.get(code, 999)
            if self.sat_cfg.hysteresis_mode == "none":
                if r <= top_k:
                    retained.append(code)
            elif self.sat_cfg.hysteresis_mode == "rank":
                if r <= max(top_k, self.sat_cfg.exit_rank):
                    retained.append(code)
            elif self.sat_cfg.hysteresis_mode == "score_margin":
                # Keep unless the best non-held candidate beats it by >= score_margin
                non_held = [c for c in ranked_trend if c not in self.state.held_risk_codes and entry_ok.get(c, False)]
                best_challenger = scores[non_held[0]] if non_held else -math.inf
                if r <= top_k or (best_challenger - scores[code]) < self.sat_cfg.score_margin:
                    retained.append(code)

        # Keep highest-ranked retained holdings if somehow > top_k
        retained = sorted(retained, key=lambda c: scores.get(c, -math.inf), reverse=True)[:top_k]

        # Step 2: Fill remaining slots from ranked entry-eligible candidates with correlation dedup
        selected = list(retained)
        for cand in ranked_trend:
            if len(selected) >= top_k:
                break
            if cand in selected or not entry_ok.get(cand, False):
                continue
            if self._is_too_correlated(data, date_idx, cand, selected):
                continue
            selected.append(cand)

        # Step 3: Allocate weights (each selected risk slot carries 1/top_k budget; empty slots -> defensive)
        risk_total_weight = len(selected) / float(top_k)
        defensive_weight = max(0.0, 1.0 - risk_total_weight)

        weights: dict[str, float] = {}
        if selected:
            if self.sat_cfg.weighting_method == "ivw":
                sel_vols = {c: vols.get(c, 0.20) for c in selected}
                rel_w = solve_ivw_weights(sel_vols)
            else:
                rel_w = {c: 1.0 / len(selected) for c in selected}
            for c, w in rel_w.items():
                weights[c] = w * risk_total_weight

        if defensive_weight > 1e-9:
            def_code = self._defensive_target_code(data, date_idx)
            if def_code is not None:
                weights[def_code] = weights.get(def_code, 0.0) + defensive_weight
            # else leave unallocated (held as cash)

        # Determine whether actual target holdings changed
        prev_w = self.state.last_weights
        all_keys = set(prev_w.keys()) | set(weights.keys())
        changed = any(abs(prev_w.get(k, 0.0) - weights.get(k, 0.0)) > 1e-6 for k in all_keys)

        # Update state entry timestamps for newly added risk holdings
        new_entry_idx: dict[str, int] = {}
        new_entry_px: dict[str, float] = {}
        new_entry_atr: dict[str, float] = {}
        for code in selected:
            if code in self.state.entry_idx_by_code:
                new_entry_idx[code] = self.state.entry_idx_by_code[code]
                new_entry_px[code] = self.state.entry_price_by_code[code]
                new_entry_atr[code] = self.state.entry_atr_by_code[code]
            else:
                new_entry_idx[code] = date_idx
                col_i = data._code_to_idx[code]
                new_entry_px[code] = float(data._adj_close_np[date_idx, col_i])
                if self.cfg.portfolio.atr_stop_mult is not None:
                    a_val = atr_pct(
                        data.adj_high[code].iloc[: date_idx + 1],
                        data.adj_low[code].iloc[: date_idx + 1],
                        data.adj_close[code].iloc[: date_idx + 1],
                        window=20,
                    )
                    new_entry_atr[code] = a_val if a_val is not None else 0.02
                else:
                    new_entry_atr[code] = 0.02

        self.state.held_risk_codes = selected
        self.state.entry_idx_by_code = new_entry_idx
        self.state.entry_price_by_code = new_entry_px
        self.state.entry_atr_by_code = new_entry_atr
        if changed or self.sat_cfg.rebalance_freq != "daily_trigger":
            self.state.last_rebalance_idx = date_idx
        self.state.last_weights = dict(weights)

        return EngineDecision(
            weights=dict(weights),
            rebalanced=changed,
            reason=reason if changed else f"no_change({reason})",
            diagnostics={
                "scores": scores,
                "ranked_trend": ranked_trend[:5],
                "selected": selected,
                "defensive_weight": defensive_weight,
            },
        )


@dataclass
class CombinedDecision:
    target_weights: dict[str, float]
    core_decision: EngineDecision
    satellite_decision: EngineDecision
    core_alloc: float
    satellite_alloc: float
    risk_scale: float
    drawdown_halted: bool
    premium_events: list[str] = field(default_factory=list)


class DualEngineCombiner:
    """顶层组合器：Core + Satellite 合并净额、动态配比、目标波动率缩放、回撤熔断、IOPV 溢价拦截。"""

    def __init__(self, cfg: EtfStrategyConfig) -> None:
        self.cfg = cfg
        self.core_engine = CoreRiskParityEngine(cfg)
        self.sat_engine = SatelliteMomentumEngine(cfg)
        self._drawdown_halted = False
        self._core_ret_hist: list[float] = []
        self._sat_ret_hist: list[float] = []

    def reset(self) -> None:
        self.core_engine.reset()
        self.sat_engine.reset()
        self._drawdown_halted = False
        self._core_ret_hist = []
        self._sat_ret_hist = []

    def _update_shadow_returns(self, data: MarketDataBundle, date_idx: int) -> None:
        """追踪 Core 与 Satellite 各自影子日收益，供 inv_vol 顶层动态配比使用。"""
        if date_idx <= 0 or self.cfg.portfolio.allocation_mode != "inv_vol":
            return
        ac_np = data._adj_close_np
        code_to_idx = data._code_to_idx
        for engine_weights, hist in (
            (self.core_engine._last_weights, self._core_ret_hist),
            (self.sat_engine.state.last_weights, self._sat_ret_hist),
        ):
            if not engine_weights:
                continue
            r = 0.0
            for code, w in engine_weights.items():
                col_i = code_to_idx.get(code)
                if col_i is not None:
                    p0 = float(ac_np[date_idx - 1, col_i])
                    p1 = float(ac_np[date_idx, col_i])
                    if math.isfinite(p0) and math.isfinite(p1) and p0 > 0:
                        r += w * (p1 / p0 - 1.0)
            hist.append(r)

    def _engine_allocations(self) -> tuple[float, float]:
        p = self.cfg.portfolio
        core_on = self.cfg.core.enabled and p.core_weight > 0.0
        sat_on = self.cfg.satellite.enabled and p.satellite_weight > 0.0
        if core_on and not sat_on:
            return 1.0, 0.0
        if sat_on and not core_on:
            return 0.0, 1.0
        if not core_on and not sat_on:
            return 0.0, 0.0

        if p.allocation_mode == "inv_vol":
            win = p.dynamic_vol_window
            if len(self._core_ret_hist) >= win and len(self._sat_ret_hist) >= win:
                v_c = float(np.std(self._core_ret_hist[-win:], ddof=1))
                v_s = float(np.std(self._sat_ret_hist[-win:], ddof=1))
                if v_c > 1e-8 and v_s > 1e-8:
                    inv_c = 1.0 / v_c
                    inv_s = 1.0 / v_s
                    tot = inv_c + inv_s
                    return inv_c / tot, inv_s / tot

        tot = p.core_weight + p.satellite_weight
        return p.core_weight / tot, p.satellite_weight / tot

    def _apply_vol_targeting(
        self,
        data: MarketDataBundle,
        date_idx: int,
        weights: dict[str, float],
    ) -> tuple[dict[str, float], float]:
        target_vol = self.cfg.portfolio.target_annual_vol
        if target_vol is None or not weights:
            return weights, 1.0

        win = self.cfg.portfolio.target_vol_window
        codes = [c for c, w in weights.items() if w > 1e-8 and c in data.adj_close.columns]
        if not codes:
            return weights, 1.0

        sub = data.adj_close[codes].iloc[max(0, date_idx - win) : date_idx + 1]
        rets = sub.pct_change().dropna(how="any")
        if len(rets) < max(15, win // 2):
            return weights, 1.0

        w_vec = np.array([weights[c] for c in codes], dtype=float)
        cov = np.cov(rets.to_numpy(dtype=float), rowvar=False) * TRADING_DAYS_PER_YEAR
        if cov.ndim == 0:
            port_var = float(w_vec[0] ** 2 * float(cov))
        else:
            port_var = float(w_vec @ cov @ w_vec)
        port_vol = math.sqrt(max(port_var, 0.0))
        if port_vol <= target_vol or port_vol <= 1e-8:
            return weights, 1.0

        scale = max(0.0, min(1.0, target_vol / port_vol))
        scaled = {c: w * scale for c, w in weights.items()}
        # Unallocated residual stays directly in cash (zero trading friction)
        return scaled, scale

    def _apply_premium_gate(
        self,
        data: MarketDataBundle,
        date_idx: int,
        target_weights: dict[str, float],
        current_weights: dict[str, float],
    ) -> tuple[dict[str, float], list[str]]:
        """E-10 完整溢价风控：
        1) 事前买入拦截：新增买入部分若溢价 > max_premium_rate (默认3%)，优先切同指数低溢价替代 ETF，否则停泊防御资产；
        2) 已持仓高溢价主动轮换：若已持仓溢价飙升至 > holding_high_premium_rotate_rate (默认8%) 且替代 ETF 合格低溢价，全仓轮换兑现溢价。
        """
        max_prem = self.cfg.portfolio.max_premium_rate
        rotate_prem = self.cfg.portfolio.holding_high_premium_rotate_rate
        trade_date = data.dates[date_idx]
        adjusted = dict(target_weights)
        events: list[str] = []

        for code in list(adjusted.keys()):
            t_w = adjusted.get(code, 0.0)
            c_w = current_weights.get(code, 0.0)
            prem = data.latest_premium_rate(trade_date, code)

            fb = self.cfg.fallback_code(code)
            fb_prem = data.latest_premium_rate(trade_date, fb) if fb else None
            fb_ready = bool(
                fb
                and data.is_eligible_pit(
                    date_idx, fb, min_listing_days=self.cfg.portfolio.min_listing_days
                )
                and (fb_prem is None or fb_prem <= max_prem)
            )

            # Case 0: Same-index fallback stickiness — if we already hold a dedicated fallback ETF
            # (not independently targeted by target_weights), stay consolidated in `fb` instead of
            # ping-ponging back to `code` on the next day unless `fb` itself breaches `rotate_prem`.
            if (
                fb is not None
                and fb != code
                and t_w > 1e-6
                and target_weights.get(fb, 0.0) <= 1e-8
                and current_weights.get(fb, 0.0) > 1e-6
            ):
                cur_fb_w = current_weights.get(fb, 0.0)
                code_low_prem = prem is None or prem <= max_prem
                fb_over_rotate = (
                    rotate_prem is not None and fb_prem is not None and fb_prem > rotate_prem
                )
                if fb_over_rotate and code_low_prem:
                    events.append(
                        f"premium_rotate_holding({fb} prem={fb_prem:.2%} > {rotate_prem:.2%} -> {code}, w={t_w:.2%})"
                    )
                    continue
                keep_w = min(t_w, cur_fb_w)
                add_w = max(0.0, t_w - keep_w)
                if add_w <= 1e-6 or fb_ready:
                    # Stay fully consolidated in held fallback `fb` (hold / trim / low-premium add)
                    adjusted.pop(code, None)
                    adjusted[fb] = adjusted.get(fb, 0.0) + t_w
                    continue
                # Keep held slice in `fb`; evaluate only the incremental `add_w` on `code`
                adjusted[fb] = adjusted.get(fb, 0.0) + keep_w
                adjusted[code] = add_w
                t_w = add_w

            if prem is None:
                continue

            # Case 1: Active high-premium take-profit rotation for existing holdings
            if rotate_prem is not None and c_w > 1e-6 and t_w > 1e-6 and prem > rotate_prem:
                if fb_ready and fb is not None:
                    adjusted.pop(code, None)
                    adjusted[fb] = adjusted.get(fb, 0.0) + t_w
                    events.append(
                        f"premium_rotate_holding({code} prem={prem:.2%} > {rotate_prem:.2%} -> {fb}, w={t_w:.2%})"
                    )
                    continue

            # Case 2: Pre-trade gate on incremental buy / add
            delta = t_w - c_w
            if delta <= 1e-6 or prem <= max_prem:
                continue

            adjusted[code] = c_w
            if adjusted[code] <= 1e-8:
                adjusted.pop(code, None)

            if fb_ready and fb is not None:
                adjusted[fb] = adjusted.get(fb, 0.0) + delta
                events.append(
                    f"premium_reroute({code} prem={prem:.2%} > {max_prem:.2%} -> {fb}, w={delta:.2%})"
                )
            else:
                # Blocked incremental weight stays directly in cash
                events.append(
                    f"premium_block({code} prem={prem:.2%} > {max_prem:.2%}, parked_cash={delta:.2%})"
                )

        return adjusted, events

    def step(
        self,
        data: MarketDataBundle,
        date_idx: int,
        current_weights: dict[str, float] | None = None,
        current_drawdown: float = 0.0,
        force: bool = False,
        live_mode: bool = False,
        current_equity: float | None = None,
    ) -> CombinedDecision:
        cur_w = current_weights or {}
        self._update_shadow_returns(data, date_idx)

        # Update account-level drawdown hysteresis state
        warn_dd = self.cfg.portfolio.drawdown_warn_pct
        if warn_dd is not None:
            if not self._drawdown_halted and current_drawdown >= warn_dd:
                self._drawdown_halted = True
            elif self._drawdown_halted and current_drawdown < self.cfg.portfolio.drawdown_recover_pct:
                self._drawdown_halted = False

        core_alloc, sat_alloc = self._engine_allocations()

        # Estimate current core-slice weights for Core drift deadband check
        # (subtract prior satellite target allocation if any symbol overlaps, and map dedicated Core
        # same-index fallback holdings back to their primary Core asset so deadband sees real exposure)
        core_codes = set(self.cfg.core.active_codes())
        sat_pool_codes = set(self.cfg.satellite_pool_codes())
        core_fb_to_primary = {
            fb: c
            for c in core_codes
            for fb in (self.cfg.fallback_code(c),)
            if fb and fb not in core_codes and fb not in sat_pool_codes
        }
        prev_sat_w = self.sat_engine.state.last_weights
        prev_eff_sat_alloc = (
            sat_alloc * self.cfg.portfolio.drawdown_satellite_scale
            if self._drawdown_halted
            else sat_alloc
        )
        core_cur_raw: dict[str, float] = {}
        for k, v in cur_w.items():
            if k in core_codes:
                core_cur_raw[k] = core_cur_raw.get(k, 0.0) + max(
                    0.0, v - prev_eff_sat_alloc * prev_sat_w.get(k, 0.0)
                )
            elif k in core_fb_to_primary:
                primary = core_fb_to_primary[k]
                core_cur_raw[primary] = core_cur_raw.get(primary, 0.0) + max(0.0, v)
        core_cur_sum = sum(core_cur_raw.values())
        core_cur_norm = (
            {k: v / core_cur_sum for k, v in core_cur_raw.items()}
            if core_cur_sum > 1e-8
            else None
        )

        min_eff_deadband: float | None = None
        if (
            current_equity is not None
            and math.isfinite(float(current_equity))
            and float(current_equity) > 0.0
            and core_alloc > 0.0
            and self.cfg.portfolio.min_trade_amount > 0.0
        ):
            core_budget = float(current_equity) * core_alloc
            min_eff_deadband = min(0.25, float(self.cfg.portfolio.min_trade_amount) / core_budget)

        core_dec = self.core_engine.compute_target_weights(
            data,
            date_idx,
            current_core_weights=core_cur_norm,
            force=force,
            min_effective_deadband=min_eff_deadband,
        )
        adv_floor = self.cfg.satellite.min_adv20_live if live_mode else self.cfg.satellite.min_adv20_backtest
        sat_dec = self.sat_engine.compute_target_weights(
            data, date_idx, force=force, min_adv20=adv_floor
        )

        eff_sat_alloc = (
            sat_alloc * self.cfg.portfolio.drawdown_satellite_scale
            if self._drawdown_halted
            else sat_alloc
        )

        # Merge Core + Satellite weights (automatic netting for overlapping ETFs;
        # any freed satellite exposure from drawdown guard stays directly in cash)
        merged: dict[str, float] = {}
        for code, w in core_dec.weights.items():
            if w > 1e-8:
                merged[code] = merged.get(code, 0.0) + core_alloc * w
        for code, w in sat_dec.weights.items():
            if w > 1e-8:
                merged[code] = merged.get(code, 0.0) + eff_sat_alloc * w

        # Optional portfolio-level volatility targeting
        merged, risk_scale = self._apply_vol_targeting(data, date_idx, merged)

        # Pre-trade IOPV premium gate
        merged, prem_events = self._apply_premium_gate(data, date_idx, merged, cur_w)

        # Clean tiny dust weights
        merged = {k: v for k, v in merged.items() if v > 1e-6}

        return CombinedDecision(
            target_weights=merged,
            core_decision=core_dec,
            satellite_decision=sat_dec,
            core_alloc=core_alloc,
            satellite_alloc=eff_sat_alloc,
            risk_scale=risk_scale,
            drawdown_halted=self._drawdown_halted,
            premium_events=prem_events,
        )


DEFAULT_ETF_ENGINE_VERSION = "v1.7"
_ENGINE_MAJOR_MINOR_RE = __import__("re").compile(r"^v?(\d+\.\d+)")

ETF_ENGINE_REGISTRY: dict[str, type[DualEngineCombiner]] = {
    "v1.6": DualEngineCombiner,
}


def register_etf_engine(version: str, *, overwrite: bool = False):
    """Register a DualEngineCombiner subclass under an immutable engine_version key (e.g. 'v1.7')."""
    key = str(version or "").strip()
    if not key:
        raise ValueError("engine_version 不能为空")

    def _decorator(cls: type[DualEngineCombiner]) -> type[DualEngineCombiner]:
        if key in ETF_ENGINE_REGISTRY and not overwrite and ETF_ENGINE_REGISTRY[key] is not cls:
            raise ValueError(f"ETF engine_version '{key}' 已注册，请使用新版本号或显式 overwrite=True")
        ETF_ENGINE_REGISTRY[key] = cls
        return cls

    return _decorator


def list_etf_engine_versions() -> list[str]:
    """Return sorted list of registered ETF engine versions."""
    return sorted(ETF_ENGINE_REGISTRY.keys())


def normalize_etf_engine_version(version: str | None) -> str:
    """Resolve an engine_version string (e.g. 'v1.6', '1.6.0-aggressive') to a registered key."""
    raw = str(version or "").strip()
    if not raw:
        return DEFAULT_ETF_ENGINE_VERSION
    if raw in ETF_ENGINE_REGISTRY:
        return raw
    m = _ENGINE_MAJOR_MINOR_RE.match(raw)
    if m:
        candidate = f"v{m.group(1)}"
        if candidate in ETF_ENGINE_REGISTRY:
            return candidate
    raise ValueError(
        f"未知的 ETF engine_version: '{raw}'（已注册版本: {', '.join(list_etf_engine_versions())}）"
    )


def create_etf_combiner(cfg: EtfStrategyConfig) -> DualEngineCombiner:
    """Dispatch and instantiate the frozen combiner implementation for `cfg.meta.engine_version`."""
    ver = normalize_etf_engine_version(cfg.meta.engine_version)
    combiner_cls = ETF_ENGINE_REGISTRY[ver]
    return combiner_cls(cfg)


def compute_shrunk_risk_parity_weights(
    returns_matrix: np.ndarray,
    *,
    shrinkage: float = 0.25,
    max_weight: float = 0.50,
    max_iter: int = 200,
    tol: float = 1e-8,
) -> np.ndarray:
    """Solve Equal Risk Contribution (ERC / RiskParity) weights on shrunk covariance matrix.

    Pure NumPy candidate optimizer for experimental engine `v1.7-rp` (never modifies frozen `v1.6`).
    """
    mat = np.asarray(returns_matrix, dtype=np.float64)
    if mat.ndim != 2 or mat.shape[1] == 0:
        return np.array([], dtype=np.float64)
    n = mat.shape[1]
    if n == 1:
        return np.array([1.0], dtype=np.float64)
    if mat.shape[0] < 5:
        return np.full(n, 1.0 / n, dtype=np.float64)

    cov = np.cov(mat, rowvar=False)
    if cov.ndim == 0:
        return np.full(n, 1.0 / n, dtype=np.float64)
    cov = np.nan_to_num(cov, nan=0.0, posinf=0.0, neginf=0.0)
    diag_target = np.diag(np.diag(cov))
    alpha = max(0.0, min(1.0, float(shrinkage)))
    shrunk = (1.0 - alpha) * cov + alpha * diag_target + np.eye(n) * 1e-10

    w = np.full(n, 1.0 / n, dtype=np.float64)
    for _ in range(max_iter):
        port_var = float(w @ shrunk @ w)
        if port_var <= 1e-16:
            break
        mrc = shrunk @ w
        rc = w * mrc
        target_rc = port_var / n
        if np.max(np.abs(rc - target_rc)) <= tol * port_var:
            break
        # Multiplicative Spinu-style update
        safe_mrc = np.maximum(mrc, 1e-12)
        w_new = w * (target_rc / np.maximum(rc, 1e-16)) ** 0.5
        w_new = np.clip(w_new, 1e-6, max_weight)
        w_sum = float(np.sum(w_new))
        if w_sum <= 0.0:
            break
        w = w_new / w_sum

    # Final iterative cap enforcement
    cap = max(1.0 / n, min(1.0, float(max_weight)))
    for _ in range(10):
        over = w > cap + 1e-12
        if not np.any(over):
            break
        excess = float(np.sum(w[over] - cap))
        w[over] = cap
        under = ~over
        under_sum = float(np.sum(w[under]))
        if under_sum <= 1e-12:
            break
        w[under] += excess * (w[under] / under_sum)
    total = float(np.sum(w))
    return (w / total) if total > 0.0 else np.full(n, 1.0 / n, dtype=np.float64)


@register_etf_engine("v1.7-rp")
class RiskParityDualEngineCombiner(DualEngineCombiner):
    """Experimental candidate engine using shrunk-covariance Risk Parity for Core allocation.

    Strictly isolated from frozen `v1.6` (`DualEngineCombiner`) via `ETF_ENGINE_REGISTRY`.
    """

    def compute_core_risk_parity_weights(
        self,
        bundle: MarketDataBundle,
        date_idx: int,
        eligible_codes: list[str],
        *,
        lookback: int = 60,
        shrinkage: float = 0.25,
    ) -> dict[str, float]:
        if not eligible_codes:
            return {}
        if len(eligible_codes) == 1:
            return {eligible_codes[0]: 1.0}
        start_i = max(0, date_idx - lookback)
        cols: list[np.ndarray] = []
        valid_codes: list[str] = []
        for c in eligible_codes:
            col_i = bundle._code_to_idx.get(c)
            if col_i is None:
                continue
            px = bundle._adj_close_np[start_i : date_idx + 1, col_i]
            if len(px) < 6 or np.any(~np.isfinite(px)) or np.any(px <= 0.0):
                continue
            rets = np.diff(px) / px[:-1]
            cols.append(rets)
            valid_codes.append(c)
        if not valid_codes:
            return {c: 1.0 / len(eligible_codes) for c in eligible_codes}
        mat = np.column_stack(cols)
        cap = float(getattr(self.cfg.core, "max_single_weight", 0.50))
        weights = compute_shrunk_risk_parity_weights(mat, shrinkage=shrinkage, max_weight=cap)
        return {c: float(w) for c, w in zip(valid_codes, weights)}


class EwmaYzCoreRiskParityEngine(CoreRiskParityEngine):
    """Core engine upgrade using asymmetric fast/slow EWMA Yang-Zhang volatility term structure.

    For each Core asset, computes effective volatility as max(EWMA_YZ(HL_fast), EWMA_YZ(HL_slow))
    to eliminate rolling-window echo jumps while capturing overnight QDII gaps & intraday range.
    """

    def __init__(
        self,
        cfg: EtfStrategyConfig,
        *,
        fast_halflife: float = 15.0,
        slow_halflife: float = 60.0,
    ) -> None:
        super().__init__(cfg)
        self.fast_halflife = float(fast_halflife)
        self.slow_halflife = float(slow_halflife)

    def _estimate_core_vol(self, data: MarketDataBundle, date_idx: int, code: str) -> float | None:
        win = self.core_cfg.vol_window
        ohlc = data.get_clean_ohlc_prefix(date_idx, code)
        if ohlc is not None:
            o_arr, h_arr, l_arr, c_arr = ohlc
            v_fast = ewma_yang_zhang_volatility_arr(
                o_arr, h_arr, l_arr, c_arr, halflife=self.fast_halflife, min_window=win
            )
            v_slow = ewma_yang_zhang_volatility_arr(
                o_arr, h_arr, l_arr, c_arr, halflife=self.slow_halflife, min_window=win
            )
            if v_fast is not None and v_slow is not None:
                return max(v_fast, v_slow)
            if v_slow is not None:
                return v_slow

        clean_c = data.get_clean_close_prefix(date_idx, code)
        if clean_c is None:
            return None
        vf_c = ewma_volatility_arr(clean_c, halflife=self.fast_halflife, min_window=win)
        vs_c = ewma_volatility_arr(clean_c, halflife=self.slow_halflife, min_window=win)
        if vf_c is not None and vs_c is not None:
            return max(vf_c, vs_c)
        return annualized_volatility_arr(clean_c, win)

    def _core_diagnostics(self, vols: dict[str, float]) -> dict[str, object]:
        return {"vols": vols, "estimator": "ewma_yz_max_15_60"}


@register_etf_engine("v1.7")
class EwmaYzDualEngineCombiner(DualEngineCombiner):
    """Production engine `v1.7`: EWMA Yang-Zhang term-structure Core + frozen Satellite.

    Strictly isolated from frozen `v1.6` (`DualEngineCombiner`) via `ETF_ENGINE_REGISTRY`.
    """

    def __init__(self, cfg: EtfStrategyConfig) -> None:
        super().__init__(cfg)
        self.core_engine = EwmaYzCoreRiskParityEngine(cfg, fast_halflife=15.0, slow_halflife=60.0)


class EwmaYzIvCoreRiskParityEngine(EwmaYzCoreRiskParityEngine):
    """Core engine blending realized EWMA Yang-Zhang vol with forward option IV (iVIX/VIX/GVZ).

    Uses 50% realized EWMA_YZ_max(15, 60) + 50% strictly PIT-aligned implied volatility;
    falls back seamlessly to pure EWMA_YZ_max whenever IV is unavailable for a symbol/date.
    """

    def __init__(
        self,
        cfg: EtfStrategyConfig,
        *,
        fast_halflife: float = 15.0,
        slow_halflife: float = 60.0,
        iv_blend_weight: float = 0.50,
    ) -> None:
        super().__init__(cfg, fast_halflife=fast_halflife, slow_halflife=slow_halflife)
        self.iv_blend_weight = max(0.0, min(1.0, float(iv_blend_weight)))

    def _estimate_core_vol(self, data: MarketDataBundle, date_idx: int, code: str) -> float | None:
        v_realized = super()._estimate_core_vol(data, date_idx, code)
        if v_realized is None:
            return None
        if self.iv_blend_weight <= 0.0:
            return v_realized
        iv_pct = data.latest_iv_close(date_idx, code)
        if iv_pct is None or not math.isfinite(iv_pct) or iv_pct <= 2.0:
            return v_realized
        v_iv = iv_pct / 100.0
        return (1.0 - self.iv_blend_weight) * v_realized + self.iv_blend_weight * v_iv


@register_etf_engine("v1.7-iv")
class EwmaYzIvDualEngineCombiner(DualEngineCombiner):
    """Experimental candidate engine `v1.7-iv`: 50/50 EWMA-YZ + Forward IV Core + frozen v1.6 Satellite.

    Strictly isolated from frozen `v1.6` and `v1.7-yz` via `ETF_ENGINE_REGISTRY`.
    """

    def __init__(self, cfg: EtfStrategyConfig) -> None:
        super().__init__(cfg)
        self.core_engine = EwmaYzIvCoreRiskParityEngine(
            cfg, fast_halflife=15.0, slow_halflife=60.0, iv_blend_weight=0.50
        )


class EwmaYzSatVolMomentumEngine(SatelliteMomentumEngine):
    """Satellite engine upgrade with weekly EWMA Yang-Zhang continuous volatility scaling.

    On each Satellite evaluation/rebalance day, scales selected risk weights by
    ``min(1.0, target_vol / ewma_yz_vol(HL))`` (excess stays in cash; never leverages > 1.0).
    Falls back cleanly to close-to-close realized volatility when OHLC history is unavailable.
    """

    def __init__(
        self,
        cfg: EtfStrategyConfig,
        *,
        vol_halflife: float = 15.0,
        target_vol: float = 0.22,
        min_window: int = 20,
    ) -> None:
        super().__init__(cfg)
        self.vol_halflife = float(vol_halflife)
        self.target_vol = float(target_vol)
        self.min_window = int(min_window)

    def _estimate_sat_vol(self, data: MarketDataBundle, date_idx: int, code: str) -> float | None:
        ohlc = data.get_clean_ohlc_prefix(date_idx, code)
        if ohlc is not None:
            v = ewma_yang_zhang_volatility_arr(
                *ohlc, halflife=self.vol_halflife, min_window=self.min_window
            )
            if v is not None and math.isfinite(v) and v > 0.0:
                return v
        clean_c = data.get_clean_close_prefix(date_idx, code)
        if clean_c is None:
            return None
        return annualized_volatility_arr(clean_c, self.min_window)

    def compute_target_weights(
        self,
        data: MarketDataBundle,
        date_idx: int,
        force: bool = False,
        min_adv20: float | None = None,
    ) -> EngineDecision:
        prev_w = dict(self.state.last_weights)
        dec = super().compute_target_weights(
            data, date_idx, force=force, min_adv20=min_adv20
        )
        # Recompute volatility scaling on evaluation/rebalance days (zero mid-week churn for periodic modes)
        evaluated = (
            dec.reason != "satellite_disabled"
            and not dec.reason.startswith("hold_")
            and (
                dec.rebalanced
                or force
                or self.state.last_rebalance_idx == date_idx
                or self.sat_cfg.rebalance_freq == "daily_trigger"
            )
        )
        if evaluated and dec.weights:
            bond_code = self.sat_cfg.bond_etf_code
            new_w: dict[str, float] = {}
            scales: dict[str, float] = {}
            for code, w in dec.weights.items():
                if self.sat_cfg.defensive_mode == "bond_trend" and code == bond_code:
                    if w > 1e-6:
                        new_w[code] = w
                    continue
                v = self._estimate_sat_vol(data, date_idx, code)
                sc = min(1.0, self.target_vol / v) if (v is not None and v > 1e-6) else 1.0
                scales[code] = sc
                if w * sc > 1e-6:
                    new_w[code] = w * sc
            all_keys = set(prev_w.keys()) | set(new_w.keys())
            changed = any(abs(new_w.get(k, 0.0) - prev_w.get(k, 0.0)) > 1e-6 for k in all_keys)
            self.state.last_weights = dict(new_w)
            dec.weights = dict(new_w)
            dec.rebalanced = changed
            dec.diagnostics["sat_vol_scales"] = scales
            dec.diagnostics["sat_target_vol"] = self.target_vol
        return dec


@register_etf_engine("v1.8-satvol")
class EwmaYzSatVolDualEngineCombiner(EwmaYzDualEngineCombiner):
    """Experimental candidate engine `v1.8-satvol`: v1.7 Core + weekly EWMA-YZ vol-scaled Satellite.

    Strictly isolated from frozen `v1.6` and production `v1.7` via `ETF_ENGINE_REGISTRY`.
    """

    def __init__(self, cfg: EtfStrategyConfig) -> None:
        super().__init__(cfg)
        self.sat_engine = EwmaYzSatVolMomentumEngine(
            cfg, vol_halflife=15.0, target_vol=0.22, min_window=20
        )
