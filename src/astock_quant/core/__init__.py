"""基础设施与公共工具归口（时间、通用转换、统计、限价计算与日志配置）。"""

from __future__ import annotations

from astock_quant.core.limit_price import (
    compute_suggested_limit_price,
    is_closing_call_auction_window,
    is_preclose_valid_window,
)
from astock_quant.core.logging_config import (
    DEFAULT_LOG_DIR,
    DEFAULT_LOG_FILE,
    resolve_log_level,
    setup_logging,
)
from astock_quant.core.stats import (
    compute_deflated_sharpe_ratio,
    compute_return_moments,
    norm_cdf,
    norm_ppf,
)
from astock_quant.core.time_utils import (
    CN_TZ,
    now_cn,
    now_cn_iso,
    to_cn_datetime,
    today_cn,
    today_cn_str,
)
from astock_quant.core.utils import (
    parse_iso_date,
    round_to_tick,
    safe_bool,
    safe_float,
)

__all__ = [
    "CN_TZ",
    "DEFAULT_LOG_DIR",
    "DEFAULT_LOG_FILE",
    "compute_deflated_sharpe_ratio",
    "compute_return_moments",
    "compute_suggested_limit_price",
    "is_closing_call_auction_window",
    "is_preclose_valid_window",
    "norm_cdf",
    "norm_ppf",
    "now_cn",
    "now_cn_iso",
    "parse_iso_date",
    "resolve_log_level",
    "round_to_tick",
    "safe_bool",
    "safe_float",
    "setup_logging",
    "to_cn_datetime",
    "today_cn",
    "today_cn_str",
]
