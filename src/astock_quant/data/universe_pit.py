from __future__ import annotations

import logging
from datetime import date
from typing import Any, Callable

from astock_quant.data.symbol import (
    build_instrument_meta,
    default_limit_pct,
    default_style_benchmark,
    normalize_code,
)
from astock_quant.data.universe_enrichment import (
    _items_from_codes_or_db,
    _pick_col,
    fetch_fundamental_risk_map,
    normalize_sw_industry,
)
from astock_quant.models import (
    AssetType,
    InstrumentMeta,
    SecurityStatusRecord,
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.storage.db import QuantDB

logger = logging.getLogger(__name__)


def _generate_quarterly_snapshot_dates(
    start_date: str,
    end_date: str | None = None,
) -> list[str]:
    """Generate quarterly Point-in-Time anchor dates (YYYY-01-01 / 04-01 / 07-01 / 10-01)."""
    start_dt = date.fromisoformat(str(start_date)[:10])
    end_dt = date.fromisoformat(str(end_date)[:10]) if end_date else date.today()
    if start_dt > end_dt:
        return []
    out: list[str] = []
    for y in range(start_dt.year, end_dt.year + 1):
        for m in (1, 4, 7, 10):
            cand = date(y, m, 1)
            if start_dt <= cand <= end_dt:
                out.append(cand.isoformat())
    if not out or out[0] > start_dt.isoformat():
        out.insert(0, start_dt.isoformat())
    return out


def fetch_historical_index_constituents(
    index_preset_or_code: str,
    as_of_date: str,
    *,
    manage_session: bool = True,
) -> list[dict[str, str]]:
    """Fetch historical index constituents as of `as_of_date` via BaoStock (supports hs300/zz500/sz50)."""
    from astock_quant.data.universe import INDEX_PRESETS

    key = index_preset_or_code.strip().lower()
    bare = INDEX_PRESETS[key][0] if key in INDEX_PRESETS else index_preset_or_code.strip()[-6:]
    query_map = {
        "000300": "query_hs300_stocks",
        "000905": "query_zz500_stocks",
        "000016": "query_sz50_stocks",
    }
    qname = query_map.get(bare)
    if not qname:
        return []

    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    try:
        import baostock as bs

        if not hasattr(bs, qname):
            return []
        logged_in = False
        if manage_session:
            lg = bs.login()
            if lg.error_code != "0":
                return []
            logged_in = True
        try:
            rs = getattr(bs, qname)(date=as_of_date[:10])
            if rs.error_code == "0":
                fields = list(rs.fields)
                while rs.next():
                    rec = dict(zip(fields, rs.get_row_data()))
                    raw_c = str(rec.get("code") or "").strip()
                    try:
                        norm = normalize_code(raw_c, is_index=False)
                    except ValueError:
                        continue
                    if norm in seen:
                        continue
                    seen.add(norm)
                    nm = str(rec.get("code_name") or "").strip()
                    rows.append({"code": norm, "name": nm or norm})
        finally:
            if logged_in:
                bs.logout()
    except Exception as exc:
        logger.debug("BaoStock historical constituent fetch failed (%s @ %s): %s", bare, as_of_date, exc)
    return rows


def backfill_universe_snapshots_to_db(
    db: QuantDB,
    *,
    start_date: str = "2015-01-01",
    end_date: str | None = None,
    presets: list[str] | None = None,
    universe_name: str | None = None,
    exclude_beijing_exchange: bool = True,
    include_fundamental_risk: bool = False,
    allow_non_pit_fallback: bool = False,
    historical_constituent_fetcher: Callable[[str, str], list[dict[str, str]]] | None = None,
    risk_fetcher: Callable[[list[str] | None, str], dict[str, tuple[bool, str]]] | None = None,
    fallback_items: list[WatchlistItem] | None = None,
) -> dict[str, object]:
    """Backfill historical quarterly PIT universe snapshots to reduce survivorship bias in backtests.

    D0-5: When `allow_non_pit_fallback=False` (default), dates where historical constituents
    cannot be fetched are recorded in `non_pit_dates` instead of fabricating snapshots from
    today's watchlist.
    """
    from astock_quant.data.universe import expand_presets

    raw_presets = [p.strip().lower() for p in (presets or ["csi800"]) if p and p.strip()]
    eff_presets = expand_presets(raw_presets)
    uni_label = universe_name or "+".join(raw_presets or eff_presets)
    snap_dates = _generate_quarterly_snapshot_dates(start_date, end_date)
    if not snap_dates:
        return {
            "universe_name": uni_label,
            "dates_written": 0,
            "rows_written": 0,
            "non_pit_dates": [],
            "warnings": ["起始日期晚于结束日期，未生成快照"],
        }

    shared_bs = None
    if historical_constituent_fetcher is None:
        try:
            import baostock as bs

            lg = bs.login()
            if lg.error_code == "0":
                shared_bs = bs
                fetcher = lambda p, d: fetch_historical_index_constituents(p, d, manage_session=False)
            else:
                fetcher = fetch_historical_index_constituents
        except Exception:
            fetcher = fetch_historical_index_constituents
    else:
        fetcher = historical_constituent_fetcher
    all_inst = {m.code: m for m in db.list_instruments()}
    all_wl = (
        list(fallback_items)
        if fallback_items is not None
        else _items_from_codes_or_db(db)
    )
    stock_wl = [it for it in all_wl if it.asset_type == AssetType.STOCK]

    warnings: list[str] = []
    non_pit_dates: list[str] = []
    total_rows = 0
    dates_written = 0

    try:
        for dt in snap_dates:
            member_names: dict[str, str] = {}
            for preset in eff_presets:
                try:
                    cons = fetcher(preset, dt)
                except Exception as exc:
                    warnings.append(f"{preset}@{dt} 历史成分拉取异常: {exc}")
                    cons = []
                for r in cons or []:
                    raw_c = str(r.get("code") or "").strip()
                    if not raw_c:
                        continue
                    try:
                        norm = normalize_code(raw_c, is_index=False)
                    except ValueError:
                        continue
                    if exclude_beijing_exchange and norm.startswith("BJ"):
                        continue
                    member_names.setdefault(norm, str(r.get("name") or "").strip() or norm)

            # D0-5: Never silently backfill historical PIT snapshots with current watchlist
            if not member_names:
                non_pit_dates.append(dt)
                if not allow_non_pit_fallback:
                    warnings.append(f"{dt} 未获取到历史成分，已跳过（禁止用当前成分回填历史）")
                    continue
                for it in stock_wl:
                    if exclude_beijing_exchange and it.code.startswith("BJ"):
                        continue
                    meta = all_inst.get(it.code)
                    if meta is not None:
                        if meta.list_date and str(meta.list_date)[:10] > dt:
                            continue
                        if meta.delist_date and str(meta.delist_date)[:10] <= dt:
                            continue
                    member_names[it.code] = it.name

            if not member_names:
                continue

            risk_map: dict[str, tuple[bool, str]] = {}
            if include_fundamental_risk:
                try:
                    if risk_fetcher is not None:
                        risk_map = risk_fetcher(list(member_names.keys()), dt) or {}
                    else:
                        risk_map = fetch_fundamental_risk_map(list(member_names.keys()), as_of_date=dt)
                except Exception as exc:
                    warnings.append(f"{dt} 基本面排雷回填失败: {exc}")

            rows: list[UniverseSnapshotRow] = []
            for code, nm in sorted(member_names.items()):
                meta = all_inst.get(code)
                raw_ind = meta.industry if meta else ""
                ind = normalize_sw_industry(raw_ind, name=nm) if raw_ind else normalize_sw_industry("", name=nm)
                is_st = ("ST" in nm.upper()) or (bool(meta.is_st) if meta else False)
                fund_risk = bool(risk_map[code][0]) if code in risk_map else False
                rows.append(
                    UniverseSnapshotRow(
                        as_of_date=dt,
                        universe_name=uni_label,
                        code=code,
                        float_mv=0.0,
                        float_mv_status="data_missing",
                        is_st=is_st,
                        fundamental_risk=fund_risk,
                        industry=ind,
                    )
                )

            if rows:
                total_rows += db.upsert_universe_snapshots(rows)
                dates_written += 1
    finally:
        if shared_bs is not None:
            try:
                shared_bs.logout()
            except (OSError, RuntimeError, AttributeError) as exc:
                logger.debug("BaoStock logout cleanup failed: %s", exc)

    return {
        "universe_name": uni_label,
        "dates_written": dates_written,
        "rows_written": total_rows,
        "non_pit_dates": non_pit_dates,
        "warnings": warnings[:20],
    }


def audit_pit_snapshot_coverage(
    db: QuantDB,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    tracked_items: list[WatchlistItem] | None = None,
) -> dict[str, object]:
    """Audit PIT universe_snapshots against daily_bars and tracked universe stocks (D0-5)."""
    snaps = db.list_universe_snapshots_range(end_date=end_date)
    if start_date:
        snaps = {dt: m for dt, m in snaps.items() if dt >= start_date}
    bar_codes = set(db.list_bar_codes())
    source_items = (
        [it for it in tracked_items if it.enabled]
        if tracked_items is not None
        else db.list_watchlist(enabled_only=True)
    )
    enabled_stocks = {
        it.code
        for it in source_items
        if it.asset_type == AssetType.STOCK and it.use_market_regime
    }

    per_date: list[dict[str, object]] = []
    all_missing_codes: set[str] = set()
    total_members = 0
    total_missing = 0
    total_float_mv_missing = 0

    for dt in sorted(snaps.keys()):
        snap_map = snaps[dt]
        members = set(snap_map.keys())
        missing = sorted(members - bar_codes)
        mv_missing = sum(
            1
            for row in snap_map.values()
            if float(row.float_mv) <= 0.0 or row.float_mv_status == "data_missing"
        )
        all_missing_codes.update(missing)
        total_members += len(members)
        total_missing += len(missing)
        total_float_mv_missing += mv_missing
        per_date.append(
            {
                "as_of_date": dt,
                "member_count": len(members),
                "data_missing_count": len(missing),
                "data_missing_ratio": round(len(missing) / len(members), 4) if members else 0.0,
                "float_mv_missing_count": mv_missing,
                "float_mv_missing_ratio": round(mv_missing / len(members), 4) if members else 0.0,
            }
        )

    latest_members = set(snaps[max(snaps.keys())].keys()) if snaps else set()
    return {
        "snapshot_count": len(snaps),
        "total_member_rows": total_members,
        "total_data_missing_rows": total_missing,
        "overall_missing_ratio": round(total_missing / total_members, 4) if total_members else 0.0,
        "total_float_mv_missing_rows": total_float_mv_missing,
        "float_mv_missing_ratio": round(total_float_mv_missing / total_members, 4) if total_members else 0.0,
        "unique_data_missing_codes": sorted(all_missing_codes),
        "enabled_stock_count": len(enabled_stocks),
        "latest_snapshot_only_codes": sorted(latest_members - enabled_stocks),
        "enabled_only_codes": sorted(enabled_stocks - latest_members),
        "per_date": per_date,
    }


def backfill_csi800_liq1000_pit_proxy(
    db: QuantDB,
    *,
    start_date: str = "2015-01-01",
    end_date: str | None = None,
    base_universe: str = "csi800",
    target_universe: str = "csi800_liq1000",
    liq_top_n: int = 1000,
    adv_window: int = 20,
) -> dict[str, object]:
    """Build strictly causal historical PIT proxy snapshots for `csi800_liq1000` (P1-3).

    For each historical `as_of_date` in `base_universe` (e.g. quarterly `csi800` snapshots):
    1. Keep all `base_universe` members.
    2. Rank all non-base A-share stocks present in local `daily_bars` on/before `as_of_date`
       by trailing `adv_window`-day average daily `amount` (strictly causal: `trade_date <= as_of_date`).
    3. Take top `liq_top_n` liquid stocks and persist the combined snapshot under `target_universe`.
    """
    all_base_snaps = db.list_universe_snapshots_range(
        universe_name=base_universe,
        end_date=end_date,
    )
    base_snaps = {
        dt: members
        for dt, members in all_base_snaps.items()
        if not start_date or dt >= start_date
    }
    if not base_snaps:
        return {
            "base_universe": base_universe,
            "target_universe": target_universe,
            "snapshot_count": 0,
            "total_rows": 0,
            "date_range": [],
            "avg_members_per_date": 0.0,
            "warning": f"未找到基础快照 {base_universe!r}（{start_date} ~ {end_date or 'latest'}）",
        }

    all_inst = {m.code: m for m in db.list_instruments()}
    stock_codes = {
        code
        for code, meta in all_inst.items()
        if meta.asset_type == AssetType.STOCK
    }
    sorted_dates = sorted(base_snaps.keys())
    lookback_cal_days = max(45, int(adv_window * 2.5) + 15)
    total_rows = 0
    per_date_counts: list[int] = []

    for dt in sorted_dates:
        base_map = base_snaps[dt]
        rows: list[UniverseSnapshotRow] = []
        seen: set[str] = set()
        for code, row in base_map.items():
            seen.add(code)
            rows.append(
                row.model_copy(update={"universe_name": target_universe, "as_of_date": dt})
            )

        from datetime import timedelta

        try:
            dt_obj = date.fromisoformat(dt[:10])
            win_start = (dt_obj - timedelta(days=lookback_cal_days)).isoformat()
        except ValueError:
            win_start = "2000-01-01"

        # Strictly causal SQLite query: last `adv_window` active bars per stock with trade_date <= dt
        sql = """
            WITH ranked AS (
                SELECT
                    code,
                    amount,
                    ROW_NUMBER() OVER (PARTITION BY code ORDER BY trade_date DESC) AS rn
                FROM daily_bars
                WHERE trade_date > ? AND trade_date <= ?
                  AND volume > 0 AND amount > 0
            )
            SELECT code, AVG(amount) AS adv, COUNT(*) AS cnt
            FROM ranked
            WHERE rn <= ?
            GROUP BY code
            HAVING cnt >= ?
            ORDER BY adv DESC, code ASC
        """
        min_active_bars = max(5, min(10, adv_window // 2))
        with db._read_conn() as conn:
            cur = conn.execute(sql, (win_start, dt[:10], int(adv_window), int(min_active_bars)))
            ranked_rows = cur.fetchall()

        added_liq = 0
        for rec in ranked_rows:
            if added_liq >= int(liq_top_n):
                break
            c = str(rec["code"])
            if c in seen:
                continue
            if stock_codes:
                if c not in stock_codes:
                    continue
            else:
                # Fallback prefix filter if instruments table is sparse
                if not (c.startswith(("SH60", "SH68", "SZ00", "SZ30", "BJ"))):
                    continue
            meta = all_inst.get(c)
            if meta is not None:
                if meta.list_date and str(meta.list_date)[:10] > dt[:10]:
                    continue
                if meta.delist_date and str(meta.delist_date)[:10] <= dt[:10]:
                    continue
            fmv = float(meta.float_mv) if meta is not None else 0.0
            # Avoid retroactive ST taint for historically delisted stocks before delist_date
            is_delisted_later = bool(meta is not None and meta.delist_date and str(meta.delist_date)[:10] > dt[:10])
            rows.append(
                UniverseSnapshotRow(
                    as_of_date=dt,
                    universe_name=target_universe,
                    code=c,
                    float_mv=fmv,
                    float_mv_status="ok" if fmv > 0.0 else "data_missing",
                    is_st=False if is_delisted_later else (bool(meta.is_st) if meta is not None else False),
                    fundamental_risk=bool(meta.fundamental_risk) if meta is not None else False,
                    industry=str(meta.industry or "") if meta is not None else "",
                )
            )
            seen.add(c)
            added_liq += 1

        if rows:
            db.upsert_universe_snapshots(rows)
            total_rows += len(rows)
            per_date_counts.append(len(rows))

    return {
        "base_universe": base_universe,
        "target_universe": target_universe,
        "snapshot_count": len(per_date_counts),
        "total_rows": total_rows,
        "date_range": [sorted_dates[0], sorted_dates[-1]] if sorted_dates else [],
        "avg_members_per_date": round(total_rows / len(per_date_counts), 1) if per_date_counts else 0.0,
    }


def _normalize_iso_date(raw: object) -> str:
    """Normalize a raw date cell (YYYY-MM-DD / YYYYMMDD / Timestamp) into YYYY-MM-DD."""
    s = str(raw or "").strip()
    if not s or s.lower() in ("nan", "none", "nat", "-"):
        return ""
    s = s.split(" ")[0].replace("/", "-").strip()
    if len(s) == 8 and s.isdigit():
        s = f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    try:
        return date.fromisoformat(s[:10]).isoformat()
    except ValueError:
        return ""


def fetch_delisted_a_shares(
    *,
    min_delist_date: str = "2015-01-01",
    exclude_beijing_exchange: bool = True,
) -> list[dict[str, str]]:
    """Fetch official historical delisted A-share roster from SSE (AKShare) and SZSE (official XLSX).

    Returns deduplicated dicts with keys: `code`, `name`, `list_date`, `delist_date`, `exchange`.
    Only keeps A-share stock codes (`60*`/`68*`/`00*`/`30*`, excluding B-shares `900*`/`200*`).
    """
    import io
    import time

    import pandas as pd

    min_dt = _normalize_iso_date(min_delist_date) or "2015-01-01"
    merged: dict[str, dict[str, str]] = {}

    def _is_valid_a_share(bare6: str, exchange: str) -> bool:
        if len(bare6) != 6 or not bare6.isdigit():
            return False
        if exchange == "SSE":
            return bare6.startswith(("60", "68"))
        if exchange == "SZSE":
            return bare6.startswith(("00", "30"))
        if not exclude_beijing_exchange and bare6.startswith(("4", "8", "92")):
            return True
        return False

    # 1. SSE delisted roster via AKShare
    try:
        import akshare as ak

        fn = getattr(ak, "stock_info_sh_delist", None)
        if fn is not None:
            df_sh = fn(symbol="全部")
            if df_sh is not None and not df_sh.empty:
                cols = list(df_sh.columns)
                c_col = _pick_col(cols, ("公司代码", "证券代码", "股票代码", "code"))
                n_col = _pick_col(cols, ("公司简称", "证券简称", "股票简称", "name"))
                l_col = _pick_col(cols, ("上市日期", "list_date"))
                d_col = _pick_col(cols, ("暂停上市日期", "终止上市日期", "退市日期", "delist_date"))
                if c_col is not None and d_col is not None:
                    for r in df_sh.to_dict(orient="records"):
                        bare = str(r.get(c_col, "") or "").strip().zfill(6)
                        if not _is_valid_a_share(bare, "SSE"):
                            continue
                        delist_dt = _normalize_iso_date(r.get(d_col))
                        if not delist_dt or delist_dt < min_dt:
                            continue
                        list_dt = _normalize_iso_date(r.get(l_col)) if l_col else ""
                        code = normalize_code(bare, is_index=False)
                        nm = str(r.get(n_col, "") or "").strip() if n_col else code
                        merged[code] = {
                            "code": code,
                            "name": nm or code,
                            "list_date": list_dt,
                            "delist_date": delist_dt,
                            "exchange": "SSE",
                        }
    except Exception as exc:
        logger.warning("SSE delisted roster fetch failed: %s", exc)

    # 2. SZSE delisted roster via official SZSE ShowReport XLSX endpoint (with retry)
    szse_url = "https://www.szse.cn/api/report/ShowReport?SHOWTYPE=xlsx&CATALOGID=1793_ssgs&TABKEY=tab2"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.szse.cn/market/stock/suspend/index.html",
    }
    try:
        import requests

        content: bytes | None = None
        last_exc: Exception | None = None
        for attempt in range(5):
            try:
                resp = requests.get(szse_url, headers=headers, timeout=25)
                if resp.status_code == 200 and resp.content:
                    content = resp.content
                    break
            except Exception as exc:
                last_exc = exc
            time.sleep(1.0 * (attempt + 1))
        if content is None and last_exc is not None:
            logger.warning("SZSE delisted roster fetch failed after retries: %s", last_exc)
        if content is not None:
            df_sz = pd.read_excel(io.BytesIO(content), dtype=str)
            if df_sz is not None and not df_sz.empty:
                cols = list(df_sz.columns)
                c_col = _pick_col(cols, ("证券代码", "公司代码", "股票代码", "code"))
                n_col = _pick_col(cols, ("证券简称", "公司简称", "股票简称", "name"))
                l_col = _pick_col(cols, ("上市日期", "list_date"))
                d_col = _pick_col(cols, ("终止上市日期", "退市日期", "暂停上市日期", "delist_date"))
                if c_col is not None and d_col is not None:
                    for r in df_sz.to_dict(orient="records"):
                        bare = str(r.get(c_col, "") or "").strip().split(".")[0].zfill(6)
                        if not _is_valid_a_share(bare, "SZSE"):
                            continue
                        delist_dt = _normalize_iso_date(r.get(d_col))
                        if not delist_dt or delist_dt < min_dt:
                            continue
                        list_dt = _normalize_iso_date(r.get(l_col)) if l_col else ""
                        code = normalize_code(bare, is_index=False)
                        nm = str(r.get(n_col, "") or "").strip() if n_col else code
                        merged[code] = {
                            "code": code,
                            "name": nm or code,
                            "list_date": list_dt,
                            "delist_date": delist_dt,
                            "exchange": "SZSE",
                        }
    except Exception as exc:
        logger.warning("SZSE delisted roster parse failed: %s", exc)

    return [merged[c] for c in sorted(merged.keys())]


def backfill_delisted_stocks_to_db(
    db: QuantDB,
    *,
    start_date: str = "2015-01-01",
    min_delist_date: str | None = None,
    exclude_beijing_exchange: bool = True,
    max_workers: int = 8,
    roster_fetcher: Callable[[], list[dict[str, str]]] | None = None,
    bar_fetcher: Callable[[str, str, str], list[Any]] | None = None,
    skip_existing_bars: bool = True,
) -> dict[str, object]:
    """Backfill historical delisted A-shares into `instruments`, `security_status_history`, and `daily_bars`.

    Strictly preserves PIT causality and production safety:
    - Never mutates `watchlist` or `config_releases`.
    - Sets `instruments.is_st = False` (to prevent retroactive ST taint from final `*ST/退` names)
      and writes two `security_status_history` rows per stock:
      1) `NORMAL` from `list_date` (or `1990-01-01`) to `delist_date - 1d`
      2) `DELISTED` from `delist_date` to `9999-12-31`
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from datetime import timedelta

    eff_min_delist = min_delist_date or start_date
    if roster_fetcher is not None:
        roster = roster_fetcher()
    else:
        live_roster = fetch_delisted_a_shares(
            min_delist_date=eff_min_delist,
            exclude_beijing_exchange=exclude_beijing_exchange,
        )
        merged_roster: dict[str, dict[str, str]] = {}
        for m in db.list_instruments():
            d_dt = _normalize_iso_date(m.delist_date)
            if d_dt and d_dt >= eff_min_delist[:10]:
                if exclude_beijing_exchange and m.code.startswith("BJ"):
                    continue
                merged_roster[m.code] = {
                    "code": m.code,
                    "name": m.name or m.code,
                    "list_date": _normalize_iso_date(m.list_date),
                    "delist_date": d_dt,
                    "exchange": "SSE" if m.code.startswith("SH") else "SZSE",
                }
        for r in live_roster:
            c = str(r.get("code") or "").strip()
            if c:
                merged_roster[c] = r
        roster = [merged_roster[c] for c in sorted(merged_roster.keys())]
    if not roster:
        return {
            "roster_count": 0,
            "sse_count": 0,
            "szse_count": 0,
            "instruments_written": 0,
            "status_rows_written": 0,
            "bars_stocks_fetched": 0,
            "bars_stocks_skipped": 0,
            "bars_stocks_empty": 0,
            "bars_rows_written": 0,
            "warnings": ["退市股名单拉取为空"],
        }

    existing_inst = db.get_instruments_batch([str(r["code"]) for r in roster if r.get("code")])
    existing_bar_codes = set(db.list_bar_codes()) if skip_existing_bars else set()

    inst_updates: list[InstrumentMeta] = []
    status_records: list[SecurityStatusRecord] = []
    fetch_jobs: list[tuple[str, str, str]] = []
    sse_count = 0
    szse_count = 0
    skipped_bars = 0

    for rec in roster:
        raw_code = str(rec.get("code") or "").strip()
        delist_dt = _normalize_iso_date(rec.get("delist_date"))
        if not raw_code or not delist_dt:
            continue
        code = normalize_code(raw_code, is_index=False)
        if exclude_beijing_exchange and code.startswith("BJ"):
            continue
        name = str(rec.get("name") or code).strip() or code
        list_dt = _normalize_iso_date(rec.get("list_date"))
        exch = str(rec.get("exchange") or ("SSE" if code.startswith("SH") else "SZSE")).upper()
        if exch == "SSE":
            sse_count += 1
        elif exch == "SZSE":
            szse_count += 1

        old = existing_inst.get(code)
        bm = (old.benchmark_code if old and old.benchmark_code else default_style_benchmark(code, AssetType.STOCK, name))
        ind = (old.industry if old and old.industry else normalize_sw_industry("", name=name))
        meta = build_instrument_meta(
            code=code,
            name=name,
            asset_type=AssetType.STOCK,
            limit_pct=default_limit_pct(code, AssetType.STOCK, name),
            benchmark_code=bm,
            industry=ind,
            list_date=list_dt or (old.list_date if old else ""),
        ).model_copy(
            update={
                "is_st": False,
                "delist_date": delist_dt,
                "float_mv": old.float_mv if old else 0.0,
                "fundamental_risk": old.fundamental_risk if old else False,
                "fundamental_risk_reason": old.fundamental_risk_reason if old else "",
            }
        )
        inst_updates.append(meta)

        normal_from = list_dt or "1990-01-01"
        try:
            delist_obj = date.fromisoformat(delist_dt)
            normal_to = (delist_obj - timedelta(days=1)).isoformat()
        except ValueError:
            normal_to = delist_dt
        if normal_from <= normal_to:
            status_records.append(
                SecurityStatusRecord(
                    code=code,
                    status_type="NORMAL",
                    effective_from=normal_from,
                    effective_to=normal_to,
                    detail=name,
                    source="delisted_backfill",
                )
            )
        status_records.append(
            SecurityStatusRecord(
                code=code,
                status_type="DELISTED",
                effective_from=delist_dt,
                effective_to="9999-12-31",
                detail=name,
                source="delisted_backfill",
            )
        )

        if skip_existing_bars and code in existing_bar_codes:
            skipped_bars += 1
        else:
            eff_start = max(start_date[:10], list_dt) if list_dt else start_date[:10]
            if eff_start <= delist_dt:
                fetch_jobs.append((code, eff_start, delist_dt))

    if inst_updates:
        db.upsert_instruments_batch(inst_updates, overwrite_manual_fields=True)
    if status_records:
        db.upsert_security_status_history(status_records)

    if bar_fetcher is None:
        from astock_quant.data.providers import TencentHttpProvider

        provider = TencentHttpProvider()

        def _default_bar_fetcher(code: str, s_dt: str, e_dt: str) -> list[Any]:
            return provider.fetch_history(code, AssetType.STOCK, s_dt, e_dt)

        fetcher_fn = _default_bar_fetcher
    else:
        fetcher_fn = bar_fetcher

    bars_stocks_fetched = 0
    bars_stocks_empty = 0
    bars_rows_written = 0
    warnings: list[str] = []

    def _run_one(job: tuple[str, str, str]) -> tuple[str, list[Any], str | None]:
        c, s_dt, e_dt = job
        try:
            bars = fetcher_fn(c, s_dt, e_dt) or []
            return c, bars, None
        except Exception as exc:
            return c, [], str(exc)

    if fetch_jobs:
        workers = max(1, min(int(max_workers), len(fetch_jobs)))
        if workers == 1:
            results = [_run_one(j) for j in fetch_jobs]
        else:
            results = []
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(_run_one, j) for j in fetch_jobs]
                for fut in as_completed(futs):
                    results.append(fut.result())

        for code, bars, err in results:
            if err:
                bars_stocks_empty += 1
                if len(warnings) < 20:
                    warnings.append(f"{code} 日线拉取失败: {err}")
                continue
            if not bars:
                bars_stocks_empty += 1
                continue
            written = db.upsert_bars(bars, source="delisted_backfill")
            bars_rows_written += int(written)
            bars_stocks_fetched += 1

    return {
        "roster_count": len(inst_updates),
        "sse_count": sse_count,
        "szse_count": szse_count,
        "instruments_written": len(inst_updates),
        "status_rows_written": len(status_records),
        "bars_stocks_fetched": bars_stocks_fetched,
        "bars_stocks_skipped": skipped_bars,
        "bars_stocks_empty": bars_stocks_empty,
        "bars_rows_written": bars_rows_written,
        "warnings": warnings,
    }
