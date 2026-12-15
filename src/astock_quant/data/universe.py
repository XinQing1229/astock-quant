from __future__ import annotations

import logging
from datetime import date
from typing import Any, Callable

from astock_quant.core.utils import pick_col as _pick_col
from astock_quant.data.symbol import (
    build_instrument_meta,
    default_limit_pct,
    default_style_benchmark,
    default_use_market_regime,
    detect_asset_type,
    normalize_code,
)
from astock_quant.models import (
    AssetType,
    InstrumentMeta,
    SecurityStatusRecord,
    UniverseSnapshotRow,
    UniverseSyncResult,
    WatchlistItem,
)
from astock_quant.storage.db import QuantDB

logger = logging.getLogger(__name__)

# Supported index universe presets mapped to 6-digit CSI/SSE/SZSE index codes
INDEX_PRESETS: dict[str, tuple[str, str]] = {
    "hs300": ("000300", "沪深300"),
    "zz500": ("000905", "中证500"),
    "zz1000": ("000852", "中证1000"),
    "sz50": ("000016", "上证50"),
    "cyb": ("399006", "创业板指"),
    "kc50": ("000688", "科创50"),
}

# Composite multi-index research universe presets
COMPOSITE_PRESETS: dict[str, list[str]] = {
    "csi300": ["hs300"],
    "csi800": ["hs300", "zz500"],
    "csi800_liq1000": ["hs300", "zz500", "zz1000"],
}

# Decoupled low-correlation cross-asset defensive ETFs (never mixed into A-share cross-section)
DEFENSIVE_ETFS: list[dict[str, object]] = [
    {"code": "SH511010", "name": "国债ETF", "use_market_regime": False, "industry": "债券避险ETF"},
    {"code": "SH518880", "name": "黄金ETF", "use_market_regime": False, "industry": "商品避险ETF"},
    {"code": "SH513500", "name": "标普500ETF", "use_market_regime": False, "industry": "跨境ETF"},
    {"code": "SH513100", "name": "纳指ETF", "use_market_regime": False, "industry": "跨境ETF"},
]

# Curated liquid A-share broad-base, sector, commodity & cross-border ETFs (legacy full list)
CURATED_ETFS: list[dict[str, object]] = [
    {"code": "SH510300", "name": "沪深300ETF", "use_market_regime": True, "industry": "宽基ETF"},
    {"code": "SH510500", "name": "中证500ETF", "use_market_regime": True, "industry": "宽基ETF"},
    {"code": "SH512100", "name": "中证1000ETF", "use_market_regime": True, "industry": "宽基ETF"},
    {"code": "SH563300", "name": "中证2000ETF", "use_market_regime": True, "industry": "宽基ETF"},
    {"code": "SZ159915", "name": "创业板ETF", "use_market_regime": True, "industry": "宽基ETF"},
    {"code": "SH588000", "name": "科创50ETF", "use_market_regime": True, "industry": "宽基ETF"},
    {"code": "SH510050", "name": "上证50ETF", "use_market_regime": True, "industry": "宽基ETF"},
    {"code": "SH510880", "name": "红利ETF", "use_market_regime": True, "industry": "红利ETF"},
    {"code": "SH512880", "name": "证券ETF", "use_market_regime": True, "industry": "金融ETF"},
    {"code": "SH512480", "name": "半导体ETF", "use_market_regime": True, "industry": "科技ETF"},
    {"code": "SH512010", "name": "医药ETF", "use_market_regime": True, "industry": "医药ETF"},
    {"code": "SZ159928", "name": "消费ETF", "use_market_regime": True, "industry": "消费ETF"},
    {"code": "SH515030", "name": "新能源车ETF", "use_market_regime": True, "industry": "制造ETF"},
    {"code": "SH512660", "name": "军工ETF", "use_market_regime": True, "industry": "军工ETF"},
    {"code": "SH562500", "name": "机器人ETF", "use_market_regime": True, "industry": "制造ETF"},
    *DEFENSIVE_ETFS,
]



def fetch_index_constituents(index_preset_or_code: str) -> list[dict[str, str]]:
    """Fetch constituent stocks for an index preset ('hs300', 'zz500', ...) or 6-digit index code."""
    key = index_preset_or_code.strip().lower()
    bare = INDEX_PRESETS[key][0] if key in INDEX_PRESETS else index_preset_or_code.strip()[-6:]

    rows: list[dict[str, str]] = []
    seen: set[str] = set()

    # 1. AKShare CSIndex / general constituent API
    try:
        import akshare as ak

        df = None
        for fn_name in ("index_stock_cons_csindex", "index_stock_cons"):
            fn = getattr(ak, fn_name, None)
            if fn is None:
                continue
            try:
                cand = fn(symbol=bare)
                if cand is not None and not cand.empty:
                    df = cand
                    break
            except Exception:
                continue
        if df is not None and not df.empty:
            cols = list(df.columns)
            code_col = _pick_col(cols, ("成分券代码", "品种代码", "股票代码", "code"))
            name_col = _pick_col(cols, ("成分券名称", "品种名称", "股票名称", "名称", "name"))
            if code_col is not None:
                for r in df.to_dict(orient="records"):
                    raw_c = str(r.get(code_col, "") or "").strip()
                    if not raw_c:
                        continue
                    try:
                        norm = normalize_code(raw_c, is_index=False)
                    except ValueError:
                        continue
                    if norm in seen:
                        continue
                    seen.add(norm)
                    nm = str(r.get(name_col, "") or "").strip() if name_col else ""
                    rows.append({"code": norm, "name": nm or norm})
                if rows:
                    return rows
    except Exception as exc:
        logger.debug("AKShare constituent fetch failed for %s: %s", bare, exc)

    # 2. BaoStock fallback for hs300 / zz500 / sz50
    try:
        import baostock as bs

        query_map = {
            "000300": "query_hs300_stocks",
            "000905": "query_zz500_stocks",
            "000016": "query_sz50_stocks",
        }
        qname = query_map.get(bare)
        if qname and hasattr(bs, qname):
            lg = bs.login()
            if lg.error_code == "0":
                try:
                    rs = getattr(bs, qname)()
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
                    bs.logout()
            if rows:
                return rows
    except Exception as exc:
        logger.debug("BaoStock constituent fetch failed for %s: %s", bare, exc)

    return rows


def fetch_stock_metadata_map(
    codes: list[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Bulk-fetch stock industry, list_date, delist_date, and name via BaoStock / AKShare."""
    wanted = {normalize_code(c) for c in codes} if codes else None
    meta_map: dict[str, dict[str, str]] = {}

    def _merge(code: str, **fields: str) -> None:
        if wanted is not None and code not in wanted:
            return
        entry = meta_map.setdefault(code, {})
        for k, v in fields.items():
            val = str(v or "").strip()
            if val:
                entry[k] = val

    # 1. BaoStock bulk query_stock_industry() + query_stock_basic() (O(1) calls for whole A-share market)
    try:
        import baostock as bs

        lg = bs.login()
        if lg.error_code == "0":
            try:
                if hasattr(bs, "query_stock_industry"):
                    rs_ind = bs.query_stock_industry()
                    if rs_ind.error_code == "0":
                        fields = list(rs_ind.fields)
                        while rs_ind.next():
                            rec = dict(zip(fields, rs_ind.get_row_data()))
                            try:
                                norm = normalize_code(str(rec.get("code") or ""))
                            except ValueError:
                                continue
                            _merge(
                                norm,
                                name=str(rec.get("code_name") or ""),
                                industry=str(rec.get("industry") or ""),
                            )
                if hasattr(bs, "query_stock_basic"):
                    rs_basic = bs.query_stock_basic()
                    if rs_basic.error_code == "0":
                        fields = list(rs_basic.fields)
                        while rs_basic.next():
                            rec = dict(zip(fields, rs_basic.get_row_data()))
                            try:
                                norm = normalize_code(str(rec.get("code") or ""))
                            except ValueError:
                                continue
                            _merge(
                                norm,
                                name=str(rec.get("code_name") or ""),
                                list_date=str(rec.get("ipoDate") or ""),
                                delist_date=str(rec.get("outDate") or ""),
                            )
            finally:
                bs.logout()
    except Exception as exc:
        logger.debug("BaoStock bulk metadata fetch failed: %s", exc)

    # 2. AKShare name fallback when entries lack names
    if wanted is None or any(c not in meta_map or not meta_map[c].get("industry") for c in wanted):
        try:
            import akshare as ak

            fn_info = getattr(ak, "stock_info_a_code_name", None)
            if fn_info is not None and (wanted is None or any(c not in meta_map for c in wanted)):
                df_info = fn_info()
                if df_info is not None and not df_info.empty:
                    for r in df_info.to_dict(orient="records"):
                        try:
                            norm = normalize_code(str(r.get("code") or ""))
                        except ValueError:
                            continue
                        _merge(norm, name=str(r.get("name") or ""))
        except Exception as exc:
            logger.debug("AKShare stock_info_a_code_name failed: %s", exc)

    return meta_map


def _parse_universe_tags(notes: str) -> set[str]:
    for part in str(notes or "").split("|"):
        part = part.strip()
        if part.startswith("universe:"):
            return {t.strip() for t in part[len("universe:") :].split(",") if t.strip()}
    return set()


def _format_universe_notes(existing_notes: str, tags: set[str]) -> str:
    other_parts = [
        p.strip()
        for p in str(existing_notes or "").split("|")
        if p.strip() and not p.strip().startswith("universe:")
    ]
    if tags:
        other_parts.insert(0, "universe:" + ",".join(sorted(tags)))
    return " | ".join(other_parts)


def expand_presets(presets: list[str] | None) -> list[str]:
    raw = [p.strip().lower() for p in (presets or ["hs300"]) if p and p.strip()]
    out: list[str] = []
    for p in raw:
        if p in COMPOSITE_PRESETS:
            for sub in COMPOSITE_PRESETS[p]:
                if sub not in out:
                    out.append(sub)
        elif p not in out:
            out.append(p)
    return out


def _collect_float_mv(
    df: Any,
    wanted: set[str] | None,
    code_col: str,
    mv_col: str,
    scale: float,
) -> dict[str, float]:
    """Extract {normalized_code: float_mv_RMB} from a bulk spot frame."""
    out: dict[str, float] = {}
    for r in df.to_dict(orient="records"):
        raw_c = str(r.get(code_col, "") or "").strip()
        if not raw_c:
            continue
        try:
            norm = normalize_code(raw_c, is_index=False)
        except ValueError:
            continue
        if wanted is not None and norm not in wanted:
            continue
        try:
            mv = float(r.get(mv_col, 0.0) or 0.0)
        except (TypeError, ValueError):
            mv = 0.0
        mv = mv * scale
        if mv > 0.0:
            out[norm] = mv
    return out


def fetch_float_mv_map(codes: list[str] | None = None) -> dict[str, float]:
    """Bulk fetch of A-share circulating market cap (RMB) with a non-Eastmoney fallback.

    Tries Tencent (`stock_zh_a_spot_tx`, `ltsz` in 亿元 -> x1e8) first to avoid Eastmoney
    push2 throttling, then Eastmoney (`stock_zh_a_spot_em`, already RMB). Failures are
    surfaced at WARNING level so callers know neutralization degrades to `log(ADV20)`.
    """
    wanted = {normalize_code(c) for c in codes} if codes else None
    try:
        import akshare as ak
    except Exception as exc:
        logger.warning("AKShare unavailable; float_mv refresh skipped: %s", exc)
        return {}

    # Primary: Tencent bulk spot (non-Eastmoney, 流通市值 in 亿元)
    try:
        fn = getattr(ak, "stock_zh_a_spot_tx", None)
        if fn is not None:
            df = fn()
            if df is not None and not df.empty:
                cols = list(df.columns)
                code_col = _pick_col(cols, ("code", "代码"))
                mv_col = _pick_col(cols, ("ltsz", "流通市值", "float_mv"))
                if code_col is not None and mv_col is not None:
                    out = _collect_float_mv(df, wanted, code_col, mv_col, 1e8)
                    if out:
                        logger.debug("float_mv resolved from Tencent spot: %d codes", len(out))
                        return out
            logger.warning("Tencent float_mv returned no usable rows; trying Eastmoney")
        else:
            logger.warning("stock_zh_a_spot_tx unavailable; trying Eastmoney")
    except Exception as exc:
        logger.warning("Tencent float_mv fetch failed (%s); trying Eastmoney", exc)

    # Fallback: Eastmoney bulk spot (already RMB)
    try:
        fn = getattr(ak, "stock_zh_a_spot_em", None)
        if fn is None:
            logger.warning("Both float_mv sources unavailable; degrading to log(ADV20)")
            return {}
        df = fn()
        if df is None or df.empty:
            logger.warning("Eastmoney spot returned empty; degrading to log(ADV20)")
            return {}
        cols = list(df.columns)
        code_col = _pick_col(cols, ("代码", "code"))
        mv_col = _pick_col(cols, ("流通市值", "float_mv", "总市值"))
        if code_col is None or mv_col is None:
            logger.warning("Unexpected Eastmoney spot columns %s; degrading to log(ADV20)", cols)
            return {}
        out = _collect_float_mv(df, wanted, code_col, mv_col, 1.0)
        if out:
            logger.debug("float_mv resolved from Eastmoney spot: %d codes", len(out))
        else:
            logger.warning("float_mv fetch produced no usable rows; degrading to log(ADV20)")
        return out
    except Exception as exc:
        logger.warning("Eastmoney float_mv fetch failed; degrading to log(ADV20): %s", exc)
        return {}


def decouple_etf_pool(
    db: QuantDB,
    *,
    keep_defensive_only: bool = True,
    items: list[WatchlistItem] | None = None,
    write_watchlist: bool = True,
) -> dict[str, Any]:
    """Disable mixed A-share equity ETFs & duplicate high-vol ETFs while preserving held positions."""
    held_codes = db.list_all_held_codes()
    defensive_codes = {normalize_code(str(e["code"]), is_index=False) for e in DEFENSIVE_ETFS}
    source_items = list(items) if items is not None else db.list_watchlist(enabled_only=False)
    to_update: list[WatchlistItem] = []
    updated_map: dict[str, WatchlistItem] = {it.code: it for it in source_items}
    deactivated = 0
    protected = 0

    for it in source_items:
        if it.asset_type != AssetType.ETF:
            continue
        if keep_defensive_only and it.code not in defensive_codes:
            if it.code in held_codes:
                protected += 1
                prot_item = it.model_copy(update={"enabled": True, "protected_holding": True})
                updated_map[it.code] = prot_item
                continue
            if it.enabled:
                dis_item = it.model_copy(update={"enabled": False})
                to_update.append(dis_item)
                updated_map[it.code] = dis_item
                deactivated += 1

    existing_map = {it.code: it for it in source_items}
    added_def = 0
    inst_updates: list[InstrumentMeta] = []
    for etf in DEFENSIVE_ETFS:
        code = normalize_code(str(etf["code"]), is_index=False)
        name = str(etf["name"])
        ind = str(etf.get("industry") or "避险ETF")
        old = existing_map.get(code)
        if old is None:
            added_def += 1
        def_item = WatchlistItem(
            code=code,
            name=name,
            asset_type=AssetType.ETF,
            limit_pct=default_limit_pct(code, AssetType.ETF, name),
            use_market_regime=False,
            enabled=True,
            notes=_format_universe_notes(old.notes if old else "", {"defensive_etf"}),
            benchmark_code="SH000300",
        )
        to_update.append(def_item)
        updated_map[code] = def_item
        inst_updates.append(
            build_instrument_meta(
                code=code,
                name=name,
                asset_type=AssetType.ETF,
                limit_pct=default_limit_pct(code, AssetType.ETF, name),
                benchmark_code="SH000300",
                industry=ind,
            )
        )

    if write_watchlist and to_update:
        db.upsert_watchlist_batch(to_update)
    if inst_updates:
        db.upsert_instruments_batch(inst_updates, overwrite_manual_fields=False)
    res: dict[str, Any] = {"deactivated": deactivated, "protected": protected, "defensive_added": added_def}
    if not write_watchlist:
        res["items"] = [updated_map[c] for c in sorted(updated_map)]
    return res


def _resolve_universe_items_internal(
    db: QuantDB,
    *,
    presets: list[str] | None = None,
    include_etfs: bool = True,
    defensive_etfs_only: bool = False,
    exclude_beijing_exchange: bool = True,
    save_snapshot: bool = True,
    snapshot_date: str | None = None,
    universe_name: str | None = None,
    deactivate_removed: bool = True,
    enrich_metadata: bool = True,
    style_benchmarks: dict[str, str] | None = None,
    constituent_fetcher: Callable[[str], list[dict[str, str]]] | None = None,
    metadata_fetcher: Callable[[list[str] | None], dict[str, dict[str, str]]] | None = None,
    float_mv_fetcher: Callable[[list[str] | None], dict[str, float]] | None = None,
    existing_items: list[WatchlistItem] | None = None,
    write_watchlist: bool = True,
) -> tuple[list[WatchlistItem], UniverseSyncResult]:
    raw_presets = [p.strip().lower() for p in (presets or ["hs300"]) if p and p.strip()]
    eff_presets = expand_presets(raw_presets)
    fetch_cons = constituent_fetcher or fetch_index_constituents
    fetch_meta = metadata_fetcher or fetch_stock_metadata_map

    warnings: list[str] = []
    existing_list = (
        list(existing_items)
        if existing_items is not None
        else (db.list_watchlist(enabled_only=False) if write_watchlist else [])
    )
    existing_wl = {item.code: item for item in existing_list}
    existing_inst = db.get_instruments_batch(list(existing_wl.keys()))
    held_codes = db.list_all_held_codes()

    merged: dict[str, dict[str, object]] = {}

    for preset in eff_presets:
        if preset not in INDEX_PRESETS:
            warnings.append(f"未知指数预设: {preset}")
            continue
        cons = fetch_cons(preset)
        if not cons:
            warnings.append(f"指数成分拉取为空: {preset} ({INDEX_PRESETS[preset][1]})")
            continue
        for row in cons:
            raw_c = str(row.get("code") or "").strip()
            if not raw_c:
                continue
            try:
                norm = normalize_code(raw_c, is_index=False)
            except ValueError:
                continue
            if exclude_beijing_exchange and norm.startswith("BJ"):
                continue
            spec = merged.setdefault(
                norm,
                {
                    "code": norm,
                    "name": str(row.get("name") or "").strip() or norm,
                    "asset_type": detect_asset_type(norm),
                    "use_market_regime": True,
                    "industry": str(row.get("industry") or "").strip(),
                    "list_date": str(row.get("list_date") or "").strip(),
                    "delist_date": str(row.get("delist_date") or "").strip(),
                    "float_mv": float(row.get("float_mv") or 0.0),
                    "fundamental_risk": bool(row.get("fundamental_risk", False)),
                    "fundamental_risk_reason": str(row.get("fundamental_risk_reason") or "").strip(),
                    "tags": set(),
                },
            )
            if row.get("name") and spec["name"] == norm:
                spec["name"] = str(row["name"]).strip()
            if row.get("industry") and not spec["industry"]:
                spec["industry"] = str(row["industry"]).strip()
            if row.get("float_mv") and float(spec.get("float_mv") or 0.0) <= 0.0:
                spec["float_mv"] = float(row["float_mv"])
            spec["tags"].add(preset)  # type: ignore[attr-defined]

    if include_etfs:
        etf_source = DEFENSIVE_ETFS if defensive_etfs_only else CURATED_ETFS
        for etf in etf_source:
            norm = normalize_code(str(etf["code"]), is_index=False)
            spec = merged.setdefault(
                norm,
                {
                    "code": norm,
                    "name": str(etf["name"]),
                    "asset_type": AssetType.ETF,
                    "use_market_regime": bool(etf.get("use_market_regime", default_use_market_regime(norm, AssetType.ETF))),
                    "industry": str(etf.get("industry") or "ETF"),
                    "list_date": "",
                    "delist_date": "",
                    "float_mv": 0.0,
                    "fundamental_risk": False,
                    "fundamental_risk_reason": "",
                    "tags": set(),
                },
            )
            spec["tags"].add("defensive_etf" if defensive_etfs_only else "etf")  # type: ignore[attr-defined]

    if not merged:
        return list(existing_list), UniverseSyncResult(
            presets=eff_presets,
            warnings=warnings or ["未拉取到任何可用标的数据，自选池未变更"],
        )

    stock_codes = [c for c, sp in merged.items() if sp["asset_type"] == AssetType.STOCK]
    bulk_meta: dict[str, dict[str, str]] = {}
    mv_map: dict[str, float] = {}
    if enrich_metadata and stock_codes:
        try:
            bulk_meta = fetch_meta(stock_codes)
        except Exception as exc:
            warnings.append(f"行业与上市元数据批量补全失败: {exc}")
        if float_mv_fetcher is not None:
            try:
                mv_map = float_mv_fetcher(stock_codes)
            except Exception as exc:
                warnings.append(f"流通市值批量补全失败: {exc}")
            if stock_codes and not mv_map:
                warnings.append(
                    "流通市值批量补全返回空（数据源限流或接口变更），本次回退 log(ADV20) 市值中性化"
                )

    wl_to_upsert: list[WatchlistItem] = []
    inst_to_upsert: list[InstrumentMeta] = []
    snap_rows: list[UniverseSnapshotRow] = []
    snap_dt = snapshot_date or date.today().isoformat()
    uni_label = universe_name or "+".join(raw_presets or eff_presets)
    added_count = 0
    updated_count = 0
    industry_filled_count = 0

    for norm, spec in sorted(merged.items()):
        atype: AssetType = spec["asset_type"]  # type: ignore[assignment]
        extra = bulk_meta.get(norm, {})
        resolved_name = str(spec["name"] or extra.get("name") or norm).strip()
        if resolved_name == norm and extra.get("name"):
            resolved_name = extra["name"]

        old_wl = existing_wl.get(norm)
        old_inst = existing_inst.get(norm)
        resolved_industry = (
            str(spec["industry"] or "").strip()
            or str(extra.get("industry") or "").strip()
            or (old_inst.industry if old_inst else "")
        )
        if resolved_industry:
            industry_filled_count += 1
        resolved_list_date = (
            str(spec["list_date"] or "").strip()
            or str(extra.get("list_date") or "").strip()
            or (old_inst.list_date if old_inst else "")
        )
        resolved_delist_date = (
            str(spec["delist_date"] or "").strip()
            or str(extra.get("delist_date") or "").strip()
            or (old_inst.delist_date if old_inst else "")
        )
        resolved_mv = (
            float(mv_map.get(norm, 0.0))
            or float(spec.get("float_mv") or 0.0)
            or float(extra.get("float_mv") or 0.0)
            or (old_inst.float_mv if old_inst else 0.0)
        )
        resolved_fund_risk = bool(spec.get("fundamental_risk", False)) or (
            old_inst.fundamental_risk if old_inst else False
        )
        resolved_fund_reason = str(spec.get("fundamental_risk_reason") or "").strip() or (
            old_inst.fundamental_risk_reason if old_inst else ""
        )

        bm_code = (
            old_wl.benchmark_code
            if (old_wl and old_wl.benchmark_code)
            else default_style_benchmark(norm, atype, resolved_name, style_benchmarks)
        )
        limit_pct = default_limit_pct(norm, atype, resolved_name)
        new_tags: set[str] = set(spec["tags"])  # type: ignore[arg-type]
        notes = _format_universe_notes(old_wl.notes if old_wl else "", new_tags)

        wl_item = WatchlistItem(
            code=norm,
            name=resolved_name,
            asset_type=atype,
            limit_pct=limit_pct,
            use_market_regime=(
                old_wl.use_market_regime
                if old_wl is not None
                else bool(spec["use_market_regime"])
            ),
            enabled=True,
            notes=notes,
            benchmark_code=bm_code,
        )
        wl_to_upsert.append(wl_item)

        meta = build_instrument_meta(
            code=norm,
            name=resolved_name,
            asset_type=atype,
            limit_pct=limit_pct,
            benchmark_code=bm_code,
            industry=resolved_industry,
            list_date=resolved_list_date,
        ).model_copy(
            update={
                "delist_date": resolved_delist_date,
                "float_mv": resolved_mv,
                "fundamental_risk": resolved_fund_risk,
                "fundamental_risk_reason": resolved_fund_reason,
            }
        )
        inst_to_upsert.append(meta)

        if save_snapshot and atype == AssetType.STOCK:
            snap_rows.append(
                UniverseSnapshotRow(
                    as_of_date=snap_dt,
                    universe_name=uni_label,
                    code=norm,
                    float_mv=resolved_mv,
                    float_mv_status="ok" if resolved_mv > 0.0 else "data_missing",
                    is_st=meta.is_st,
                    fundamental_risk=resolved_fund_risk,
                    industry=resolved_industry,
                )
            )

        if old_wl is None:
            added_count += 1
        else:
            updated_count += 1

    # Constituent exit protection: deactivate removed universe items ONLY if not currently held
    deactivated_count = 0
    protected_held_codes: list[str] = []
    resolved_map: dict[str, WatchlistItem] = {it.code: it for it in wl_to_upsert}
    if deactivate_removed:
        imported_codes = set(merged.keys())
        for code, old_wl in existing_wl.items():
            if code in imported_codes:
                continue
            tags = _parse_universe_tags(old_wl.notes)
            if not tags:
                resolved_map[code] = old_wl
                continue  # Never deactivate user manually-added symbols
            if code in held_codes:
                protected_held_codes.append(code)
                prot_item = old_wl.model_copy(update={"enabled": True, "protected_holding": True})
                resolved_map[code] = prot_item
                if not old_wl.enabled:
                    wl_to_upsert.append(prot_item)
                continue
            if old_wl.enabled:
                dis_item = old_wl.model_copy(update={"enabled": False})
                wl_to_upsert.append(dis_item)
                deactivated_count += 1
    else:
        for code, old_wl in existing_wl.items():
            if code not in resolved_map:
                resolved_map[code] = old_wl

    if not write_watchlist:
        for hc in sorted(held_codes):
            if hc in resolved_map:
                continue
            meta = db.get_instrument(hc)
            atype = meta.asset_type if meta else detect_asset_type(hc)
            nm = meta.name if meta else hc
            protected_held_codes.append(hc)
            resolved_map[hc] = WatchlistItem(
                code=hc,
                name=nm,
                asset_type=atype,
                limit_pct=meta.limit_pct if meta else default_limit_pct(hc, atype, nm),
                use_market_regime=default_use_market_regime(hc, atype),
                enabled=True,
                protected_holding=True,
                notes="protected_holding:removed_from_universe",
                benchmark_code=(meta.benchmark_code if meta and meta.benchmark_code else default_style_benchmark(hc, atype, nm, style_benchmarks)),
            )

    if write_watchlist:
        db.upsert_watchlist_batch(wl_to_upsert)
    db.upsert_instruments_batch(inst_to_upsert, overwrite_manual_fields=False)
    status_records: list[SecurityStatusRecord] = []
    for meta in inst_to_upsert:
        if meta.is_st:
            status_records.append(
                SecurityStatusRecord(
                    code=meta.code,
                    status_type="ST",
                    effective_from=snap_dt,
                    detail=meta.name,
                    source="universe_sync",
                )
            )
        if meta.delist_date:
            status_records.append(
                SecurityStatusRecord(
                    code=meta.code,
                    status_type="DELISTED",
                    effective_from=str(meta.delist_date)[:10],
                    detail=meta.name,
                    source="universe_sync",
                )
            )
    if status_records:
        db.upsert_security_status_history(status_records)
    if save_snapshot and snap_rows:
        db.upsert_universe_snapshots(snap_rows)

    resolved_items = [resolved_map[c] for c in sorted(resolved_map)]
    result = UniverseSyncResult(
        presets=eff_presets,
        total_imported=len(merged),
        added_count=added_count,
        updated_count=updated_count,
        deactivated_count=deactivated_count,
        protected_held_codes=sorted(set(protected_held_codes)),
        industry_filled_count=industry_filled_count,
        warnings=warnings,
    )
    return resolved_items, result


def resolve_draft_universe_items(
    db: QuantDB,
    *,
    presets: list[str] | None = None,
    include_etfs: bool = True,
    defensive_etfs_only: bool = False,
    exclude_beijing_exchange: bool = True,
    save_snapshot: bool = True,
    snapshot_date: str | None = None,
    universe_name: str | None = None,
    deactivate_removed: bool = True,
    enrich_metadata: bool = True,
    style_benchmarks: dict[str, str] | None = None,
    constituent_fetcher: Callable[[str], list[dict[str, str]]] | None = None,
    metadata_fetcher: Callable[[list[str] | None], dict[str, dict[str, str]]] | None = None,
    float_mv_fetcher: Callable[[list[str] | None], dict[str, float]] | None = None,
    existing_items: list[WatchlistItem] | None = None,
) -> tuple[list[WatchlistItem], UniverseSyncResult]:
    """Resolve universe constituents for a config draft without mutating legacy watchlist."""
    return _resolve_universe_items_internal(
        db,
        presets=presets,
        include_etfs=include_etfs,
        defensive_etfs_only=defensive_etfs_only,
        exclude_beijing_exchange=exclude_beijing_exchange,
        save_snapshot=save_snapshot,
        snapshot_date=snapshot_date,
        universe_name=universe_name,
        deactivate_removed=deactivate_removed,
        enrich_metadata=enrich_metadata,
        style_benchmarks=style_benchmarks,
        constituent_fetcher=constituent_fetcher,
        metadata_fetcher=metadata_fetcher,
        float_mv_fetcher=float_mv_fetcher,
        existing_items=existing_items,
        write_watchlist=False,
    )


def sync_universe_to_db(
    db: QuantDB,
    *,
    presets: list[str] | None = None,
    include_etfs: bool = True,
    defensive_etfs_only: bool = False,
    exclude_beijing_exchange: bool = True,
    save_snapshot: bool = True,
    snapshot_date: str | None = None,
    universe_name: str | None = None,
    deactivate_removed: bool = True,
    enrich_metadata: bool = True,
    style_benchmarks: dict[str, str] | None = None,
    constituent_fetcher: Callable[[str], list[dict[str, str]]] | None = None,
    metadata_fetcher: Callable[[list[str] | None], dict[str, dict[str, str]]] | None = None,
    float_mv_fetcher: Callable[[list[str] | None], dict[str, float]] | None = None,
    existing_items: list[WatchlistItem] | None = None,
    write_watchlist: bool = True,
) -> UniverseSyncResult:
    """Sync index constituent stocks and curated/defensive ETFs into instruments + PIT snapshots (and optional legacy watchlist)."""
    _, result = _resolve_universe_items_internal(
        db,
        presets=presets,
        include_etfs=include_etfs,
        defensive_etfs_only=defensive_etfs_only,
        exclude_beijing_exchange=exclude_beijing_exchange,
        save_snapshot=save_snapshot,
        snapshot_date=snapshot_date,
        universe_name=universe_name,
        deactivate_removed=deactivate_removed,
        enrich_metadata=enrich_metadata,
        style_benchmarks=style_benchmarks,
        constituent_fetcher=constituent_fetcher,
        metadata_fetcher=metadata_fetcher,
        float_mv_fetcher=float_mv_fetcher,
        existing_items=existing_items,
        write_watchlist=write_watchlist,
    )
    return result


# Re-exports from split submodules for 100% backward compatibility
from astock_quant.data.universe_enrichment import (  # noqa: E402, F401
    CSRC_TO_SW_INDUSTRY,
    SW_LEVEL1_INDUSTRIES,
    _HIGH_CONFIDENCE_NAME_OVERRIDES,
    _NAME_TO_SW_HINTS,
    _SW_LEVEL1_SET,
    _items_from_codes_or_db,
    _latest_report_dates,
    build_fundamental_risk_map_from_pit_db,
    enrich_instruments_metadata,
    enrich_watchlist_metadata,
    evaluate_fundamental_risk,
    fetch_fundamental_risk_map,
    fetch_sw_industry_map,
    normalize_sw_industry,
    refresh_fundamental_risk_to_db,
)
from astock_quant.data.universe_pit import (  # noqa: E402, F401
    _generate_quarterly_snapshot_dates,
    _normalize_iso_date,
    audit_pit_snapshot_coverage,
    backfill_csi800_liq1000_pit_proxy,
    backfill_delisted_stocks_to_db,
    backfill_universe_snapshots_to_db,
    fetch_delisted_a_shares,
    fetch_historical_index_constituents,
)

__all__ = [
    "COMPOSITE_PRESETS",
    "CSRC_TO_SW_INDUSTRY",
    "CURATED_ETFS",
    "DEFENSIVE_ETFS",
    "INDEX_PRESETS",
    "SW_LEVEL1_INDUSTRIES",
    "_HIGH_CONFIDENCE_NAME_OVERRIDES",
    "_NAME_TO_SW_HINTS",
    "_SW_LEVEL1_SET",
    "_generate_quarterly_snapshot_dates",
    "_items_from_codes_or_db",
    "_latest_report_dates",
    "_normalize_iso_date",
    "audit_pit_snapshot_coverage",
    "backfill_csi800_liq1000_pit_proxy",
    "backfill_delisted_stocks_to_db",
    "backfill_universe_snapshots_to_db",
    "build_fundamental_risk_map_from_pit_db",
    "decouple_etf_pool",
    "enrich_instruments_metadata",
    "enrich_watchlist_metadata",
    "evaluate_fundamental_risk",
    "expand_presets",
    "fetch_delisted_a_shares",
    "fetch_float_mv_map",
    "fetch_fundamental_risk_map",
    "fetch_historical_index_constituents",
    "fetch_index_constituents",
    "fetch_stock_metadata_map",
    "fetch_sw_industry_map",
    "normalize_sw_industry",
    "refresh_fundamental_risk_to_db",
    "resolve_draft_universe_items",
    "sync_universe_to_db",
]
