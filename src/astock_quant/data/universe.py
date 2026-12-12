from __future__ import annotations

import logging
from datetime import date
from typing import Any, Callable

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


def _pick_col(columns: list[str], candidates: tuple[str, ...]) -> str | None:
    for c in candidates:
        if c in columns:
            return c
    return None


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


# Official 31 Shenwan (申万2021) Level-1 industries
SW_LEVEL1_INDUSTRIES: tuple[str, ...] = (
    "农林牧渔", "基础化工", "钢铁", "有色金属", "电子", "汽车", "家用电器", "食品饮料",
    "纺织服饰", "轻工制造", "医药生物", "公用事业", "交通运输", "房地产", "商贸零售",
    "社会服务", "银行", "非银金融", "综合", "建筑材料", "建筑装饰", "电力设备",
    "机械设备", "国防军工", "计算机", "传媒", "通信", "煤炭", "石油石化", "环保", "美容护理",
)
_SW_LEVEL1_SET: frozenset[str] = frozenset(SW_LEVEL1_INDUSTRIES)

# Fallback mapping from CSRC 3-char industry prefix to Shenwan Level-1
CSRC_TO_SW_INDUSTRY: dict[str, str] = {
    "A01": "农林牧渔", "A02": "农林牧渔", "A03": "农林牧渔", "A04": "农林牧渔", "A05": "农林牧渔",
    "B06": "煤炭", "B07": "石油石化", "B08": "钢铁", "B09": "有色金属", "B10": "建筑材料", "B11": "石油石化",
    "C13": "食品饮料", "C14": "食品饮料", "C15": "食品饮料", "C16": "食品饮料", "C17": "纺织服饰", "C18": "纺织服饰", "C19": "纺织服饰",
    "C20": "轻工制造", "C21": "轻工制造", "C22": "轻工制造", "C23": "轻工制造", "C24": "轻工制造",
    "C25": "石油石化", "C26": "基础化工", "C27": "医药生物", "C28": "基础化工", "C29": "基础化工",
    "C30": "建筑材料", "C31": "钢铁", "C32": "有色金属", "C33": "机械设备", "C34": "机械设备",
    "C35": "机械设备", "C36": "汽车", "C37": "国防军工", "C38": "电力设备", "C39": "电子",
    "C40": "机械设备", "C41": "轻工制造", "C42": "环保", "C43": "机械设备",
    "D44": "公用事业", "D45": "公用事业", "D46": "环保",
    "E47": "建筑装饰", "E48": "建筑装饰", "E49": "建筑装饰", "E50": "建筑装饰",
    "F51": "商贸零售", "F52": "商贸零售",
    "G53": "交通运输", "G54": "交通运输", "G55": "交通运输", "G56": "交通运输", "G58": "交通运输", "G59": "交通运输", "G60": "交通运输",
    "H61": "社会服务", "H62": "社会服务",
    "I63": "通信", "I64": "传媒", "I65": "计算机",
    "J66": "银行", "J67": "非银金融", "J68": "非银金融", "J69": "非银金融",
    "K70": "房地产",
    "L71": "非银金融", "L72": "社会服务",
    "M73": "社会服务", "M74": "建筑装饰", "M75": "社会服务",
    "N77": "环保", "N78": "社会服务",
    "P82": "社会服务", "P83": "社会服务", "Q83": "医药生物", "Q84": "医药生物",
    "R85": "传媒", "R86": "传媒", "R87": "传媒", "R88": "传媒", "R89": "社会服务",
    "S90": "综合",
}

_NAME_TO_SW_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("光纤", "光迅", "光模块", "通信", "电信", "联通", "移动", "中兴", "烽火", "亨通光电"), "通信"),
    (("银行",), "银行"),
    (("证券", "保险", "信托", "期货", "东方财富"), "非银金融"),
    (("半导体", "芯片", "电子", "光电", "风华高科", "立讯", "歌尔", "京东方"), "电子"),
    (("医药", "药业", "生物", "医疗", "疫苗", "片仔癀", "迈瑞"), "医药生物"),
    (("软件", "信息", "数据", "云", "智算", "科大讯飞", "金山"), "计算机"),
    (("汽车", "比亚迪", "赛力斯", "长安", "长城", "宇通"), "汽车"),
    (("光伏", "锂电", "电池", "宁德", "隆基", "阳光电源", "电气"), "电力设备"),
    (("茅台", "五粮液", "酒", "乳业", "食品", "饮料", "海天"), "食品饮料"),
    (("电力", "水电", "核电", "火电", "燃气", "能源"), "公用事业"),
    (("航空", "军工", "航发", "中航", "船舶", "航天"), "国防军工"),
)

# Unambiguous name -> SW L1 overrides. The coarse CSRC prefix (e.g. C38 electrical
# machinery) cannot separate 电力设备 from 家用电器, and C26 chemicals lumps in
# cosmetics. These names are precise, so they safely override a wrong raw label.
_HIGH_CONFIDENCE_NAME_OVERRIDES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        (
            "美的集团", "格力电器", "海尔智家", "苏泊尔", "九阳股份", "老板电器",
            "科沃斯", "石头科技", "小天鹅", "海信家电", "长虹美菱", "小熊电器",
            "飞科电器", "莱克电气", "万和电气", "火星人", "亿田智能",
        ),
        "家用电器",
    ),
    (
        (
            "珀莱雅", "贝泰妮", "爱美客", "华熙生物", "上海家化", "丸美", "水羊股份",
            "敷尔佳", "巨子生物", "登康口腔", "可靠股份", "青松股份",
        ),
        "美容护理",
    ),
)


def normalize_sw_industry(raw_industry: str, name: str = "") -> str:
    """Normalize a raw industry string (SW Level-1 / CSRC code / EM board) into canonical SW Level-1."""
    raw = str(raw_industry or "").strip()
    if raw.endswith("ETF"):
        return raw

    stock_name = str(name or "").strip()
    if stock_name:
        for kws, sw_label in _HIGH_CONFIDENCE_NAME_OVERRIDES:
            if any(kw in stock_name for kw in kws):
                return sw_label

    if raw in _SW_LEVEL1_SET:
        return raw

    cleaned = raw.rstrip("ⅠI").replace("行业", "").strip()
    if cleaned in _SW_LEVEL1_SET:
        return cleaned

    if stock_name:
        for kws, sw_label in _NAME_TO_SW_HINTS:
            if any(kw in stock_name for kw in kws):
                if not raw or raw.startswith("C39"):
                    return sw_label

    if len(raw) >= 3:
        prefix3 = raw[:3].upper()
        if prefix3 in CSRC_TO_SW_INDUSTRY:
            return CSRC_TO_SW_INDUSTRY[prefix3]

    for sw_name in SW_LEVEL1_INDUSTRIES:
        if sw_name in raw:
            return sw_name

    if stock_name:
        for kws, sw_label in _NAME_TO_SW_HINTS:
            if any(kw in stock_name for kw in kws):
                return sw_label

    return raw


def fetch_sw_industry_map(codes: list[str] | None = None) -> dict[str, str]:
    """Fetch canonical Shenwan Level-1 industry mapping via AKShare (best-effort, O(31) calls).

    Resolves the 31 SW L1 industries through `index_first_info_sw` (AKShare >= 1.16) with a
    legacy fallback to `sw_index_first_info`, then loads constituents via `index_component_sw`.
    """
    wanted = {normalize_code(c) for c in codes} if codes else None
    out: dict[str, str] = {}
    try:
        import akshare as ak
    except Exception as exc:
        logger.warning("AKShare unavailable; SW Level-1 industry refresh skipped: %s", exc)
        return out
    try:
        info_fn = getattr(ak, "index_first_info_sw", None) or getattr(
            ak, "sw_index_first_info", None
        )
        comp_fn = getattr(ak, "index_component_sw", None)
        if info_fn is None or comp_fn is None:
            logger.warning(
                "AKShare is missing SW index APIs (index_first_info_sw / index_component_sw); "
                "industry labels will fall back to coarse CSRC mapping"
            )
            return out
        df_info = info_fn()
        if df_info is None or df_info.empty:
            logger.warning("SW Level-1 industry list returned empty; keeping existing labels")
            return out
        cols = list(df_info.columns)
        idx_col = _pick_col(cols, ("行业代码", "指数代码", "code"))
        nm_col = _pick_col(cols, ("行业名称", "指数名称", "name"))
        if idx_col is None or nm_col is None:
            logger.warning("Unexpected SW industry list columns %s; keeping existing labels", cols)
            return out

        for row in df_info.to_dict(orient="records"):
            raw_idx = str(row.get(idx_col, "") or "").strip()
            sw_name = normalize_sw_industry(str(row.get(nm_col, "") or "").strip())
            if not raw_idx or not sw_name:
                continue
            sym = raw_idx.split(".")[0]
            try:
                cdf = comp_fn(symbol=sym)
            except Exception as exc:
                logger.debug("SW component fetch failed for %s (%s): %s", sym, sw_name, exc)
                continue
            if cdf is None or cdf.empty:
                continue
            c_col = _pick_col(list(cdf.columns), ("证券代码", "股票代码", "成分券代码", "code"))
            if c_col is None:
                continue
            for raw_c in cdf[c_col].tolist():
                try:
                    norm = normalize_code(str(raw_c or "").strip(), is_index=False)
                except ValueError:
                    continue
                if wanted is not None and norm not in wanted:
                    continue
                out[norm] = sw_name
    except Exception as exc:
        logger.debug("AKShare SW Level-1 industry fetch failed: %s", exc)
    return out


def evaluate_fundamental_risk(
    *,
    net_assets_per_share: float | None = None,
    net_profit_y1: float | None = None,
    net_profit_y2: float | None = None,
    audit_opinion: str = "",
    is_st: bool = False,
) -> tuple[bool, str]:
    """Deterministic quarterly fundamental risk screening for concentrated portfolios."""
    reasons: list[str] = []
    if is_st:
        reasons.append("ST/退市警示")
    if net_assets_per_share is not None and net_assets_per_share < 0.0:
        reasons.append(f"每股净资产为负({net_assets_per_share:.2f})")
    if (
        net_profit_y1 is not None
        and net_profit_y2 is not None
        and net_profit_y1 < 0.0
        and net_profit_y2 < 0.0
    ):
        reasons.append("连续两年亏损")
    audit = str(audit_opinion or "").strip()
    if audit and (
        ("保留" in audit and "无保留" not in audit)
        or "否定" in audit
        or "无法表示" in audit
    ):
        reasons.append(f"审计意见非标({audit})")
    return (len(reasons) > 0, "；".join(reasons))


def _latest_report_dates(as_of: date) -> tuple[str, str, str]:
    """Return (latest_quarter_yyyymmdd, prev_annual_yyyymmdd, prev2_annual_yyyymmdd)."""
    y, m = as_of.year, as_of.month
    if m >= 11:
        latest_q = f"{y}0930"
    elif m >= 9:
        latest_q = f"{y}0630"
    elif m >= 5:
        latest_q = f"{y}0331"
    else:
        latest_q = f"{y - 1}0930"
    ann1 = f"{y - 1}1231" if m >= 5 else f"{y - 2}1231"
    ann2 = f"{int(ann1[:4]) - 1}1231"
    return latest_q, ann1, ann2


def build_fundamental_risk_map_from_pit_db(
    db: QuantDB,
    codes: list[str] | None = None,
    *,
    as_of_date: str | None = None,
) -> dict[str, tuple[bool, str]]:
    """Causal local fallback for fundamental risk screening using `pit_financials` in SQLite."""
    ref_dt = date.fromisoformat(as_of_date[:10]) if as_of_date else date.today()
    ref_iso = ref_dt.isoformat()
    _, ann1_compact, ann2_compact = _latest_report_dates(ref_dt)
    ann1_iso = f"{ann1_compact[:4]}-{ann1_compact[4:6]}-{ann1_compact[6:8]}"
    ann2_iso = f"{ann2_compact[:4]}-{ann2_compact[4:6]}-{ann2_compact[6:8]}"
    wanted = {normalize_code(c) for c in codes} if codes else None

    naps_map: dict[str, float] = {}
    profit_y1: dict[str, float] = {}
    profit_y2: dict[str, float] = {}

    with db._read_conn() as conn:
        rows = conn.execute(
            """
            SELECT code, report_date, announce_date, bps, net_profit
            FROM pit_financials
            WHERE announce_date <= ?
            ORDER BY code ASC, report_date ASC, announce_date ASC
            """,
            (ref_iso,),
        ).fetchall()

    for r in rows:
        code = str(r["code"])
        if wanted is not None and code not in wanted:
            continue
        rdate = str(r["report_date"])[:10]
        bps = r["bps"]
        np_val = r["net_profit"]
        if bps is not None:
            try:
                f_bps = float(bps)
                if f_bps == f_bps:
                    naps_map[code] = f_bps
            except (TypeError, ValueError):
                pass
        if np_val is not None:
            try:
                f_np = float(np_val)
                if f_np == f_np:
                    if rdate == ann1_iso:
                        profit_y1[code] = f_np
                    elif rdate == ann2_iso:
                        profit_y2[code] = f_np
            except (TypeError, ValueError):
                pass

    all_seen = set(naps_map) | set(profit_y1) | set(profit_y2)
    out: dict[str, tuple[bool, str]] = {}
    for code in all_seen:
        out[code] = evaluate_fundamental_risk(
            net_assets_per_share=naps_map.get(code),
            net_profit_y1=profit_y1.get(code),
            net_profit_y2=profit_y2.get(code),
        )
    return out


def fetch_fundamental_risk_map(
    codes: list[str] | None = None,
    *,
    as_of_date: str | None = None,
) -> dict[str, tuple[bool, str]]:
    """Bulk-fetch quarterly fundamental screening flags via AKShare `stock_yjbb_em` (O(3) calls)."""
    wanted = {normalize_code(c) for c in codes} if codes else None
    ref_dt = date.fromisoformat(as_of_date[:10]) if as_of_date else date.today()
    latest_q, ann1, ann2 = _latest_report_dates(ref_dt)

    naps_map: dict[str, float] = {}
    profit_y1: dict[str, float] = {}
    profit_y2: dict[str, float] = {}
    audit_map: dict[str, str] = {}

    def _safe_num(val: object) -> float | None:
        try:
            f = float(val)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return f if f == f else None

    try:
        import akshare as ak

        fn = getattr(ak, "stock_yjbb_em", None)
        if fn is None:
            logger.warning("AKShare missing stock_yjbb_em; fundamental screening returned empty")
            return {}

        def _load_period(dt_str: str) -> list[tuple[str, float | None, float | None, str]]:
            try:
                df = fn(date=dt_str)
            except Exception as exc:
                logger.warning("stock_yjbb_em(%s) failed: %s", dt_str, exc)
                return []
            if df is None or df.empty:
                return []
            cols = list(df.columns)
            c_col = _pick_col(cols, ("股票代码", "代码", "code"))
            naps_col = _pick_col(cols, ("每股净资产", "bps"))
            prof_col = _pick_col(cols, ("净利润-净利润", "归属净利润", "扣非净利润", "净利润"))
            audit_col = _pick_col(cols, ("审计意见", "意见类型", "audit_opinion"))
            if c_col is None:
                return []
            res: list[tuple[str, float | None, float | None, str]] = []
            for r in df.to_dict(orient="records"):
                try:
                    norm = normalize_code(str(r.get(c_col, "") or "").strip(), is_index=False)
                except ValueError:
                    continue
                if wanted is not None and norm not in wanted:
                    continue
                naps = _safe_num(r.get(naps_col)) if naps_col else None
                prof = _safe_num(r.get(prof_col)) if prof_col else None
                aud = str(r.get(audit_col, "") or "").strip() if audit_col else ""
                if aud.lower() in ("nan", "none"):
                    aud = ""
                res.append((norm, naps, prof, aud))
            return res

        for norm, naps, _, aud in _load_period(latest_q):
            if naps is not None:
                naps_map[norm] = naps
            if aud:
                audit_map[norm] = aud
        for norm, naps, prof, aud in _load_period(ann1):
            if naps is not None and norm not in naps_map:
                naps_map[norm] = naps
            if prof is not None:
                profit_y1[norm] = prof
            if aud and norm not in audit_map:
                audit_map[norm] = aud
        for norm, _, prof, _ in _load_period(ann2):
            if prof is not None:
                profit_y2[norm] = prof
    except Exception as exc:
        logger.warning("AKShare fundamental risk fetch failed: %s", exc)
        return {}

    all_seen = set(naps_map) | set(profit_y1) | set(profit_y2) | set(audit_map)
    out: dict[str, tuple[bool, str]] = {}
    for code in all_seen:
        out[code] = evaluate_fundamental_risk(
            net_assets_per_share=naps_map.get(code),
            net_profit_y1=profit_y1.get(code),
            net_profit_y2=profit_y2.get(code),
            audit_opinion=audit_map.get(code, ""),
        )
    return out


def _items_from_codes_or_db(
    db: QuantDB,
    *,
    codes: list[str] | None = None,
    items: list[WatchlistItem] | None = None,
) -> list[WatchlistItem]:
    if items is not None:
        resolved = list(items)
        if codes:
            wanted = {normalize_code(c) for c in codes}
            resolved = [it for it in resolved if it.code in wanted]
        return resolved
    if codes is not None:
        norm_codes = list(dict.fromkeys(normalize_code(c) for c in codes if c))
        inst_map = db.get_instruments_batch(norm_codes)
        wl_map = {it.code: it for it in db.list_watchlist(enabled_only=False)}
        out: list[WatchlistItem] = []
        for c in norm_codes:
            if c in wl_map:
                out.append(wl_map[c])
            elif c in inst_map:
                m = inst_map[c]
                out.append(
                    WatchlistItem(
                        code=m.code,
                        name=m.name,
                        asset_type=m.asset_type,
                        limit_pct=m.limit_pct,
                        use_market_regime=default_use_market_regime(m.code, m.asset_type),
                        enabled=True,
                        benchmark_code=m.benchmark_code,
                    )
                )
            else:
                atype = detect_asset_type(c)
                out.append(
                    WatchlistItem(
                        code=c,
                        name=c,
                        asset_type=atype,
                        limit_pct=default_limit_pct(c, atype, c),
                        use_market_regime=default_use_market_regime(c, atype),
                        enabled=True,
                    )
                )
        return out
    wl_items = db.list_watchlist(enabled_only=False)
    if wl_items:
        return wl_items
    return [
        WatchlistItem(
            code=m.code,
            name=m.name,
            asset_type=m.asset_type,
            limit_pct=m.limit_pct,
            use_market_regime=default_use_market_regime(m.code, m.asset_type),
            enabled=True,
            benchmark_code=m.benchmark_code,
        )
        for m in db.list_instruments()
    ]


def refresh_fundamental_risk_to_db(
    db: QuantDB,
    *,
    codes: list[str] | None = None,
    items: list[WatchlistItem] | None = None,
    as_of_date: str | None = None,
    risk_fetcher: Callable[[list[str] | None], dict[str, tuple[bool, str]]] | None = None,
    update_latest_snapshot: bool = True,
    use_pit_db_fallback: bool = True,
    min_coverage_warn_ratio: float = 0.80,
) -> dict[str, object]:
    """Run quarterly fundamental risk screening and persist flags to `instruments` & latest snapshot."""
    resolved_items = _items_from_codes_or_db(db, codes=codes, items=items)
    stock_items = [it for it in resolved_items if it.asset_type == AssetType.STOCK]
    if not stock_items:
        return {"total": 0, "evaluated": 0, "flagged": 0, "flagged_codes": [], "coverage_ratio": 0.0, "source": "none", "warnings": []}

    stock_codes = [it.code for it in stock_items]
    warnings: list[str] = []
    source = "akshare_em"
    fetcher = risk_fetcher or (lambda cs: fetch_fundamental_risk_map(cs, as_of_date=as_of_date))
    fetcher_failed = False
    try:
        risk_map = fetcher(stock_codes) or {}
    except Exception as exc:
        logger.warning("Online fundamental risk fetcher failed (%s); will fallback if enabled.", exc)
        risk_map = {}
        fetcher_failed = True
    if (risk_fetcher is None or fetcher_failed) and use_pit_db_fallback and len(risk_map) < int(len(stock_codes) * min_coverage_warn_ratio):
        pit_map = build_fundamental_risk_map_from_pit_db(db, stock_codes, as_of_date=as_of_date)
        if pit_map:
            if not risk_map:
                source = "pit_financials_db"
                warnings.append("AKShare 业绩报表拉取为空，已自动回退至本地 pit_financials 完成因果排雷")
            else:
                source = "akshare_em+pit_financials_db"
                warnings.append(
                    f"AKShare 业绩报表覆盖偏低({len(risk_map)}/{len(stock_codes)})，已用本地 pit_financials 补齐缺失标的"
                )
            merged = dict(pit_map)
            merged.update(risk_map)
            risk_map = merged

    coverage_ratio = round(len(risk_map) / len(stock_codes), 4) if stock_codes else 0.0
    if coverage_ratio < min_coverage_warn_ratio:
        msg = (
            f"基本面排雷覆盖率偏低：{len(risk_map)}/{len(stock_codes)} ({coverage_ratio:.1%}) "
            f"< {min_coverage_warn_ratio:.0%}"
        )
        logger.warning(msg)
        warnings.append(msg)

    existing_inst = db.get_instruments_batch(stock_codes)

    updates: list[InstrumentMeta] = []
    flagged_codes: list[str] = []
    for it in stock_items:
        old = existing_inst.get(it.code)
        if it.code not in risk_map:
            continue
        is_risky, reason = risk_map[it.code]
        if "ST" in (it.name or "").upper() and not is_risky:
            is_risky = True
            reason = "ST/退市警示"
        if is_risky:
            flagged_codes.append(it.code)
        base_meta = old or build_instrument_meta(
            code=it.code,
            name=it.name,
            asset_type=it.asset_type,
            limit_pct=it.limit_pct,
            benchmark_code=it.benchmark_code,
        )
        updates.append(
            base_meta.model_copy(
                update={
                    "fundamental_risk": bool(is_risky),
                    "fundamental_risk_reason": str(reason or ""),
                }
            )
        )

    if updates:
        db.upsert_instruments_batch(updates, overwrite_manual_fields=True)

    if update_latest_snapshot and updates:
        snap_dates = db.list_universe_snapshot_dates()
        if snap_dates:
            latest_dt = snap_dates[-1]
            all_snaps = db.list_universe_snapshots_range(end_date=latest_dt).get(latest_dt, {})
            if all_snaps:
                snap_updates: list[UniverseSnapshotRow] = []
                for code, row in all_snaps.items():
                    if code in risk_map:
                        is_risky, _ = risk_map[code]
                        snap_updates.append(row.model_copy(update={"fundamental_risk": bool(is_risky)}))
                if snap_updates:
                    db.upsert_universe_snapshots(snap_updates)

    return {
        "total": len(stock_items),
        "evaluated": len(updates),
        "flagged": len(flagged_codes),
        "flagged_codes": sorted(flagged_codes),
        "coverage_ratio": coverage_ratio,
        "source": source,
        "warnings": warnings,
    }


def enrich_instruments_metadata(
    db: QuantDB,
    *,
    codes: list[str] | None = None,
    items: list[WatchlistItem] | None = None,
    prefer_sw_industry: bool = True,
    style_benchmarks: dict[str, str] | None = None,
    metadata_fetcher: Callable[[list[str] | None], dict[str, dict[str, str]]] | None = None,
    sw_industry_fetcher: Callable[[list[str] | None], dict[str, str]] | None = None,
) -> dict[str, int]:
    """Refresh SW Level-1 industry, ST status, limit_pct, and listing dates in `instruments`."""
    resolved_items = _items_from_codes_or_db(db, codes=codes, items=items)
    if not resolved_items:
        return {"total": 0, "updated": 0, "industry_filled": 0}

    stock_codes = [it.code for it in resolved_items if it.asset_type == AssetType.STOCK]
    fetch_meta = metadata_fetcher or fetch_stock_metadata_map
    bulk_meta = fetch_meta(stock_codes) if stock_codes else {}
    sw_map: dict[str, str] = {}
    if prefer_sw_industry and stock_codes:
        sw_fn = sw_industry_fetcher or fetch_sw_industry_map
        try:
            sw_map = sw_fn(stock_codes) or {}
        except Exception as exc:
            logger.debug("SW industry fetch failed, falling back to CSRC normalization: %s", exc)

    existing_inst = db.get_instruments_batch([it.code for it in resolved_items])
    etf_industry_map = {
        normalize_code(str(e["code"]), is_index=False): str(e.get("industry") or "ETF")
        for e in CURATED_ETFS
    }

    inst_updates: list[InstrumentMeta] = []
    industry_filled = 0
    for it in resolved_items:
        old = existing_inst.get(it.code)
        extra = bulk_meta.get(it.code, {})
        resolved_name = str(extra.get("name") or it.name or it.code).strip()
        raw_ind = (
            str(sw_map.get(it.code) or "").strip()
            or str(extra.get("industry") or "").strip()
            or (old.industry if old else "")
            or etf_industry_map.get(it.code, "")
        )
        ind = (
            normalize_sw_industry(raw_ind, name=resolved_name)
            if (prefer_sw_industry and it.asset_type == AssetType.STOCK)
            else raw_ind
        )
        if ind:
            industry_filled += 1
        list_dt = str(extra.get("list_date") or "").strip() or (old.list_date if old else "")
        delist_dt = str(extra.get("delist_date") or "").strip() or (old.delist_date if old else "")
        bm = it.benchmark_code or default_style_benchmark(it.code, it.asset_type, resolved_name, style_benchmarks)
        meta = build_instrument_meta(
            code=it.code,
            name=resolved_name,
            asset_type=it.asset_type,
            limit_pct=default_limit_pct(it.code, it.asset_type, resolved_name),
            benchmark_code=bm,
            industry=ind,
            list_date=list_dt,
        ).model_copy(
            update={
                "delist_date": delist_dt,
                "float_mv": old.float_mv if old else 0.0,
                "fundamental_risk": old.fundamental_risk if old else False,
                "fundamental_risk_reason": old.fundamental_risk_reason if old else "",
            }
        )
        inst_updates.append(meta)

    db.upsert_instruments_batch(inst_updates, overwrite_manual_fields=prefer_sw_industry)
    return {
        "total": len(resolved_items),
        "updated": len(inst_updates),
        "industry_filled": industry_filled,
    }


def enrich_watchlist_metadata(
    db: QuantDB,
    *,
    codes: list[str] | None = None,
    items: list[WatchlistItem] | None = None,
    prefer_sw_industry: bool = True,
    style_benchmarks: dict[str, str] | None = None,
    metadata_fetcher: Callable[[list[str] | None], dict[str, dict[str, str]]] | None = None,
    sw_industry_fetcher: Callable[[list[str] | None], dict[str, str]] | None = None,
) -> dict[str, int]:
    """Backward-compatible alias for `enrich_instruments_metadata`."""
    return enrich_instruments_metadata(
        db,
        codes=codes,
        items=items,
        prefer_sw_industry=prefer_sw_industry,
        style_benchmarks=style_benchmarks,
        metadata_fetcher=metadata_fetcher,
        sw_industry_fetcher=sw_industry_fetcher,
    )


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
            except Exception:
                pass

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
