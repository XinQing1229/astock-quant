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
    atr_pct,
    momentum_score,
    solve_erc_weights,
    solve_ivw_weights,
    volatility_percentile,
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

    def compute_target_weights(
        self,
        data: MarketDataBundle,
        date_idx: int,
        current_core_weights: dict[str, float] | None = None,
        force: bool = False,
    ) -> EngineDecision:
        if not self.core_cfg.enabled:
            return EngineDecision(weights={}, rebalanced=False, reason="core_disabled")

        is_first = not self._last_weights
        is_sched = _is_period_end(data.dates, date_idx, self.core_cfg.rebalance_freq)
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

        hist_slice = data.adj_close.iloc[: date_idx + 1]
        budgets = self._risk_budgets(candidates)
        caps: dict[str, float] = {}
        if self.core_cfg.bond_weight_cap is not None and self.core_cfg.bond_code in candidates:
            caps[self.core_cfg.bond_code] = float(self.core_cfg.bond_weight_cap)

        vols: dict[str, float] = {}
        for code in candidates:
            vol = annualized_volatility(hist_slice[code], self.core_cfg.vol_window)
            if vol is not None:
                vols[code] = vol

        valid_codes = [c for c in candidates if c in vols]
        if not valid_codes:
            return EngineDecision(
                weights=dict(self._last_weights),
                rebalanced=False,
                reason="insufficient_vol_history",
            )

        if self.core_cfg.weighting_method == "erc":
            rets = (
                hist_slice[valid_codes]
                .iloc[-(self.core_cfg.vol_window + 1) :]
                .pct_change()
                .dropna(how="any")
            )
            target = solve_erc_weights(rets, caps=caps, risk_budgets=budgets)
        else:
            target = solve_ivw_weights(vols, caps=caps, risk_budgets=budgets)

        # Drift deadband check (only when already holding and not forced)
        if not force and not is_first and current_core_weights:
            all_keys = set(target.keys()) | set(current_core_weights.keys())
            max_drift = max(
                abs(target.get(k, 0.0) - current_core_weights.get(k, 0.0)) for k in all_keys
            )
            if max_drift < self.core_cfg.drift_deadband:
                return EngineDecision(
                    weights=dict(self._last_weights),
                    rebalanced=False,
                    reason=f"within_deadband(max_drift={max_drift:.4f})",
                    diagnostics={"vols": vols, "candidate_target": target},
                )

        self._last_weights = dict(target)
        return EngineDecision(
            weights=dict(target),
            rebalanced=True,
            reason="initial_build" if is_first else "scheduled_rebalance",
            diagnostics={"vols": vols},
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
            series = data.adj_close[bond_code].iloc[: date_idx + 1].dropna()
            if len(series) >= self.sat_cfg.ma_window:
                ma_val = float(series.iloc[-self.sat_cfg.ma_window :].mean())
                if float(series.iloc[-1]) > ma_val:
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
        hist_close = data.adj_close.iloc[: date_idx + 1]
        hist_amt = data.amount.iloc[: date_idx + 1]
        adv_floor = self.sat_cfg.min_adv20_backtest if min_adv20 is None else float(min_adv20)

        raw_mom: dict[str, float] = {}
        raw_vp: dict[str, float] = {}
        trend_ok: dict[str, bool] = {}
        entry_ok: dict[str, bool] = {}
        vols: dict[str, float] = {}

        for code in pool_codes:
            if not data.is_eligible_pit(date_idx, code, min_listing_days=min_days):
                continue
            series = hist_close[code].dropna()
            sc = momentum_score(
                series,
                method=self.sat_cfg.score_method,
                lookback_days=self.sat_cfg.lookback_days,
            )
            if sc is None or not math.isfinite(sc):
                continue
            raw_mom[code] = sc

            vol = annualized_volatility(series, self.sat_cfg.vol_window)
            if vol is not None:
                vols[code] = vol

            # Trend filter
            if self.sat_cfg.trend_filter == "none":
                t_ok = True
            elif self.sat_cfg.trend_filter == "score_only":
                t_ok = sc > 0.0
            else:
                ma_val = float(series.iloc[-self.sat_cfg.ma_window :].mean())
                t_ok = (sc > 0.0) and (float(series.iloc[-1]) > ma_val)

            # Liquidity gate for new entries
            liq_ok = True
            if adv_floor > 0.0 and code in hist_amt.columns:
                adv20 = float(hist_amt[code].iloc[-20:].mean())
                liq_ok = math.isfinite(adv20) and adv20 >= adv_floor

            # New-entry extra overheat / vol-spike brakes
            e_ok = t_ok and liq_ok
            if e_ok and self.sat_cfg.max_5d_return_cap is not None and len(series) >= 6:
                ret_5d = float(series.iloc[-1]) / float(series.iloc[-6]) - 1.0
                if ret_5d > self.sat_cfg.max_5d_return_cap:
                    e_ok = False
            if e_ok and self.sat_cfg.vol_percentile_cap is not None:
                vp = volatility_percentile(series, vol_window=self.sat_cfg.vol_window)
                if vp is not None and vp > self.sat_cfg.vol_percentile_cap:
                    e_ok = False

            # Optional volume-price confirmation factor
            if self.sat_cfg.volume_factor != "none" and code in hist_amt.columns:
                vf = volume_price_flow_factor(
                    hist_close[code],
                    hist_amt[code],
                    window=self.sat_cfg.lookback_days,
                    mode=self.sat_cfg.volume_factor,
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
        cols = [candidate, *selected]
        sub = data.adj_close[cols].iloc[max(0, date_idx - window) : date_idx + 1]
        rets = sub.pct_change().dropna(how="any")
        if len(rets) < max(15, window // 3):
            return False
        cand_r = rets[candidate]
        for other in selected:
            corr = float(cand_r.corr(rets[other]))
            if math.isfinite(corr) and corr > self.sat_cfg.corr_threshold:
                return True
        return False

    def _is_atr_stopped(self, data: MarketDataBundle, date_idx: int, code: str) -> bool:
        mult = self.cfg.portfolio.atr_stop_mult
        if mult is None:
            return False
        entry_px = self.state.entry_price_by_code.get(code)
        entry_atr = self.state.entry_atr_by_code.get(code)
        if not entry_px or not entry_atr or code not in data.adj_close.columns:
            return False
        cur_px = float(data.adj_close[code].iat[date_idx])
        if not math.isfinite(cur_px):
            return False
        return (cur_px / entry_px - 1.0) <= -(mult * entry_atr)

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

        if freq == "every_2d":
            if date_idx - self.state.last_rebalance_idx >= 2:
                return True, "every_2d_schedule"
            return False, "hold_every_2d"

        if freq == "weekly":
            if _is_week_rebalance_day(data.dates, date_idx, self.sat_cfg.rebalance_weekday):
                return True, "weekly_schedule"
            return False, "hold_weekly"

        if freq == "biweekly":
            if _is_week_rebalance_day(data.dates, date_idx, self.sat_cfg.rebalance_weekday):
                self.state.week_counter += 1
                if self.state.week_counter % 2 == 1:
                    return True, "biweekly_schedule"
            return False, "hold_biweekly"

        if freq == "monthly":
            if _is_period_end(data.dates, date_idx, "monthly"):
                return True, "monthly_schedule"
            return False, "hold_monthly"

        raise ValueError(f"Unsupported satellite rebalance_freq: {freq}")

    def compute_target_weights(
        self,
        data: MarketDataBundle,
        date_idx: int,
        force: bool = False,
        min_adv20: float | None = None,
    ) -> EngineDecision:
        if not self.sat_cfg.enabled:
            return EngineDecision(weights={}, rebalanced=False, reason="satellite_disabled")

        scores, trend_ok, entry_ok, vols = self._evaluate_pool(data, date_idx, min_adv20=min_adv20)
        should_eval, reason = (
            (True, "forced") if force else self._should_evaluate_today(data, date_idx, trend_ok, entry_ok)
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
                new_entry_px[code] = float(data.adj_close[code].iat[date_idx])
                a_val = atr_pct(
                    data.adj_high[code].iloc[: date_idx + 1],
                    data.adj_low[code].iloc[: date_idx + 1],
                    data.adj_close[code].iloc[: date_idx + 1],
                    window=20,
                )
                new_entry_atr[code] = a_val if a_val is not None else 0.02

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
        if date_idx <= 0:
            return
        for engine_weights, hist in (
            (self.core_engine._last_weights, self._core_ret_hist),
            (self.sat_engine.state.last_weights, self._sat_ret_hist),
        ):
            if not engine_weights:
                continue
            r = 0.0
            for code, w in engine_weights.items():
                if code in data.adj_close.columns:
                    p0 = float(data.adj_close[code].iat[date_idx - 1])
                    p1 = float(data.adj_close[code].iat[date_idx])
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
            if prem is None:
                continue

            fb = self.cfg.fallback_code(code)
            fb_prem = data.latest_premium_rate(trade_date, fb) if fb else None
            fb_ready = bool(
                fb
                and data.is_eligible_pit(
                    date_idx, fb, min_listing_days=self.cfg.portfolio.min_listing_days
                )
                and (fb_prem is None or fb_prem <= max_prem)
            )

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
        core_codes = set(self.cfg.core.active_codes())
        core_cur_raw = {k: v for k, v in cur_w.items() if k in core_codes}
        core_cur_sum = sum(core_cur_raw.values())
        core_cur_norm = (
            {k: v / core_cur_sum for k, v in core_cur_raw.items()}
            if core_cur_sum > 1e-8
            else None
        )

        core_dec = self.core_engine.compute_target_weights(
            data, date_idx, current_core_weights=core_cur_norm, force=force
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
