from __future__ import annotations

import math
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

from astock_quant.models import AssetType, InstrumentMeta, WatchlistItem

if TYPE_CHECKING:
    from astock_quant.config import BacktestConfig

_RE_PREFIX = re.compile(r"(SH|SZ|BJ)[._-]?(\d{6})")
_RE_SUFFIX = re.compile(r"(\d{6})[._-](SH|SZ|BJ)")
_RE_BARE = re.compile(r"(\d{6})")

# Known common indices when given with prefix or is_index=True
KNOWN_SH_INDICES = {"000001", "000300", "000016", "000905", "000852", "000688"}
KNOWN_SZ_INDICES = {"399001", "399006", "399005", "399300", "399905"}

# Common 20%-limit ETFs on SZ/SH (ChiNext / STAR board ETFs)
ETF_20_PCT_PREFIXES = ("588", "589")
ETF_20_PCT_CODES = {
    "SZ159363",  # 创业板人工智能ETF
    "SZ159915",  # 创业板ETF
    "SZ159949",  # 创业板50ETF
    "SZ159952",  # 创业板ETF广发
    "SZ159977",  # 创业板ETF天弘
    "SZ159781",  # 双创50ETF
    "SH588000",  # 科创50ETF
    "SH588080",  # 科创板50ETF
    "SH588200",  # 科创芯片ETF
}
ETF_20_PCT_NAME_KEYWORDS = ("创业板", "科创", "双创")

# Common small-cap (CSI 1000 / CSI 2000 / CNI 2000) ETFs mapped to small style benchmark
SMALL_CAP_ETF_CODES = {
    "SH512100",
    "SZ159845",
    "SH560010",
    "SZ159531",
    "SH563300",
    "SZ159629",
    "SH562500",
    "SZ159660",
}
SMALL_CAP_ETF_NAME_KEYWORDS = ("中证1000", "中证2000", "国证2000", "小盘", "1000ETF", "2000ETF")

# ETFs where A-share equity market regime filter defaults to False (hedges / commodities / overseas / bonds)
DEFAULT_REGIME_EXEMPT_PREFIXES = ("518", "513", "159934", "159937", "511", "159941", "513100", "513500")


@lru_cache(maxsize=16384)
def normalize_code(raw: str, is_index: bool = False) -> str:
    """Normalize A-share ticker into standard format: SH600519 / SZ002594 / BJ830799."""
    s = raw.strip().upper()
    if not s:
        raise ValueError("Empty symbol code")

    # Fast path for already-normalized 8-char codes (e.g. SH600519, SZ000001, BJ830799)
    if len(s) == 8 and s[:2] in ("SH", "SZ", "BJ") and s[2:].isdigit():
        return s

    # Formats like 600519.SH, sh.600519, sh600519, SH600519
    m_prefix = _RE_PREFIX.fullmatch(s)
    if m_prefix:
        return f"{m_prefix.group(1)}{m_prefix.group(2)}"

    m_suffix = _RE_SUFFIX.fullmatch(s)
    if m_suffix:
        return f"{m_suffix.group(2)}{m_suffix.group(1)}"

    m_bare = _RE_BARE.fullmatch(s)
    if not m_bare:
        raise ValueError(f"Unsupported A-share code format: {raw!r}")

    digits = m_bare.group(1)
    if is_index:
        if digits in KNOWN_SZ_INDICES or digits.startswith("399"):
            return f"SZ{digits}"
        return f"SH{digits}"

    if digits.startswith(("6", "5", "9")):
        return f"SH{digits}"
    if digits.startswith(("0", "1", "2", "3")):
        return f"SZ{digits}"
    if digits.startswith(("4", "8")):
        return f"BJ{digits}"
    raise ValueError(f"Cannot infer exchange for code: {raw!r}")


def split_code(code: str) -> tuple[str, str]:
    norm = normalize_code(code)
    return norm[:2], norm[2:]


def to_bare_code(code: str) -> str:
    _, digits = split_code(code)
    return digits


def to_tencent_code(code: str) -> str:
    ex, digits = split_code(code)
    return f"{ex.lower()}{digits}"


def to_baostock_code(code: str) -> str:
    ex, digits = split_code(code)
    return f"{ex.lower()}.{digits}"


def to_hithink_code(code: str) -> str:
    ex, digits = split_code(code)
    return f"{digits}.{ex.upper()}"


def detect_asset_type(code: str, is_index: bool = False) -> AssetType:
    norm = normalize_code(code, is_index=is_index)
    ex, digits = norm[:2], norm[2:]
    if is_index:
        return AssetType.INDEX
    if ex == "SH" and digits in KNOWN_SH_INDICES:
        return AssetType.INDEX
    if ex == "SZ" and digits.startswith("399"):
        return AssetType.INDEX
    if ex == "SH" and digits.startswith(("51", "56", "58")):
        return AssetType.ETF
    if ex == "SZ" and digits.startswith(("15", "16")):
        return AssetType.ETF
    return AssetType.STOCK


CHINEXT_20PCT_EFFECTIVE_DATE = "2020-08-24"
# 沪深交易所 2026-04-24 修订《交易规则》，自 2026-07-06 起主板风险警示股票(ST/*ST)涨跌幅由 5% 调至 10%
MAIN_ST_10PCT_EFFECTIVE_DATE = "2026-07-06"
# 上交所《交易规则（2026年修订）》第6.7条核实：科创板自 2019-07-22 开板以来维持单笔不小于200股+1股递增
STAR_LOT_200_EFFECTIVE_DATE = "2019-07-22"


def resolve_pit_limit_pct_fast(
    board: str,
    asset_type: AssetType,
    default_etf_or_idx_limit: float,
    trade_date: str,
    is_st: bool,
) -> float:
    """Zero-regex O(1) PIT limit_pct lookup using pre-resolved board tag."""
    if asset_type in (AssetType.INDEX, AssetType.ETF):
        return default_etf_or_idx_limit
    if board == "BSE":
        return 0.30
    if board == "STAR":
        return 0.20
    if board == "CHINEXT":
        if trade_date < CHINEXT_20PCT_EFFECTIVE_DATE:
            return 0.05 if is_st else 0.10
        return 0.20
    if is_st:
        return 0.10 if trade_date >= MAIN_ST_10PCT_EFFECTIVE_DATE else 0.05
    return 0.10


def resolve_pit_limit_pct(
    code: str,
    asset_type: AssetType,
    trade_date: str | None = None,
    *,
    name: str = "",
    is_st: bool = False,
    rules: list[dict] | None = None,
) -> float:
    """Resolve point-in-time daily price limit ratio by board, ST flag, and trade_date (D1-2 / P2-1).

    Shared by live decisioning and historical backtesting:
    - ChiNext (SZ300/SZ301): 10% (ST 5%) before 2020-08-24, 20% (incl. ST) from 2020-08-24.
    - STAR (SH688/SH689): 20% (incl. ST) from 2019-07-22.
    - BSE (BJ*): 30% from 2021-11-15.
    - Main board: 10% (ST 5% before 2026-07-06, 10% from 2026-07-06 per SSE/SZSE 2026-04-24 revision).
    """
    norm = normalize_code(code, is_index=(asset_type == AssetType.INDEX))
    if asset_type in (AssetType.INDEX, AssetType.ETF):
        return default_limit_pct(norm, asset_type, name=name)

    eff_dt = str(trade_date or "9999-12-31")[:10]
    eff_st = bool(is_st or ("ST" in (name or "").upper()))
    board = infer_board(norm, asset_type)

    if rules:
        for r in rules:
            if str(r.get("board", "")).upper() != board:
                continue
            if bool(r.get("is_st", False)) != eff_st:
                continue
            eff_from = str(r.get("effective_from", "1990-01-01"))[:10]
            eff_to = str(r.get("effective_to", "9999-12-31"))[:10]
            if eff_from <= eff_dt <= eff_to:
                return float(r["limit_pct"])

    return resolve_pit_limit_pct_fast(board, asset_type, 0.10, eff_dt, eff_st)


@lru_cache(maxsize=16384)
def default_limit_pct(code: str, asset_type: AssetType, name: str = "") -> float:
    norm = normalize_code(code, is_index=(asset_type == AssetType.INDEX))
    ex, digits = norm[:2], norm[2:]
    upper_name = name.upper()

    if asset_type == AssetType.INDEX:
        return 0.10
    if "ST" in upper_name:
        return 0.05
    if ex == "BJ":
        return 0.30
    if asset_type == AssetType.ETF:
        if (
            norm in ETF_20_PCT_CODES
            or digits.startswith(ETF_20_PCT_PREFIXES)
            or any(kw in name for kw in ETF_20_PCT_NAME_KEYWORDS)
        ):
            return 0.20
        return 0.10
    # STOCK
    if (ex == "SH" and digits.startswith(("688", "689"))) or (
        ex == "SZ" and digits.startswith(("300", "301"))
    ):
        return 0.20
    return 0.10


def default_use_market_regime(code: str, asset_type: AssetType) -> bool:
    if asset_type != AssetType.ETF:
        return True
    digits = to_bare_code(code)
    return not digits.startswith(DEFAULT_REGIME_EXEMPT_PREFIXES)


def default_style_benchmark(
    code: str,
    asset_type: AssetType,
    name: str = "",
    style_benchmarks: dict[str, str] | None = None,
) -> str:
    """Resolve the style benchmark index code (main board / ChiNext-STAR growth / small-cap)."""
    norm = normalize_code(code, is_index=(asset_type == AssetType.INDEX))
    ex, digits = norm[:2], norm[2:]
    bm_cfg = style_benchmarks or {}
    main_bm = normalize_code(bm_cfg.get("main", "SH000300"), is_index=True)
    growth_bm = normalize_code(bm_cfg.get("growth", "SZ399006"), is_index=True)
    small_bm = normalize_code(bm_cfg.get("small", "SH000852"), is_index=True)

    if asset_type == AssetType.INDEX:
        return norm
    if asset_type == AssetType.STOCK:
        if ex == "BJ":
            return small_bm
        if (ex == "SH" and digits.startswith(("688", "689"))) or (
            ex == "SZ" and digits.startswith(("300", "301"))
        ):
            return growth_bm
        return main_bm
    if asset_type == AssetType.ETF:
        if (
            norm in ETF_20_PCT_CODES
            or digits.startswith(ETF_20_PCT_PREFIXES)
            or any(kw in name for kw in ETF_20_PCT_NAME_KEYWORDS)
        ):
            return growth_bm
        if (
            norm in SMALL_CAP_ETF_CODES
            or any(kw in name for kw in SMALL_CAP_ETF_NAME_KEYWORDS)
        ):
            return small_bm
        return main_bm
    return main_bm


def compute_style_weights(
    items: list[WatchlistItem],
    style_benchmarks: dict[str, str] | None = None,
) -> dict[str, float]:
    """Aggregate style benchmark weights across watchlist items with market regime enabled."""
    weights: dict[str, float] = {}
    for item in items:
        if not item.use_market_regime or item.asset_type == AssetType.INDEX:
            continue
        bm = ""
        if item.benchmark_code and item.benchmark_code.strip():
            try:
                bm = normalize_code(item.benchmark_code.strip(), is_index=True)
            except ValueError:
                bm = ""
        if not bm:
            bm = default_style_benchmark(
                item.code,
                item.asset_type,
                item.name,
                style_benchmarks=style_benchmarks,
            )
        weights[bm] = weights.get(bm, 0.0) + 1.0
    return weights


def resolve_slippage_rate(
    code: str,
    asset_type: AssetType,
    limit_pct: float,
    bt_cfg: "BacktestConfig",
) -> float:
    """Resolve one-way slippage rate differentiated by asset class and board."""
    if not getattr(bt_cfg, "use_differentiated_slippage", False):
        return max(0.0, float(bt_cfg.slippage_rate))
    if asset_type == AssetType.ETF:
        return max(0.0, float(bt_cfg.etf_slippage_rate))
    if asset_type == AssetType.STOCK:
        if float(limit_pct) >= 0.19:
            return max(0.0, float(bt_cfg.growth_board_slippage_rate))
        return max(0.0, float(bt_cfg.main_board_slippage_rate))
    return 0.0


def infer_price_tick(asset_type: AssetType) -> float:
    """Return minimum quote tick size in RMB (0.001 for ETFs, 0.01 for stocks/indices)."""
    return 0.001 if asset_type == AssetType.ETF else 0.01


@lru_cache(maxsize=16384)
def infer_board(code: str, asset_type: AssetType) -> str:
    """Infer market board tag (INDEX / ETF / BSE / STAR / CHINEXT / MAIN)."""
    norm = normalize_code(code, is_index=(asset_type == AssetType.INDEX))
    ex, digits = norm[:2], norm[2:]
    if asset_type == AssetType.INDEX:
        return "INDEX"
    if asset_type == AssetType.ETF:
        return "ETF"
    if ex == "BJ":
        return "BSE"
    if ex == "SH" and digits.startswith(("688", "689")):
        return "STAR"
    if ex == "SZ" and digits.startswith(("300", "301")):
        return "CHINEXT"
    return "MAIN"


def build_instrument_meta(
    code: str,
    name: str = "",
    asset_type: AssetType | None = None,
    limit_pct: float | None = None,
    benchmark_code: str = "",
    industry: str = "",
    list_date: str = "",
) -> InstrumentMeta:
    """Construct a normalized InstrumentMeta record from symbol attributes."""
    is_idx = asset_type == AssetType.INDEX
    norm = normalize_code(code, is_index=is_idx)
    resolved_type = asset_type or detect_asset_type(norm)
    resolved_name = name.strip() or norm
    resolved_limit = (
        float(limit_pct)
        if limit_pct is not None
        else default_limit_pct(norm, resolved_type, resolved_name)
    )
    resolved_bm = (
        normalize_code(benchmark_code, is_index=True)
        if benchmark_code and benchmark_code.strip()
        else default_style_benchmark(norm, resolved_type, resolved_name)
    )
    return InstrumentMeta(
        code=norm,
        name=resolved_name,
        asset_type=resolved_type,
        exchange=norm[:2],
        board=infer_board(norm, resolved_type),
        limit_pct=resolved_limit,
        price_tick=infer_price_tick(resolved_type),
        is_st=("ST" in resolved_name.upper()),
        list_date=list_date,
        industry=industry,
        benchmark_code=resolved_bm,
    )


def calc_limit_prices(
    prev_close: float,
    limit_pct: float,
    asset_type: AssetType | None = None,
) -> tuple[float, float]:
    """Compute A-share rounded limit-up and limit-down prices (3 decimals for ETF, 2 for stocks)."""
    if prev_close <= 0:
        return 0.0, 0.0
    if asset_type == AssetType.ETF:
        digits = 3
    elif asset_type in (AssetType.STOCK, AssetType.INDEX):
        digits = 2
    else:
        digits = 3 if prev_close < 10 else 2
    up = round(prev_close * (1.0 + limit_pct), digits)
    down = round(prev_close * (1.0 - limit_pct), digits)
    return up, down


@dataclass(frozen=True, slots=True)
class LotRule:
    """A-share board-specific order lot sizing rules (P0-2).

    - Main / ChiNext / ETF: min buy 100 shares, buy step 100, partial sell step 100.
    - STAR (SH688/SH689): min buy 200 shares, buy step 1, partial sell step 1 (odd-lot <200 must sell all).
    - BSE (BJ*): min buy 100 shares, buy step 1, partial sell step 1 (odd-lot <100 must sell all).
    """

    board: str
    min_buy_shares: int = 100
    buy_step: int = 100
    sell_step: int = 100
    allow_odd_lot_full_sell: bool = True

    def is_valid_buy_shares(self, shares: int) -> bool:
        n = int(shares)
        if n < self.min_buy_shares:
            return False
        return (n - self.min_buy_shares) % max(1, self.buy_step) == 0


@lru_cache(maxsize=16384)
def resolve_lot_rule(
    code: str,
    asset_type: AssetType | None = None,
    trade_date: str | None = None,
) -> LotRule:
    """Resolve PIT board-specific order lot sizing rule for a symbol.

    Official verification (SSE Trading Rules 2026 revision, Art. 6.7):
    - STAR (SH688/SH689): min 200 shares + 1 share increment since 2019-07-22 (unchanged through 2026).
    - BSE (BJ*): min 100 shares + 1 share increment since 2021-11-15.
    - Main / ChiNext / ETF: min 100 shares + 100 share increment; odd-lot (<100) must sell all.
    """
    _ = trade_date  # Reserved for future date-partitioned lot rule transitions
    resolved_type = asset_type or detect_asset_type(code)
    board = infer_board(code, resolved_type)
    if board == "STAR":
        return LotRule(board="STAR", min_buy_shares=200, buy_step=1, sell_step=1, allow_odd_lot_full_sell=True)
    if board == "BSE":
        return LotRule(board="BSE", min_buy_shares=100, buy_step=1, sell_step=1, allow_odd_lot_full_sell=True)
    return LotRule(board=board, min_buy_shares=100, buy_step=100, sell_step=100, allow_odd_lot_full_sell=True)


def round_buy_shares(raw_shares: float | int, lot_rule: LotRule) -> int:
    """Floor raw desired buy shares to the nearest valid buy quantity under `lot_rule`."""
    n = int(math.floor(float(raw_shares) + 1e-9))
    if n < lot_rule.min_buy_shares:
        return 0
    step = max(1, int(lot_rule.buy_step))
    return lot_rule.min_buy_shares + ((n - lot_rule.min_buy_shares) // step) * step


def round_sell_shares(
    desired_shares: float | int,
    available_shares: int,
    lot_rule: LotRule,
    *,
    full_exit: bool = False,
) -> int:
    """Round desired sell shares under `lot_rule`, supporting A-share odd-lot full sell.

    If `full_exit=True` or `available_shares < min_buy_shares` (or remaining would be an
    unsellable fragment when desired >= available), returns `available_shares`.
    For partial sells, rounds down to `sell_step` (100 for Main/ChiNext/ETF, 1 for STAR/BSE).
    """
    avail = max(0, int(available_shares))
    if avail <= 0:
        return 0
    if full_exit:
        return avail
    raw = int(math.floor(float(desired_shares) + 1e-9))
    if raw <= 0:
        return 0
    if raw >= avail:
        return avail
    if avail < lot_rule.min_buy_shares and lot_rule.allow_odd_lot_full_sell:
        return avail
    step = max(1, int(lot_rule.sell_step))
    rounded = (raw // step) * step
    return min(avail, rounded)

