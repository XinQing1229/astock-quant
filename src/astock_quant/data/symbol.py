from __future__ import annotations

import re

from typing import TYPE_CHECKING

from astock_quant.models import AssetType, InstrumentMeta, WatchlistItem

if TYPE_CHECKING:
    from astock_quant.config import BacktestConfig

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


def normalize_code(raw: str, is_index: bool = False) -> str:
    """Normalize A-share ticker into standard format: SH600519 / SZ002594 / BJ830799."""
    s = raw.strip().upper()
    if not s:
        raise ValueError("Empty symbol code")

    # Formats like 600519.SH, sh.600519, sh600519, SH600519
    m_prefix = re.fullmatch(r"(SH|SZ|BJ)[._-]?(\d{6})", s)
    if m_prefix:
        return f"{m_prefix.group(1)}{m_prefix.group(2)}"

    m_suffix = re.fullmatch(r"(\d{6})[._-](SH|SZ|BJ)", s)
    if m_suffix:
        return f"{m_suffix.group(2)}{m_suffix.group(1)}"

    m_bare = re.fullmatch(r"(\d{6})", s)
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


def resolve_pit_limit_pct(
    code: str,
    asset_type: AssetType,
    trade_date: str | None = None,
    *,
    name: str = "",
    is_st: bool = False,
    rules: list[dict] | None = None,
) -> float:
    """Resolve point-in-time daily price limit ratio by board, ST flag, and trade_date (D1-2).

    Shared by live decisioning and historical backtesting:
    - ChiNext (SZ300/SZ301): 10% (ST 5%) before 2020-08-24, 20% (incl. ST) from 2020-08-24.
    - STAR (SH688/SH689): 20% (incl. ST).
    - BSE (BJ*): 30%.
    - Main board: 10% (ST 5%).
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

    if board == "BSE":
        return 0.30
    if board == "STAR":
        return 0.20
    if board == "CHINEXT":
        if eff_dt < CHINEXT_20PCT_EFFECTIVE_DATE:
            return 0.05 if eff_st else 0.10
        return 0.20
    return 0.05 if eff_st else 0.10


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
