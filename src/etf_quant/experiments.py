"""受控消融实验框架：完整覆盖方案文档 Stage 0 与 E-01 ~ E-12 注册表。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Callable

from etf_quant.backtest import BacktestResult, GateReport, evaluate_gates, run_backtest
from etf_quant.config import EtfStrategyConfig
from etf_quant.data import MarketDataBundle


@dataclass(frozen=True)
class ExperimentVariant:
    exp_id: str
    variant_name: str
    description: str
    mutate: Callable[[EtfStrategyConfig], EtfStrategyConfig]


@dataclass
class ExperimentRow:
    exp_id: str
    variant_name: str
    description: str
    result: BacktestResult
    gate: GateReport


def _clone(cfg: EtfStrategyConfig) -> EtfStrategyConfig:
    return deepcopy(cfg)


def build_stage0_variants() -> list[ExperimentVariant]:
    """Stage 0：零调参基线对照（Core / Satellite / Combined 50-50）。"""

    def _core_only(c: EtfStrategyConfig) -> EtfStrategyConfig:
        x = _clone(c)
        x.core.enabled = True
        x.satellite.enabled = False
        x.portfolio.core_weight = 1.0
        x.portfolio.satellite_weight = 0.0
        return x

    def _sat_only(c: EtfStrategyConfig) -> EtfStrategyConfig:
        x = _clone(c)
        x.core.enabled = False
        x.satellite.enabled = True
        x.portfolio.core_weight = 0.0
        x.portfolio.satellite_weight = 1.0
        return x

    def _combined(c: EtfStrategyConfig) -> EtfStrategyConfig:
        x = _clone(c)
        x.core.enabled = True
        x.satellite.enabled = True
        x.portfolio.core_weight = 0.50
        x.portfolio.satellite_weight = 0.50
        return x

    return [
        ExperimentVariant("STAGE0", "core_baseline", "纯 Core 大类风险平价基线 (100/0)", _core_only),
        ExperimentVariant("STAGE0", "satellite_baseline", "纯 Satellite 跨资产动量轮动基线 (0/100)", _sat_only),
        ExperimentVariant("STAGE0", "combined_50_50", "双引擎合并基线 (50/50)", _combined),
    ]


def build_ablation_variants(exp_id: str) -> list[ExperimentVariant]:
    """按实验编号 E-01 ~ E-12 构造受控单变量消融变体列表。"""
    key = exp_id.upper()

    if key == "E-01":
        def _mk_alloc(mode: str, cw: float, sw: float, name: str, desc: str) -> ExperimentVariant:
            def _fn(c: EtfStrategyConfig) -> EtfStrategyConfig:
                x = _clone(c)
                x.core.enabled = cw > 0
                x.satellite.enabled = sw > 0
                x.portfolio.allocation_mode = mode  # type: ignore[assignment]
                x.portfolio.core_weight = cw
                x.portfolio.satellite_weight = sw
                return x
            return ExperimentVariant(key, name, desc, _fn)

        return [
            _mk_alloc("static", 1.0, 0.0, "100_0_core", "纯 Core 100%"),
            _mk_alloc("static", 0.0, 1.0, "0_100_sat", "纯 Satellite 100%"),
            _mk_alloc("static", 0.60, 0.40, "static_60_40", "静态 Core 60% / Sat 40%"),
            _mk_alloc("static", 0.50, 0.50, "static_50_50", "静态 Core 50% / Sat 50% (基线)"),
            _mk_alloc("static", 0.40, 0.60, "static_40_60", "静态 Core 40% / Sat 60%"),
            _mk_alloc("inv_vol", 0.50, 0.50, "dynamic_inv_vol", "60d 波动率倒数动态配比"),
        ]

    if key == "E-02":
        variants = []
        for mode, desc in [
            ("hs300", "A股桶=沪深300 (基线)"),
            ("dividend", "A股桶=红利ETF"),
            ("split_50_50", "A股桶=沪深300+红利各半"),
        ]:
            def _fn(c: EtfStrategyConfig, m: str = mode) -> EtfStrategyConfig:
                x = _clone(c)
                x.core.cn_equity_mode = m  # type: ignore[assignment]
                return x
            variants.append(ExperimentVariant(key, f"cn_{mode}", desc, _fn))
        return variants

    if key == "E-03":
        variants = []
        for extra, name, desc in [
            (False, "4_assets", "4大类经典池 (基线)"),
            (True, "5_assets_hk", "5大类扩容 (+恒生科技)"),
        ]:
            def _fn(c: EtfStrategyConfig, e: bool = extra) -> EtfStrategyConfig:
                x = _clone(c)
                x.core.overseas_extra_enabled = e
                return x
            variants.append(ExperimentVariant(key, name, desc, _fn))
        return variants

    if key == "E-04":
        combos = [
            ("ivw", 60, 0.50, "ivw_60d_cap50", "IVW 60d 债限50% (基线)"),
            ("ivw", 60, None, "ivw_60d_nocap", "IVW 60d 无债限"),
            ("ivw", 60, 0.40, "ivw_60d_cap40", "IVW 60d 债限40%"),
            ("ivw", 20, 0.50, "ivw_20d_cap50", "IVW 20d 债限50%"),
            ("ivw", 120, 0.50, "ivw_120d_cap50", "IVW 120d 债限50%"),
            ("erc", 60, 0.50, "erc_60d_cap50", "ERC(收缩协方差) 60d 债限50%"),
            ("erc", 60, None, "erc_60d_nocap", "ERC(收缩协方差) 60d 无债限"),
        ]
        variants = []
        for method, win, cap, name, desc in combos:
            def _fn(c: EtfStrategyConfig, m: str = method, w: int = win, cp: float | None = cap) -> EtfStrategyConfig:
                x = _clone(c)
                x.core.weighting_method = m  # type: ignore[assignment]
                x.core.vol_window = w
                x.core.bond_weight_cap = cp
                return x
            variants.append(ExperimentVariant(key, name, desc, _fn))
        return variants

    if key == "E-05":
        combos = [
            ("monthly", 0.03, "monthly_db3", "月频 + 3% 死区"),
            ("monthly", 0.05, "monthly_db5", "月频 + 5% 死区 (基线)"),
            ("monthly", 0.08, "monthly_db8", "月频 + 8% 死区"),
            ("quarterly", 0.05, "quarterly_db5", "季频 + 5% 死区"),
        ]
        variants = []
        for freq, db, name, desc in combos:
            def _fn(c: EtfStrategyConfig, f: str = freq, d: float = db) -> EtfStrategyConfig:
                x = _clone(c)
                x.core.rebalance_freq = f  # type: ignore[assignment]
                x.core.drift_deadband = d
                return x
            variants.append(ExperimentVariant(key, name, desc, _fn))
        return variants

    if key == "E-06":
        pools = [
            ("P1_broad", "P1 纯宽基ETF池"),
            ("P2_sector", "P2 纯行业ETF池"),
            ("P3_cross_asset", "P3 宽基+跨境+黄金大类池 (基线)"),
            ("P4_hybrid", "P4 大类+核心行业混合池"),
        ]
        variants = []
        for pname, desc in pools:
            def _fn(c: EtfStrategyConfig, p: str = pname) -> EtfStrategyConfig:
                x = _clone(c)
                x.satellite.pool_name = p
                return x
            variants.append(ExperimentVariant(key, pname, desc, _fn))
        return variants

    if key == "E-07":
        combos = [
            ("slope_r2", 25, None, "slope_r2_25d", "斜率×R² 25d (基线)"),
            ("slope_r2", 20, None, "slope_r2_20d", "斜率×R² 20d"),
            ("slope_r2", 40, None, "slope_r2_40d", "斜率×R² 40d"),
            ("slope_r2", 60, None, "slope_r2_60d", "斜率×R² 60d"),
            ("sharpe", 25, None, "sharpe_25d", "收益/波动率 25d"),
            ("sortino", 25, None, "sortino_25d", "收益/下行波动率 25d"),
            ("composite_20_60", 60, None, "comp_20_60", "20d+60d 风险调整复合动量"),
            ("raw_momentum", 25, None, "raw_mom_25d", "纯区间涨幅 25d (对照)"),
            ("slope_r2", 25, 0.12, "slope_r2_25d_cap12", "斜率×R² 25d + 5日涨幅>12%不追高"),
        ]
        variants = []
        for method, lb, cap5, name, desc in combos:
            def _fn(c: EtfStrategyConfig, m: str = method, l: int = lb, c5: float | None = cap5) -> EtfStrategyConfig:
                x = _clone(c)
                x.satellite.score_method = m  # type: ignore[assignment]
                x.satellite.lookback_days = l
                x.satellite.max_5d_return_cap = c5
                return x
            variants.append(ExperimentVariant(key, name, desc, _fn))
        return variants

    if key == "E-08":
        combos = [
            ("none", 20, "cash", None, "no_filter", "无趋势过滤 (纯截面对照)"),
            ("score_only", 20, "cash", None, "score_gt0_cash", "仅Score>0 + 留现金"),
            ("score_and_ma", 20, "cash", None, "score_ma20_cash", "Score>0 & MA20 + 留现金 (基线)"),
            ("score_and_ma", 60, "cash", None, "score_ma60_cash", "Score>0 & MA60 + 留现金"),
            ("score_and_ma", 20, "bond_trend", None, "score_ma20_bond", "Score>0 & MA20 + 切国债趋势/现金"),
            ("score_and_ma", 20, "cash", 0.90, "score_ma20_vp90", "Score>0 & MA20 + 波动分位>90%刹车"),
        ]
        variants = []
        for tf, ma, dm, vp, name, desc in combos:
            def _fn(
                c: EtfStrategyConfig,
                t: str = tf,
                m: int = ma,
                d: str = dm,
                v: float | None = vp,
            ) -> EtfStrategyConfig:
                x = _clone(c)
                x.satellite.trend_filter = t  # type: ignore[assignment]
                x.satellite.ma_window = m
                x.satellite.defensive_mode = d  # type: ignore[assignment]
                x.satellite.vol_percentile_cap = v
                return x
            variants.append(ExperimentVariant(key, name, desc, _fn))
        return variants

    if key == "E-09":
        combos = [
            (2, "equal", "weekly", "rank", 3, 0, "top2_weekly_hyst3", "Top2 等权 周频 进2出3 (基线)"),
            (1, "equal", "weekly", "rank", 2, 0, "top1_weekly_hyst2", "Top1 周频 进1出2"),
            (3, "equal", "weekly", "rank", 4, 0, "top3_weekly_hyst4", "Top3 等权 周频 进3出4"),
            (2, "ivw", "weekly", "rank", 3, 0, "top2_ivw_weekly", "Top2 波动倒数 周频 进2出3"),
            (2, "equal", "biweekly", "rank", 3, 0, "top2_biweekly", "Top2 双周频 进2出3"),
            (2, "equal", "monthly", "rank", 3, 0, "top2_monthly", "Top2 月频 进2出3"),
            (2, "equal", "every_2d", "rank", 4, 3, "top2_2d_minhold3", "Top2 2日频 进2出4 最短持有3日"),
            (2, "equal", "daily_trigger", "rank", 4, 5, "top2_daily_trig_mh5", "Top2 日频触发 进2出4 最短持有5日+对称回补"),
            (2, "equal", "weekly", "none", 2, 0, "top2_weekly_nohyst", "Top2 周频 无防抖"),
        ]
        variants = []
        for k, wm, freq, hm, er, mh, name, desc in combos:
            def _fn(
                c: EtfStrategyConfig,
                kk: int = k,
                w: str = wm,
                f: str = freq,
                h: str = hm,
                e: int = er,
                m: int = mh,
            ) -> EtfStrategyConfig:
                x = _clone(c)
                x.satellite.top_k = kk
                x.satellite.weighting_method = w  # type: ignore[assignment]
                x.satellite.rebalance_freq = f  # type: ignore[assignment]
                x.satellite.hysteresis_mode = h  # type: ignore[assignment]
                x.satellite.exit_rank = e
                x.satellite.min_holding_days = m
                return x
            variants.append(ExperimentVariant(key, name, desc, _fn))
        return variants

    if key == "E-10":
        combos = [
            (0.015, 0.08, "prem_15bps_rot8", "买入拦截 1.5% + 持仓>8%主动轮换"),
            (0.025, 0.08, "prem_25bps_rot8", "买入拦截 2.5% + 持仓>8%主动轮换"),
            (0.030, 0.08, "prem_30bps_rot8", "买入拦截 3.0% + 持仓>8%主动轮换 (默认)"),
            (0.030, None, "prem_30bps_norot", "买入拦截 3.0% + 不做持仓高溢价轮换"),
        ]
        variants = []
        for prem, rot, name, desc in combos:
            def _fn(c: EtfStrategyConfig, p: float = prem, r: float | None = rot) -> EtfStrategyConfig:
                x = _clone(c)
                x.portfolio.max_premium_rate = p
                x.portfolio.holding_high_premium_rotate_rate = r
                return x
            variants.append(ExperimentVariant(key, name, desc, _fn))
        return variants

    if key == "E-11":
        combos = [
            (None, None, None, "risk_baseline", "无硬止损/无目标波/无熔断 (基线)"),
            (3.5, None, None, "atr_stop_3.5", "宽幅 3.5xATR 止损"),
            (None, 0.12, None, "target_vol_12", "组合目标年化波动率 12%"),
            (None, 0.15, None, "target_vol_15", "组合目标年化波动率 15%"),
            (None, None, 0.10, "dd_guard_10", "账户回撤>=10% Satellite减半 (<5%恢复)"),
        ]
        variants = []
        for atr_m, tv, dd, name, desc in combos:
            def _fn(
                c: EtfStrategyConfig,
                a: float | None = atr_m,
                t: float | None = tv,
                d: float | None = dd,
            ) -> EtfStrategyConfig:
                x = _clone(c)
                x.portfolio.atr_stop_mult = a
                x.portfolio.target_annual_vol = t
                x.portfolio.drawdown_warn_pct = d
                return x
            variants.append(ExperimentVariant(key, name, desc, _fn))
        return variants

    if key == "E-12":
        combos = [
            (False, 0.0004, "next_open", "non_min5_4bps_open", "万2.5不免5 + 4bps滑点 + next_open (实盘基准)"),
            (True, 0.0004, "next_open", "exempt_min5_4bps_open", "万2.5免5 + 4bps滑点 + next_open"),
            (False, 0.0010, "next_open", "non_min5_10bps_open", "万2.5不免5 + 10bps悲观滑点 + next_open"),
            (False, 0.0004, "same_close_approx", "non_min5_4bps_close", "万2.5不免5 + 4bps滑点 + 14:50尾盘近似"),
            (False, 0.0010, "same_close_approx", "non_min5_10bps_close", "万2.5不免5 + 10bps滑点 + 14:50尾盘近似"),
        ]
        variants = []
        for ex5, slip, fmode, name, desc in combos:
            def _fn(
                c: EtfStrategyConfig,
                e5: bool = ex5,
                s: float = slip,
                fm: str = fmode,
            ) -> EtfStrategyConfig:
                x = _clone(c)
                x.execution.exempt_min5 = e5
                x.execution.slippage_rate = s
                x.execution.fill_price_mode = fm  # type: ignore[assignment]
                return x
            variants.append(ExperimentVariant(key, name, desc, _fn))
        return variants

    raise ValueError(f"Unknown experiment id: {exp_id}. Expected E-01 .. E-12.")


def run_variants(
    base_cfg: EtfStrategyConfig,
    data: MarketDataBundle,
    variants: list[ExperimentVariant],
    with_stress_gate: bool = False,
) -> list[ExperimentRow]:
    """顺序执行一组消融变体并返回带门禁评分的结果表。"""
    rows: list[ExperimentRow] = []
    for var in variants:
        cfg = var.mutate(base_cfg)
        res = run_backtest(cfg, data)
        stress_res: BacktestResult | None = None
        if with_stress_gate:
            stress_cfg = _clone(cfg)
            stress_cfg.execution.slippage_rate = max(0.0010, stress_cfg.execution.slippage_rate)
            stress_res = run_backtest(stress_cfg, data)
        gate = evaluate_gates(res, stress_result=stress_res)
        rows.append(
            ExperimentRow(
                exp_id=var.exp_id,
                variant_name=var.variant_name,
                description=var.description,
                result=res,
                gate=gate,
            )
        )
    return rows
