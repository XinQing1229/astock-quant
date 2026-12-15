"""v1.6.0-aggressive Rebalance Timing Luck 体检 & 15d/20d/25d 信号集成消融实验。

严格只读 `data/quant.db` 与 `config/etf_strategy.yaml`：
- 保持 Core 75% (红利 + 标普500 + 黄金, 60d inv_var, cap 50%, 月频) 完全不变；
- 保持 Satellite 25% (`P3_cross_equity` 6只, Top 1, MA30, 量价20%, 进1出2) 骨架不变；
- 严格 next_open 成交、万 2.5 不免 5、4bps / 10bps 滑点加压、8 项 Gate 验收；
- 修复测试期严格「每周仅触发一次」的周频日历映射（避免生产 `data.is_week_rebalance_day`
  在 `target_weekday < 4` 时同时在目标周几与周五触发两次的潜在偏差）；
- 检验内容：
  Part 1: v1.6.0 (20d) 周一~周五 5 条调仓曲线的夏普、CAGR、MaxDD、OOS 与离散度体检；
  Part 2: 15d / 20d / 25d 单周期周五参数高原锚点；
  Part 3: 15d/20d/25d 信号集成（ENS_score 打分平均 / ENS_maj 多数趋势投票 / ENS_vote 三子信号权重集成）；
  Part 4: ENS_score 与 ENS_vote 在周一~周五 5 个调仓日的离散度对比（检验是否真正压缩 Timing Luck）。
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path

import numpy as np
import pandas as pd

from etf_quant.backtest import BacktestResult, evaluate_gates, run_backtest
from etf_quant.config import EtfStrategyConfig, load_etf_config
from etf_quant.data import MarketDataBundle, load_etf_data_from_sqlite
from etf_quant.engines import (
    DualEngineCombiner,
    EngineDecision,
    SatelliteMomentumEngine,
    register_etf_engine,
)
from etf_quant.indicators import (
    annualized_volatility_arr,
    momentum_score_arr,
    volume_price_flow_arr,
)

WEEKDAY_NAMES = {0: "Mon", 1: "Tue", 2: "Wed", 3: "Thu", 4: "Fri"}


def build_strict_weekly_mask(dates: list[str], target_weekday: int) -> np.ndarray:
    """构造严格「每个 ISO 周仅触发 1 次」的周频调仓布尔掩码。

    规则：
    - 在每个 ISO 周的交易日序列中，选取首个 `weekday >= target_weekday` 的交易日；
    - 若该周后半段全为节假日（例如周五休市），则回退至该周最后一个交易日；
    - 对于最后一周（样本末尾），若当天尚未到 target_weekday 且后续无数据，则不触发（与生产逻辑一致）。
    """
    n = len(dates)
    mask = np.zeros(n, dtype=bool)
    ts_list = [pd.Timestamp(d) for d in dates]

    # Group indices by ISO (year, week)
    week_groups: list[list[int]] = []
    cur_key: tuple[int, int] | None = None
    for i, ts in enumerate(ts_list):
        iso = ts.isocalendar()
        key = (int(iso[0]), int(iso[1]))
        if key != cur_key:
            week_groups.append([i])
            cur_key = key
        else:
            week_groups[-1].append(i)

    for g_idx, idxs in enumerate(week_groups):
        is_last_week = g_idx == len(week_groups) - 1
        chosen: int | None = None
        for idx in idxs:
            if ts_list[idx].weekday() >= target_weekday:
                chosen = idx
                break
        if chosen is None:
            # No trading day >= target_weekday in this week
            if not is_last_week:
                chosen = idxs[-1]
        if chosen is not None:
            mask[chosen] = True

    return mask


@dataclass(frozen=True)
class ExpSpec:
    tag: str
    desc: str
    weekday: int = 4
    mode: str = "single"  # single | ens_score | ens_maj | ens_vote
    lookbacks: tuple[int, ...] = (20,)


class _StrictWeeklySatelliteEngine(SatelliteMomentumEngine):
    """使用严格每周一次掩码的 Satellite 引擎，支持单周期或 15/20/25d 打分集成。"""

    def __init__(
        self,
        cfg: EtfStrategyConfig,
        weekly_mask: np.ndarray,
        mode: str = "single",
        lookbacks: tuple[int, ...] = (20,),
    ) -> None:
        super().__init__(cfg)
        self._weekly_mask = weekly_mask
        self._mode = mode
        self._lookbacks = lookbacks

    def _check_schedule_only(self, data: MarketDataBundle, date_idx: int) -> tuple[bool, str]:
        if self.state.last_rebalance_idx is None:
            return True, "initial_build"
        if self.cfg.portfolio.atr_stop_mult is not None:
            for code in self.state.held_risk_codes:
                if self._is_atr_stopped(data, date_idx, code):
                    return True, f"atr_stop({code})"
        if self.sat_cfg.rebalance_freq == "weekly":
            if bool(self._weekly_mask[date_idx]):
                return True, "weekly_schedule"
            return False, "hold_weekly"
        return super()._check_schedule_only(data, date_idx)

    def _score_single_horizon(
        self,
        data: MarketDataBundle,
        date_idx: int,
        pool_codes: list[str],
        lookback: int,
        min_days: int,
    ) -> tuple[dict[str, float], dict[str, float]]:
        """计算单一回看窗口 lookback 下的 (blended_score, raw_mom)。"""
        score_method = self.sat_cfg.score_method
        vp_mode = self.sat_cfg.volume_factor
        raw_mom: dict[str, float] = {}
        raw_vp: dict[str, float] = {}

        for code in pool_codes:
            if not data.is_eligible_pit(date_idx, code, min_listing_days=min_days):
                continue
            clean_c = data.get_clean_close_prefix(date_idx, code)
            if clean_c is None or len(clean_c) < lookback + 1:
                continue
            sc = momentum_score_arr(clean_c, method=score_method, lookback_days=lookback)
            if sc is None or not math.isfinite(sc):
                continue
            raw_mom[code] = sc

            if vp_mode != "none":
                ca_pair = data.get_clean_ca_prefix(date_idx, code)
                if ca_pair is not None:
                    vf = volume_price_flow_arr(
                        ca_pair[0], ca_pair[1], window=lookback, mode=vp_mode
                    )
                    if vf is not None and math.isfinite(vf):
                        raw_vp[code] = vf

        scores: dict[str, float] = dict(raw_mom)
        if (
            vp_mode != "none"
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
                        scores[c] = w_m * ((raw_mom[c] - m_mu) / m_sd) + w_v * (
                            (raw_vp[c] - v_mu) / v_sd
                        )
        return scores, raw_mom

    def _evaluate_pool(
        self,
        data: MarketDataBundle,
        date_idx: int,
        min_adv20: float | None = None,
    ) -> tuple[dict[str, float], dict[str, bool], dict[str, bool], dict[str, float]]:
        if self._mode == "single":
            return super()._evaluate_pool(data, date_idx, min_adv20=min_adv20)

        pool_codes = self.cfg.satellite_pool_codes()
        max_lb = max(self._lookbacks)
        ma_win = self.sat_cfg.ma_window
        vol_win = self.sat_cfg.vol_window
        min_days = max(self.cfg.portfolio.min_listing_days, max_lb + 1, ma_win)
        adv_floor = self.sat_cfg.min_adv20_backtest if min_adv20 is None else float(min_adv20)
        amt_np = data._amount_np
        code_to_idx = data._code_to_idx

        per_h_scores: list[dict[str, float]] = []
        per_h_raw: list[dict[str, float]] = []
        for lb in self._lookbacks:
            sc_map, raw_map = self._score_single_horizon(data, date_idx, pool_codes, lb, min_days)
            per_h_scores.append(sc_map)
            per_h_raw.append(raw_map)

        scores: dict[str, float] = {}
        trend_ok: dict[str, bool] = {}
        entry_ok: dict[str, bool] = {}
        vols: dict[str, float] = {}

        for code in pool_codes:
            if not all(code in m for m in per_h_scores):
                continue
            clean_c = data.get_clean_close_prefix(date_idx, code)
            if clean_c is None or len(clean_c) < ma_win:
                continue

            avg_score = float(np.mean([m[code] for m in per_h_scores]))
            raw_vals = [m[code] for m in per_h_raw]
            scores[code] = avg_score

            vol = annualized_volatility_arr(clean_c, vol_win)
            if vol is not None:
                vols[code] = vol

            ma_val = float(np.mean(clean_c[-ma_win:]))
            above_ma = float(clean_c[-1]) > ma_val
            if self._mode == "ens_maj":
                pos_votes = sum(1 for v in raw_vals if v > 0.0)
                t_ok = (pos_votes >= (len(raw_vals) // 2 + 1)) and above_ma
            else:
                # ens_score: average raw slope_r2 > 0 and above MA30
                t_ok = (float(np.mean(raw_vals)) > 0.0) and above_ma

            liq_ok = True
            if adv_floor > 0.0:
                col_i = code_to_idx.get(code)
                if col_i is not None:
                    start_i = max(0, date_idx - 19)
                    adv_slice = amt_np[start_i : date_idx + 1, col_i]
                    adv20 = float(np.nanmean(adv_slice)) if len(adv_slice) > 0 else 0.0
                    liq_ok = math.isfinite(adv20) and adv20 >= adv_floor

            trend_ok[code] = t_ok
            entry_ok[code] = t_ok and liq_ok

        return scores, trend_ok, entry_ok, vols


class _VoteEnsembleSatelliteEngine(SatelliteMomentumEngine):
    """三子信号权重投票集成：15d/20d/25d 各自独立维护进1出2状态，目标权重等权 1/3 合并。"""

    def __init__(
        self,
        cfg: EtfStrategyConfig,
        weekly_mask: np.ndarray,
        lookbacks: tuple[int, ...] = (15, 20, 25),
    ) -> None:
        super().__init__(cfg)
        self._sub_engines: list[_StrictWeeklySatelliteEngine] = []
        for lb in lookbacks:
            sub_cfg = cfg.model_copy(deep=True)
            sub_cfg.satellite.lookback_days = lb
            self._sub_engines.append(
                _StrictWeeklySatelliteEngine(sub_cfg, weekly_mask=weekly_mask, mode="single", lookbacks=(lb,))
            )

    def reset(self) -> None:
        super().reset()
        for eng in self._sub_engines:
            eng.reset()

    def compute_target_weights(
        self,
        data: MarketDataBundle,
        date_idx: int,
        force: bool = False,
        min_adv20: float | None = None,
    ) -> EngineDecision:
        if not self.sat_cfg.enabled:
            return EngineDecision(weights={}, rebalanced=False, reason="satellite_disabled")

        n = len(self._sub_engines)
        merged: dict[str, float] = {}
        any_rebal = False
        for eng in self._sub_engines:
            dec = eng.compute_target_weights(data, date_idx, force=force, min_adv20=min_adv20)
            if dec.rebalanced:
                any_rebal = True
            for c, w in dec.weights.items():
                if w > 1e-8:
                    merged[c] = merged.get(c, 0.0) + w / float(n)

        prev_w = self.state.last_weights
        all_keys = set(prev_w.keys()) | set(merged.keys())
        changed = any(abs(prev_w.get(k, 0.0) - merged.get(k, 0.0)) > 1e-6 for k in all_keys)
        self.state.last_weights = dict(merged)
        return EngineDecision(
            weights=dict(merged),
            rebalanced=changed or any_rebal,
            reason="vote_ensemble" if changed else "no_change(vote_ensemble)",
        )


def _run_spec(
    base_cfg: EtfStrategyConfig,
    data: MarketDataBundle,
    masks: dict[int, np.ndarray],
    spec: ExpSpec,
) -> tuple[BacktestResult, BacktestResult, int, int]:
    eng_key = f"v1.7-{spec.tag}"
    mask = masks[spec.weekday]

    class _DynCombiner(DualEngineCombiner):
        def __init__(self, cfg: EtfStrategyConfig) -> None:
            super().__init__(cfg)
            if spec.mode == "ens_vote":
                self.sat_engine = _VoteEnsembleSatelliteEngine(
                    cfg, weekly_mask=mask, lookbacks=spec.lookbacks
                )
            else:
                self.sat_engine = _StrictWeeklySatelliteEngine(
                    cfg, weekly_mask=mask, mode=spec.mode, lookbacks=spec.lookbacks
                )

    register_etf_engine(eng_key, overwrite=True)(_DynCombiner)

    cfg = base_cfg.model_copy(deep=True)
    cfg.meta.engine_version = eng_key
    cfg.satellite.rebalance_weekday = spec.weekday
    if spec.mode == "single":
        cfg.satellite.lookback_days = spec.lookbacks[0]

    res = run_backtest(cfg, data)

    stress_cfg = cfg.model_copy(deep=True)
    stress_cfg.execution.slippage_rate = 0.0010
    stress_res = run_backtest(stress_cfg, data)

    gate = evaluate_gates(res, stress_result=stress_res)
    passed = sum(1 for c in gate.checks if c.passed)
    total = len(gate.checks)
    return res, stress_res, passed, total


def _print_row(
    spec: ExpSpec,
    res: BacktestResult,
    stress_res: BacktestResult,
    passed: int,
    total: int,
) -> None:
    fm = res.full_metrics
    ism = res.is_metrics
    oom = res.oos_metrics
    sm = stress_res.full_metrics
    print(
        f"{spec.tag:<12} | {fm.cagr:>8.2%} | {fm.sharpe:>6.2f} | {fm.max_drawdown:>6.2%} | "
        f"{fm.calmar:>6.2f} | {fm.annual_turnover:>5.2f}x | {fm.worst_year_return:>6.2%} | "
        f"{(ism.sharpe if ism else 0.0):>6.2f} | {(oom.cagr if oom else 0.0):>7.2%} | "
        f"{(oom.sharpe if oom else 0.0):>7.2f} | {(oom.max_drawdown if oom else 0.0):>6.2%} | "
        f"{sm.sharpe:>5.2f} | {passed}/{total:>1} | {spec.desc}"
    )


def _summarize_dispersion(
    label: str,
    rows: list[tuple[int, BacktestResult, BacktestResult, int, int]],
) -> None:
    cagrs = np.array([r[1].full_metrics.cagr for r in rows])
    sharpes = np.array([r[1].full_metrics.sharpe for r in rows])
    dds = np.array([r[1].full_metrics.max_drawdown for r in rows])
    calmars = np.array([r[1].full_metrics.calmar for r in rows])
    oos_shps = np.array([r[1].oos_metrics.sharpe if r[1].oos_metrics else 0.0 for r in rows])
    oos_dds = np.array([r[1].oos_metrics.max_drawdown if r[1].oos_metrics else 0.0 for r in rows])
    s10s = np.array([r[2].full_metrics.sharpe for r in rows])
    turns = np.array([r[1].full_metrics.annual_turnover for r in rows])
    gates_ok = sum(1 for r in rows if r[3] == r[4])

    fri_shp = sharpes[-1]
    fri_dd = dds[-1]
    fri_rank = int(np.sum(sharpes > fri_shp)) + 1

    print(f"\n[{label} — 周一~周五 5 曲线离散度统计]")
    print(
        f"  Full CAGR : Mean={cagrs.mean():.2%}, Std={cagrs.std(ddof=1):.2%}, "
        f"Min={cagrs.min():.2%}, Max={cagrs.max():.2%}, Spread={cagrs.max()-cagrs.min():.2%}"
    )
    print(
        f"  Full Shp  : Mean={sharpes.mean():.3f}, Std={sharpes.std(ddof=1):.3f}, "
        f"Min={sharpes.min():.2f}, Max={sharpes.max():.2f}, Spread={sharpes.max()-sharpes.min():.2f} "
        f"(Fri={fri_shp:.2f}, Rank #{fri_rank}/5)"
    )
    print(
        f"  Full MaxDD: Mean={dds.mean():.2%}, Std={dds.std(ddof=1):.2%}, "
        f"Min={dds.min():.2%}, Max={dds.max():.2%}, Spread={dds.max()-dds.min():.2%} "
        f"(Fri={fri_dd:.2%})"
    )
    print(
        f"  Full Calm : Mean={calmars.mean():.2f}, Std={calmars.std(ddof=1):.2f}, "
        f"Range=[{calmars.min():.2f}, {calmars.max():.2f}]"
    )
    print(
        f"  OOS Shp   : Mean={oos_shps.mean():.3f}, Std={oos_shps.std(ddof=1):.3f}, "
        f"Range=[{oos_shps.min():.2f}, {oos_shps.max():.2f}] | "
        f"OOS MaxDD: Mean={oos_dds.mean():.2%}, Range=[{oos_dds.min():.2%}, {oos_dds.max():.2%}]"
    )
    print(
        f"  10bps Shp : Mean={s10s.mean():.3f}, Std={s10s.std(ddof=1):.3f}, "
        f"Range=[{s10s.min():.2f}, {s10s.max():.2f}] | "
        f"Turnover Mean={turns.mean():.2f}x | Gate 8/8: {gates_ok}/5"
    )


def main() -> None:
    base_cfg = load_etf_config(Path("config/etf_strategy.yaml"))
    codes = base_cfg.all_required_codes()
    data = load_etf_data_from_sqlite(
        db_path=Path(base_cfg.meta.db_path),
        codes=codes,
        start_date=base_cfg.meta.start_date,
        end_date=base_cfg.meta.end_date,
    )
    print(f"Loaded DB: {data.dates[0]} .. {data.dates[-1]} ({len(data.dates)} days, {len(codes)} ETFs)")

    masks = {wd: build_strict_weekly_mask(data.dates, wd) for wd in range(5)}
    # Sanity check: verify strict weekly counts and exact match for Friday (wd=4)
    prod_fri_count = sum(1 for i in range(len(data.dates)) if data.is_week_rebalance_day(i, 4))
    prod_mon_count = sum(1 for i in range(len(data.dates)) if data.is_week_rebalance_day(i, 0))
    print(
        "Weekly trigger counts (strict once/week): "
        + ", ".join(f"{WEEKDAY_NAMES[w]}={int(masks[w].sum())}" for w in range(5))
        + f" | prod data.py check: Fri={prod_fri_count}, Mon={prod_mon_count}"
    )

    header = (
        f"{'Tag':<12} | {'Full CAGR':>9} | {'Sharpe':>6} | {'MaxDD':>7} | {'Calmar':>6} | "
        f"{'Turn':>6} | {'WorstYr':>7} | {'IS Shp':>6} | {'OOS CAGR':>8} | {'OOS Shp':>7} | "
        f"{'OOS DD':>7} | {'10bps':>5} | {'Gate':>4} | Desc"
    )

    # ── Part 1: v1.6.0 (20d) Mon-Fri Rebalance Timing Luck ──
    print("\n" + "=" * len(header))
    print("PART 1: v1.6.0-aggressive (20d 单周期) 周一~周五 Rebalance Timing Luck 体检")
    print("=" * len(header))
    print(header)
    print("-" * len(header))
    base_wd_rows: list[tuple[int, BacktestResult, BacktestResult, int, int]] = []
    for wd in range(5):
        spec = ExpSpec(
            tag=f"B0_{WEEKDAY_NAMES[wd]}",
            desc=f"v1.6.0 20d 调仓日={WEEKDAY_NAMES[wd]}" + (" (当前实盘基准)" if wd == 4 else ""),
            weekday=wd,
            mode="single",
            lookbacks=(20,),
        )
        res, sres, p, t = _run_spec(base_cfg, data, masks, spec)
        _print_row(spec, res, sres, p, t)
        base_wd_rows.append((wd, res, sres, p, t))
    _summarize_dispersion("v1.6.0 (20d 单周期)", base_wd_rows)

    # ── Part 2 & 3: 15d/20d/25d 单周期锚点 & 信号集成 (周五基准) ──
    print("\n" + "=" * len(header))
    print("PART 2 & 3: 15d / 20d / 25d 单周期参数高原 & 信号集成 (周五调仓)")
    print("=" * len(header))
    print(header)
    print("-" * len(header))
    fri_specs = [
        ExpSpec("LB15_Fri", "单周期 15d slope_r2 + 20% vp (周五)", weekday=4, mode="single", lookbacks=(15,)),
        ExpSpec("LB20_Fri", "单周期 20d slope_r2 + 20% vp (周五 B0 基准)", weekday=4, mode="single", lookbacks=(20,)),
        ExpSpec("LB25_Fri", "单周期 25d slope_r2 + 20% vp (周五)", weekday=4, mode="single", lookbacks=(25,)),
        ExpSpec("ENS_sc_Fri", "15/20/25d 等权打分集成 (均值趋势>0 & MA30)", weekday=4, mode="ens_score", lookbacks=(15, 20, 25)),
        ExpSpec("ENS_mj_Fri", "15/20/25d 等权打分集成 (2/3多数趋势>0 & MA30)", weekday=4, mode="ens_maj", lookbacks=(15, 20, 25)),
        ExpSpec("ENS_vt_Fri", "15/20/25d 三子信号权重投票集成 (各自进1出2)", weekday=4, mode="ens_vote", lookbacks=(15, 20, 25)),
    ]
    for spec in fri_specs:
        res, sres, p, t = _run_spec(base_cfg, data, masks, spec)
        _print_row(spec, res, sres, p, t)

    # ── Part 4: 15/20/25d 信号集成的周一~周五 Timing Luck 体检 ──
    for mode_key, mode_label in [
        ("ens_score", "ENS_score (15/20/25d 打分集成)"),
        ("ens_vote", "ENS_vote (15/20/25d 三子信号权重投票)"),
    ]:
        print("\n" + "=" * len(header))
        print(f"PART 4: {mode_label} 周一~周五 Rebalance Timing Luck 体检")
        print("=" * len(header))
        print(header)
        print("-" * len(header))
        ens_wd_rows: list[tuple[int, BacktestResult, BacktestResult, int, int]] = []
        prefix = "ESc" if mode_key == "ens_score" else "EVt"
        for wd in range(5):
            spec = ExpSpec(
                tag=f"{prefix}_{WEEKDAY_NAMES[wd]}",
                desc=f"{mode_label} 调仓日={WEEKDAY_NAMES[wd]}",
                weekday=wd,
                mode=mode_key,
                lookbacks=(15, 20, 25),
            )
            res, sres, p, t = _run_spec(base_cfg, data, masks, spec)
            _print_row(spec, res, sres, p, t)
            ens_wd_rows.append((wd, res, sres, p, t))
        _summarize_dispersion(mode_label, ens_wd_rows)


if __name__ == "__main__":
    main()
