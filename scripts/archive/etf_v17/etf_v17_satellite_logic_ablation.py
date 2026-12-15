"""Satellite 子引擎量化选股与排序逻辑升级消融实验。

严格只读 `data/quant.db` 与 `config/etf_strategy.yaml`：
- 保持 Core 75% (红利 + 标普500 + 黄金, 60d inv_var, cap 50%) 完全不变；
- 保持 Satellite 25% (`P3_cross_equity` 6只, Top 1, 周五定频) 骨架不变；
- 严格 next_open 成交、万 2.5 不免 5、4bps / 10bps 滑点加压；
- 系统测试 5 大类 Satellite 选股逻辑：
  S1) 排序主因子替换（线性衰减加权回归 / 20d夏普 / 20d索提诺 / 纯涨幅 / 跳过近2日反转）
  S2) 趋势质量与结构因子（考夫曼效率系数 ER / 60日新高接近度 / ud_ratio / 关闭量价对照）
  S3) 二阶动量加速度（启动加速 vs 强弩之末）
  S4) 独立 Alpha 动量（相对池均值回归截距）
  S5) 切换防抖与入场过滤（Z-score 分差阈值 / 双均线多头排列）
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path

import numpy as np

from etf_quant.backtest import BacktestResult, evaluate_gates, run_backtest
from etf_quant.config import EtfStrategyConfig, load_etf_config
from etf_quant.data import MarketDataBundle, load_etf_data_from_sqlite
from etf_quant.engines import (
    DualEngineCombiner,
    SatelliteMomentumEngine,
    register_etf_engine,
)
from etf_quant.indicators import (
    annualized_volatility_arr,
    momentum_score_arr,
    regression_slope_r2_arr,
    volume_price_flow_arr,
)


@dataclass(frozen=True)
class SatExpSpec:
    tag: str
    desc: str
    mode: str
    vp_weight: float | None = None
    vp_mode: str | None = None
    hysteresis_mode: str | None = None
    score_margin: float | None = None


class _ExpSatelliteEngine(SatelliteMomentumEngine):
    def __init__(self, cfg: EtfStrategyConfig, spec: SatExpSpec) -> None:
        super().__init__(cfg)
        self.spec = spec

    def _compute_custom_score(
        self,
        clean_c: np.ndarray,
        data: MarketDataBundle,
        date_idx: int,
        code: str,
    ) -> float | None:
        mode = self.spec.mode
        lb = self.sat_cfg.lookback_days

        if mode == "wreg20":
            res = regression_slope_r2_arr(clean_c, window=lb, linear_decay_weights=True)
            return (res[0] * res[1]) if res is not None else None

        if mode in ("sharpe", "sortino", "raw_momentum"):
            return momentum_score_arr(clean_c, method=mode, lookback_days=lb)

        if mode == "skip2_mom":
            # 20d momentum skipping last 2 days to avoid ultra-short-term reversal
            if len(clean_c) < lb + 3:
                return None
            p_end = float(clean_c[-3])
            p_start = float(clean_c[-(lb + 3)])
            vol = annualized_volatility_arr(clean_c[:-2], window=lb)
            if p_start <= 0.0 or vol is None or vol <= 1e-8:
                return None
            return (p_end / p_start - 1.0) / vol

        if mode == "kaufman_er":
            # Kaufman Efficiency Ratio * 20d return (rewards straight-line trends)
            if len(clean_c) < lb + 1:
                return None
            seg = clean_c[-(lb + 1) :]
            net_move = abs(float(seg[-1] - seg[0]))
            path_len = float(np.sum(np.abs(np.diff(seg))))
            if path_len <= 1e-12 or seg[0] <= 0.0:
                return None
            er = net_move / path_len
            ret = float(seg[-1] / seg[0] - 1.0)
            return ret * er

        if mode == "high_prox":
            # 60d High Proximity (George & Hwang) blended with 20d slope_r2
            if len(clean_c) < 60:
                return None
            base = momentum_score_arr(clean_c, method="slope_r2", lookback_days=lb)
            if base is None:
                return None
            hi60 = float(np.max(clean_c[-60:]))
            if hi60 <= 0.0:
                return None
            prox = float(clean_c[-1]) / hi60  # in (0, 1]
            # Scale positive momentum by proximity^2 (penalize deep-underwater bounces)
            return base * (prox ** 2) if base > 0 else base

        if mode == "accel":
            # Momentum + Acceleration: rewards trends accelerating in last 10d vs prior 10d
            if len(clean_c) < lb + 1:
                return None
            base = momentum_score_arr(clean_c, method="slope_r2", lookback_days=lb)
            if base is None:
                return None
            r10_now = float(clean_c[-1] / clean_c[-11] - 1.0)
            r10_prev = float(clean_c[-11] / clean_c[-21] - 1.0)
            accel = (r10_now - r10_prev) * 12.0  # annualized accel proxy
            return 0.75 * base + 0.25 * accel

        return momentum_score_arr(clean_c, method=self.sat_cfg.score_method, lookback_days=lb)

    def _evaluate_pool(
        self,
        data: MarketDataBundle,
        date_idx: int,
        min_adv20: float | None = None,
    ) -> tuple[dict[str, float], dict[str, bool], dict[str, bool], dict[str, float]]:
        mode = self.spec.mode
        if mode in ("baseline", "ud_ratio", "no_vp", "margin03", "margin05"):
            return super()._evaluate_pool(data, date_idx, min_adv20=min_adv20)

        pool_codes = self.cfg.satellite_pool_codes()
        min_days = max(
            self.cfg.portfolio.min_listing_days,
            self.sat_cfg.lookback_days + 3,
            self.sat_cfg.ma_window,
            60 if mode == "high_prox" else 0,
        )
        adv_floor = self.sat_cfg.min_adv20_backtest if min_adv20 is None else float(min_adv20)
        amt_np = data._amount_np
        code_to_idx = data._code_to_idx

        raw_mom: dict[str, float] = {}
        raw_vp: dict[str, float] = {}
        trend_ok: dict[str, bool] = {}
        entry_ok: dict[str, bool] = {}
        vols: dict[str, float] = {}

        lb = self.sat_cfg.lookback_days
        vol_win = self.sat_cfg.vol_window
        ma_win = self.sat_cfg.ma_window
        vp_mode = self.sat_cfg.volume_factor

        # Optional pool-level return vector for S4 residual alpha
        pool_rets_mat: dict[str, np.ndarray] = {}
        if mode == "rs_alpha":
            for c in pool_codes:
                if data.is_eligible_pit(date_idx, c, min_listing_days=min_days):
                    cc = data.get_clean_close_prefix(date_idx, c)
                    if cc is not None and len(cc) >= lb + 1:
                        seg = cc[-(lb + 1) :]
                        pool_rets_mat[c] = seg[1:] / seg[:-1] - 1.0
            if len(pool_rets_mat) >= 3:
                mkt = np.mean(np.vstack(list(pool_rets_mat.values())), axis=0)
                mkt_c = mkt - float(np.mean(mkt))
                mkt_var = float(np.dot(mkt_c, mkt_c))
            else:
                mkt = None
                mkt_c = None
                mkt_var = 0.0
        else:
            mkt = None
            mkt_c = None
            mkt_var = 0.0

        for code in pool_codes:
            if not data.is_eligible_pit(date_idx, code, min_listing_days=min_days):
                continue
            clean_c = data.get_clean_close_prefix(date_idx, code)
            if clean_c is None or len(clean_c) < ma_win:
                continue

            if mode == "rs_alpha":
                r_vec = pool_rets_mat.get(code)
                if r_vec is None or mkt is None or mkt_c is None or mkt_var <= 1e-12:
                    continue
                beta = float(np.dot(r_vec - float(np.mean(r_vec)), mkt_c)) / mkt_var
                alpha_daily = float(np.mean(r_vec)) - beta * float(np.mean(mkt))
                # Use base 20d slope_r2 > 0 for absolute trend check, alpha for ranking
                base_sc = momentum_score_arr(clean_c, method="slope_r2", lookback_days=lb)
                if base_sc is None:
                    continue
                sc = alpha_daily * 252.0
                trend_score_for_gate = base_sc
            else:
                sc = self._compute_custom_score(clean_c, data, date_idx, code)
                if sc is None or not math.isfinite(sc):
                    continue
                trend_score_for_gate = sc

            raw_mom[code] = sc

            vol = annualized_volatility_arr(clean_c, vol_win)
            if vol is not None:
                vols[code] = vol

            ma_val = float(np.mean(clean_c[-ma_win:]))
            if mode == "dual_ma":
                ma10 = float(np.mean(clean_c[-10:]))
                ma20 = float(np.mean(clean_c[-20:]))
                t_ok = (trend_score_for_gate > 0.0) and (float(clean_c[-1]) > ma20) and (ma10 > ma_val)
            else:
                t_ok = (trend_score_for_gate > 0.0) and (float(clean_c[-1]) > ma_val)

            liq_ok = True
            if adv_floor > 0.0:
                col_i = code_to_idx.get(code)
                if col_i is not None:
                    start_i = max(0, date_idx - 19)
                    adv_slice = amt_np[start_i : date_idx + 1, col_i]
                    adv20 = float(np.nanmean(adv_slice)) if len(adv_slice) > 0 else 0.0
                    liq_ok = math.isfinite(adv20) and adv20 >= adv_floor

            e_ok = t_ok and liq_ok

            if vp_mode != "none":
                ca_pair = data.get_clean_ca_prefix(date_idx, code)
                if ca_pair is not None:
                    vf = volume_price_flow_arr(ca_pair[0], ca_pair[1], window=lb, mode=vp_mode)
                    if vf is not None and math.isfinite(vf):
                        raw_vp[code] = vf

            trend_ok[code] = t_ok
            entry_ok[code] = e_ok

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
                        scores[c] = w_m * ((raw_mom[c] - m_mu) / m_sd) + w_v * (
                            (raw_vp[c] - v_mu) / v_sd
                        )
        return scores, trend_ok, entry_ok, vols


class _SatExpCombiner(DualEngineCombiner):
    SPEC: SatExpSpec = SatExpSpec(tag="B0", desc="baseline", mode="baseline")

    def __init__(self, cfg: EtfStrategyConfig) -> None:
        super().__init__(cfg)
        self.sat_engine = _ExpSatelliteEngine(cfg, self.SPEC)


def _run_spec(
    base_cfg: EtfStrategyConfig,
    data: MarketDataBundle,
    spec: SatExpSpec,
) -> tuple[BacktestResult, BacktestResult, int, int]:
    eng_key = f"v1.7-{spec.tag}"

    class _DynCombiner(_SatExpCombiner):
        SPEC = spec

    register_etf_engine(eng_key, overwrite=True)(_DynCombiner)

    cfg = base_cfg.model_copy(deep=True)
    cfg.meta.engine_version = eng_key
    if spec.vp_weight is not None:
        cfg.satellite.volume_factor_weight = spec.vp_weight
    if spec.vp_mode is not None:
        cfg.satellite.volume_factor = spec.vp_mode
    if spec.hysteresis_mode is not None:
        cfg.satellite.hysteresis_mode = spec.hysteresis_mode
    if spec.score_margin is not None:
        cfg.satellite.score_margin = spec.score_margin

    res = run_backtest(cfg, data)

    stress_cfg = cfg.model_copy(deep=True)
    stress_cfg.execution.slippage_rate = 0.0010
    stress_res = run_backtest(stress_cfg, data)

    gate = evaluate_gates(res, stress_result=stress_res)
    passed = sum(1 for c in gate.checks if c.passed)
    total = len(gate.checks)
    return res, stress_res, passed, total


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

    specs = [
        SatExpSpec("B0", "v1.6.0 基准: 20d slope_r2 + 20% vol_weighted_ret + 进1出2", "baseline"),
        # S1: 排序主因子替换
        SatExpSpec("S1_wreg", "线性衰减加权回归 slope×R² (近期2x权重)", "wreg20"),
        SatExpSpec("S1_shp20", "20日夏普动量 (收益 / 总波动率)", "sharpe"),
        SatExpSpec("S1_srt20", "20日索提诺动量 (收益 / 下行波动率)", "sortino"),
        SatExpSpec("S1_raw20", "纯20日原始涨幅 (对照R²价值)", "raw_momentum"),
        SatExpSpec("S1_skip2", "跳过近2日短期反转的20日风险调整动量", "skip2_mom"),
        # S2: 趋势质量与结构因子
        SatExpSpec("S2_er20", "考夫曼效率系数 ER × 20日收益 (惩罚锯齿)", "kaufman_er"),
        SatExpSpec("S2_hi60", "60日新高接近度² × slope_r2 (抑制深水反弹)", "high_prox"),
        SatExpSpec("S2_ud", "量价因子改为 ud_ratio (涨跌日成交额差, 20%)", "ud_ratio", vp_mode="ud_ratio"),
        SatExpSpec("S2_novp", "关闭量价因子 (0%权重, 纯slope_r2对照)", "no_vp", vp_weight=0.0),
        # S3: 二阶动量加速度
        SatExpSpec("S3_accel", "0.75×slope_r2 + 0.25×二阶动量加速度", "accel"),
        # S4: 独立 Alpha 动量
        SatExpSpec("S4_alpha", "剥离池Beta后的独立Alpha排序 (仍需绝对趋势>0)", "rs_alpha"),
        # S5: 防抖与双均线过滤
        SatExpSpec("S5_mrg03", "分差防抖 score_margin=0.30σ (替代进1出2)", "margin03", hysteresis_mode="score_margin", score_margin=0.30),
        SatExpSpec("S5_mrg05", "分差防抖 score_margin=0.50σ (替代进1出2)", "margin05", hysteresis_mode="score_margin", score_margin=0.50),
        SatExpSpec("S5_dma", "双均线过滤 (Close>MA20 且 MA10>MA30)", "dual_ma"),
    ]

    header = (
        f"{'Tag':<9} | {'Full CAGR':>9} | {'Sharpe':>6} | {'MaxDD':>7} | {'Calmar':>6} | "
        f"{'Turn':>6} | {'WorstYr':>7} | {'IS Shp':>6} | {'OOS CAGR':>8} | {'OOS Shp':>7} | "
        f"{'OOS DD':>7} | {'10bps':>5} | {'Gate':>4} | Desc"
    )
    print(header)
    print("-" * len(header))

    res_map: dict[str, BacktestResult] = {}
    for spec in specs:
        res, stress_res, passed, total = _run_spec(base_cfg, data, spec)
        res_map[spec.tag] = res
        fm = res.full_metrics
        ism = res.is_metrics
        oom = res.oos_metrics
        sm = stress_res.full_metrics
        print(
            f"{spec.tag:<9} | {fm.cagr:>8.2%} | {fm.sharpe:>6.2f} | {fm.max_drawdown:>6.2%} | "
            f"{fm.calmar:>6.2f} | {fm.annual_turnover:>5.2f}x | {fm.worst_year_return:>6.2%} | "
            f"{(ism.sharpe if ism else 0.0):>6.2f} | {(oom.cagr if oom else 0.0):>7.2%} | "
            f"{(oom.sharpe if oom else 0.0):>7.2f} | {(oom.max_drawdown if oom else 0.0):>6.2%} | "
            f"{sm.sharpe:>5.2f} | {passed}/{total:>1} | {spec.desc}"
        )


if __name__ == "__main__":
    main()
