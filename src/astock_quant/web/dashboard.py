from __future__ import annotations

import html
import os
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

# Ensure `src/` is importable and watched by Streamlit hot-reload when executed directly
_SRC_DIR = Path(__file__).resolve().parents[2]
_SRC_DIR_STR = str(_SRC_DIR)
if _SRC_DIR_STR not in sys.path:
    sys.path.insert(0, _SRC_DIR_STR)
_existing_pypath = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
if _SRC_DIR_STR not in _existing_pypath:
    os.environ["PYTHONPATH"] = os.pathsep.join([_SRC_DIR_STR, *_existing_pypath])

from astock_quant.config import FeeConfig, RiskProfile  # noqa: E402
from astock_quant.data.symbol import default_limit_pct, detect_asset_type, normalize_code  # noqa: E402
from astock_quant.models import (  # noqa: E402
    AssetType,
    BacktestMetrics,
    BacktestResult,
    DecisionReport,
    MarketRegime,
    OrderPlan,
    OrderSide,
    Position,
    RiskAttributionSummary,
    SignalAction,
    SignalResult,
    WatchlistItem,
)
from astock_quant.notify.webhook import format_decision_markdown, send_webhook  # noqa: E402
from astock_quant.portfolio.conditional_orders import (  # noqa: E402
    export_conditional_orders_csv,
    export_conditional_orders_markdown,
)
from astock_quant.portfolio.risk_model import compute_return_correlation_matrix  # noqa: E402
from astock_quant.service import QuantService  # noqa: E402
from astock_quant.strategy.models import ALPHA_MODEL_REGISTRY  # noqa: E402
from astock_quant.strategy.regime import evaluate_market_regime  # noqa: E402
from astock_quant.strategy.risk import evaluate_risk  # noqa: E402
from astock_quant.strategy.scorer import score_symbol  # noqa: E402


# ============================================================
# Formatting & Styling Helpers
# ============================================================

_ACCOUNT_DISPLAY: dict[str, str] = {
    "paper": "模拟盘 · 20万同花顺对齐",
    "live": "实盘 · 10万",
}

_PROFILE_DISPLAY: dict[str, str] = {
    "aggressive": "积极进取档",
    "balanced": "均衡稳健档",
    "defensive": "严格防守档",
}

_REGIME_META: dict[MarketRegime, tuple[str, str]] = {
    MarketRegime.BULL: ("多头顺势 (BULL)", "success"),
    MarketRegime.NEUTRAL: ("震荡均衡 (NEUTRAL)", "info"),
    MarketRegime.BEAR: ("弱势防守 (BEAR)", "warning"),
    MarketRegime.CRASH: ("极端下跌 (CRASH)", "error"),
}

_ACTION_BADGE: dict[SignalAction, str] = {
    SignalAction.BUY: "🔴 买入",
    SignalAction.SELL: "🟢 卖出",
    SignalAction.HOLD: "🟡 持有",
    SignalAction.WAIT: "⚪ 观望",
}

_NAV_PAGES: dict[str, str] = {
    "decision": "🎯 今日决策看板",
    "diagnostics": "🔍 个股/ETF 诊断",
    "ledger": "📒 双账本与持仓管理",
    "backtest": "🧪 历史回测实验室",
    "settings": "⚙️ 自选池与系统设置",
}

_PLOTLY_FONT = "PingFang SC, Microsoft YaHei, Helvetica Neue, Arial, sans-serif"


def _get_service() -> QuantService:
    """Create a fresh QuantService per rerun (QuantDB uses short-lived WAL connections)."""
    return QuantService()


def _fmt_price(val: float | None) -> str:
    if val is None or val <= 0:
        return "-"
    return f"{val:.3f}" if val < 10 else f"{val:.2f}"


def _fmt_money(val: float, signed: bool = False) -> str:
    return f"¥{val:+,.2f}" if signed else f"¥{val:,.2f}"


def _fmt_pct(val: float, signed: bool = False) -> str:
    return f"{val:+.2%}" if signed else f"{val:.1%}"


def _fmt_ratio(val: float | None, win_rate: float = 0.0) -> str:
    if val is None:
        return "∞ (全胜)" if win_rate > 0 else "-"
    return f"{val:.2f}"


def _inject_custom_css() -> None:
    st.markdown(
        """
        <style>
        .block-container {
            padding-top: 2.8rem;
            padding-bottom: 2.5rem;
        }
        [data-testid="stMetricValue"] {
            font-variant-numeric: tabular-nums;
            font-weight: 700;
            font-size: clamp(1.05rem, 1.45vw, 1.5rem);
        }
        [data-testid="stMetricDelta"] {
            font-variant-numeric: tabular-nums;
            font-size: 0.82rem;
        }
        .aq-regime-card {
            border-radius: 10px;
            padding: 14px 18px;
            margin: 8px 0 14px 0;
            border-left: 5px solid #2563eb;
            background: rgba(37, 99, 235, 0.06);
        }
        .aq-regime-bull { border-left-color: #16a34a; background: rgba(22, 163, 74, 0.08); }
        .aq-regime-neutral { border-left-color: #2563eb; background: rgba(37, 99, 235, 0.07); }
        .aq-regime-bear { border-left-color: #d97706; background: rgba(217, 119, 6, 0.09); }
        .aq-regime-crash { border-left-color: #dc2626; background: rgba(220, 38, 38, 0.09); }
        .aq-regime-title {
            font-size: 1.02rem;
            font-weight: 700;
            margin-bottom: 4px;
        }
        .aq-regime-sub {
            font-size: 0.90rem;
            opacity: 0.92;
            line-height: 1.5;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def _build_regime_banner_html(report: DecisionReport) -> str:
    reg = report.regime
    label, _ = _REGIME_META.get(reg.regime, (reg.regime.value, "info"))
    cls_map = {
        MarketRegime.BULL: "aq-regime-bull",
        MarketRegime.NEUTRAL: "aq-regime-neutral",
        MarketRegime.BEAR: "aq-regime-bear",
        MarketRegime.CRASH: "aq-regime-crash",
    }
    css_cls = cls_map.get(reg.regime, "aq-regime-neutral")
    safe_label = html.escape(label)
    safe_code = html.escape(reg.benchmark_code)
    safe_summary = html.escape(reg.summary)

    style_chips = ""
    if report.style_regimes:
        chip_parts = [
            f"<b>{html.escape(bm)}</b>: {html.escape(st_reg.regime.value)} ({_fmt_pct(st_reg.ret_20d, signed=True)})"
            for bm, st_reg in report.style_regimes.items()
        ]
        style_chips = "<br/>风格基准分项：" + " &nbsp;|&nbsp; ".join(chip_parts)

    rebal_badge = "周频调仓日" if getattr(report, "is_rebalance_day", True) else "风控守护日"
    breadth_str = ""
    if getattr(reg, "breadth_ma20", None) is not None:
        breadth_str = f" · MA20宽度 <b>{reg.breadth_ma20:.0%}</b>"
        if getattr(reg, "breadth_ma60", None) is not None:
            breadth_str += f" / MA60 <b>{reg.breadth_ma60:.0%}</b>"

    return f"""
        <div class="aq-regime-card {css_cls}">
            <div class="aq-regime-title">
                大盘环境：{safe_label} &nbsp;|&nbsp; 主基准 ({safe_code})：{_fmt_price(reg.close)}
                &nbsp;(MA20 {_fmt_price(reg.ma20)} / MA60 {_fmt_price(reg.ma60)}) &nbsp;|&nbsp; 调度：{rebal_badge}
            </div>
            <div class="aq-regime-sub">
                10日涨跌 <b>{_fmt_pct(reg.ret_10d, signed=True)}</b> ·
                20日涨跌 <b>{_fmt_pct(reg.ret_20d, signed=True)}</b>{breadth_str} ·
                A股仓位上限 <b>{_fmt_pct(reg.max_total_exposure)}</b> ·
                买入阈值 <b>{reg.buy_threshold:.1f} 分</b>{style_chips}<br/>
                判断总结：{safe_summary}
            </div>
        </div>
        """


def _render_regime_banner(report: DecisionReport) -> None:
    st.markdown(_build_regime_banner_html(report), unsafe_allow_html=True)


def _format_stops_cell(order: OrderPlan) -> str:
    parts: list[str] = []
    if order.hard_stop_price is not None:
        parts.append(f"止损 {_fmt_price(order.hard_stop_price)}")
    if order.trailing_stop_price is not None:
        parts.append(f"止盈 {_fmt_price(order.trailing_stop_price)}")
    return " / ".join(parts) if parts else "-"


def _format_triggers_cell(order: OrderPlan) -> str:
    parts: list[str] = []
    if order.next_buy_trigger_price is not None:
        parts.append(f"买 {_fmt_price(order.next_buy_trigger_price)}")
    if order.next_sell_trigger_price is not None:
        parts.append(f"卖 {_fmt_price(order.next_sell_trigger_price)}")
    return " / ".join(parts) if parts else "-"


def _action_label(order: OrderPlan) -> str:
    base = _ACTION_BADGE.get(order.action, order.action.value)
    if order.action in (SignalAction.BUY, SignalAction.SELL) and not order.executable:
        return f"{base}(受限)"
    return base


def _flash_and_rerun(message: str, level: str = "success", icon: str = "✅") -> None:
    """Persist a one-shot feedback banner across st.rerun() and immediately rerun."""
    st.session_state["_flash_notice"] = {"level": level, "message": message, "icon": icon}
    st.rerun()


def _render_flash_message() -> None:
    notice = st.session_state.pop("_flash_notice", None)
    if not isinstance(notice, dict):
        return
    msg = str(notice.get("message", "")).strip()
    if not msg:
        return
    level = str(notice.get("level", "success"))
    icon = str(notice.get("icon", "✅"))
    st.toast(msg, icon=icon)
    if level == "warning":
        st.warning(msg)
    elif level == "info":
        st.info(msg)
    else:
        st.success(msg)


def _load_or_build_report(
    service: QuantService,
    account: str,
    profile_name: str,
    mode: str,
    force_refresh: bool = False,
) -> DecisionReport | None:
    resolved_profile = service.resolve_profile_name(profile_name)
    fp = service.compute_decision_fingerprint(account, resolved_profile)
    state_key = f"decision_report::{account}::{resolved_profile}::{mode}::{fp}"
    if force_refresh or state_key not in st.session_state:
        if not force_refresh and mode == "review":
            cached_rep = service.get_cached_decision(account, mode=mode, profile_name=resolved_profile)
            if cached_rep is not None:
                st.session_state[state_key] = cached_rep
        if force_refresh or state_key not in st.session_state:
            wl = service.list_watchlist(enabled_only=True)
            positions = service.db.list_positions(account)
            if not wl and not positions:
                return None
            rep = service.generate_decision(
                account=account,
                mode=mode,
                profile_name=resolved_profile,
                save_report=True,
                update_nav=(mode == "review"),
                notify=False,
            )
            st.session_state[state_key] = rep
            if rep.state_fingerprint:
                actual_key = f"decision_report::{account}::{resolved_profile}::{mode}::{rep.state_fingerprint}"
                st.session_state[actual_key] = rep
            return rep
    return st.session_state.get(state_key)


def _clear_account_report_cache(account: str) -> None:
    prefix = f"decision_report::{account}::"
    for k in [key for key in st.session_state if key.startswith(prefix)]:
        del st.session_state[k]


# ============================================================
# Tab 1: 今日决策看板
# ============================================================


def _render_portfolio_risk_card(report: DecisionReport) -> None:
    if report.active_cooldowns:
        cd_items = "；".join(
            f"`{cd.code}` (触发 {cd.trigger_date} → 冷却至 {cd.cooldown_until}"
            f"{f'：{cd.reason}' if cd.reason else ''})"
            for cd in report.active_cooldowns
        )
        st.warning(f"⏳ **活跃硬止损冷却期（共 {len(report.active_cooldowns)} 只禁买）**：{cd_items}")

    pr = report.portfolio_risk
    if pr is None:
        return

    with st.container(border=True):
        st.markdown("#### 🛡️ 组合风险画像 & 压力测试")
        r1, r2, r3, r4 = st.columns(4)
        r1.metric(
            "集中度 (HHI / 有效持仓数)",
            f"{pr.hhi:.3f} / {pr.effective_n:.1f}",
            f"Top1 {_fmt_pct(pr.top1_weight)} · Top3 {_fmt_pct(pr.top3_weight)}",
            delta_color="off",
        )
        r2.metric(
            "预期 / 目标年化波动率",
            f"{_fmt_pct(pr.expected_annual_vol)} / {_fmt_pct(pr.target_annual_vol)}",
            f"波动率缩放系数 {pr.vol_scale_factor:.2f}x",
            delta_color="off",
        )
        r3.metric(
            "95% 1日 VaR / CVaR",
            f"{_fmt_pct(pr.var_95_1d_pct)} / {_fmt_pct(pr.cvar_95_1d_pct)}",
            f"约 {_fmt_money(pr.var_95_1d_amount)} / {_fmt_money(pr.cvar_95_1d_amount)}",
            delta_color="off",
        )
        r4.metric(
            "基准 -5% 压力测试",
            _fmt_pct(pr.stress_bench_drop_5pct_pnl_pct, signed=True),
            f"估算损益 {_fmt_money(pr.stress_bench_drop_5pct_amount, signed=True)}",
            delta_color="inverse",
        )

        exp_parts: list[str] = []
        if pr.style_exposure:
            style_txt = " / ".join(f"{k}: {_fmt_pct(v)}" for k, v in pr.style_exposure.items())
            exp_parts.append(f"风格暴露：{style_txt}")
        if pr.industry_exposure:
            ind_txt = " / ".join(f"{k}: {_fmt_pct(v)}" for k, v in pr.industry_exposure.items())
            exp_parts.append(f"行业暴露：{ind_txt}")
        if exp_parts:
            st.caption(" ｜ ".join(exp_parts))

        if pr.warnings:
            for warn_msg in pr.warnings:
                st.warning(f"⚠️ {warn_msg}")


def _render_conditional_orders_panel(report: DecisionReport, account: str) -> None:
    orders = report.conditional_orders
    with st.expander(f"📋 券商条件单导出（CSV / Markdown · 共 {len(orders)} 笔）", expanded=False):
        if not orders:
            st.caption("当前无待挂起的硬止损、移动止盈或高分观察条件单。")
            return

        cond_rows = [
            {
                "代码": co.code,
                "名称": co.name,
                "类型": co.order_kind,
                "方向": "🔴 买入" if co.side == OrderSide.BUY else "🟢 卖出",
                "现价": _fmt_price(co.current_price),
                "触发价": _fmt_price(co.trigger_price),
                "限价": _fmt_price(co.limit_price),
                "股数": co.shares,
                "距触发": f"{co.distance_pct:+.2%}",
                "有效期至": co.valid_until or "-",
                "说明": co.reason or "-",
            }
            for co in orders
        ]
        st.dataframe(pd.DataFrame(cond_rows), width="stretch", hide_index=True)

        dl_c1, dl_c2 = st.columns(2)
        csv_payload = export_conditional_orders_csv(orders).encode("utf-8")
        md_payload = export_conditional_orders_markdown(orders, as_of_date=report.as_of_date).encode("utf-8")
        fp_tag = report.state_fingerprint or "default"
        dl_c1.download_button(
            "📥 导出条件单 CSV",
            data=csv_payload,
            file_name=f"astock_conditional_orders_{account}_{report.as_of_date}.csv",
            mime="text/csv",
            width="stretch",
            key=f"dl_cond_csv_{account}_{report.mode}_{report.as_of_date}_{fp_tag}",
        )
        dl_c2.download_button(
            "📥 导出条件单 Markdown",
            data=md_payload,
            file_name=f"astock_conditional_orders_{account}_{report.as_of_date}.md",
            mime="text/markdown",
            width="stretch",
            key=f"dl_cond_md_{account}_{report.mode}_{report.as_of_date}_{fp_tag}",
        )


def _render_tab_decision(service: QuantService, account: str, profile_name: str) -> None:
    top_l, top_m, top_r1, top_r2 = st.columns([2.1, 1.3, 1.35, 1.25])
    with top_l:
        mode_choice = st.radio(
            "决策模式",
            options=["review", "preclose"],
            format_func=lambda m: "盘后复盘 (review)" if m == "review" else "14:40 尾盘确认 (preclose)",
            horizontal=True,
            key="decision_mode_radio",
        )
    with top_m:
        st.write("")
        refresh_clicked = st.button("⚡ 刷新信号", type="primary", width="stretch")
    with top_r1:
        st.write("")
        push_clicked = st.button("📤 推送Webhook", width="stretch")

    try:
        report = _load_or_build_report(
            service=service,
            account=account,
            profile_name=profile_name,
            mode=mode_choice,
            force_refresh=refresh_clicked,
        )
    except Exception as exc:
        st.error(f"生成决策信号失败：{exc}")
        return

    if report is None:
        st.info("自选池与持仓均为空。请先前往「⚙️ 自选池与系统设置」添加标的，并点击侧边栏「🔄 同步收盘日线」。")
        return

    with top_r2:
        st.write("")
        md_text = format_decision_markdown(report)
        st.download_button(
            "📥 导出简报",
            data=md_text.encode("utf-8"),
            file_name=f"astock_{account}_{mode_choice}_{report.as_of_date}.md",
            mime="text/markdown",
            width="stretch",
        )

    if push_clicked:
        title = f"AStock Quant {'尾盘确认' if mode_choice == 'preclose' else '盘后复盘'} ({account} | {report.as_of_date})"
        ok, msg = send_webhook(service.config.notify, title, md_text)
        if ok:
            st.toast(f"推送成功：{msg}", icon="✅")
            st.success(f"Webhook 推送成功：{msg}")
        else:
            st.warning(f"Webhook 推送未完成：{msg}")

    if report.is_intraday_preview:
        st.warning(
            "⚠️ **当前处于 14:30 前盘中预览时段**：成交量已按 A 股 U 型曲线折算，信号仅作提前参考，请务必于 **14:35 ~ 14:50** 再次点击「⚡ 刷新信号」确认最终下单股数！"
        )

    # 4 KPI metrics (A-share red-up / green-down for PnL; off for static summaries)
    s = report.summary
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("总资产", _fmt_money(s.total_equity), f"持仓市值 {_fmt_money(s.market_value)}", delta_color="off")
    c2.metric("可用现金", _fmt_money(s.cash), f"初始本金 {_fmt_money(s.initial_capital)}", delta_color="off")
    c3.metric("当前仓位", _fmt_pct(s.position_ratio), f"大盘上限 {_fmt_pct(report.regime.max_total_exposure)}", delta_color="off")
    c4.metric(
        "累计盈亏",
        _fmt_money(s.total_pnl, signed=True),
        _fmt_pct(s.total_pnl_pct, signed=True),
        delta_color="inverse",
    )

    _render_regime_banner(report)

    if report.drawdown_guard is not None and report.drawdown_guard.active_level != "NORMAL":
        dg = report.drawdown_guard
        guard_msg = (
            f"🛡️ **账户回撤熔断 ({dg.active_level})**：{dg.message}"
            f"（历史峰值 {_fmt_money(dg.peak_equity)} ｜ 当前回撤 {_fmt_pct(dg.current_drawdown)} ｜ "
            f"生效档位 `{dg.effective_profile}`）"
        )
        if dg.active_level == "HALTED":
            st.error(guard_msg)
        else:
            st.warning(guard_msg)

    if report.pending_corporate_actions:
        ca_col1, ca_col2 = st.columns([3.5, 1.3])
        with ca_col1:
            ca_desc = "；".join(
                f"{a.code} ({a.ex_date}: 分红 ¥{a.cash_dividend_per_share:.4f}, 送转 {a.bonus_shares_ratio:.3f})"
                for a in report.pending_corporate_actions
            )
            st.warning(f"📌 **检测到持仓未同步除权事件**（请同步账本以防误止损）：{ca_desc}")
        with ca_col2:
            st.write("")
            if st.button("🔄 一键同步除权到账本", key=f"sync_ca_btn_{account}", width="stretch"):
                synced = 0
                for act in report.pending_corporate_actions:
                    try:
                        service.apply_pending_corporate_action(account, act.code, act.ex_date)
                        synced += 1
                    except Exception as exc:
                        st.error(f"同步 {act.code} 除权失败：{exc}")
                _clear_account_report_cache(account)
                _flash_and_rerun(f"已同步 {synced} 笔除权除息记录到账本 {account}。")

    _render_portfolio_risk_card(report)

    # Main action table
    st.subheader(f"每日操作指令表 · 基准日 {report.as_of_date}")
    st.caption(
        f"生成时间：{report.generated_at} ｜ 风险档位：{_PROFILE_DISPLAY.get(profile_name, profile_name)} ｜ "
        f"打分引擎：{service.config.strategy.scoring_mode}"
    )

    sig_map = {sig.code: sig for sig in report.signals}
    rows: list[dict[str, Any]] = []
    for o in report.orders:
        sig = sig_map.get(o.code)
        chg_str = f"{sig.change_pct:+.2%}" if sig is not None else "-"
        reason_text = "；".join(o.reasons[:2]) if o.reasons else "-"
        if sig is not None and sig.etf_premium_rate is not None:
            reason_text += f" ｜ 折溢价 {sig.etf_premium_rate:+.2%}"
        if o.warnings:
            reason_text += " ｜ ⚠ " + "；".join(o.warnings[:2])
        rows.append(
            {
                "代码": o.code,
                "名称": o.name,
                "类型": o.asset_type.value,
                "建议动作": _action_label(o),
                "综合分": round(o.score, 1),
                "现价": _fmt_price(o.ref_price),
                "建议限价": (
                    f"{_fmt_price(o.suggested_limit_price)}"
                    + (f" ({o.limit_price_note})" if o.limit_price_note else "")
                    if (o.suggested_limit_price is not None and o.suggested_limit_price > 0)
                    else "-"
                ),
                "涨跌幅": chg_str,
                "当前/可卖股数": f"{o.current_shares} / {o.available_shares}",
                "建议买卖股数": f"{o.delta_shares:+d}" if o.delta_shares != 0 else "0",
                "预计金额": _fmt_money(o.est_gross_amount) if o.est_gross_amount > 0 else "-",
                "预计费用": f"¥{o.est_fee:.2f}" if o.est_fee > 0 else "-",
                "止损/移动止盈位": _format_stops_cell(o),
                "明日买入/卖出临界价": _format_triggers_cell(o),
                "核心理由与风险提示": reason_text,
            }
        )

    if rows:
        st.dataframe(
            pd.DataFrame(rows),
            width="stretch",
            hide_index=True,
            column_config={
                "综合分": st.column_config.NumberColumn("综合分", format="%.1f"),
            },
        )
    else:
        st.info("暂无信号记录，请先点击左侧「🔄 同步收盘日线」。")

    if report.notes:
        with st.expander("📝 策略备注与执行提示", expanded=False):
            for note in report.notes:
                st.markdown(f"- {note}")

    if report.mode == "review" and report.daily_pnl is not None:
        dp = report.daily_pnl
        with st.expander(
            f"💰 当日盈亏拆解：{dp.total_daily_pnl:+,.2f}元 ({dp.total_daily_return:+.2%}) ｜ "
            f"vs {dp.benchmark_code} 超额 {dp.excess_vs_benchmark:+.2%}",
            expanded=True,
        ):
            dc1, dc2, dc3, dc4 = st.columns(4)
            dc1.metric("当日净盈亏", f"¥{dp.total_daily_pnl:+,.2f}", f"{dp.total_daily_return:+.2%}")
            dc2.metric(f"基准 ({dp.benchmark_code})", f"{dp.benchmark_return:+.2%}")
            dc3.metric("基准超额收益", f"{dp.excess_vs_benchmark:+.2%}")
            dc4.metric("当日手续费 / 残差", f"¥{dp.total_fees_today:.2f}", f"残差 ¥{dp.residual_pnl:+.2f}")
            if dp.positions:
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "代码": pp.code,
                                "名称": pp.name,
                                "前股数": pp.prev_shares,
                                "今股数": pp.curr_shares,
                                "持有盈亏": round(pp.holding_pnl, 2),
                                "盘中交易盈亏": round(pp.intraday_trade_pnl, 2),
                                "手续费": round(pp.fees, 2),
                                "净盈亏": round(pp.net_pnl, 2),
                                "贡献(bps)": round(pp.contribution_bps, 1),
                                "个股涨幅": f"{pp.daily_return:+.2%}",
                            }
                            for pp in dp.positions
                        ]
                    ),
                    width="stretch",
                    hide_index=True,
                )

    if report.mode == "review" and report.review_delta is not None:
        rd = report.review_delta
        with st.expander(
            f"📈 信号 Delta 与昨日观察位回顾（对比 {rd.prev_report_date or '上日'}）",
            expanded=False,
        ):
            if rd.holding_deltas:
                st.markdown("**持仓评分与安全垫变化**")
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "代码": d.code,
                                "名称": d.name,
                                "评分": d.curr_score,
                                "Δ分": f"{d.delta_score:+.1f}",
                                "当前排名": d.curr_rank,
                                "Δ排名": f"{d.delta_rank:+d}",
                                "动作": f"{d.prev_action}->{d.curr_action}" if d.action_changed else d.curr_action,
                                "距硬止损": f"{d.hard_stop_cushion_pct:.1%}" if d.hard_stop_cushion_pct is not None else "-",
                                "距移动止盈": f"{d.trailing_stop_cushion_pct:.1%}" if d.trailing_stop_cushion_pct is not None else "-",
                            }
                            for d in rd.holding_deltas
                        ]
                    ),
                    width="stretch",
                    hide_index=True,
                )
            if rd.new_top_candidates:
                st.markdown("**今日新进 Top 候选**")
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "代码": d.code,
                                "名称": d.name,
                                "当前排名": d.curr_rank,
                                "Δ排名": f"{d.delta_rank:+d}",
                                "评分": d.curr_score,
                                "Δ分": f"{d.delta_score:+.1f}",
                                "动作": d.curr_action,
                            }
                            for d in rd.new_top_candidates
                        ]
                    ),
                    width="stretch",
                    hide_index=True,
                )
            if rd.trigger_reviews:
                st.markdown("**昨日观察临界价今日盘中触发回顾**")
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "代码": tr.code,
                                "名称": tr.name,
                                "昨买点": _fmt_price(tr.prev_buy_trigger_price),
                                "昨卖点": _fmt_price(tr.prev_sell_trigger_price),
                                "今高": _fmt_price(tr.today_high),
                                "今低": _fmt_price(tr.today_low),
                                "今收": _fmt_price(tr.today_close),
                                "触发结论": tr.status_note,
                            }
                            for tr in rd.trigger_reviews
                        ]
                    ),
                    width="stretch",
                    hide_index=True,
                )

    _render_conditional_orders_panel(report, account)

    # One-click trade confirmation form
    st.divider()
    with st.expander("✅ 一键确认成交（按券商/同花顺实际成交价入账）", expanded=True):
        pending_dt, pending_preclose = service.get_unconfirmed_preclose_orders(
            account=account,
            trade_date=report.as_of_date,
        )
        if pending_preclose:
            st.markdown(f"**⚡ 一键按 {pending_dt} 14:30 建议单批量确认（共 {len(pending_preclose)} 笔，先卖后买）**")
            with st.form(key=f"batch_preclose_confirm_{account}_{pending_dt}_{len(pending_preclose)}"):
                batch_inputs: list[dict[str, Any]] = []
                for idx, po in enumerate(pending_preclose):
                    bc1, bc2, bc3, bc4 = st.columns([2.2, 1.1, 1.1, 0.8])
                    side_cn = "卖出" if po.side == OrderSide.SELL else "买入"
                    def_px = float(po.suggested_limit_price or po.ref_price or 1.0)
                    def_sh = max(1, abs(int(po.delta_shares)))
                    bc1.markdown(f"**[{side_cn}] {po.code} {po.name}**（建议 {def_sh}股 @ {_fmt_price(def_px)}）")
                    px_in = bc2.number_input(
                        "成交均价",
                        min_value=0.001,
                        step=0.01,
                        value=round(def_px, 4),
                        format="%.4f",
                        key=f"bc_px_{account}_{pending_dt}_{po.code}_{idx}",
                    )
                    sh_in = bc3.number_input(
                        "成交股数",
                        min_value=1,
                        step=100,
                        value=def_sh,
                        key=f"bc_sh_{account}_{pending_dt}_{po.code}_{idx}",
                    )
                    skip_in = bc4.checkbox(
                        "跳过",
                        value=False,
                        key=f"bc_skip_{account}_{pending_dt}_{po.code}_{idx}",
                    )
                    batch_inputs.append(
                        {
                            "code": po.code,
                            "side": po.side,
                            "price": float(px_in),
                            "shares": int(sh_in),
                            "skip": bool(skip_in),
                            "note": "看板一键批量确认",
                        }
                    )
                if st.form_submit_button("⚡ 一键批量确认入账", type="primary"):
                    batch_res = service.confirm_preclose_orders(
                        account=account,
                        entries=batch_inputs,
                        trade_date=pending_dt,
                    )
                    if batch_res["errors"]:
                        st.error("部分确认失败：" + "；".join(batch_res["errors"]))
                    if batch_res["recorded"] or batch_res["skipped"]:
                        _clear_account_report_cache(account)
                        _flash_and_rerun(
                            f"批量确认完成：入账 {len(batch_res['recorded'])} 笔，跳过 {len(batch_res['skipped'])} 笔。"
                        )
            st.divider()

        order_options: list[tuple[str, OrderPlan | None, str]] = []
        for o in report.orders:
            if o.executable and o.delta_shares != 0:
                tag = "建议买入" if o.delta_shares > 0 else "建议卖出"
                order_options.append(
                    (f"[{tag}] {o.code} {o.name} ({abs(o.delta_shares)}股 @ {_fmt_price(o.ref_price)})", o, o.code)
                )
        for o in report.orders:
            if not (o.executable and o.delta_shares != 0):
                order_options.append((f"[自选/持仓] {o.code} {o.name} (现价 {_fmt_price(o.ref_price)})", o, o.code))

        if not order_options:
            st.caption("当前无可确认的标的，请先同步数据。")
        else:
            labels = [x[0] for x in order_options]
            fp_tag = report.state_fingerprint or "default"
            selected_idx = st.selectbox(
                "选择建议指令或任意跟踪标的",
                options=range(len(labels)),
                format_func=lambda i: labels[i],
                key=f"quick_confirm_selector_{account}_{mode_choice}_{report.as_of_date}_{fp_tag}",
            )
            _, sel_order, sel_code = order_options[selected_idx]
            sel_key = (
                f"{account}_{mode_choice}_{report.as_of_date}_{fp_tag}_"
                f"{sel_code}_{sel_order.delta_shares if sel_order else 0}"
            )

            default_side = (
                "SELL"
                if (sel_order and (sel_order.side == OrderSide.SELL or sel_order.delta_shares < 0))
                else "BUY"
            )
            default_shares = (
                abs(sel_order.delta_shares)
                if (sel_order and sel_order.delta_shares != 0)
                else (sel_order.available_shares if (sel_order and default_side == "SELL" and sel_order.available_shares > 0) else 100)
            )
            default_price = (
                float(sel_order.suggested_limit_price)
                if (sel_order and sel_order.suggested_limit_price and sel_order.suggested_limit_price > 0)
                else (float(sel_order.ref_price) if (sel_order and sel_order.ref_price > 0) else 1.0)
            )
            try:
                default_dt = datetime.strptime(report.as_of_date, "%Y-%m-%d").date()
            except ValueError:
                default_dt = date.today()

            with st.form(key=f"quick_trade_form_{sel_key}"):
                fc1, fc2, fc3, fc4 = st.columns(4)
                side_val = fc1.selectbox(
                    "方向",
                    options=["BUY", "SELL"],
                    index=0 if default_side == "BUY" else 1,
                    format_func=lambda x: "买入 (BUY)" if x == "BUY" else "卖出 (SELL)",
                    key=f"qt_side_{sel_key}",
                )
                shares_val = fc2.number_input(
                    "成交股数",
                    min_value=1,
                    step=100,
                    value=max(1, int(default_shares)),
                    key=f"qt_shares_{sel_key}",
                )
                price_val = fc3.number_input(
                    "实际成交均价 (元)",
                    min_value=0.001,
                    step=0.01,
                    value=round(default_price, 4),
                    format="%.4f",
                    key=f"qt_price_{sel_key}",
                )
                dt_val = fc4.date_input("成交日期", value=default_dt, key=f"qt_dt_{sel_key}")

                fc5, fc6, fc7 = st.columns([1.2, 2.2, 1.0])
                fee_val = fc5.number_input(
                    "实收总费用 (0=按费率自动算)",
                    min_value=0.0,
                    step=0.5,
                    value=0.0,
                    format="%.2f",
                    key=f"qt_fee_{sel_key}",
                )
                note_val = fc6.text_input(
                    "备注",
                    value=f"看板确认 ({mode_choice})",
                    key=f"qt_note_{sel_key}",
                )
                override_t1 = fc7.checkbox("跳过T+1校验", value=False, key=f"qt_t1_{sel_key}")

                submitted = st.form_submit_button("💾 确认入账并刷新账本", type="primary")
                if submitted:
                    if side_val == "BUY" and int(shares_val) % 100 != 0:
                        st.error("A 股买入股数必须为 100 的整数倍。")
                    else:
                        try:
                            rec = service.record_trade(
                                account=account,
                                trade_date=dt_val.isoformat(),
                                code=sel_code,
                                side=OrderSide(side_val),
                                shares=int(shares_val),
                                price=float(price_val),
                                custom_fee=float(fee_val) if fee_val > 0 else None,
                                note=note_val,
                                override_t1=override_t1,
                            )
                            _clear_account_report_cache(account)
                            _flash_and_rerun(
                                f"成交已入账 #{rec.id}：{rec.name} ({rec.code}) {rec.side.value} {rec.shares}股 @ {_fmt_price(rec.price)}，"
                                f"费用 ¥{rec.total_fee:.2f}，资金变动 {_fmt_money(rec.net_cash_flow, signed=True)}。"
                            )
                        except Exception as exc:
                            st.error(f"录入成交失败：{exc}")


# ============================================================
# Tab 2: 个股/ETF 诊断
# ============================================================


def _build_candlestick_figure(
    df: pd.DataFrame,
    item: WatchlistItem,
    position: Position | None,
    hard_stop: float | None,
    trailing_stop: float | None,
) -> go.Figure:
    plot_df = df.copy()
    adj_factor = (
        plot_df["adj_factor"].astype(float).replace(0.0, np.nan)
        if "adj_factor" in plot_df.columns
        else pd.Series(1.0, index=plot_df.index)
    )

    fig = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.05,
        row_heights=[0.74, 0.26],
        subplot_titles=(f"{item.name} ({item.code}) 日K线与均线（真实价格坐标）", "成交量 (手) & 20日均量"),
    )

    dates = plot_df["trade_date"].astype(str)

    # Row 1: Candlestick in A-share red-up / green-down convention
    fig.add_trace(
        go.Candlestick(
            x=dates,
            open=plot_df["raw_open"],
            high=plot_df["raw_high"],
            low=plot_df["raw_low"],
            close=plot_df["raw_close"],
            name="日K",
            increasing_line_color="#ef4444",
            increasing_fillcolor="#ef4444",
            decreasing_line_color="#16a34a",
            decreasing_fillcolor="#16a34a",
        ),
        row=1,
        col=1,
    )

    # Convert back-adjusted MAs to raw scale via ma / adj_factor so lines align with raw candlestick
    ma_specs = [
        ("ma5", "MA5", "#f59e0b", 1.2),
        ("ma10", "MA10", "#3b82f6", 1.3),
        ("ma20", "MA20", "#8b5cf6", 1.8),
        ("ma60", "MA60", "#0f766e", 1.8),
    ]
    for col, label, color, width in ma_specs:
        if col in plot_df.columns:
            raw_ma = plot_df[col].astype(float) / adj_factor
            fig.add_trace(
                go.Scatter(
                    x=dates,
                    y=raw_ma,
                    mode="lines",
                    name=label,
                    line={"color": color, "width": width},
                    connectgaps=True,
                ),
                row=1,
                col=1,
            )

    # Horizontal dashed lines for position cost & risk stops
    if position is not None and position.avg_cost > 0:
        fig.add_hline(
            y=position.avg_cost,
            line_dash="dash",
            line_color="#2563eb",
            line_width=1.4,
            annotation_text=f"持仓成本 {_fmt_price(position.avg_cost)}",
            annotation_position="top right",
            annotation_bgcolor="rgba(255, 255, 255, 0.86)",
            row=1,
            col=1,
        )
    if hard_stop is not None and hard_stop > 0:
        fig.add_hline(
            y=hard_stop,
            line_dash="dash",
            line_color="#dc2626",
            line_width=1.5,
            annotation_text=f"硬止损 {_fmt_price(hard_stop)}",
            annotation_position="bottom right",
            annotation_bgcolor="rgba(255, 255, 255, 0.86)",
            row=1,
            col=1,
        )
    if trailing_stop is not None and trailing_stop > 0:
        fig.add_hline(
            y=trailing_stop,
            line_dash="dot",
            line_color="#d97706",
            line_width=1.5,
            annotation_text=f"移动止盈 {_fmt_price(trailing_stop)}",
            annotation_position="top left",
            annotation_bgcolor="rgba(255, 255, 255, 0.86)",
            row=1,
            col=1,
        )

    # Row 2: Volume bars + 20d volume MA
    vol_colors = [
        "rgba(239, 68, 68, 0.72)" if c >= o else "rgba(22, 163, 74, 0.72)"
        for o, c in zip(plot_df["raw_open"], plot_df["raw_close"])
    ]
    fig.add_trace(
        go.Bar(
            x=dates,
            y=plot_df["volume"],
            name="成交量",
            marker_color=vol_colors,
            showlegend=False,
        ),
        row=2,
        col=1,
    )
    if "vol_ma20" in plot_df.columns:
        fig.add_trace(
            go.Scatter(
                x=dates,
                y=plot_df["vol_ma20"],
                mode="lines",
                name="20日均量",
                line={"color": "#f59e0b", "width": 1.5},
            ),
            row=2,
            col=1,
        )

    fig.update_layout(
        height=620,
        font={"family": _PLOTLY_FONT},
        margin={"l": 16, "r": 16, "t": 48, "b": 56},
        xaxis_rangeslider_visible=False,
        hovermode="x unified",
        legend={"orientation": "h", "yanchor": "top", "y": -0.09, "xanchor": "center", "x": 0.5},
    )
    fig.update_xaxes(type="category", nticks=10)
    fig.update_yaxes(title_text="价格 (元)", row=1, col=1)
    fig.update_yaxes(title_text="成交量 (手)", row=2, col=1)
    return fig


def _build_factor_bar_chart(sig: SignalResult) -> go.Figure:
    bd = sig.breakdown
    if bd.component_scores:
        items = list(bd.component_scores.items())
        dims = [bd.component_labels.get(k, k) for k, _ in items][::-1]
        scores = [float(v) for _, v in items][::-1]
    else:
        dims = ["回踩控制", "量价Alpha", "尾部稳健", "趋势质量"]
        scores = [
            bd.pullback_score,
            bd.volume_price_score,
            bd.tail_stability_score,
            bd.trend_quality_score,
        ]
    max_vals = [100.0] * len(dims)
    colors = [
        "#16a34a" if s >= 65.0 else ("#2563eb" if s >= 50.0 else "#f59e0b")
        for s in scores
    ]

    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            y=dims,
            x=max_vals,
            orientation="h",
            marker_color="rgba(148, 163, 184, 0.22)",
            name="满分",
            hoverinfo="skip",
        )
    )
    fig.add_trace(
        go.Bar(
            y=dims,
            x=scores,
            orientation="h",
            marker_color=colors,
            name="得分",
            text=[f"{s:.1f}" for s in scores],
            textposition="outside",
            cliponaxis=False,
        )
    )
    fig.update_layout(
        barmode="overlay",
        height=max(270, 56 * len(dims) + 50),
        font={"family": _PLOTLY_FONT},
        margin={"l": 10, "r": 44, "t": 44, "b": 10},
        title=f"因子维度拆解（综合 {sig.score:.1f} / 100）",
        showlegend=False,
        xaxis={"range": [0, 112], "title": "分值 (0-100)"},
    )
    return fig


def _render_tab_diagnostics(service: QuantService, account: str, profile_name: str) -> None:
    items = service._collect_tracked_items(account=account)
    if not items:
        st.info("暂无可诊断标的，请先添加自选股并同步日线数据。")
        return

    col_sel, col_win = st.columns([2.5, 1.5])
    with col_sel:
        selected_item = st.selectbox(
            "选择诊断标的",
            options=items,
            format_func=lambda x: f"{x.code} · {x.name} ({x.asset_type.value})",
            key=f"diag_symbol_{account}",
        )
    with col_win:
        lookback_label = st.selectbox(
            "K线展示区间",
            options=["近 60 日", "近 120 日", "近 250 日", "全部历史"],
            index=1,
            key="diag_lookback",
        )

    df = service.get_symbol_bars(selected_item.code, include_indicators=True)
    if df.empty:
        st.warning(f"本地尚无 {selected_item.name} ({selected_item.code}) 的历史日线，请点击侧边栏「🔄 同步收盘日线」。")
        return

    profile: RiskProfile = service.config.profiles.get(profile_name, service.config.active_risk_profile)
    bench_code = service._resolve_item_benchmark(selected_item)
    bench_df = service.market_data.get_bars(bench_code)
    if bench_df.empty:
        bench_code = normalize_code(service.config.market.benchmark_code, is_index=True)
        bench_df = service.market_data.get_bars(bench_code)
    regime = evaluate_market_regime(bench_df, profile, benchmark_code=bench_code)

    summary = service.get_account_summary(account)
    pos_map = {p.code: p for p in summary.positions}
    pos = pos_map.get(selected_item.code)

    tail_limit = max(220, int(getattr(service.config.strategy, "preclose_tail_bars", 260)))
    cross_bars = service.db.get_tail_bars_batch_df([it.code for it in items], limit=tail_limit)
    cross_bars[selected_item.code] = df
    inst_map = service.db.get_instruments_batch([it.code for it in items])

    sig = score_symbol(
        item=selected_item,
        bars_df=df,
        benchmark_df=bench_df if not bench_df.empty else None,
        regime=regime,
        position=pos,
        config=service.config,
        profile=profile,
        mode="review",
        compute_triggers=True,
        scoring_mode=service.config.strategy.scoring_mode,
        cross_section_bars=cross_bars,
        cross_section_items=items,
        instruments_by_code=inst_map,
    )

    # Top quick metrics
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("最新收盘", _fmt_price(sig.price), f"{sig.change_pct:+.2%}", delta_color="inverse")
    m2.metric("综合评分", f"{sig.score:.1f} 分", _ACTION_BADGE.get(sig.action, sig.action.value), delta_color="off")
    m3.metric(
        "ATR14",
        _fmt_price(sig.atr_raw),
        f"波动 {(sig.atr_raw / sig.price):.2%}" if sig.price > 0 else "-",
        delta_color="off",
    )
    m4.metric("买点观察价", _fmt_price(sig.next_buy_trigger_price))
    m5.metric("卖点警戒价", _fmt_price(sig.next_sell_trigger_price))

    win_map = {"近 60 日": 60, "近 120 日": 120, "近 250 日": 250, "全部历史": None}
    n_bars = win_map[lookback_label]
    plot_df = df.tail(n_bars) if n_bars else df

    fig_k = _build_candlestick_figure(
        df=plot_df,
        item=selected_item,
        position=pos,
        hard_stop=sig.risk.hard_stop_price,
        trailing_stop=sig.risk.trailing_stop_price,
    )
    st.plotly_chart(fig_k, width="stretch")

    # Factor breakdown + Chinese reasons + Next-day trigger callouts
    left, right = st.columns([1.15, 1.35])
    with left:
        st.plotly_chart(_build_factor_bar_chart(sig), width="stretch")
        latest = df.iloc[-1]
        tech_cols = st.columns(3)
        rsi_val = latest.get("rsi14")
        bias_val = latest.get("bias20")
        vr_val = latest.get("vol_ratio")
        tech_cols[0].metric("RSI14", f"{float(rsi_val):.1f}" if pd.notna(rsi_val) else "-")
        tech_cols[1].metric("MA20乖离", f"{float(bias_val):+.2%}" if pd.notna(bias_val) else "-")
        tech_cols[2].metric("20日量比", f"{float(vr_val):.2f}x" if pd.notna(vr_val) else "-")

    with right:
        st.markdown("#### 📋 策略诊断理由")
        if sig.breakdown.reasons:
            for reason in sig.breakdown.reasons:
                st.markdown(f"- {reason}")
        else:
            st.caption("暂无详细因子说明。")

        if sig.risk.warnings or sig.risk.block_reasons:
            st.markdown("#### 🛡️ 风控状态与提醒")
            for msg in list(dict.fromkeys([*sig.risk.block_reasons, *sig.risk.warnings])):
                st.warning(msg)

        st.markdown("#### 🎯 明日临界触发参考")
        tc1, tc2 = st.columns(2)
        with tc1:
            if sig.next_buy_trigger_price is not None:
                diff = (sig.next_buy_trigger_price - sig.price) / sig.price if sig.price > 0 else 0.0
                st.info(f"**明日买入参考价**：`{_fmt_price(sig.next_buy_trigger_price)}`（距现价 {diff:+.2%}）")
            else:
                st.info("**明日买入参考价**：暂无（当前环境或形态未接近买点）")
        with tc2:
            if sig.next_sell_trigger_price is not None:
                diff = (sig.next_sell_trigger_price - sig.price) / sig.price if sig.price > 0 else 0.0
                st.error(f"**明日卖出警戒价**：`{_fmt_price(sig.next_sell_trigger_price)}`（距现价 {diff:+.2%}）")
            else:
                st.success("**明日卖出警戒价**：暂无明确破位/止损触发价")


# ============================================================
# Tab 3: 双账本与持仓管理
# ============================================================


def _build_nav_figure(nav_df: pd.DataFrame, base_eq: float) -> go.Figure:
    """Build account NAV curve figure, preferring unit_nav when valid and falling back to total_equity."""
    fig_nav = go.Figure()
    has_unit_nav = False
    if "unit_nav" in nav_df.columns:
        unit_series = pd.to_numeric(nav_df["unit_nav"], errors="coerce")
        has_unit_nav = bool(unit_series.notna().any() and (unit_series.dropna() > 0).any())

    if has_unit_nav:
        unit_series = pd.to_numeric(nav_df["unit_nav"], errors="coerce")
        fig_nav.add_trace(
            go.Scatter(
                x=nav_df["trade_date"].astype(str),
                y=unit_series,
                mode="lines+markers",
                name="单位净值 (Unit NAV)",
                line={"color": "#2563eb", "width": 2.2},
                fill="tozeroy",
                fillcolor="rgba(37, 99, 235, 0.08)",
                hovertemplate="日期: %{x}<br>单位净值: %{y:.4f}<extra></extra>",
            )
        )
        fig_nav.add_hline(
            y=1.0,
            line_dash="dot",
            line_color="#94a3b8",
            annotation_text="初始净值 1.0000",
        )
        yaxis_title = "单位净值"
    else:
        fig_nav.add_trace(
            go.Scatter(
                x=nav_df["trade_date"].astype(str),
                y=nav_df["total_equity"],
                mode="lines+markers",
                name="总资产 (元)",
                line={"color": "#2563eb", "width": 2.2},
                fill="tozeroy",
                fillcolor="rgba(37, 99, 235, 0.08)",
                hovertemplate="日期: %{x}<br>总资产: ¥%{y:,.2f}<extra></extra>",
            )
        )
        fig_nav.add_hline(
            y=base_eq,
            line_dash="dot",
            line_color="#94a3b8",
            annotation_text=f"本金 ¥{base_eq:,.0f}",
        )
        yaxis_title = "总资产 (元)"

    fig_nav.update_layout(
        height=340,
        font={"family": _PLOTLY_FONT},
        margin={"l": 10, "r": 10, "t": 20, "b": 10},
        yaxis_title=yaxis_title,
    )
    if len(nav_df) <= 3:
        fig_nav.update_xaxes(type="category")
    return fig_nav


def _render_tab_ledger(service: QuantService, account: str, profile_name: str) -> None:
    summary = service.get_account_summary(account)
    profile = service.config.profiles.get(profile_name, service.config.active_risk_profile)

    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric("账本总资产", _fmt_money(summary.total_equity))
    k2.metric("可用现金", _fmt_money(summary.cash))
    k3.metric("持仓市值", _fmt_money(summary.market_value))
    k4.metric("当前仓位", _fmt_pct(summary.position_ratio))
    k5.metric(
        "累计盈亏",
        _fmt_money(summary.total_pnl, signed=True),
        _fmt_pct(summary.total_pnl_pct, signed=True),
        delta_color="inverse",
    )

    s1, s2, s3 = st.columns(3)
    s1.metric(
        "单位净值 (Unit NAV)",
        f"{summary.unit_nav:.4f}",
        f"{(summary.unit_nav - 1.0):+.2%}",
        delta_color="inverse",
    )
    s2.metric("账户总份额", f"{summary.total_shares:,.2f} 份")
    s3.metric("累计净出入金", _fmt_money(summary.net_cash_flow, signed=True))

    st.subheader(f"当前持仓明细 · {summary.label}")
    if summary.positions:
        pos_rows: list[dict[str, Any]] = []
        for p in summary.positions:
            bars = service.get_symbol_bars(p.code, include_indicators=True)
            hard_stop_price: float | None = None
            if not bars.empty:
                latest_row = bars.iloc[-1]
                prev_row = bars.iloc[-2] if len(bars) >= 2 else None
                atr_raw = float(latest_row["atr_raw"]) if pd.notna(latest_row.get("atr_raw")) else 0.0
                wl_item = service.db.get_watchlist_item(p.code) or WatchlistItem(
                    code=p.code,
                    name=p.name,
                    asset_type=p.asset_type,
                    limit_pct=default_limit_pct(p.code, p.asset_type, p.name),
                )
                risk = evaluate_risk(wl_item, latest_row, prev_row, p, profile, atr_raw)
                hard_stop_price = risk.hard_stop_price
            elif p.avg_cost > 0:
                hard_stop_price = round(p.avg_cost * (1.0 - profile.hard_stop_pct), 4)

            dist_stop = (
                f"{(p.last_price - hard_stop_price) / p.last_price:+.2%}"
                if (hard_stop_price and p.last_price > 0)
                else "-"
            )
            pos_rows.append(
                {
                    "代码": p.code,
                    "名称": p.name,
                    "类型": p.asset_type.value,
                    "总股数": p.total_shares,
                    "T+1可卖": p.available_shares,
                    "成本价": _fmt_price(p.avg_cost),
                    "现价": _fmt_price(p.last_price),
                    "市值": _fmt_money(p.market_value),
                    "浮盈亏": _fmt_money(p.unrealized_pnl, signed=True),
                    "浮盈亏%": f"{p.unrealized_pnl_pct:+.2%}",
                    "硬止损位": _fmt_price(hard_stop_price),
                    "距止损幅度": dist_stop,
                    "建仓日期": p.entry_date,
                }
            )
        st.dataframe(pd.DataFrame(pos_rows), width="stretch", hide_index=True)
    else:
        st.info("当前账本为空仓状态。")

    st.divider()
    st.subheader("账本操作与校准")
    row1_l, row1_r = st.columns(2)

    with row1_l:
        with st.expander("📥 导入已有持仓（同花顺/券商）", expanded=False):
            sync_cash_chk = st.checkbox(
                "同时校准可用现金",
                value=False,
                key=f"imp_sync_cash_{account}",
            )
            with st.form(f"import_pos_form_{account}"):
                ic1, ic2 = st.columns(2)
                imp_code = ic1.text_input("证券代码", placeholder="如 510300 或 002594")
                imp_name = ic2.text_input("名称（留空自动识别）", placeholder="可选")
                ic3, ic4 = st.columns(2)
                imp_shares = ic3.number_input("持仓股数", min_value=1, step=100, value=1000)
                imp_cost = ic4.number_input("成本均价 (元)", min_value=0.001, step=0.01, value=10.0, format="%.4f")
                imp_date = st.date_input("建仓日期", value=date.today())
                imp_cash = st.number_input(
                    "校准后的可用现金 (元)",
                    min_value=0.0,
                    step=1000.0,
                    value=float(summary.cash),
                    format="%.2f",
                    disabled=not sync_cash_chk,
                )
                if st.form_submit_button("导入持仓", type="primary"):
                    try:
                        norm = normalize_code(imp_code)
                        wl = service.db.get_watchlist_item(norm)
                        atype = wl.asset_type if wl else detect_asset_type(norm)
                        r_name = imp_name.strip() or (wl.name if wl else "")
                        if not r_name:
                            try:
                                r_name = service.market_data.provider.lookup_symbol_name(norm) or norm
                            except Exception:
                                r_name = norm
                        entry_atr = 0.0
                        bars = service.get_symbol_bars(norm, include_indicators=True)
                        if not bars.empty and pd.notna(bars.iloc[-1].get("atr_raw")):
                            entry_atr = float(bars.iloc[-1]["atr_raw"])
                        pos = service.ledger.import_position(
                            account=account,
                            code=norm,
                            name=r_name,
                            asset_type=atype,
                            shares=int(imp_shares),
                            avg_cost=float(imp_cost),
                            entry_date=imp_date.isoformat(),
                            set_cash=float(imp_cash) if sync_cash_chk else None,
                            entry_atr=entry_atr,
                        )
                        _clear_account_report_cache(account)
                        _flash_and_rerun(f"已导入持仓：{pos.name} ({pos.code}) {pos.total_shares}股 @ {_fmt_price(pos.avg_cost)}")
                    except Exception as exc:
                        st.error(f"导入失败：{exc}")

    with row1_r:
        with st.expander("✍️ 手动录入成交", expanded=False):
            with st.form(f"manual_trade_form_{account}"):
                mc1, mc2 = st.columns(2)
                m_side = mc1.selectbox(
                    "交易方向",
                    options=["BUY", "SELL"],
                    format_func=lambda x: "买入 (BUY)" if x == "BUY" else "卖出 (SELL)",
                )
                m_code = mc2.text_input("证券代码", placeholder="如 510300 / 600519")
                mc3, mc4 = st.columns(2)
                m_shares = mc3.number_input("成交股数", min_value=1, step=100, value=100)
                m_price = mc4.number_input("成交价 (元)", min_value=0.001, step=0.01, value=10.0, format="%.4f")
                mc5, mc6 = st.columns(2)
                m_date = mc5.date_input("成交日期", value=date.today())
                m_fee = mc6.number_input("实收总费用 (0=自动计算)", min_value=0.0, step=0.5, value=0.0, format="%.2f")
                m_note = st.text_input("备注", placeholder="可选")
                m_t1 = st.checkbox("强制跳过 T+1 校验（仅特殊补录使用）", value=False)
                if st.form_submit_button("录入成交", type="primary"):
                    if m_side == "BUY" and int(m_shares) % 100 != 0:
                        st.error("A 股买入股数必须为 100 的整数倍。")
                    else:
                        try:
                            rec = service.record_trade(
                                account=account,
                                trade_date=m_date.isoformat(),
                                code=m_code,
                                side=OrderSide(m_side),
                                shares=int(m_shares),
                                price=float(m_price),
                                custom_fee=float(m_fee) if m_fee > 0 else None,
                                note=m_note,
                                override_t1=m_t1,
                            )
                            _clear_account_report_cache(account)
                            _flash_and_rerun(
                                f"已录入 #{rec.id}：{rec.side.value} {rec.name} {rec.shares}股 @ {_fmt_price(rec.price)}，"
                                f"费用 ¥{rec.total_fee:.2f}"
                            )
                        except Exception as exc:
                            st.error(f"录入失败：{exc}")

    row2_l, row2_r = st.columns(2)

    with row2_l:
        with st.expander("💸 分红/送转除权校准", expanded=False):
            held_codes = [p.code for p in summary.positions]
            with st.form(f"corp_action_form_{account}"):
                if held_codes:
                    ca_code = st.selectbox("选择持仓标的", options=held_codes)
                else:
                    ca_code = st.text_input("证券代码", placeholder="当前无持仓")
                cc1, cc2 = st.columns(2)
                ca_div = cc1.number_input(
                    "每股现金分红 (元，如10派5填0.5)",
                    min_value=0.0,
                    step=0.05,
                    value=0.0,
                    format="%.4f",
                )
                ca_bonus = cc2.number_input(
                    "每股送转比例 (如10送3填0.3)",
                    min_value=0.0,
                    step=0.05,
                    value=0.0,
                    format="%.4f",
                )
                ca_date = st.date_input("除权除息日期", value=date.today())
                if st.form_submit_button("执行除权校准"):
                    try:
                        updated = service.apply_manual_corporate_action(
                            account=account,
                            code=ca_code,
                            cash_dividend_per_share=float(ca_div),
                            bonus_shares_ratio=float(ca_bonus),
                            trade_date=ca_date.isoformat(),
                        )
                        if updated is None:
                            st.warning("当前账本未持有该标的，未做修改。")
                        else:
                            _clear_account_report_cache(account)
                            _flash_and_rerun(
                                f"除权完成：{updated.name} 最新股数 {updated.total_shares}，调整后成本 {_fmt_price(updated.avg_cost)}"
                            )
                    except Exception as exc:
                        st.error(f"除权校准失败：{exc}")

    with row2_r:
        with st.expander("🏦 调整现金 / 一键重置账本（预设 20 万模拟 / 10 万实盘）", expanded=False):
            update_init_chk = st.checkbox(
                "同时修改初始本金",
                value=False,
                key=f"adj_init_chk_{account}",
            )
            with st.form(f"adjust_cash_form_{account}"):
                ac1, ac2 = st.columns(2)
                new_cash = ac1.number_input(
                    "最新可用现金 (元)",
                    min_value=0.0,
                    step=1000.0,
                    value=float(summary.cash),
                    format="%.2f",
                )
                new_init = ac2.number_input(
                    "新初始本金 (元)",
                    min_value=1000.0,
                    step=10000.0,
                    value=float(summary.initial_capital),
                    format="%.2f",
                    disabled=not update_init_chk,
                )
                if st.form_submit_button("保存现金校准"):
                    try:
                        service.ledger.adjust_cash(
                            account=account,
                            new_cash=float(new_cash),
                            new_initial_capital=float(new_init) if update_init_chk else None,
                        )
                        _clear_account_report_cache(account)
                        _flash_and_rerun(f"账本 {account} 现金余额已更新为 {_fmt_money(float(new_cash))}。")
                    except Exception as exc:
                        st.error(f"调整现金失败：{exc}")

            st.markdown("---")
            st.caption("⚠️ 一键重置将清空当前账本所有持仓、成交流水与净值记录：")
            default_reset_cap = 200000.0 if account == "paper" else 100000.0
            rc1, rc2 = st.columns(2)
            reset_cap = rc1.number_input(
                "重置初始资金 (元)",
                min_value=10000.0,
                step=10000.0,
                value=default_reset_cap,
                key=f"reset_cap_input_{account}",
            )
            confirm_reset = rc2.checkbox("确认清空并重置", value=False, key=f"reset_confirm_{account}")
            if st.button(
                f"🔄 一键重置 {account} 账本（¥{reset_cap:,.0f}）",
                disabled=not confirm_reset,
                width="stretch",
                key=f"reset_btn_{account}",
            ):
                try:
                    service.ledger.reset_account(account=account, initial_capital=float(reset_cap))
                    _clear_account_report_cache(account)
                    _flash_and_rerun(f"账本 {account} 已重置为 ¥{reset_cap:,.0f}。")
                except Exception as exc:
                    st.error(f"重置失败：{exc}")

    with st.expander("💳 出入金登记与流水明细（按当前单位净值申购/赎回份额）", expanded=False):
        cf_l, cf_r = st.columns([1.0, 1.45])
        with cf_l:
            with st.form(f"cash_flow_form_{account}"):
                cf_date = st.date_input("出入金日期", value=date.today(), key=f"cf_date_{account}")
                cf_amount = st.number_input(
                    "金额 (元，正数=入金 / 负数=出金)",
                    step=1000.0,
                    value=0.0,
                    format="%.2f",
                    key=f"cf_amount_{account}",
                )
                cf_note = st.text_input("备注", placeholder="如 银证转入 / 盈利提取", key=f"cf_note_{account}")
                if st.form_submit_button("💾 登记出入金", type="primary"):
                    if abs(float(cf_amount)) < 1e-6:
                        st.error("出入金金额不能为 0。")
                    else:
                        try:
                            cf_rec = service.record_cash_flow(
                                account=account,
                                flow_date=cf_date.isoformat(),
                                amount=float(cf_amount),
                                note=cf_note,
                            )
                            _clear_account_report_cache(account)
                            _flash_and_rerun(
                                f"已登记出入金 #{cf_rec.id}：{_fmt_money(cf_rec.amount, signed=True)}，"
                                f"份额变动 {cf_rec.shares_delta:+,.2f} 份（净值 {cf_rec.unit_nav:.4f}）。"
                            )
                        except Exception as exc:
                            st.error(f"登记出入金失败：{exc}")

        with cf_r:
            cash_flows = service.db.list_cash_flows(account)
            if cash_flows:
                cf_rows = [
                    {
                        "ID": cf.id,
                        "日期": cf.flow_date,
                        "类型": "🔴 入金" if cf.amount > 0 else "🟢 出金",
                        "金额": _fmt_money(cf.amount, signed=True),
                        "份额变动": f"{cf.shares_delta:+,.2f}",
                        "当时净值": f"{cf.unit_nav:.4f}",
                        "备注": cf.note or "-",
                    }
                    for cf in cash_flows
                ]
                st.dataframe(pd.DataFrame(cf_rows), width="stretch", hide_index=True, height=240)
            else:
                st.info("当前账本暂无出入金流水记录。")

    # Trade History & NAV Curve
    st.divider()
    nav_col, trade_col = st.columns([1.05, 1.25])

    with nav_col:
        st.subheader("账本净值曲线")
        nav_df = service.db.list_nav(account)
        if nav_df.empty:
            st.info("暂无净值快照。每日运行盘后复盘（review）后会自动记录净值曲线。")
        else:
            nav_df = nav_df.copy()
            base_eq = summary.initial_capital if summary.initial_capital > 0 else float(nav_df.iloc[0]["total_equity"])
            nav_df["cum_ret"] = (nav_df["total_equity"] / base_eq) - 1.0
            st.plotly_chart(_build_nav_figure(nav_df, base_eq), width="stretch")

    with trade_col:
        st.subheader("历史成交流水")
        trades = service.db.list_trades(account, limit=200)
        if not trades:
            st.info("当前账本暂无成交记录。")
        else:
            t_rows = [
                {
                    "ID": t.id,
                    "日期": t.trade_date,
                    "方向": "🔴 买入" if t.side == OrderSide.BUY else "🟢 卖出",
                    "代码": t.code,
                    "名称": t.name,
                    "股数": t.shares,
                    "成交价": _fmt_price(t.price),
                    "成交额": _fmt_money(t.gross_amount),
                    "总费用": f"¥{t.total_fee:.2f}",
                    "资金变动": _fmt_money(t.net_cash_flow, signed=True),
                    "备注": t.note or "-",
                }
                for t in trades
            ]
            st.dataframe(pd.DataFrame(t_rows), width="stretch", hide_index=True, height=340)


# ============================================================
# Tab 4: 历史回测实验室
# ============================================================


def _extract_curve_df(result: BacktestResult) -> pd.DataFrame:
    if not result.equity_curve:
        return pd.DataFrame()
    df = pd.DataFrame(result.equity_curve)
    if df.empty:
        return df

    # Normalize date column
    for cand in ("trade_date", "date"):
        if cand in df.columns:
            df["trade_date"] = df[cand].astype(str)
            break

    # Normalize strategy NAV (starting around 1.0)
    if "strategy_nav" not in df.columns:
        if "nav" in df.columns:
            df["strategy_nav"] = df["nav"].astype(float)
        elif "total_equity" in df.columns:
            base = float(result.initial_capital) or float(df["total_equity"].iloc[0])
            df["strategy_nav"] = df["total_equity"].astype(float) / base
        elif "equity" in df.columns:
            base = float(result.initial_capital) or float(df["equity"].iloc[0])
            df["strategy_nav"] = df["equity"].astype(float) / base

    # Normalize baselines if present under alternate keys
    alias_map = {
        "benchmark_nav": ("benchmark_nav", "bench_nav", "hs300_nav"),
        "buy_and_hold_nav": ("buy_and_hold_nav", "bh_nav", "equal_weight_nav", "buy_hold_nav"),
        "ma20_nav": ("ma20_nav", "ma20_baseline_nav", "baseline_ma20_nav"),
    }
    for target, candidates in alias_map.items():
        if target not in df.columns:
            for c in candidates:
                if c in df.columns:
                    df[target] = df[c].astype(float)
                    break

    # Compute underwater drawdown if absent; normalize to <= 0 for underwater chart
    if "drawdown" not in df.columns and "strategy_nav" in df.columns:
        running_peak = df["strategy_nav"].cummax().replace(0.0, np.nan)
        df["drawdown"] = (df["strategy_nav"] / running_peak) - 1.0
    if "drawdown" in df.columns:
        df["drawdown"] = -df["drawdown"].astype(float).abs()

    return df


def _build_corr_heatmap(corr_df: pd.DataFrame, title: str = "相关性矩阵热力图") -> go.Figure:
    fig = go.Figure()
    if corr_df is None or corr_df.empty:
        fig.update_layout(title=title, height=320, font={"family": _PLOTLY_FONT})
        return fig

    z_vals = corr_df.to_numpy(dtype=float)
    x_labels = [str(c) for c in corr_df.columns]
    y_labels = [str(r) for r in corr_df.index]
    text_vals = [[f"{val:.2f}" for val in row] for row in z_vals]
    fig.add_trace(
        go.Heatmap(
            z=z_vals,
            x=x_labels,
            y=y_labels,
            zmin=-1.0,
            zmax=1.0,
            colorscale="RdBu_r",
            text=text_vals,
            texttemplate="%{text}",
            hovertemplate="%{y} vs %{x}: %{z:.3f}<extra></extra>",
        )
    )
    fig.update_layout(
        title=title,
        height=max(320, 42 * len(y_labels) + 110),
        font={"family": _PLOTLY_FONT},
        margin={"l": 16, "r": 16, "t": 44, "b": 16},
    )
    return fig


def _render_backtest_kpis(m: BacktestMetrics) -> None:
    r1 = st.columns(4)
    r1[0].metric("总收益率", _fmt_pct(m.total_return, signed=True), f"期末 {_fmt_money(m.final_equity)}", delta_color="off")
    r1[1].metric(
        "年化收益率",
        _fmt_pct(m.annual_return, signed=True),
        f"{m.excess_return:+.2%} 超额(vs沪深300)",
        delta_color="inverse",
    )
    r1[2].metric("最大回撤", _fmt_pct(m.max_drawdown), f"恢复 {m.max_drawdown_recovery_days} 交易日", delta_color="off")
    r1[3].metric("夏普 / 索提诺", f"{m.sharpe_ratio:.2f} / {m.sortino_ratio:.2f}", f"卡玛 {m.calmar_ratio:.2f}", delta_color="off")

    r2 = st.columns(4)
    r2[0].metric("胜率", _fmt_pct(m.win_rate), f"最大连亏 {m.max_consecutive_losses} 笔", delta_color="off")
    r2[1].metric("盈亏比 / PF", f"{_fmt_ratio(m.profit_loss_ratio, m.win_rate)} / {_fmt_ratio(m.profit_factor, m.win_rate)}")
    r2[2].metric("年化波动 / 换手", f"{_fmt_pct(m.annual_volatility)} / {_fmt_pct(m.annual_turnover)}", f"均持仓 {m.avg_holding_days:.1f} 天", delta_color="off")
    r2[3].metric("信息比率 (IR)", f"{m.information_ratio:.2f}", f"α {m.alpha:+.2%} / β {m.beta:.2f}", delta_color="off")

    r3 = st.columns(4)
    r3[0].metric("交易次数", f"{m.trade_count} 笔")
    r3[1].metric("手续费损耗", _fmt_pct(m.fee_drag_pct), f"累计 {_fmt_money(m.total_fees)}", delta_color="off")
    r3[2].metric("自选等权死拿", _fmt_pct(m.buy_and_hold_return, signed=True))
    r3[3].metric("MA20 基线收益", _fmt_pct(m.ma20_baseline_return, signed=True))


def _render_factor_lab_subtab(service: QuantService) -> None:
    st.markdown("#### 🔬 因子库体检、经典因子储备库与 Barra CNE5 风格暴露")
    default_start_dt = datetime.strptime(service.config.backtest.default_start_date, "%Y-%m-%d").date()
    fc1, fc2, fc3, fc4, fc5 = st.columns([1.1, 1.1, 1.3, 1.1, 1.1])
    fl_start = fc1.date_input("研究起始日期", value=default_start_dt, key="fl_start_date")
    fl_end = fc2.date_input("研究结束日期", value=date.today(), key="fl_end_date")
    fl_labels = {**ALPHA_MODEL_REGISTRY.labels_map(factor_lab_only=True), "compare": "静态 vs 滚动IC-IR 对比"}
    fl_mode = fc3.selectbox(
        "Alpha 引擎",
        options=[*ALPHA_MODEL_REGISTRY.all_names(factor_lab_only=True), "compare"],
        format_func=lambda x: fl_labels.get(x, x),
        key="fl_scoring_mode",
    )
    fl_include_zoo = fc4.checkbox("扫描经典储备库 (29因子)", value=True, key="fl_include_zoo")
    fc5.write("")
    fl_btn = fc5.button("🔬 运行因子检验", type="primary", width="stretch", key="fl_run_btn")

    if fl_btn:
        if fl_start > fl_end:
            st.error("研究起始日期不能晚于结束日期。")
            return
        try:
            with st.spinner("正在计算 5/10/20 日 RankIC、中性化纯净IC、Barra暴露与储备库体检..."):
                if fl_mode == "compare":
                    st.session_state["last_factor_lab_payload"] = {
                        "mode": "compare",
                        "static": service.run_factor_lab(
                            start_date=fl_start.isoformat(),
                            end_date=fl_end.isoformat(),
                            scoring_mode="alpha_static",
                            include_zoo=fl_include_zoo,
                        ),
                        "icir": service.run_factor_lab(
                            start_date=fl_start.isoformat(),
                            end_date=fl_end.isoformat(),
                            scoring_mode="alpha_icir",
                            include_zoo=False,
                        ),
                    }
                else:
                    st.session_state["last_factor_lab_payload"] = {
                        "mode": fl_mode,
                        "primary": service.run_factor_lab(
                            start_date=fl_start.isoformat(),
                            end_date=fl_end.isoformat(),
                            scoring_mode=fl_mode,
                            include_zoo=fl_include_zoo,
                        ),
                    }
        except Exception as exc:
            st.error(f"因子检验失败：{exc}")
            return

    fl_payload = st.session_state.get("last_factor_lab_payload")
    if fl_payload:
        is_fl_cmp = fl_payload["mode"] == "compare"
        primary_fl = fl_payload["static"] if is_fl_cmp else fl_payload["primary"]
        secondary_fl = fl_payload["icir"] if is_fl_cmp else None

        st.caption(
            f"研究区间：{primary_fl.start_date} ~ {primary_fl.end_date} ｜ "
            f"标的数：{primary_fl.symbol_count} ｜ 有效交易日：{primary_fl.sample_days}"
        )

        ic_rows = [
            {
                "因子家族": r.factor,
                "前瞻期": f"{r.horizon}D",
                "RankIC均值": round(r.mean_rank_ic, 4),
                "ICIR_NW": round(r.icir_nw, 3),
                "t_stat_NW": round(r.t_stat_nw, 2),
                "纯净IC": round(r.neutralized_mean_rank_ic, 4) if r.neutralized_mean_rank_ic is not None else None,
                "纯净t_NW": round(r.neutralized_t_stat_nw, 2) if r.neutralized_t_stat_nw is not None else None,
                "IC胜率": f"{r.ic_positive_rate:.1%}",
                "有效截面日": r.valid_cross_section_days or r.sample_days,
            }
            for r in primary_fl.factor_metrics
        ]
        st.markdown(f"**活跃因子家族 RankIC / Newey-West HAC 汇总（{primary_fl.scoring_mode}）**")
        if primary_fl.verdict:
            st.info(f"📋 **统计体检结论**：{primary_fl.verdict}")
        st.dataframe(pd.DataFrame(ic_rows), width="stretch", hide_index=True)

        hm_col1, hm_col2 = st.columns(2)
        with hm_col1:
            if primary_fl.factor_correlation:
                corr_df = pd.DataFrame(primary_fl.factor_correlation)
                st.plotly_chart(
                    _build_corr_heatmap(corr_df, f"4大因子家族 Spearman 相关性 ({primary_fl.scoring_mode})"),
                    width="stretch",
                )
        with hm_col2:
            if primary_fl.barra_exposures:
                b_items = list(primary_fl.barra_exposures.items())
                fig_b = go.Figure(
                    go.Bar(
                        x=[k for k, _ in b_items],
                        y=[v for _, v in b_items],
                        marker_color=["#2563eb" if v >= 0 else "#f59e0b" for _, v in b_items],
                        text=[f"{v:+.2f}σ" for _, v in b_items],
                        textposition="outside",
                    )
                )
                fig_b.add_hline(y=0.0, line_color="#94a3b8", line_dash="dot")
                fig_b.update_layout(
                    height=340,
                    font={"family": _PLOTLY_FONT},
                    title="组合 Top-K Barra CNE5 风格暴露 (截面Z-Score)",
                    yaxis_title="风格偏离 (σ)",
                    margin={"l": 16, "r": 16, "t": 44, "b": 24},
                )
                st.plotly_chart(fig_b, width="stretch")

        if primary_fl.quantile_returns:
            q_rows = [
                {
                    "前瞻期": f"{h}D",
                    "毛多空(Q3-Q1)": _fmt_pct(qm.get("spread_high_minus_low", 0.0), True),
                    "净Q1": _fmt_pct(primary_fl.tradable_quantile_returns.get(h, {}).get("Q1_low_net", 0.0), True),
                    "净Q3": _fmt_pct(primary_fl.tradable_quantile_returns.get(h, {}).get("Q3_high_net", 0.0), True),
                    "净多空(Q3-Q1)": _fmt_pct(primary_fl.tradable_quantile_returns.get(h, {}).get("spread_net", 0.0), True),
                    "Top10%净": _fmt_pct(primary_fl.tradable_quantile_returns.get(h, {}).get("top_10pct_net", 0.0), True),
                    "Top-K净": _fmt_pct(primary_fl.tradable_quantile_returns.get(h, {}).get("top_k_net", 0.0), True),
                }
                for h, qm in sorted(primary_fl.quantile_returns.items())
            ]
            st.markdown("**总分三分位与扣费可交易分层前瞻收益**")
            st.dataframe(pd.DataFrame(q_rows), width="stretch", hide_index=True)

        if is_fl_cmp and secondary_fl is not None:
            st.markdown("**alpha_static vs alpha_icir 总分分层收益对比**")
            cmp_q = []
            for h in sorted(primary_fl.quantile_returns.keys()):
                qm2 = primary_fl.quantile_returns.get(h, {})
                qm1 = secondary_fl.quantile_returns.get(h, {})
                cmp_q.append(
                    {
                        "前瞻期": f"{h}D",
                        "静态 高分Q3": _fmt_pct(qm2.get("Q3_high", 0.0), True),
                        "静态 多空差": _fmt_pct(qm2.get("spread_high_minus_low", 0.0), True),
                        "滚动ICIR 高分Q3": _fmt_pct(qm1.get("Q3_high", 0.0), True),
                        "滚动ICIR 多空差": _fmt_pct(qm1.get("spread_high_minus_low", 0.0), True),
                    }
                )
            st.dataframe(pd.DataFrame(cmp_q), width="stretch", hide_index=True)

        if primary_fl.zoo_metrics:
            st.divider()
            st.markdown(f"**🏛️ 经典因子储备库全量体检（Qlib158 / WQ101 / GTJA191 / BarraCNE5 / Core，共 {len(primary_fl.zoo_metrics)} 个）**")
            src_filter = st.multiselect(
                "按因子库来源筛选",
                options=["Core", "Qlib158", "WQ101", "GTJA191", "BarraCNE5"],
                default=["Core", "Qlib158", "WQ101", "GTJA191", "BarraCNE5"],
                key="zoo_source_filter",
            )
            zoo_rows = [
                {
                    "因子": r.factor,
                    "来源": r.source,
                    "家族": r.family,
                    "状态": r.status,
                    "原始IC(10D)": round(r.mean_rank_ic, 4),
                    "纯净IC": round(r.neutralized_mean_rank_ic, 4),
                    "纯净t_NW": round(r.neutralized_t_stat_nw, 2),
                    "FDR q值": round(r.fdr_q_value, 4),
                    "Q5-Q1年化": _fmt_pct(r.q5_minus_q1_ann, True),
                    "TopK超额年化": _fmt_pct(r.top_k_excess_ann, True),
                    "周留存": round(r.weekly_retention, 2),
                    "说明": r.description,
                }
                for r in primary_fl.zoo_metrics
                if r.source in src_filter
            ]
            st.dataframe(pd.DataFrame(zoo_rows), width="stretch", hide_index=True)

    # Always allow inspecting live 60-day watchlist return correlation matrix
    st.divider()
    st.markdown("#### 🕸️ 当前自选池近 60 日收益率相关性矩阵")
    items = service.list_watchlist(enabled_only=True)
    if len(items) >= 2:
        display_items = items[:30]
        if len(items) > 30:
            st.caption(f"当前启用标的共 {len(items)} 只，热力图默认展示前 30 只标的以保持界面流畅。")
        bars_map = service.db.get_tail_bars_batch_df(
            [it.code for it in display_items],
            limit=max(80, int(service.config.strategy.correlation_lookback_days) + 15),
        )
        name_map = {it.code: f"{it.name}({it.code[2:]})" for it in display_items}
        live_corr = compute_return_correlation_matrix(
            bars_map,
            lookback=service.config.strategy.correlation_lookback_days,
        )
        if not live_corr.empty:
            renamed = live_corr.rename(index=name_map, columns=name_map)
            st.plotly_chart(_build_corr_heatmap(renamed, "自选池近60日日收益相关性热力图"), width="stretch")
        else:
            st.info("本地行情样本不足，暂无法绘制自选池相关性矩阵。")
    else:
        st.info("至少需要 2 只启用中的自选标的才能计算相关性矩阵。")


def _render_risk_attribution_panel(attr: RiskAttributionSummary | None) -> None:
    if attr is None:
        return
    st.markdown(f"#### 🛡️ 风控规则归因分析（前瞻 {attr.horizon_days} 个交易日）")
    a1, a2, a3, a4 = st.columns(4)
    a1.metric("风控触发总次数", f"{attr.total_events} 次")
    a2.metric("合计挽回损失", _fmt_money(attr.total_avoided_loss))
    a3.metric("合计踏空收益", _fmt_money(attr.total_missed_gain))
    a4.metric("风控净附加值", _fmt_money(attr.net_value_added, signed=True))

    if attr.rules:
        rule_rows = [
            {
                "风控规则": r.rule_name,
                "触发次数": r.trigger_count,
                "可评估样本": r.evaluated_count,
                "涉及金额": _fmt_money(r.total_notional),
                "挽回损失": _fmt_money(r.avoided_loss_amount),
                "踏空收益": _fmt_money(r.missed_gain_amount),
                "净附加值": _fmt_money(r.net_value_added, signed=True),
                "有效胜率": f"{r.win_rate:.1%}",
            }
            for r in attr.rules
        ]
        st.dataframe(pd.DataFrame(rule_rows), width="stretch", hide_index=True)
    else:
        st.caption("本次回测区间未触发事前拦截、单标修剪、熔断或强制风控卖出事件。")


def _render_walk_forward_experiments_subtab(
    service: QuantService, account: str, profile_name: str
) -> None:
    st.markdown("#### 🧪 Walk-Forward 滚动样本外验证")
    wf_c1, wf_c2, wf_c3, wf_c4, wf_c5 = st.columns([1.1, 1.1, 1.1, 1.1, 1.1])
    wf_start = wf_c1.date_input(
        "总样本起点",
        value=datetime.strptime("2020-07-01", "%Y-%m-%d").date(),
        key="wf_start_date",
    )
    wf_end = wf_c2.date_input("总样本终点", value=date.today(), key="wf_end_date")
    wf_mode = wf_c3.selectbox("窗口模式", options=["expanding", "rolling"], key="wf_win_mode")
    wf_fill = wf_c4.selectbox("撮合模式", options=["close", "next_open"], key="wf_fill_mode")
    wf_labels = ALPHA_MODEL_REGISTRY.labels_map()
    wf_scoring = wf_c5.selectbox(
        "Alpha 引擎",
        options=ALPHA_MODEL_REGISTRY.all_names(),
        format_func=lambda x: wf_labels.get(x, x),
        key="wf_scoring_mode",
    )
    wf_btn = st.button("🚀 运行 Walk-Forward 验证", type="primary", key="wf_run_btn")

    if wf_btn:
        try:
            with st.spinner("正在执行多窗口滚动 Walk-Forward 样本外验证..."):
                st.session_state["last_wf_result"] = service.run_walk_forward(
                    start_date=wf_start.isoformat(),
                    end_date=wf_end.isoformat(),
                    window_mode=wf_mode,
                    fill_mode=wf_fill,
                    profile_name=profile_name,
                    account_for_fees=account,
                    scoring_mode=wf_scoring,
                )
        except Exception as exc:
            st.error(f"Walk-Forward 失败：{exc}")

    wf_res = st.session_state.get("last_wf_result")
    if wf_res is not None:
        sm = wf_res.stitched_metrics
        w1, w2, w3, w4 = st.columns(4)
        w1.metric("拼接 OOS 总收益", _fmt_pct(sm.total_return, True), f"年化 {_fmt_pct(sm.annual_return, True)}")
        w2.metric("OOS 夏普 / 卡玛", f"{sm.sharpe_ratio:.2f} / {sm.calmar_ratio:.2f}")
        w3.metric("OOS 最大回撤", _fmt_pct(sm.max_drawdown), f"换手 {_fmt_pct(sm.annual_turnover)}")
        w4.metric("正收益窗口率", f"{wf_res.oos_positive_window_rate:.1%}", f"中位夏普 {wf_res.oos_median_sharpe:.2f}")

        if wf_res.yearly_breakdown:
            yr_rows = [
                {
                    "年份": y.year,
                    "交易日": y.trading_days,
                    "年度收益": _fmt_pct(y.total_return, True),
                    "最大回撤": _fmt_pct(y.max_drawdown),
                    "夏普": round(y.sharpe_ratio, 2),
                    "卡玛": round(y.calmar_ratio, 2),
                    "沪深300": _fmt_pct(y.benchmark_return, True),
                    "超额": _fmt_pct(y.excess_return, True),
                }
                for y in wf_res.yearly_breakdown
            ]
            st.dataframe(pd.DataFrame(yr_rows), width="stretch", hide_index=True)

    st.divider()
    st.markdown("#### 📒 研究实验演进台 & DSR 防过拟合追踪")
    exps = service.list_experiments(limit=30)
    if not exps:
        st.info("暂无已保存实验。可在「组合回测」页签点击「💾 保存为实验记录」，或通过 `astock backtest --save-exp` 落库。")
        return
    exp_rows = []
    for e in exps:
        m = e.metrics
        dsr_v = e.dsr if e.dsr is not None else 0.0
        risk_badge = "✅ 稳健" if dsr_v >= 0.80 else ("⚠ 警惕" if dsr_v >= 0.50 else "🚨 过拟合风险")
        exp_rows.append(
            {
                "ID": e.id,
                "标签": e.tag or "-",
                "区间": e.split_type,
                "引擎": e.scoring_mode,
                "撮合": e.fill_mode,
                "日期范围": f"{e.start_date}~{e.end_date}",
                "年化收益": _fmt_pct(float(m.get("annual_return", 0.0)), True),
                "夏普": round(float(m.get("sharpe_ratio", 0.0)), 2),
                "最大回撤": _fmt_pct(float(m.get("max_drawdown", 0.0))),
                "年化换手": f"{float(m.get('annual_turnover', 0.0)):.1%}",
                "费损": _fmt_pct(float(m.get("fee_drag_pct", 0.0))),
                "DSR (m)": f"{dsr_v:.3f} (m={e.trial_count}) {risk_badge}",
            }
        )
    st.dataframe(pd.DataFrame(exp_rows), width="stretch", hide_index=True)


def _render_tab_backtest(service: QuantService, account: str, profile_name: str) -> None:
    st.subheader("多标的组合历史回测实验室")
    tab_bt, tab_fl, tab_wf = st.tabs(
        [
            "📊 组合回测 & 合成模式对照",
            "🔬 因子库体检 & Barra 风格暴露",
            "🧪 Walk-Forward 样本外验证 & 实验演进台",
        ]
    )
    with tab_bt:
        _render_backtest_subtab(service, account, profile_name)
    with tab_fl:
        _render_factor_lab_subtab(service)
    with tab_wf:
        _render_walk_forward_experiments_subtab(service, account, profile_name)


def _render_backtest_subtab(service: QuantService, account: str, profile_name: str) -> None:

    profile_keys = list(service.config.profiles.keys()) or ["aggressive", "balanced", "defensive"]
    target_cap_preset = "20万 (模拟盘)" if account == "paper" else "10万 (实盘)"
    if st.session_state.get("_bt_synced_account") != account:
        st.session_state["bt_cap_preset"] = target_cap_preset
        st.session_state["_bt_synced_account"] = account
    if st.session_state.get("_bt_synced_profile") != profile_name and profile_name in profile_keys:
        st.session_state["bt_profile"] = profile_name
        st.session_state["_bt_synced_profile"] = profile_name
    elif "bt_profile" not in st.session_state:
        st.session_state["bt_profile"] = profile_name if profile_name in profile_keys else profile_keys[0]

    default_start_dt = datetime.strptime(service.config.backtest.default_start_date, "%Y-%m-%d").date()
    c1, c2, c3, c4 = st.columns([1.2, 1.2, 1.4, 1.4])
    start_dt = c1.date_input("回测起始日期", value=default_start_dt, key="bt_start_date")
    end_dt = c2.date_input("回测结束日期", value=date.today(), key="bt_end_date")
    cap_preset = c3.selectbox(
        "初始资金方案",
        options=["20万 (模拟盘)", "10万 (实盘)", "自定义"],
        key="bt_cap_preset",
    )
    fill_choice = c4.selectbox(
        "撮合模式",
        options=["close", "next_open", "compare"],
        format_func=lambda x: {
            "close": "收盘成交 (close)",
            "next_open": "次日开盘成交 (next_open)",
            "compare": "双撮合对比 (close vs next_open)",
        }[x],
        key="bt_fill_mode",
    )

    c5, c6, c7, c8, c9 = st.columns([1.2, 1.1, 1.3, 1.1, 1.1])
    if cap_preset == "20万 (模拟盘)":
        bt_capital = 200000.0
        c5.number_input("初始资金 (元)", value=200000.0, disabled=True, key="bt_cap_200k")
    elif cap_preset == "10万 (实盘)":
        bt_capital = 100000.0
        c5.number_input("初始资金 (元)", value=100000.0, disabled=True, key="bt_cap_100k")
    else:
        bt_capital = float(
            c5.number_input("自定义初始资金 (元)", min_value=10000.0, step=10000.0, value=200000.0, key="bt_cap_custom")
        )

    bt_profile = c6.selectbox(
        "回测风险档位",
        options=profile_keys,
        format_func=lambda k: _PROFILE_DISPLAY.get(k, service.config.profiles[k].label if k in service.config.profiles else k),
        key="bt_profile",
    )
    bt_labels = {**ALPHA_MODEL_REGISTRY.labels_map(), "compare": "静态 vs 滚动IC-IR 对比"}
    scoring_choice = c7.selectbox(
        "Alpha 引擎",
        options=[*ALPHA_MODEL_REGISTRY.all_names(), "compare"],
        format_func=lambda x: bt_labels.get(x, x),
        key="bt_scoring_mode",
    )
    run_sens = c8.checkbox("敏感性检查", value=False, key="bt_run_sens")
    c9.write("")
    run_btn = c9.button("🚀 运行历史回测", type="primary", width="stretch")

    if run_btn:
        if start_dt > end_dt:
            st.error(f"回测起始日期 ({start_dt.isoformat()}) 不能晚于结束日期 ({end_dt.isoformat()})，请重新选择。")
            return
        try:
            with st.spinner("正在执行 A 股高仿真组合回测（含除权还原 / T+1 / 连续宽度择时 / 周频轮动 / 熔断）..."):
                if scoring_choice == "compare":
                    eff_fill = "close" if fill_choice == "compare" else fill_choice
                    res_static, res_icir = service.compare_scoring_modes(
                        start_date=start_dt.isoformat(),
                        end_date=end_dt.isoformat(),
                        initial_capital=bt_capital,
                        fill_mode=eff_fill,
                        profile_name=bt_profile,
                        account_for_fees=account,
                    )
                    payload: dict[str, Any] = {
                        "mode": "compare_scoring",
                        "primary": res_static,
                        "secondary": res_icir,
                        "primary_label": "先验静态 (alpha_static)",
                        "secondary_label": "因果滚动IC-IR (alpha_icir)",
                    }
                elif fill_choice == "compare":
                    res_close, res_open = service.compare_fill_modes(
                        start_date=start_dt.isoformat(),
                        end_date=end_dt.isoformat(),
                        initial_capital=bt_capital,
                        profile_name=bt_profile,
                        account_for_fees=account,
                        scoring_mode=scoring_choice,
                    )
                    payload = {
                        "mode": "compare",
                        "primary": res_close,
                        "secondary": res_open,
                        "primary_label": "收盘成交 (close)",
                        "secondary_label": "次日开盘 (next_open)",
                    }
                else:
                    res = service.run_backtest(
                        start_date=start_dt.isoformat(),
                        end_date=end_dt.isoformat(),
                        initial_capital=bt_capital,
                        fill_mode=fill_choice,
                        profile_name=bt_profile,
                        account_for_fees=account,
                        scoring_mode=scoring_choice,
                    )
                    payload = {"mode": fill_choice, "primary": res}

                if run_sens:
                    payload["sensitivity"] = service.run_sensitivity_check(
                        start_date=start_dt.isoformat(),
                        end_date=end_dt.isoformat(),
                        initial_capital=bt_capital,
                        fill_mode="close" if fill_choice == "compare" else fill_choice,
                        profile_name=bt_profile,
                        account_for_fees=account,
                        scoring_mode="alpha_static" if scoring_choice == "compare" else scoring_choice,
                    )
                st.session_state["last_backtest_payload"] = payload
        except Exception as exc:
            st.error(f"回测运行失败：{exc}")
            return

    payload = st.session_state.get("last_backtest_payload")
    if not payload:
        st.info("配置上方参数后点击「🚀 运行历史回测」，即可对比策略净值、MA20 基线、自选等权死拿与沪深300表现。")
        return

    is_compare = payload["mode"] in ("compare", "compare_scoring")
    primary: BacktestResult = payload.get("primary") or payload.get("close")
    secondary: BacktestResult | None = payload.get("secondary") or payload.get("next_open")
    primary_label = payload.get("primary_label", "收盘成交 (close)")
    secondary_label = payload.get("secondary_label", "次日开盘成交 (next_open)")

    st.divider()
    _render_backtest_kpis(primary.metrics)

    if is_compare and secondary is not None:
        st.markdown(f"#### ⚖️ 对比分析（{primary_label} vs {secondary_label}）")
        cmp_rows = [
            ("总收益率", _fmt_pct(primary.metrics.total_return, True), _fmt_pct(secondary.metrics.total_return, True)),
            ("年化收益率", _fmt_pct(primary.metrics.annual_return, True), _fmt_pct(secondary.metrics.annual_return, True)),
            ("最大回撤", _fmt_pct(primary.metrics.max_drawdown), _fmt_pct(secondary.metrics.max_drawdown)),
            ("夏普 / 索提诺", f"{primary.metrics.sharpe_ratio:.2f} / {primary.metrics.sortino_ratio:.2f}", f"{secondary.metrics.sharpe_ratio:.2f} / {secondary.metrics.sortino_ratio:.2f}"),
            ("卡玛 / 信息比率", f"{primary.metrics.calmar_ratio:.2f} / {primary.metrics.information_ratio:.2f}", f"{secondary.metrics.calmar_ratio:.2f} / {secondary.metrics.information_ratio:.2f}"),
            ("胜率", _fmt_pct(primary.metrics.win_rate), _fmt_pct(secondary.metrics.win_rate)),
            ("盈亏比", _fmt_ratio(primary.metrics.profit_loss_ratio, primary.metrics.win_rate), _fmt_ratio(secondary.metrics.profit_loss_ratio, secondary.metrics.win_rate)),
            ("年化换手率", _fmt_pct(primary.metrics.annual_turnover), _fmt_pct(secondary.metrics.annual_turnover)),
            ("交易次数", f"{primary.metrics.trade_count} 笔", f"{secondary.metrics.trade_count} 笔"),
            ("手续费损耗占比", _fmt_pct(primary.metrics.fee_drag_pct), _fmt_pct(secondary.metrics.fee_drag_pct)),
        ]
        st.dataframe(
            pd.DataFrame(cmp_rows, columns=["指标", primary_label, secondary_label]),
            width="stretch",
            hide_index=True,
        )

    # Multi-line NAV comparison chart
    curve_df = _extract_curve_df(primary)
    if not curve_df.empty and "trade_date" in curve_df.columns and "strategy_nav" in curve_df.columns:
        st.markdown("#### 📈 策略净值 vs 三重基线对比")
        fig_eq = go.Figure()
        fig_eq.add_trace(
            go.Scatter(
                x=curve_df["trade_date"],
                y=curve_df["strategy_nav"],
                mode="lines",
                name=f"策略净值 ({primary_label})" if is_compare else f"策略净值 ({primary.fill_mode})",
                line={"color": "#2563eb", "width": 2.6},
            )
        )
        if secondary is not None:
            sec_df = _extract_curve_df(secondary)
            if not sec_df.empty and "strategy_nav" in sec_df.columns:
                fig_eq.add_trace(
                    go.Scatter(
                        x=sec_df["trade_date"],
                        y=sec_df["strategy_nav"],
                        mode="lines",
                        name=f"策略净值 ({secondary_label})",
                        line={"color": "#7c3aed", "width": 2.2, "dash": "dash"},
                    )
                )
        if "ma20_nav" in curve_df.columns:
            fig_eq.add_trace(
                go.Scatter(
                    x=curve_df["trade_date"],
                    y=curve_df["ma20_nav"],
                    mode="lines",
                    name="MA20 极简基线",
                    line={"color": "#f59e0b", "width": 1.8},
                )
            )
        if "buy_and_hold_nav" in curve_df.columns:
            fig_eq.add_trace(
                go.Scatter(
                    x=curve_df["trade_date"],
                    y=curve_df["buy_and_hold_nav"],
                    mode="lines",
                    name="自选等权死拿",
                    line={"color": "#10b981", "width": 1.8, "dash": "dot"},
                )
            )
        if "benchmark_nav" in curve_df.columns:
            fig_eq.add_trace(
                go.Scatter(
                    x=curve_df["trade_date"],
                    y=curve_df["benchmark_nav"],
                    mode="lines",
                    name="沪深300基准",
                    line={"color": "#64748b", "width": 1.6},
                )
            )

        fig_eq.add_hline(y=1.0, line_dash="dot", line_color="rgba(148,163,184,0.6)")
        fig_eq.update_layout(
            height=420,
            font={"family": _PLOTLY_FONT},
            hovermode="x unified",
            yaxis_title="归一化净值 (初始=1.0)",
            margin={"l": 12, "r": 12, "t": 20, "b": 12},
            legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "xanchor": "right", "x": 1.0},
        )
        st.plotly_chart(fig_eq, width="stretch")

        # Underwater Drawdown chart
        if "drawdown" in curve_df.columns:
            st.markdown("#### 🌊 策略动态回撤曲线 (Underwater Drawdown)")
            fig_dd = go.Figure()
            fig_dd.add_trace(
                go.Scatter(
                    x=curve_df["trade_date"],
                    y=curve_df["drawdown"] * 100.0,
                    mode="lines",
                    name="动态回撤 (%)",
                    line={"color": "#dc2626", "width": 1.8},
                    fill="tozeroy",
                    fillcolor="rgba(220, 38, 38, 0.16)",
                    hovertemplate="日期: %{x}<br>回撤: %{y:.2f}%<extra></extra>",
                )
            )
            fig_dd.update_layout(
                height=240,
                font={"family": _PLOTLY_FONT},
                hovermode="x unified",
                yaxis_title="回撤 (%)",
                margin={"l": 12, "r": 12, "t": 12, "b": 12},
            )
            st.plotly_chart(fig_dd, width="stretch")

        # Continuous Market Breadth & Exposure Cap chart
        if "breadth_ma20" in curve_df.columns and curve_df["breadth_ma20"].notna().any():
            st.markdown("#### 🌡️ 连续市场宽度 (MA20/MA60) 与目标仓位曲线")
            fig_br = go.Figure()
            fig_br.add_trace(
                go.Scatter(
                    x=curve_df["trade_date"],
                    y=curve_df["breadth_ma20"] * 100.0,
                    mode="lines",
                    name="MA20宽度 (%)",
                    line={"color": "#0ea5e9", "width": 1.6},
                )
            )
            if "regime_exposure" in curve_df.columns:
                fig_br.add_trace(
                    go.Scatter(
                        x=curve_df["trade_date"],
                        y=curve_df["regime_exposure"] * 100.0,
                        mode="lines",
                        name="A股连续仓位上限 (%)",
                        line={"color": "#10b981", "width": 2.0},
                    )
                )
            fig_br.update_layout(
                height=240,
                font={"family": _PLOTLY_FONT},
                hovermode="x unified",
                yaxis_title="百分比 (%)",
                margin={"l": 12, "r": 12, "t": 12, "b": 12},
                legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "xanchor": "right", "x": 1.0},
            )
            st.plotly_chart(fig_br, width="stretch")

    # Save to Experiment Tracking button
    sv1, sv2, sv3 = st.columns([1.4, 1.0, 1.0])
    exp_tag_in = sv1.text_input("实验标签 (可选)", value="", placeholder="如 baseline / weekly_v1", key="bt_exp_tag")
    exp_split_in = sv2.selectbox("样本区间", options=["full", "in_sample", "out_of_sample"], key="bt_exp_split")
    sv3.write("")
    if sv3.button("💾 保存为实验记录 (计算DSR)", key="bt_save_exp_btn"):
        saved = service.save_experiment(primary, tag=exp_tag_in, split_type=exp_split_in)
        st.success(f"已保存实验 #{saved.id}（DSR={saved.dsr:.3f}, m={saved.trial_count}）")

    # Regime breakdown table
    if primary.regime_breakdown:
        st.markdown(f"#### 🧭 分市场状态绩效拆解 ({primary.scoring_mode})")
        reg_rows = []
        for reg_key in ("BULL", "NEUTRAL", "BEAR", "CRASH"):
            perf = primary.regime_breakdown.get(reg_key)
            if perf is None or perf.days == 0:
                continue
            reg_rows.append(
                {
                    "市场状态": reg_key,
                    "交易日数": perf.days,
                    "区间累计收益": _fmt_pct(perf.total_return, True),
                    "年化收益": _fmt_pct(perf.annual_return, True),
                    "状态内最大回撤": _fmt_pct(perf.max_drawdown),
                    "平均仓位": _fmt_pct(perf.avg_position_ratio),
                }
            )
        if reg_rows:
            st.dataframe(pd.DataFrame(reg_rows), width="stretch", hide_index=True)

    # In-Sample vs Out-of-Sample table
    if primary.in_sample_metrics is not None and primary.out_of_sample_metrics is not None:
        st.markdown("#### 🧪 样本内 (In-Sample) vs 样本外 (Out-of-Sample) 稳健性检验")
        is_m = primary.in_sample_metrics
        oos_m = primary.out_of_sample_metrics
        io_rows = [
            ("总收益率", _fmt_pct(is_m.total_return, True), _fmt_pct(oos_m.total_return, True)),
            ("年化收益率", _fmt_pct(is_m.annual_return, True), _fmt_pct(oos_m.annual_return, True)),
            ("最大回撤", _fmt_pct(is_m.max_drawdown), _fmt_pct(oos_m.max_drawdown)),
            ("夏普比率", f"{is_m.sharpe_ratio:.2f}", f"{oos_m.sharpe_ratio:.2f}"),
            ("胜率", _fmt_pct(is_m.win_rate), _fmt_pct(oos_m.win_rate)),
            ("盈亏比", _fmt_ratio(is_m.profit_loss_ratio, is_m.win_rate), _fmt_ratio(oos_m.profit_loss_ratio, oos_m.win_rate)),
            ("交易次数", f"{is_m.trade_count} 笔", f"{oos_m.trade_count} 笔"),
        ]
        st.dataframe(
            pd.DataFrame(io_rows, columns=["指标", "样本内 (IS)", "样本外 (OOS)"]),
            width="stretch",
            hide_index=True,
        )

    _render_risk_attribution_panel(primary.risk_attribution)

    # Optional parameter sensitivity table
    sens_rows = payload.get("sensitivity")
    if sens_rows:
        st.markdown("#### 🔬 参数敏感性与稳定性矩阵")
        sens_df = pd.DataFrame(sens_rows).copy()
        for pct_col in ("stop_pct", "hard_stop_pct", "max_drawdown", "win_rate"):
            if pct_col in sens_df.columns:
                sens_df[pct_col] = sens_df[pct_col].map(lambda v: f"{float(v):.2%}")
        for signed_col in ("total_return", "annual_return"):
            if signed_col in sens_df.columns:
                sens_df[signed_col] = sens_df[signed_col].map(lambda v: f"{float(v):+.2%}")
        if "buy_offset" in sens_df.columns:
            sens_df["buy_offset"] = sens_df["buy_offset"].map(lambda v: f"{float(v):+.1f}")
        if "sharpe_ratio" in sens_df.columns:
            sens_df["sharpe_ratio"] = sens_df["sharpe_ratio"].map(lambda v: f"{float(v):.2f}")
        rename_map = {
            "name": "测试组",
            "label": "测试组",
            "param": "参数",
            "value": "取值",
            "buy_offset": "买入阈值偏移",
            "buy_threshold_shift": "买入阈值偏移",
            "stop_pct": "硬止损比例",
            "hard_stop_pct": "硬止损比例",
            "total_return": "总收益",
            "annual_return": "年化收益",
            "max_drawdown": "最大回撤",
            "sharpe_ratio": "夏普比率",
            "win_rate": "胜率",
            "trade_count": "交易次数",
        }
        st.dataframe(sens_df.rename(columns=rename_map), width="stretch", hide_index=True)

    # Trade log table
    with st.expander(f"📜 回测逐笔交易明细（共 {len(primary.trades)} 笔）", expanded=False):
        if primary.trades:
            bt_trade_rows = [
                {
                    "日期": t.trade_date,
                    "方向": "🔴 买入" if t.side == OrderSide.BUY else "🟢 卖出",
                    "代码": t.code,
                    "名称": t.name,
                    "股数": t.shares,
                    "成交价": _fmt_price(t.price),
                    "成交额": _fmt_money(t.gross_amount),
                    "费用": f"¥{t.total_fee:.2f}",
                    "资金变动": _fmt_money(t.net_cash_flow, signed=True),
                    "说明": t.note or "-",
                }
                for t in primary.trades
            ]
            st.dataframe(pd.DataFrame(bt_trade_rows), width="stretch", hide_index=True)
        else:
            st.caption("本次回测区间未产生交易。")


# ============================================================
# Tab 5: 自选池与系统设置
# ============================================================


def _render_tab_settings(service: QuantService, account: str) -> None:
    st.subheader("1. 自选股 / ETF 观察池管理")
    items = service.list_watchlist(enabled_only=False)
    inst_map = {inst.code: inst for inst in service.db.list_instruments()}
    if items:
        wl_rows = [
            {
                "代码": i.code,
                "名称": i.name,
                "类型": i.asset_type.value,
                "行业标签": (inst_map[i.code].industry if i.code in inst_map and inst_map[i.code].industry else "-"),
                "涨跌幅限制": f"{i.limit_pct:.0%}",
                "风格基准": i.benchmark_code or service._resolve_item_benchmark(i),
                "大盘过滤": "✅ 开启" if i.use_market_regime else "⚪ 关闭（跨类/避险）",
                "状态": "启用" if i.enabled else "停用",
                "备注": i.notes or "-",
            }
            for i in items
        ]
        st.dataframe(pd.DataFrame(wl_rows), width="stretch", hide_index=True)
    else:
        st.info("自选池当前为空。")

    add_col, rm_col = st.columns([1.6, 1.0])
    with add_col:
        if st.session_state.pop("_clear_wl_add_form", False):
            st.session_state["wl_add_code"] = ""
            st.session_state["wl_add_name"] = ""
            st.session_state["wl_add_notes"] = ""
        with st.form("add_watchlist_form"):
            st.markdown("**➕ 新增 / 更新自选标的**")
            wc1, wc2 = st.columns(2)
            new_code = wc1.text_input("6位代码（支持自动识别沪深/ETF）", placeholder="如 510300 / 300750 / 600519", key="wl_add_code")
            new_name = wc2.text_input("名称（留空自动查询）", placeholder="可选", key="wl_add_name")
            wc3, wc4, wc5 = st.columns(3)
            use_regime = wc3.checkbox("启用大盘环境过滤", value=True, help="黄金/美股/债基等跨类ETF建议取消勾选")
            custom_limit = wc4.number_input(
                "涨跌幅限制（0=自动）",
                min_value=0.0,
                max_value=0.30,
                step=0.05,
                value=0.0,
                format="%.2f",
            )
            custom_bm = wc5.selectbox(
                "风格基准",
                options=["", "SH000300", "SZ399006", "SH000852"],
                format_func=lambda x: {
                    "": "自动匹配",
                    "SH000300": "沪深300 (SH000300)",
                    "SZ399006": "创业板指 (SZ399006)",
                    "SH000852": "中证1000 (SH000852)",
                }[x],
            )
            new_notes = st.text_input("备注", placeholder="如 核心宽基 / 避险对冲", key="wl_add_notes")
            if st.form_submit_button("添加到自选池", type="primary"):
                try:
                    added = service.add_watchlist_symbol(
                        code=new_code,
                        name=new_name,
                        use_market_regime=use_regime,
                        limit_pct=float(custom_limit) if custom_limit > 0 else None,
                        notes=new_notes,
                        benchmark_code=custom_bm,
                    )
                    _clear_account_report_cache(account)
                    st.session_state["_clear_wl_add_form"] = True
                    _flash_and_rerun(f"已添加：{added.name} ({added.code})，请记得同步日线数据。")
                except Exception as exc:
                    st.error(f"添加失败：{exc}")

    with rm_col:
        st.markdown("**🗑️ 移除自选标的**")
        if items:
            rm_target = st.selectbox(
                "选择要移除的标的",
                options=items,
                format_func=lambda x: f"{x.code} · {x.name}",
                key="remove_wl_selector",
            )
            if st.button("移除选中标的", width="stretch"):
                ok = service.remove_watchlist_symbol(rm_target.code)
                if ok:
                    _clear_account_report_cache(account)
                    _flash_and_rerun(f"已移除自选标的：{rm_target.name} ({rm_target.code})", icon="🗑️")
        else:
            st.caption("无可移除标的。")

    if items:
        st.markdown("**🏷️ 维护自选标的行业标签（用于单行业暴露上限约束）**")
        ind_target = st.selectbox(
            "选择编辑行业标签的标的",
            options=items,
            format_func=lambda x: f"{x.code} · {x.name}",
            key="edit_wl_industry_selector",
        )
        cur_inst = inst_map.get(ind_target.code) or service.db.get_instrument(ind_target.code)
        cur_ind = cur_inst.industry if cur_inst is not None else ""
        with st.form(f"edit_watchlist_industry_form_{ind_target.code}"):
            ic_1, ic_2 = st.columns([2.5, 1.0])
            new_industry = ic_1.text_input(
                "行业标签（留空表示不归入任何行业组）",
                value=cur_ind,
                placeholder="如 半导体 / 新能源汽车 / 银行 / 消费",
                key=f"wl_ind_input_{ind_target.code}",
            )
            ic_2.write("")
            if ic_2.form_submit_button("💾 保存行业标签", width="stretch"):
                try:
                    updated_meta = service.update_watchlist_industry(ind_target.code, new_industry)
                    _clear_account_report_cache(account)
                    ind_label = updated_meta.industry or "（已清除）"
                    _flash_and_rerun(f"已更新 {ind_target.code} {ind_target.name} 行业标签：{ind_label}")
                except Exception as exc:
                    st.error(f"更新行业标签失败：{exc}")

    # Account Fee settings
    st.divider()
    st.subheader(f"2. 账户费率设置 · {_ACCOUNT_DISPLAY.get(account, account)}")
    fees = service.ledger.get_account_fees(account)
    with st.form(f"fee_settings_form_{account}"):
        fc1, fc2, fc3, fc4 = st.columns(4)
        stock_comm = fc1.number_input(
            "股票佣金率 (如 0.00025 = 万2.5)",
            min_value=0.0,
            max_value=0.01,
            step=0.00005,
            value=float(fees.stock_commission_rate),
            format="%.5f",
        )
        stock_min = fc2.number_input(
            "股票最低佣金 (元)",
            min_value=0.0,
            max_value=50.0,
            step=1.0,
            value=float(fees.stock_min_commission),
            format="%.2f",
        )
        stamp_duty = fc3.number_input(
            "股票卖出印花税 (如 0.0005 = 千0.5)",
            min_value=0.0,
            max_value=0.01,
            step=0.0001,
            value=float(fees.stock_stamp_duty_rate),
            format="%.5f",
        )
        transfer_fee = fc4.number_input(
            "过户费率 (如 0.00001 = 万0.1)",
            min_value=0.0,
            max_value=0.001,
            step=0.00001,
            value=float(fees.stock_transfer_fee_rate),
            format="%.5f",
        )

        ef1, ef2, ef3 = st.columns(3)
        etf_comm = ef1.number_input(
            "ETF 佣金率 (如 0.0001 = 万1)",
            min_value=0.0,
            max_value=0.01,
            step=0.00005,
            value=float(fees.etf_commission_rate),
            format="%.5f",
        )
        etf_min = ef2.number_input(
            "ETF 最低佣金 (元)",
            min_value=0.0,
            max_value=50.0,
            step=1.0,
            value=float(fees.etf_min_commission),
            format="%.2f",
        )
        etf_exempt = ef3.checkbox("ETF 免最低 5 元佣金（免5）", value=bool(fees.etf_exempt_min5))

        if st.form_submit_button("💾 保存账户费率", type="primary"):
            new_fees = FeeConfig(
                stock_commission_rate=float(stock_comm),
                stock_min_commission=float(stock_min),
                stock_stamp_duty_rate=float(stamp_duty),
                stock_transfer_fee_rate=float(transfer_fee),
                etf_commission_rate=float(etf_comm),
                etf_min_commission=float(etf_min),
                etf_exempt_min5=bool(etf_exempt),
            )
            service.ledger.update_account_fees(account, new_fees)
            _clear_account_report_cache(account)
            _flash_and_rerun(f"账本 {account} 费率配置已保存。")

    # Webhook notification settings
    st.divider()
    st.subheader("3. Webhook 定时/手动消息推送设置")
    notify_cfg = service.config.notify
    with st.form("webhook_settings_form"):
        nc1, nc2 = st.columns([1.0, 1.5])
        wh_enabled = nc1.checkbox("启用 Webhook 推送", value=bool(notify_cfg.enabled))
        providers = ["feishu", "wecom", "generic"]
        p_idx = providers.index(notify_cfg.provider) if notify_cfg.provider in providers else 2
        wh_provider = nc2.selectbox(
            "推送平台",
            options=providers,
            index=p_idx,
            format_func=lambda p: {"feishu": "飞书机器人 (feishu)", "wecom": "企业微信机器人 (wecom)", "generic": "通用 JSON Webhook (generic)"}[p],
        )
        wh_url = st.text_input("Webhook URL", value=notify_cfg.webhook_url, placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/...")

        if st.form_submit_button("💾 保存推送设置", type="primary"):
            service.update_user_settings(
                {
                    "notify": {
                        "enabled": bool(wh_enabled),
                        "provider": wh_provider,
                        "webhook_url": wh_url.strip(),
                    }
                }
            )
            _flash_and_rerun("Webhook 配置已写入 config/user.yaml。")

    if st.button("🔔 发送测试消息", use_container_width=False):
        ok, msg = send_webhook(
            service.config.notify,
            "AStock Quant 推送连通性测试",
            f"测试时间：`{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n\n如果您看到此消息，说明 Webhook 推送配置已就绪。",
        )
        if ok:
            st.success(f"测试消息发送成功：{msg}")
        else:
            st.error(f"测试消息发送失败：{msg}")

    # Quant engine & portfolio risk settings
    st.divider()
    st.subheader("4. 量化引擎与组合风控设置")
    strat_cfg = service.config.strategy
    with st.form("quant_strategy_settings_form"):
        st.markdown("**基础引擎与相关/熔断设置**")
        sc1, sc2, sc3, sc4 = st.columns(4)
        scoring_opts = ALPHA_MODEL_REGISTRY.all_names()
        scoring_labels = ALPHA_MODEL_REGISTRY.labels_map()
        sc_idx = scoring_opts.index(strat_cfg.scoring_mode) if strat_cfg.scoring_mode in scoring_opts else 0
        sel_scoring = sc1.selectbox(
            "默认 Alpha 引擎",
            options=scoring_opts,
            index=sc_idx,
            format_func=lambda x: scoring_labels.get(x, x),
        )
        rebal_opts = ["weekly", "biweekly", "daily"]
        cur_rebal = str(getattr(strat_cfg, "rebalance_frequency", "weekly") or "weekly")
        rb_idx = rebal_opts.index(cur_rebal) if cur_rebal in rebal_opts else 0
        sel_rebal = sc2.selectbox(
            "常规轮动调仓频率",
            options=rebal_opts,
            index=rb_idx,
            format_func=lambda x: {"weekly": "周频 (每5日)", "biweekly": "双周频 (每10日)", "daily": "日频"}.get(x, x),
        )
        en_corr = sc3.checkbox("启用相关性软风控", value=bool(strat_cfg.enable_correlation_penalty))
        en_dd_guard = sc4.checkbox("启用账户回撤滞回熔断", value=bool(strat_cfg.enable_drawdown_guard))

        sc4, sc5, sc6 = st.columns(3)
        corr_th = sc4.number_input(
            "高相关软折扣阈值 (60日相关系数)",
            min_value=0.30,
            max_value=0.98,
            step=0.05,
            value=float(strat_cfg.correlation_threshold),
            format="%.2f",
        )
        etf_prem = sc5.number_input(
            "ETF 尾盘溢价禁买上限",
            min_value=0.005,
            max_value=0.20,
            step=0.005,
            value=float(strat_cfg.etf_max_premium_rate),
            format="%.3f",
        )
        dd_second_halt = sc6.number_input(
            "试探恢复期二次深跌熔断阈值",
            min_value=0.01,
            max_value=0.20,
            step=0.01,
            value=float(strat_cfg.drawdown_second_halt_extra_pct),
            format="%.2f",
        )

        st.markdown("**事前风控网关 (Pre-Trade Gate) 与冷却期**")
        pg1, pg2, pg3 = st.columns(3)
        en_pretrade = pg1.checkbox("启用事前风控网关", value=bool(strat_cfg.enable_pretrade_gate))
        blk_st = pg2.checkbox("禁止买入 ST / 退市警示股", value=bool(strat_cfg.block_st_buy))
        en_anom = pg3.checkbox("启用无除权涨跌幅断层保护", value=bool(strat_cfg.enable_price_anomaly_guard))

        pg4, pg5, pg6, pg7 = st.columns(4)
        min_list_days = pg4.number_input(
            "次新股最小上市天数",
            min_value=0,
            max_value=365,
            step=5,
            value=int(strat_cfg.min_listing_days),
        )
        min_adv_amt = pg5.number_input(
            "近20日最小日均成交额 (元)",
            min_value=0.0,
            step=5_000_000.0,
            value=float(strat_cfg.min_avg_daily_amount),
            format="%.0f",
        )
        max_adv_ratio = pg6.number_input(
            "单笔买入占20日ADV上限",
            min_value=0.001,
            max_value=0.50,
            step=0.005,
            value=float(strat_cfg.max_order_adv_ratio),
            format="%.3f",
        )
        sl_cooldown = pg7.number_input(
            "单标硬止损禁买冷却 (交易日)",
            min_value=0,
            max_value=60,
            step=1,
            value=int(strat_cfg.stop_loss_cooldown_days),
        )

        st.markdown("**组合构建约束与目标波动率缩放**")
        pb1, pb2, pb3 = st.columns(3)
        en_trim = pb1.checkbox("启用存量单标超限修剪", value=bool(strat_cfg.enable_single_weight_trim))
        en_style_caps = pb2.checkbox("启用风格桶仓位上限约束", value=bool(strat_cfg.enable_style_bucket_caps))
        en_vol_target = pb3.checkbox("启用目标波动率预算缩放", value=bool(strat_cfg.enable_vol_targeting))

        pb4, pb5, pb6, pb7 = st.columns(4)
        trim_db = pb4.number_input(
            "单标超限修剪死区",
            min_value=0.0,
            max_value=0.20,
            step=0.005,
            value=float(strat_cfg.trim_deadband),
            format="%.3f",
        )
        cluster_mult = pb5.number_input(
            "高相关簇上限倍率 (×单标上限)",
            min_value=1.0,
            max_value=3.0,
            step=0.05,
            value=float(strat_cfg.max_correlated_cluster_mult),
            format="%.2f",
        )
        max_ind_wt = pb6.number_input(
            "单行业暴露上限",
            min_value=0.10,
            max_value=1.00,
            step=0.05,
            value=float(strat_cfg.max_industry_weight),
            format="%.2f",
        )
        max_turnover = pb7.number_input(
            "单日最大双边换手上限",
            min_value=0.10,
            max_value=2.00,
            step=0.05,
            value=float(strat_cfg.max_daily_turnover),
            format="%.2f",
        )

        pb8, pb9, pb10 = st.columns(3)
        use_etf_deadband = pb8.checkbox(
            "启用 ETF 独立调仓防抖死区",
            value=strat_cfg.etf_rebalance_deadband is not None,
        )
        etf_deadband_val = pb9.number_input(
            "ETF 调仓防抖死区 (未启用时回退通用死区)",
            min_value=0.0,
            max_value=0.30,
            step=0.01,
            value=float(
                strat_cfg.etf_rebalance_deadband
                if strat_cfg.etf_rebalance_deadband is not None
                else strat_cfg.rebalance_deadband
            ),
            format="%.3f",
        )
        vol_lookback = pb10.number_input(
            "收缩协方差与波动率回看天数",
            min_value=20,
            max_value=250,
            step=5,
            value=int(strat_cfg.vol_lookback_days),
        )

        st.markdown("**持仓时间止损 (Time Stop)**")
        ts1, ts2, ts3, ts4 = st.columns(4)
        en_time_stop = ts1.checkbox("启用持仓时间止损", value=bool(strat_cfg.enable_time_stop))
        ts_days = ts2.number_input(
            "时间止损持仓天数阈值",
            min_value=5,
            max_value=250,
            step=5,
            value=int(strat_cfg.time_stop_days),
        )
        ts_min_pnl = ts3.number_input(
            "时间止损最低浮盈豁免线",
            min_value=-0.20,
            max_value=0.50,
            step=0.01,
            value=float(strat_cfg.time_stop_min_pnl),
            format="%.2f",
        )
        ts_max_score = ts4.number_input(
            "时间止损评分豁免线",
            min_value=0.0,
            max_value=100.0,
            step=2.0,
            value=float(strat_cfg.time_stop_max_score),
            format="%.1f",
        )

        st.markdown("**各风险档位目标年化波动率 (`RiskProfile.target_annual_vol`)**")
        profile_vol_inputs: dict[str, float] = {}
        prof_entries = list(service.config.profiles.items())
        if prof_entries:
            pv_cols = st.columns(len(prof_entries))
            for idx, (pkey, pobj) in enumerate(prof_entries):
                profile_vol_inputs[pkey] = float(
                    pv_cols[idx].number_input(
                        f"{_PROFILE_DISPLAY.get(pkey, pobj.label)} ({pkey})",
                        min_value=0.03,
                        max_value=0.60,
                        step=0.01,
                        value=float(pobj.target_annual_vol),
                        format="%.2f",
                        key=f"prof_target_vol_{pkey}",
                    )
                )

        if st.form_submit_button("💾 保存量化引擎与风控设置", type="primary"):
            overrides: dict[str, Any] = {
                "strategy": {
                    "scoring_mode": sel_scoring,
                    "rebalance_frequency": sel_rebal,
                    "enable_correlation_penalty": bool(en_corr),
                    "enable_drawdown_guard": bool(en_dd_guard),
                    "correlation_threshold": round(float(corr_th), 4),
                    "etf_max_premium_rate": round(float(etf_prem), 4),
                    "drawdown_second_halt_extra_pct": round(float(dd_second_halt), 4),
                    "enable_pretrade_gate": bool(en_pretrade),
                    "block_st_buy": bool(blk_st),
                    "min_listing_days": int(min_list_days),
                    "min_avg_daily_amount": float(min_adv_amt),
                    "max_order_adv_ratio": round(float(max_adv_ratio), 4),
                    "enable_price_anomaly_guard": bool(en_anom),
                    "stop_loss_cooldown_days": int(sl_cooldown),
                    "enable_single_weight_trim": bool(en_trim),
                    "trim_deadband": round(float(trim_db), 4),
                    "enable_style_bucket_caps": bool(en_style_caps),
                    "max_correlated_cluster_mult": round(float(cluster_mult), 4),
                    "max_industry_weight": round(float(max_ind_wt), 4),
                    "max_daily_turnover": round(float(max_turnover), 4),
                    "etf_rebalance_deadband": round(float(etf_deadband_val), 4) if use_etf_deadband else None,
                    "enable_vol_targeting": bool(en_vol_target),
                    "vol_lookback_days": int(vol_lookback),
                    "enable_time_stop": bool(en_time_stop),
                    "time_stop_days": int(ts_days),
                    "time_stop_min_pnl": round(float(ts_min_pnl), 4),
                    "time_stop_max_score": round(float(ts_max_score), 2),
                }
            }
            if profile_vol_inputs:
                overrides["profiles"] = {
                    pkey: {"target_annual_vol": round(float(pval), 4)}
                    for pkey, pval in profile_vol_inputs.items()
                }
            service.update_user_settings(overrides)
            _clear_account_report_cache(account)
            _flash_and_rerun("量化引擎与风控配置已写入 config/user.yaml。")

    # Data source & storage maintenance
    st.divider()
    st.subheader("5. 数据源配置、质量巡检与存储运维")
    mkt_cfg = service.config.market
    all_sources = ["tencent", "akshare", "baostock"]
    cur_order = [s for s in mkt_cfg.history_provider_order if s in all_sources] or ["tencent", "akshare", "baostock"]
    with st.form("data_source_settings_form"):
        ds1, ds2, ds3 = st.columns(3)
        primary_src = ds1.selectbox(
            "历史行情首选数据源",
            options=all_sources,
            index=all_sources.index(cur_order[0]),
            format_func=lambda x: {
                "tencent": "Tencent (速度快，缺换手率)",
                "akshare": "AKShare / 东财 (含换手率与成交额)",
                "baostock": "BaoStock (稳定兜底，仅股/指)",
            }.get(x, x),
        )
        stickiness = ds2.checkbox("启用数据源黏性 (减少复权口径漂移)", value=bool(mkt_cfg.source_stickiness))
        record_snaps = ds3.checkbox("尾盘自动归档快照与 ETF IOPV", value=bool(mkt_cfg.record_intraday_snapshots))
        if st.form_submit_button("💾 保存数据源配置"):
            new_order = [primary_src] + [s for s in all_sources if s != primary_src]
            service.update_user_settings(
                {
                    "market": {
                        "history_provider_order": new_order,
                        "source_stickiness": bool(stickiness),
                        "record_intraday_snapshots": bool(record_snaps),
                    }
                }
            )
            _flash_and_rerun("数据源配置已写入 config/user.yaml。")

    op_c1, op_c2, op_c3 = st.columns(3)
    with op_c1:
        if st.button("🔍 运行数据质量巡检", key="btn_data_audit", width="stretch"):
            st.session_state["_last_quality_report"] = service.audit_data_quality().model_dump()
    with op_c2:
        if st.button("🧩 回填公司行动与交易日历", key="btn_data_backfill", width="stretch"):
            bf_res = service.backfill_storage(fetch_provider_ca=False)
            _clear_account_report_cache(account)
            _flash_and_rerun(
                f"回填完成：{bf_res['symbols']} 只标的，公司行动 {bf_res['corporate_actions']} 条，交易日历 {bf_res['calendar_days']} 天。"
            )
    with op_c3:
        if st.button("💾 立即在线热备数据库", key="btn_data_backup", width="stretch"):
            bk_path = service.backup_database()
            _flash_and_rerun(f"数据库在线热备成功：{bk_path.name}")

    cached_qr = st.session_state.get("_last_quality_report")
    if isinstance(cached_qr, dict):
        q1, q2, q3, q4, q5 = st.columns(5)
        q1.metric("Schema 版本", f"v{cached_qr.get('schema_version', '-')}")
        q2.metric("日线总数", f"{int(cached_qr.get('total_bars', 0)):,}")
        q3.metric("换手率空值", f"{int(cached_qr.get('null_turnover_count', 0)):,}")
        q4.metric("零成交额", f"{int(cached_qr.get('zero_amount_count', 0)):,}")
        q5.metric("公司行动 / 日历", f"{cached_qr.get('corporate_actions_count', 0)} / {cached_qr.get('calendar_days_count', 0)}")
        iss_list = cached_qr.get("issues") or []
        if iss_list:
            st.dataframe(pd.DataFrame(iss_list), width="stretch", hide_index=True)
        else:
            st.success("数据库巡检通过，未发现异常告警。")


# ============================================================
# Main App Entrypoint
# ============================================================


def main() -> None:
    st.set_page_config(
        page_title="AStock Quant 量化决策看板",
        page_icon="📈",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    _inject_custom_css()

    service = _get_service()

    # Sidebar
    with st.sidebar:
        st.title("📈 AStock Quant")
        st.caption("A股自选股 / ETF 量化决策与双账本系统")
        st.divider()

        accounts = [a["account"] for a in service.db.list_accounts()]
        for default_acct in ("paper", "live"):
            if default_acct not in accounts:
                accounts.append(default_acct)
        # Ensure paper comes first, live second
        ordered_accounts = [a for a in ("paper", "live") if a in accounts] + [
            a for a in accounts if a not in ("paper", "live")
        ]

        selected_account = st.selectbox(
            "当前账本",
            options=ordered_accounts,
            format_func=lambda a: _ACCOUNT_DISPLAY.get(a, a),
            key="sidebar_account",
        )

        profile_keys = list(service.config.profiles.keys()) or ["aggressive", "balanced", "defensive"]
        default_prof = service.config.strategy.active_profile
        prof_idx = profile_keys.index(default_prof) if default_prof in profile_keys else 0
        selected_profile = st.selectbox(
            "风控档位",
            options=profile_keys,
            index=prof_idx,
            format_func=lambda k: _PROFILE_DISPLAY.get(
                k, service.config.profiles[k].label if k in service.config.profiles else k
            ),
            key="sidebar_profile",
        )

        if selected_profile in service.config.profiles:
            prof_obj = service.config.profiles[selected_profile]
            st.caption(
                f"单标的上限 {prof_obj.max_single_weight:.0%} · 硬止损 {prof_obj.hard_stop_pct:.0%} · "
                f"移动止盈激活 +{prof_obj.trailing_activate_pct:.0%}"
            )

        st.divider()
        force_full_sync = st.checkbox("强制全量重拉历史日线", value=False, key="sidebar_force_full")
        if st.button("🔄 同步收盘日线 (sync)", type="primary", width="stretch"):
            with st.spinner("正在拉取最新收盘日线数据..."):
                counts, errors = service.sync_market_data(force_full=force_full_sync)
            total_written = sum(counts.values())
            _clear_account_report_cache(selected_account)
            st.toast(f"同步完成：共更新 {len(counts)} 只标的，写入 {total_written} 条日线。", icon="✅")
            st.success(f"已同步 {len(counts)} 只标的，写入 {total_written} 条K线。")
            if errors:
                err_text = "\n".join(f"- {k}: {v}" for k, v in errors.items())
                st.warning(f"部分标的同步异常：\n{err_text}")

        st.divider()
        st.caption(
            "⚠️ **风险提示**：本系统仅提供基于历史量价数据的纪律化决策辅助与双账本记录，不构成任何投资建议。实盘下单前请务必核对实时行情、停牌/除权与账户资金。"
        )

    # On-demand Top Navigation (renders only active page)
    active_page = st.segmented_control(
        "功能页面导航",
        options=list(_NAV_PAGES.keys()),
        default="decision",
        format_func=lambda k: _NAV_PAGES[k],
        selection_mode="single",
        label_visibility="collapsed",
        key="main_nav_control",
        width="stretch",
    )
    if active_page is None:
        active_page = st.session_state.get("_last_active_page", "decision")
    st.session_state["_last_active_page"] = active_page

    _render_flash_message()

    if active_page == "decision":
        _render_tab_decision(service, selected_account, selected_profile)
    elif active_page == "diagnostics":
        _render_tab_diagnostics(service, selected_account, selected_profile)
    elif active_page == "ledger":
        _render_tab_ledger(service, selected_account, selected_profile)
    elif active_page == "backtest":
        _render_tab_backtest(service, selected_account, selected_profile)
    else:
        _render_tab_settings(service, selected_account)


if __name__ == "__main__":
    main()
