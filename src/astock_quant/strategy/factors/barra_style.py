from __future__ import annotations

import numpy as np
import pandas as pd

from astock_quant.strategy.factors.registry import FactorInputs, register_factor


def _resolve_bench_ret1(inputs: FactorInputs) -> pd.Series:
    if inputs.bench_ret1 is not None and not inputs.bench_ret1.empty:
        aligned = inputs.bench_ret1.reindex(inputs.ret1.index)
        if int(aligned.notna().sum()) >= 20:
            return aligned.fillna(0.0)
    return inputs.ret1.mean(axis=1).fillna(0.0)


@register_factor(
    name="barra_rstr120",
    source="BarraCNE5",
    family="trend_quality",
    status="risk_style",
    min_bars=65,
    description="Barra CNE5 相对强弱动量 RSTR（120日剔除最近10日，短样本回退60日剔除5日，风格曝光监控）",
)
def calc_barra_rstr120(inputs: FactorInputs) -> pd.DataFrame:
    c = inputs.close
    rstr120 = (c.shift(10) / c.shift(120).replace(0.0, np.nan)) - 1.0
    rstr60 = (c.shift(5) / c.shift(60).replace(0.0, np.nan)) - 1.0
    return rstr120.fillna(rstr60)


@register_factor(
    name="barra_beta60",
    source="BarraCNE5",
    family="barra_style",
    status="risk_style",
    min_bars=65,
    description="Barra CNE5 市场 Beta（60日相对基准回归系数，用于风格暴露监控）",
)
def calc_barra_beta60(inputs: FactorInputs) -> pd.DataFrame:
    bm_r = _resolve_bench_ret1(inputs)
    bm_var = bm_r.rolling(window=60, min_periods=30).var()
    cov = inputs.ret1.rolling(window=60, min_periods=30).cov(bm_r)
    return cov.div(bm_var + 1e-12, axis=0)


@register_factor(
    name="barra_hsigma60",
    source="BarraCNE5",
    family="barra_style",
    status="risk_style",
    min_bars=65,
    description="Barra CNE5 特质残差波动率 HSIGMA（60日残差标准差）",
)
def calc_barra_hsigma60(inputs: FactorInputs) -> pd.DataFrame:
    bm_r = _resolve_bench_ret1(inputs)
    beta = calc_barra_beta60(inputs)
    resid = inputs.ret1 - beta.mul(bm_r, axis=0)
    return resid.rolling(window=60, min_periods=30).std()


@register_factor(
    name="barra_cmra120",
    source="BarraCNE5",
    family="barra_style",
    status="risk_style",
    min_bars=65,
    description="Barra CNE5 累计收益极差 CMRA（120日20日对数收益波幅）",
)
def calc_barra_cmra120(inputs: FactorInputs) -> pd.DataFrame:
    log_r20 = np.log((inputs.close / inputs.close.shift(20).replace(0.0, np.nan)).clip(lower=1e-6))
    return log_r20.rolling(window=120, min_periods=40).max() - log_r20.rolling(
        window=120, min_periods=40
    ).min()


@register_factor(
    name="barra_liq20",
    source="BarraCNE5",
    family="barra_style",
    status="risk_style",
    min_bars=25,
    description="Barra CNE5 流动性代理 LIQ（20日日均对数成交额）",
)
def calc_barra_liq20(inputs: FactorInputs) -> pd.DataFrame:
    adv20 = inputs.amount.rolling(window=20, min_periods=10).mean().clip(lower=1.0)
    return np.log(adv20)
