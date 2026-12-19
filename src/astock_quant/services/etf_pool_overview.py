"""ETF 池全景投影与 Core/Satellite 引擎归类辅助模块。"""

from __future__ import annotations

from typing import Any, Literal

from astock_quant.models import SignalResult

EtfEngineType = Literal["core", "satellite", "fallback"]


def _resolve_etf_engine_info(
    is_etf_rotation: bool,
    sig: SignalResult | None,
) -> tuple[EtfEngineType | None, str | None]:
    """Return structured (engine_type, engine_label) for ETF rotation signals."""
    if not is_etf_rotation or sig is None:
        return None, None
    ec = sig.breakdown.metrics.get("engine_code")
    if ec == 1.0:
        return "core", "Core 底仓"
    if ec == 2.0:
        return "satellite", "Satellite 动量"
    if ec == 3.0:
        return "fallback", "溢价替代"
    if "core_inv_var" in sig.breakdown.component_scores:
        return "core", "Core 底仓"
    if "momentum_slope_r2" in sig.breakdown.component_scores:
        return "satellite", "Satellite 动量"
    return "fallback", "溢价替代"


def _build_etf_pool_overview(
    signals: list[SignalResult],
    pos_codes: set[str],
    actionable_orders: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build two minimalist Core/Satellite pool tables with plain-language status and reasons."""
    pending_order_side: dict[str, str] = {}
    for o in actionable_orders:
        if str(o.get("status", "")) in ("pending", "partial") and o.get("code") and o.get("side"):
            pending_order_side[str(o["code"])] = str(o["side"])

    core_signals: list[SignalResult] = []
    sat_signals: list[SignalResult] = []
    for s in signals:
        eng_type, _ = _resolve_etf_engine_info(True, s)
        if eng_type == "core":
            core_signals.append(s)
        elif eng_type == "satellite":
            sat_signals.append(s)
        elif eng_type == "fallback" and (s.code in pos_codes or s.code in pending_order_side):
            core_signals.append(s)

    core_rows: list[tuple[tuple[int, float, float, str], dict[str, Any]]] = []
    for s in core_signals:
        m = s.breakdown.metrics
        is_held = s.code in pos_codes
        order_side = pending_order_side.get(s.code)
        tgt_w_pct = round(float(m.get("target_weight_pct", 0.0)), 1)
        core_w_pct = float(m.get("core_weight_pct", 0.0))
        max_asset_w_pct = float(m.get("max_asset_weight_pct", 50.0))
        if "max_account_weight_pct" in m:
            account_cap_pct = float(m["max_account_weight_pct"])
        elif "core_alloc_pct" in m:
            account_cap_pct = float(m["core_alloc_pct"]) * max_asset_w_pct / 100.0
        elif core_w_pct > 0.0 and tgt_w_pct > 0.0:
            account_cap_pct = (tgt_w_pct / core_w_pct) * max_asset_w_pct
        else:
            account_cap_pct = max_asset_w_pct
        account_cap_label = f"{account_cap_pct:.1f}".rstrip("0").rstrip(".")
        prem = s.etf_premium_rate
        max_prem = float(m.get("max_premium_rate_pct", 3.0)) / 100.0
        has_prem_warn = (prem is not None and prem > max_prem) or any(
            "溢价" in w for w in s.risk.warnings
        )
        hit_cap = (core_w_pct >= max_asset_w_pct - 0.05) or any(
            "上限" in r for r in s.breakdown.reasons
        )

        if order_side == "BUY":
            status, status_label = "buy", "待买入"
            reason = "已达调仓门槛，待执行买入" if is_held else "已纳入底仓配置，待执行买入"
        elif order_side == "SELL":
            status, status_label = "sell", "待卖出"
            reason = "溢价偏高，触发高溢价轮换" if has_prem_warn else "权重偏高，待执行减仓"
        elif is_held:
            status, status_label = "hold", "持有中"
            reason = f"已达到单资产 {account_cap_label}% 上限" if hit_cap else "底仓正常配置中"
        elif has_prem_warn:
            status, status_label = "warn", "溢价拦截"
            reason = "溢价偏高，对应资金留作现金"
        elif tgt_w_pct > 0.0:
            status, status_label = "watch", "候补观察"
            reason = "已纳入目标配置，待调仓日建仓"
        else:
            status, status_label = "muted", "暂未配置"
            reason = "当前目标为 0%，对应资金留作现金"

        dim_rank = 1 if status in ("warn", "muted") else 0
        core_rows.append(
            (
                (dim_rank, -tgt_w_pct, -core_w_pct, s.code),
                {
                    "code": s.code,
                    "name": s.name,
                    "engine_type": "core",
                    "status": status,
                    "status_label": status_label,
                    "target_weight_pct": tgt_w_pct,
                    "premium_rate": prem,
                    "price": s.price,
                    "change_pct": s.change_pct,
                    "reason": reason,
                },
            )
        )
    core_rows.sort(key=lambda pair: pair[0])

    sat_meta: list[dict[str, Any]] = []
    for s in sat_signals:
        m = s.breakdown.metrics
        is_held = s.code in pos_codes
        order_side = pending_order_side.get(s.code)
        z_val = round(float(m["sat_zscore"]), 2) if "sat_zscore" in m else None
        ma_win = int(round(float(m.get("sat_ma_window", 30.0))))
        top_k = max(1, int(round(float(m.get("sat_top_k", 1.0)))))
        prem = s.etf_premium_rate
        max_prem = float(m.get("max_premium_rate_pct", 3.0)) / 100.0
        prem_blocked = (prem is not None and prem > max_prem) or any(
            "溢价" in w for w in s.risk.warnings
        )
        below_ma = (m.get("sat_below_ma") == 1.0) or any(
            ("趋势线" in b or "MA" in b) for b in s.risk.block_reasons
        )
        neg_slope = (m.get("sat_neg_slope") == 1.0) or any(
            "斜率" in b for b in s.risk.block_reasons
        )
        low_liq = any("均额" in b for b in s.risk.block_reasons)
        overheat = any(("波动率" in b or "过热" in b) for b in s.risk.block_reasons)
        if "sat_trend_ok" in m:
            trend_ok = bool(m["sat_trend_ok"] >= 0.5)
        else:
            trend_ok = (not below_ma and not neg_slope) and (
                s.risk.can_buy_today or low_liq or overheat
            )

        sat_meta.append(
            {
                "sig": s,
                "is_held": is_held,
                "order_side": order_side,
                "z_val": z_val,
                "ma_win": ma_win,
                "top_k": top_k,
                "prem": prem,
                "prem_blocked": prem_blocked,
                "below_ma": below_ma,
                "neg_slope": neg_slope,
                "low_liq": low_liq,
                "overheat": overheat,
                "trend_ok": trend_ok,
            }
        )

    sat_meta.sort(
        key=lambda x: (
            0 if (x["trend_ok"] or x["is_held"] or x["order_side"] is not None) else 1,
            -(x["z_val"] if x["z_val"] is not None else -999.0),
            x["sig"].code,
        )
    )

    sat_rows: list[dict[str, Any]] = []
    trend_rank = 0
    for meta in sat_meta:
        s = meta["sig"]
        if (
            meta["trend_ok"]
            and not meta["prem_blocked"]
            and not meta["low_liq"]
            and not meta["overheat"]
        ):
            trend_rank += 1
        cur_rank = trend_rank
        order_side = meta["order_side"]
        is_held = meta["is_held"]
        trend_ok = meta["trend_ok"]
        below_ma = meta["below_ma"]
        neg_slope = meta["neg_slope"]
        prem_blocked = meta["prem_blocked"]
        low_liq = meta["low_liq"]
        overheat = meta["overheat"]
        ma_win = meta["ma_win"]
        top_k = meta["top_k"]

        if order_side == "BUY":
            status, status_label = "buy", "待买入"
            reason = "动量领先且趋势通过，待执行买入"
        elif order_side == "SELL":
            status, status_label = "sell", "待卖出"
            if below_ma:
                reason = f"价格跌破 {ma_win} 日均线，待执行卖出"
            elif not trend_ok:
                reason = "趋势转弱，待执行卖出"
            else:
                reason = "排名滑出，待执行轮出"
        elif is_held:
            status, status_label = "hold", "持有中"
            reason = "当前持仓，趋势未破继续持有" if trend_ok else "当前持仓，待下次调仓评估"
        elif not trend_ok:
            status, status_label = "muted", "破趋势"
            if below_ma:
                reason = f"价格低于 {ma_win} 日均线"
            elif neg_slope:
                reason = "近 20 日趋势走弱"
            else:
                reason = "未通过趋势过滤"
        elif prem_blocked:
            status, status_label = "warn", "溢价拦截"
            reason = "实时溢价偏高，暂不买入"
        elif overheat:
            status, status_label = "warn", "波动过热"
            reason = "近期波动偏高，暂缓买入"
        elif low_liq:
            status, status_label = "muted", "流动性不足"
            reason = "近 20 日均额不足 1 亿元"
        elif cur_rank <= top_k:
            status, status_label = "watch", "候补观察"
            reason = "动量排第一，待下次调仓评估" if cur_rank == 1 else f"动量位列前 {top_k}，待下次调仓评估"
        else:
            status, status_label = "muted", "未入选"
            reason = f"趋势尚可，但排名未进前 {top_k}"

        sat_rows.append(
            {
                "code": s.code,
                "name": s.name,
                "engine_type": "satellite",
                "status": status,
                "status_label": status_label,
                "sat_zscore": meta["z_val"],
                "premium_rate": meta["prem"],
                "price": s.price,
                "change_pct": s.change_pct,
                "reason": reason,
            }
        )

    core_list = [row for _, row in core_rows]
    return {
        "total_count": len(core_list) + len(sat_rows),
        "core": core_list,
        "satellite": sat_rows,
    }
