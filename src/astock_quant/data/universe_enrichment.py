from __future__ import annotations

import logging
from datetime import date
from typing import Callable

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
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.storage.db import QuantDB

logger = logging.getLogger(__name__)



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
    from astock_quant.data.universe import CURATED_ETFS, fetch_stock_metadata_map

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
