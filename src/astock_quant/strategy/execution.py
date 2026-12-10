"""兼容层：交易时点与限价计算已迁移至 astock_quant.core.limit_price。

保留本模块仅为兼容既有 import 路径；新代码请直接从 astock_quant.core.limit_price 导入。
"""

from astock_quant.core.limit_price import (  # noqa: F401
    _parse_quote_seconds,
    compute_suggested_limit_price,
    is_closing_call_auction_window,
    is_preclose_valid_window,
)

__all__ = [
    "_parse_quote_seconds",
    "compute_suggested_limit_price",
    "is_closing_call_auction_window",
    "is_preclose_valid_window",
]
