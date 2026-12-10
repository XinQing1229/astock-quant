"""A-share event risk fetchers: restricted share unlocks & earnings forecasts (AKShare Eastmoney)."""

from __future__ import annotations

import logging
import math
from datetime import date, timedelta
from typing import Any

import pandas as pd

from astock_quant.core.time_utils import today_cn_str
from astock_quant.data.symbol import normalize_code
from astock_quant.models import EarningsForecastEvent, RestrictedUnlockEvent
from astock_quant.storage.db import QuantDB

logger = logging.getLogger(__name__)


def _to_float_or_none(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    text = str(val).strip().replace(",", "").replace("%", "")
    if not text or text in ("-", "--", "nan", "NaN", "None"):
        return None
    try:
        f = float(text)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def _to_iso_date(val: Any) -> str:
    if val is None:
        return ""
    text = str(val).strip()
    if not text or text.lower() in ("nan", "nat", "none"):
        return ""
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    digits = "".join(ch for ch in text[:10] if ch.isdigit())
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return ""


def _pick_col(df: pd.DataFrame, candidates: tuple[str, ...]) -> str | None:
    cols = set(df.columns)
    for c in candidates:
        if c in cols:
            return c
    return None


def _normalize_ratio_decimal(val: float | None) -> float:
    """Convert Eastmoney ratio field (often in % like 8.5 or decimal like 0.085) to decimal."""
    if val is None or not math.isfinite(val):
        return 0.0
    # Eastmoney FREE_RATIO / 占解禁前流通市值比例 or 占总股本比例:
    # Values > 1.0 are percentages (e.g. 12.5 means 12.5% = 0.125).
    # Values in (0, 1] from AKShare stock_restricted_release_detail_em are usually already decimal
    # OR small percentages like 0.52 (%). AKShare `stock_restricted_release_detail_em` returns
    # Eastmoney raw ratio as percentage (e.g. 5.23 = 5.23%, 0.45 = 0.45%) on column `占解禁前流通市值比例`
    # or `占解禁前流通股本比例`, whereas raw API FREE_RATIO is decimal [0, 1].
    # We handle column-aware scaling in the caller; this helper guards extreme values.
    return max(0.0, float(val))


def resolve_forecast_report_dates(as_of_date: str | None = None) -> list[str]:
    """Return the relevant quarterly report period end dates (`YYYYMMDD`) for earnings forecasts."""
    ref_s = (as_of_date or today_cn_str())[:10]
    try:
        ref = date.fromisoformat(ref_s)
    except ValueError:
        ref = date.today()

    y = ref.year
    m = ref.month
    if m <= 4:
        # Annual report & Q1 forecast season (Jan-Apr)
        return [f"{y - 1}1231", f"{y}0331"]
    if m <= 8:
        # H1 interim forecast season (May-Aug)
        return [f"{y}0630", f"{y}0331"]
    if m <= 10:
        # Q3 forecast season (Sep-Oct)
        return [f"{y}0930", f"{y}0630"]
    # Year-end preview season (Nov-Dec)
    return [f"{y}1231", f"{y}0930"]


def fetch_restricted_unlocks_em(
    start_date: str,
    end_date: str,
    *,
    codes: set[str] | None = None,
    ak_module: Any = None,
) -> list[RestrictedUnlockEvent]:
    """Fetch A-share restricted share unlock calendar from AKShare Eastmoney."""
    if ak_module is None:
        import akshare as ak_module  # type: ignore[no-redef]

    s_arg = str(start_date).replace("-", "")[:8]
    e_arg = str(end_date).replace("-", "")[:8]
    df = ak_module.stock_restricted_release_detail_em(start_date=s_arg, end_date=e_arg)
    if df is None or df.empty:
        return []

    code_col = _pick_col(df, ("股票代码", "代码", "SECURITY_CODE"))
    date_col = _pick_col(df, ("解禁时间", "解禁日期", "FREE_DATE"))
    if code_col is None or date_col is None:
        logger.warning("Unexpected columns in stock_restricted_release_detail_em: %s", list(df.columns))
        return []

    shares_col = _pick_col(df, ("实际解禁数量", "解禁数量", "ABLE_FREE_SHARES", "CURRENT_FREE_SHARES"))
    val_col = _pick_col(df, ("实际解禁市值", "解禁市值", "LIFT_MARKET_CAP"))
    float_ratio_col = _pick_col(
        df,
        (
            "占解禁前流通市值比例",
            "占解禁前流通股本比例",
            "占流通股本比例",
            "占流通市值比例",
            "FREE_RATIO",
        ),
    )
    total_ratio_col = _pick_col(df, ("占总股本比例", "TOTAL_RATIO"))
    type_col = _pick_col(df, ("限售股类型", "解禁股份类型", "FREE_SHARES_TYPE"))

    # AKShare `stock_restricted_release_detail_em` directly renames Eastmoney's raw decimal
    # `FREE_RATIO` -> `占解禁前流通市值比例` (e.g. 0.085 = 8.5%, 2.60 = 260% of pre-unlock float)
    # without multiplying by 100. Only divide by 100 when a raw cell explicitly carries a '%' sign.
    def _parse_ratio_cell(raw_val: Any) -> float | None:
        is_pct_str = isinstance(raw_val, str) and "%" in raw_val
        num = _to_float_or_none(raw_val)
        if num is None:
            return None
        return num / 100.0 if is_pct_str else num

    events: list[RestrictedUnlockEvent] = []
    for _, row in df.iterrows():
        raw_code = str(row.get(code_col, "") or "").strip()
        if not raw_code:
            continue
        try:
            norm_code = normalize_code(raw_code)
        except ValueError:
            continue
        if codes is not None and norm_code not in codes:
            continue
        u_date = _to_iso_date(row.get(date_col))
        if not u_date:
            continue

        u_shares = _to_float_or_none(row.get(shares_col)) if shares_col else None
        u_val = _to_float_or_none(row.get(val_col)) if val_col else None
        f_rat = _parse_ratio_cell(row.get(float_ratio_col)) if float_ratio_col else None
        t_rat = _parse_ratio_cell(row.get(total_ratio_col)) if total_ratio_col else None

        share_type = str(row.get(type_col, "") or "").strip() if type_col else ""
        if share_type.lower() in ("nan", "none"):
            share_type = ""

        events.append(
            RestrictedUnlockEvent(
                code=norm_code,
                unlock_date=u_date,
                unlock_shares=max(0.0, float(u_shares or 0.0)),
                unlock_ratio_float=_normalize_ratio_decimal(f_rat),
                unlock_ratio_total=_normalize_ratio_decimal(t_rat),
                unlock_value=max(0.0, float(u_val or 0.0)),
                share_type=share_type,
                source="akshare_em",
            )
        )
    return events


def fetch_earnings_forecasts_em(
    report_dates: list[str],
    *,
    codes: set[str] | None = None,
    ak_module: Any = None,
) -> list[EarningsForecastEvent]:
    """Fetch A-share earnings forecasts (业绩预告) from AKShare Eastmoney."""
    if ak_module is None:
        import akshare as ak_module  # type: ignore[no-redef]

    events: list[EarningsForecastEvent] = []
    for raw_rdate in report_dates:
        rdate_arg = str(raw_rdate).replace("-", "")[:8]
        rdate_iso = _to_iso_date(rdate_arg)
        if not rdate_iso:
            continue
        try:
            df = ak_module.stock_yjyg_em(date=rdate_arg)
        except Exception as exc:
            logger.warning("stock_yjyg_em(%s) failed: %s", rdate_arg, exc)
            continue
        if df is None or df.empty:
            continue

        code_col = _pick_col(df, ("股票代码", "代码", "SECURITY_CODE"))
        ann_col = _pick_col(df, ("公告日期", "最新公告日期", "NOTICE_DATE"))
        type_col = _pick_col(df, ("预告类型", "PREDICT_TYPE"))
        chg_col = _pick_col(df, ("业绩变动幅度", "预计净利润变动幅度", "PREDICT_AMT_LOWER"))
        chg_min_col = _pick_col(df, ("预计净利润变动幅度下限", "业绩变动幅度下限", "ADD_AMP_LOWER"))
        chg_max_col = _pick_col(df, ("预计净利润变动幅度上限", "业绩变动幅度上限", "ADD_AMP_UPPER"))
        summary_col = _pick_col(df, ("业绩变动", "业绩变动原因", "PREDICT_CONTENT"))
        if code_col is None:
            continue

        for _, row in df.iterrows():
            raw_code = str(row.get(code_col, "") or "").strip()
            if not raw_code:
                continue
            try:
                norm_code = normalize_code(raw_code)
            except ValueError:
                continue
            if codes is not None and norm_code not in codes:
                continue

            ann_date = _to_iso_date(row.get(ann_col)) if ann_col else ""
            if not ann_date:
                continue
            ftype = str(row.get(type_col, "") or "").strip() if type_col else ""
            if ftype.lower() in ("nan", "none"):
                ftype = ""

            c_min = _to_float_or_none(row.get(chg_min_col)) if chg_min_col else None
            c_max = _to_float_or_none(row.get(chg_max_col)) if chg_max_col else None
            if c_min is None and chg_col is not None:
                c_min = _to_float_or_none(row.get(chg_col))
            if c_max is None and c_min is not None:
                c_max = c_min

            # Eastmoney percentage change columns are in % (e.g. -65.0 = -65%)
            if c_min is not None:
                c_min = round(c_min / 100.0, 6)
            if c_max is not None:
                c_max = round(c_max / 100.0, 6)

            summary = str(row.get(summary_col, "") or "").strip() if summary_col else ""
            if summary.lower() in ("nan", "none"):
                summary = ""
            if len(summary) > 120:
                summary = summary[:117] + "..."

            events.append(
                EarningsForecastEvent(
                    code=norm_code,
                    report_date=rdate_iso,
                    announce_date=ann_date,
                    forecast_type=ftype,
                    change_min_pct=c_min,
                    change_max_pct=c_max,
                    summary=summary,
                    source="akshare_em",
                )
            )
    return events


def sync_event_risks_to_db(
    db: QuantDB,
    *,
    as_of_date: str | None = None,
    unlock_lookahead_calendar_days: int = 35,
    codes: list[str] | None = None,
    ak_module: Any = None,
) -> dict[str, Any]:
    """Sync upcoming restricted share unlocks and recent earnings forecasts into SQLite."""
    ref_s = (as_of_date or today_cn_str())[:10]
    try:
        ref_d = date.fromisoformat(ref_s)
    except ValueError:
        ref_d = date.today()
        ref_s = ref_d.isoformat()

    end_d = ref_d + timedelta(days=max(7, int(unlock_lookahead_calendar_days)))
    code_filter: set[str] | None = None
    if codes is not None:
        code_filter = {normalize_code(c) for c in codes if c}

    warnings: list[str] = []
    unlocks_written = 0
    forecasts_written = 0

    try:
        unlock_events = fetch_restricted_unlocks_em(
            start_date=ref_s,
            end_date=end_d.isoformat(),
            codes=code_filter,
            ak_module=ak_module,
        )
        unlocks_written = db.upsert_restricted_unlocks(unlock_events)
    except Exception as exc:
        logger.warning("Failed to sync restricted unlocks: %s", exc)
        warnings.append(f"限售股解禁同步失败: {exc}")

    report_dates = resolve_forecast_report_dates(ref_s)
    try:
        forecast_events = fetch_earnings_forecasts_em(
            report_dates=report_dates,
            codes=code_filter,
            ak_module=ak_module,
        )
        forecasts_written = db.upsert_earnings_forecasts(forecast_events)
    except Exception as exc:
        logger.warning("Failed to sync earnings forecasts: %s", exc)
        warnings.append(f"业绩预告同步失败: {exc}")

    return {
        "as_of_date": ref_s,
        "unlock_window_end": end_d.isoformat(),
        "report_dates": report_dates,
        "unlocks_written": unlocks_written,
        "forecasts_written": forecasts_written,
        "warnings": warnings,
    }
