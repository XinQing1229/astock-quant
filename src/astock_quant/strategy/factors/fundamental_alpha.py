"""Stage 3 (D2-1): Point-in-Time 基本面连续因子（严格按 announce_date 对齐，未公告前为 NaN）。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from astock_quant.strategy.factors.registry import FactorInputs, register_factor


def _get_fundamental_panel(inputs: FactorInputs, key: str) -> pd.DataFrame:
    if inputs.fundamentals and key in inputs.fundamentals:
        return inputs.fundamentals[key].reindex(
            index=inputs.close.index, columns=inputs.close.columns
        )
    return pd.DataFrame(np.nan, index=inputs.close.index, columns=inputs.close.columns, dtype=float)


@register_factor(
    name="roe_ttm",
    source="PITFundamental",
    family="fundamental_quality",
    status="reserve",
    min_bars=20,
    description="PIT 滚动四季净资产收益率 ROE_TTM（盈利能力）",
)
def factor_roe_ttm(inputs: FactorInputs) -> pd.DataFrame:
    return _get_fundamental_panel(inputs, "roe_ttm")


@register_factor(
    name="delta_roe_yoy",
    source="PITFundamental",
    family="fundamental_quality",
    status="reserve",
    min_bars=20,
    description="PIT ROE_TTM 同比改善 ΔROE_YoY（景气边际变化）",
)
def factor_delta_roe_yoy(inputs: FactorInputs) -> pd.DataFrame:
    return _get_fundamental_panel(inputs, "delta_roe_yoy")


@register_factor(
    name="delta_gross_margin_yoy",
    source="PITFundamental",
    family="fundamental_quality",
    status="reserve",
    min_bars=20,
    description="PIT 销售毛利率同比改善 ΔGrossMargin_YoY（定价权与行业景气度）",
)
def factor_delta_gross_margin_yoy(inputs: FactorInputs) -> pd.DataFrame:
    return _get_fundamental_panel(inputs, "delta_gross_margin_yoy")


@register_factor(
    name="np_yoy_growth_ttm",
    source="PITFundamental",
    family="fundamental_quality",
    status="reserve",
    min_bars=20,
    description="PIT 滚动四季净利润同比增速 NP_YoY_Growth_TTM（净资产下限稳健化）",
)
def factor_np_yoy_growth_ttm(inputs: FactorInputs) -> pd.DataFrame:
    return _get_fundamental_panel(inputs, "np_yoy_growth_ttm")


@register_factor(
    name="cfo_to_ni_ttm",
    source="PITFundamental",
    family="fundamental_quality",
    status="reserve",
    min_bars=20,
    description="PIT 经营现金流/净利润比 CFO_to_NI_TTM（盈利现金含金量）",
)
def factor_cfo_to_ni_ttm(inputs: FactorInputs) -> pd.DataFrame:
    return _get_fundamental_panel(inputs, "cfo_to_ni_ttm")


@register_factor(
    name="ep_ttm",
    source="PITFundamental",
    family="fundamental_quality",
    status="reserve",
    min_bars=20,
    description="PIT 盈利收益率 E/P_TTM（估值倒数，兼容负利润）",
)
def factor_ep_ttm(inputs: FactorInputs) -> pd.DataFrame:
    return _get_fundamental_panel(inputs, "ep_ttm")


@register_factor(
    name="div_yield_ttm",
    source="PITFundamental",
    family="fundamental_quality",
    status="reserve",
    min_bars=20,
    description="PIT 过去 365 日现金分红股息率 DivYield_TTM（股东回报）",
)
def factor_div_yield_ttm(inputs: FactorInputs) -> pd.DataFrame:
    return _get_fundamental_panel(inputs, "div_yield_ttm")


@register_factor(
    name="earnings_surprise_pos",
    source="PITFundamental",
    family="fundamental_quality",
    status="reserve",
    min_bars=20,
    description="PIT 正向业绩预告漂移因子（严格按 announce_date <= trade_date 激活，40日线性衰减）",
)
def factor_earnings_surprise_pos(inputs: FactorInputs) -> pd.DataFrame:
    return _get_fundamental_panel(inputs, "earnings_surprise_pos")
