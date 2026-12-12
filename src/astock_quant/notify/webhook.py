from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from astock_quant.config import NotifyConfig

logger = logging.getLogger(__name__)

_WECOM_MAX_BYTES = 4096
_FEISHU_MAX_CHARS = 16000
_TRUNCATE_SUFFIX = "\n\n...(内容过长已截断，完整内容请查看看板或 CLI)"
from astock_quant.models import (
    DecisionReport,
    MarketRegime,
    OrderPlan,
    OrderSide,
    SignalAction,
)

_REGIME_LABELS: dict[MarketRegime, str] = {
    MarketRegime.BULL: "多头顺势 (BULL)",
    MarketRegime.NEUTRAL: "震荡均衡 (NEUTRAL)",
    MarketRegime.BEAR: "弱势防守 (BEAR)",
    MarketRegime.CRASH: "极端下跌 (CRASH)",
}

_MODE_LABELS: dict[str, str] = {
    "review": "盘后复盘",
    "preclose": "尾盘决策",
}


def _fmt_price(price: float | None) -> str:
    if price is None or price <= 0:
        return "-"
    return f"{price:.3f}" if price < 10 else f"{price:.2f}"


def _fmt_pct(val: float, signed: bool = False) -> str:
    return f"{val:+.2%}" if signed else f"{val:.1%}"


def _split_orders(report: DecisionReport) -> tuple[list[OrderPlan], list[OrderPlan], list[OrderPlan]]:
    """Split orders into (sells_first_actionable, held_non_actionable, watch_non_held)."""
    actionable = [
        o
        for o in report.orders
        if o.action in (SignalAction.BUY, SignalAction.SELL) or o.delta_shares != 0
    ]
    sells = [o for o in actionable if o.side == OrderSide.SELL or o.delta_shares < 0]
    buys = [o for o in actionable if o not in sells]
    ordered_actionable = sells + buys

    actionable_codes = {id(o) for o in actionable}
    remaining = [o for o in report.orders if id(o) not in actionable_codes]
    held = [o for o in remaining if o.current_shares > 0 or o.action == SignalAction.HOLD]
    watch = [o for o in remaining if o not in held]
    return ordered_actionable, held, watch


def _format_order_line(order: OrderPlan) -> str:
    direction = "买入" if order.side == OrderSide.BUY or order.action == SignalAction.BUY else "卖出"
    status = "可执行" if order.executable else "受限/提醒"
    shares = abs(order.delta_shares)
    reasons_text = "；".join(order.reasons[:3]) if order.reasons else "-"

    price_segment = f"参考价: `{_fmt_price(order.ref_price)}`"
    if order.suggested_limit_price is not None and order.suggested_limit_price > 0:
        lim_str = f"建议限价: **`{_fmt_price(order.suggested_limit_price)}`**"
        if order.limit_price_note:
            lim_str += f" ({order.limit_price_note})"
        price_segment = f"{lim_str} | {price_segment}"

    parts = [
        f"- **[{direction}·{status}] {order.name} (`{order.code}`)**",
        f"数量: `{shares}股` | {price_segment}",
    ]
    if order.bid1_price or order.ask1_price:
        sp_txt = f" | 点差 `{order.spread_bps:.1f}bps`" if order.spread_bps is not None else ""
        parts.append(
            f"L1盘口: 买一 `{_fmt_price(order.bid1_price)}` / 卖一 `{_fmt_price(order.ask1_price)}`{sp_txt}"
        )
    parts.extend(
        [
            f"预计金额: `¥{order.est_gross_amount:,.2f}` (费约 `¥{order.est_fee:.2f}`)",
            f"仓位: `{_fmt_pct(order.current_weight)}` -> `{_fmt_pct(order.target_weight)}` | 评分: `{order.score:.1f}`",
            f"依据: {reasons_text}",
        ]
    )
    stops: list[str] = []
    if order.hard_stop_price is not None:
        stops.append(f"硬止损 `{_fmt_price(order.hard_stop_price)}`")
    if order.trailing_stop_price is not None:
        stops.append(f"移动止盈 `{_fmt_price(order.trailing_stop_price)}`")
    if stops:
        parts.append("风控位: " + " / ".join(stops))
    if order.warnings:
        parts.append("提示: " + "；".join(order.warnings[:2]))
    return " | ".join(parts[:2]) + "\n  " + " | ".join(parts[2:])


def _format_watch_line(order: OrderPlan) -> str:
    tag = "持有" if order.current_shares > 0 or order.action == SignalAction.HOLD else "观望"
    pos_text = (
        f"持仓 `{order.current_shares}股` ({_fmt_pct(order.current_weight)})"
        if order.current_shares > 0
        else "空仓"
    )
    triggers: list[str] = []
    if order.next_buy_trigger_price is not None:
        triggers.append(f"买点参考 `{_fmt_price(order.next_buy_trigger_price)}`")
    if order.next_sell_trigger_price is not None:
        triggers.append(f"卖点参考 `{_fmt_price(order.next_sell_trigger_price)}`")
    if order.hard_stop_price is not None and order.current_shares > 0:
        triggers.append(f"硬止损 `{_fmt_price(order.hard_stop_price)}`")
    if order.trailing_stop_price is not None and order.current_shares > 0:
        triggers.append(f"移动止盈 `{_fmt_price(order.trailing_stop_price)}`")
    trigger_str = " / ".join(triggers) if triggers else "暂无明确临界价"
    return (
        f"- **[{tag}] {order.name} (`{order.code}`)** | 评分 `{order.score:.1f}` | "
        f"现价 `{_fmt_price(order.ref_price)}` | {pos_text} | 明日临界: {trigger_str}"
    )


def _collect_risk_alerts(report: DecisionReport, orders: list[OrderPlan]) -> list[str]:
    alerts: list[str] = []
    if report.drawdown_guard is not None and report.drawdown_guard.active_level != "NORMAL":
        dg = report.drawdown_guard
        alerts.append(
            f"**回撤熔断 ({dg.active_level})**: {dg.message or '已触发回撤保护'} "
            f"(当前回撤 `{_fmt_pct(dg.current_drawdown)}`, 生效档位 `{dg.effective_profile}`)"
        )
    if report.pending_corporate_actions:
        ca_str = "、".join(f"{a.code}({a.ex_date})" for a in report.pending_corporate_actions[:5])
        alerts.append(f"**持仓待确认除权**: {ca_str}，请先同步账本避免误判止损")
    for note in report.notes:
        if "缺口" in note or "拦截" in note or "异常" in note:
            alerts.append(note)
    for order in orders:
        for w in order.warnings:
            if any(kw in w for kw in ("点差", "封死", "集合竞价", "停牌", "跌停", "涨停", "硬止损", "移动止盈")):
                alerts.append(f"`{order.code}` {order.name}: {w}")
    if report.portfolio_risk is not None and report.portfolio_risk.warnings:
        alerts.append("组合风险提示: " + "；".join(report.portfolio_risk.warnings))
    return list(dict.fromkeys(alerts))


def _format_cash_budget_line(report: DecisionReport, actionable: list[OrderPlan]) -> str | None:
    exec_orders = [o for o in actionable if o.executable and o.delta_shares != 0]
    if not exec_orders:
        return None
    sell_inflow = sum(max(0.0, o.est_net_cash) for o in exec_orders if o.delta_shares < 0)
    buy_outflow = sum(max(0.0, -o.est_net_cash) for o in exec_orders if o.delta_shares > 0)
    est_cash_after = report.summary.cash + sell_inflow - buy_outflow
    parts = []
    if sell_inflow > 0:
        parts.append(f"预计卖出回笼 `¥{sell_inflow:,.2f}`")
    if buy_outflow > 0:
        parts.append(f"预计买入占用 `¥{buy_outflow:,.2f}`")
    parts.append(f"执行后预计可用现金 `¥{est_cash_after:,.2f}`")
    return "- 资金预算: " + " | ".join(parts)


def format_preclose_markdown(report: DecisionReport) -> str:
    """Format a compact, first-screen actionable preclose trading guide."""
    regime_label = _REGIME_LABELS.get(report.regime.regime, report.regime.regime.value)
    actionable, held, watch = _split_orders(report)

    rebal_badge = "周频调仓日" if getattr(report, "is_rebalance_day", True) else "风控守护日"
    breadth_str = (
        f" · MA20宽度 `{report.regime.breadth_ma20:.0%}`"
        if getattr(report.regime, "breadth_ma20", None) is not None
        else ""
    )

    lines: list[str] = [
        f"# AStock Quant 每日决策简报 ({report.as_of_date}) · 尾盘指南",
        f"> 账户: **{report.summary.label}** (`{report.account}`) | 模式: **尾盘决策 ({rebal_badge})** | 生成时间: `{report.generated_at}`",
    ]
    if report.is_intraday_preview:
        lines.append(
            "> **盘中预览提示**: 当前早于 14:30，成交量已按 A 股 U 型曲线推算，仅供观察，实际下单请以 14:30 后尾盘决策为准。"
        )

    lines.extend(["", "## 1. 今日可执行买卖指令（先卖后买）"])
    if actionable:
        budget_line = _format_cash_budget_line(report, actionable)
        if budget_line:
            lines.append(budget_line)
        for order in actionable:
            lines.append(_format_order_line(order))
    else:
        lines.append("- 今日无买卖调仓指令，继续持有或观望。")

    alerts = _collect_risk_alerts(report, actionable or held)
    if alerts:
        lines.extend(["", "## 风控警报"])
        for alert in alerts[:10]:
            lines.append(f"- ⚠ {alert}")

    lines.extend(
        [
            "",
            "## 2. 大盘与账户速览",
            f"- 大盘 (`{report.regime.benchmark_code}`): **{regime_label}** | "
            f"现价 `{_fmt_price(report.regime.close)}` (MA20 `{_fmt_price(report.regime.ma20)}` / MA60 `{_fmt_price(report.regime.ma60)}`) | "
            f"仓位上限 `{_fmt_pct(report.regime.max_total_exposure)}`{breadth_str} | 买入阈值 `{report.regime.buy_threshold:.1f}分`",
            f"- 账户资产: 总资产 **¥{report.summary.total_equity:,.2f}** | "
            f"持仓市值 `¥{report.summary.market_value:,.2f}` | 可用现金 `¥{report.summary.cash:,.2f}` | "
            f"当前仓位 `{_fmt_pct(report.summary.position_ratio)}` | 累计盈亏 `{report.summary.total_pnl:+,.2f}元` (`{_fmt_pct(report.summary.total_pnl_pct, signed=True)}`)",
        ]
    )

    lines.extend(["", "## 3. 当前持仓跟踪"])
    if held:
        for order in held:
            lines.append(_format_watch_line(order))
    else:
        lines.append("- 当前无其他存量持仓。")
    if watch:
        lines.append(f"- *其余 {len(watch)} 只非持仓观望标的已折叠（不占用推送首屏，可在看板或 CLI 查看）。*")

    extra_notes = [n for n in report.notes if "缺口" not in n and "拦截" not in n]
    if extra_notes:
        lines.extend(["", "## 4. 补充说明"])
        for note in extra_notes:
            lines.append(f"- {note}")

    return "\n".join(lines).strip() + "\n"


def format_review_markdown(
    report: DecisionReport,
    *,
    max_watch_items: int = 10,
) -> str:
    """Format a concise post-close review briefing highlighting holdings, changes, and top candidates."""
    regime_label = _REGIME_LABELS.get(report.regime.regime, report.regime.regime.value)
    actionable, held, watch = _split_orders(report)

    rebal_badge = "周频调仓日" if getattr(report, "is_rebalance_day", True) else "风控守护日"
    lines: list[str] = [
        f"# AStock Quant 每日决策简报 ({report.as_of_date}) · 盘后复盘",
        f"> 账户: **{report.summary.label}** (`{report.account}`) | 模式: **盘后复盘 ({rebal_badge})** | 生成时间: `{report.generated_at}`",
    ]

    unconfirmed_notes = [n for n in report.notes if "成交确认提醒" in n]
    for unote in unconfirmed_notes:
        lines.append(f"> 💡 **{unote}**")

    lines.extend(
        [
            "",
            "## 1. 大盘环境与账户概览",
            f"- 基准 (`{report.regime.benchmark_code}`): 收盘 `{_fmt_price(report.regime.close)}` | "
            f"MA20 `{_fmt_price(report.regime.ma20)}` | MA60 `{_fmt_price(report.regime.ma60)}` | "
            f"**{regime_label}** (10日 `{_fmt_pct(report.regime.ret_10d, signed=True)}` / 20日 `{_fmt_pct(report.regime.ret_20d, signed=True)}`)",
            f"- 策略约束: 仓位上限 `{_fmt_pct(report.regime.max_total_exposure)}` | 买入阈值 `{report.regime.buy_threshold:.1f}分` | 结论: {report.regime.summary}",
            f"- 总资产: **¥{report.summary.total_equity:,.2f}** | "
            f"持仓市值 `¥{report.summary.market_value:,.2f}` | 可用现金 `¥{report.summary.cash:,.2f}` | "
            f"仓位 `{_fmt_pct(report.summary.position_ratio)}` | 累计盈亏 `{report.summary.total_pnl:+,.2f}元` (`{_fmt_pct(report.summary.total_pnl_pct, signed=True)}`)",
        ]
    )

    lines.extend(["", "## 2. 今日变动标的"])
    if actionable:
        for order in actionable:
            lines.append(_format_order_line(order))
    else:
        lines.append("- 今日无触发调仓/买卖信号。")

    lines.extend(["", "## 3. 当前持仓与安全位"])
    if held:
        for order in held:
            lines.append(_format_watch_line(order))
    else:
        lines.append("- 当前无其余持有仓位。")

    lines.extend(["", "## 4. Top 观察池（明日临界参考）"])
    if watch:
        top_watch = sorted(watch, key=lambda o: o.score, reverse=True)[: max(1, int(max_watch_items))]
        for order in top_watch:
            lines.append(_format_watch_line(order))
        if len(watch) > len(top_watch):
            lines.append(f"- *其余 {len(watch) - len(top_watch)} 只观察池标的已折叠，可在看板或 `astock review` 查看。*")
    elif not report.orders and report.signals:
        top_sigs = sorted(report.signals, key=lambda s: s.score, reverse=True)[: max(1, int(max_watch_items))]
        for sig in top_sigs:
            triggers = []
            if sig.next_buy_trigger_price is not None:
                triggers.append(f"买点 `{_fmt_price(sig.next_buy_trigger_price)}`")
            if sig.next_sell_trigger_price is not None:
                triggers.append(f"卖点 `{_fmt_price(sig.next_sell_trigger_price)}`")
            trigger_str = " / ".join(triggers) if triggers else "-"
            lines.append(
                f"- **[{sig.action.value}] {sig.name} (`{sig.code}`)** | "
                f"评分 `{sig.score:.1f}` | 现价 `{_fmt_price(sig.price)}` | 明日临界: {trigger_str}"
            )
    else:
        lines.append("- 暂无其他观察标的。")

    if report.portfolio_risk is not None:
        pr = report.portfolio_risk
        lines.extend(
            [
                "",
                "## 组合风险摘要",
                f"- 集中度: 持仓 `{pr.position_count}` 只 | HHI `{pr.hhi:.3f}` | "
                f"Effective N `{pr.effective_n:.2f}` | Top1 `{_fmt_pct(pr.top1_weight)}` / Top3 `{_fmt_pct(pr.top3_weight)}`",
                f"- 波动率: 预期年化波动 `{_fmt_pct(pr.expected_annual_vol)}` "
                f"(目标 `{_fmt_pct(pr.target_annual_vol)}` | 缩放 `{pr.vol_scale_factor:.2f}`)",
                f"- 95% 1日风险: VaR `{pr.var_95_1d_pct:.2%}` (`¥{pr.var_95_1d_amount:,.2f}`) | "
                f"CVaR `{pr.cvar_95_1d_pct:.2%}` (`¥{pr.cvar_95_1d_amount:,.2f}`)",
                f"- 基准 -5% 压力测试: 预计盈亏 `{pr.stress_bench_drop_5pct_pnl_pct:+.2%}` "
                f"(`¥{pr.stress_bench_drop_5pct_amount:+,.2f}`)",
            ]
        )
        if pr.warnings:
            lines.append(f"- 风险提示: {'；'.join(pr.warnings)}")

    stop_orders = [
        o for o in report.conditional_orders if o.order_kind in ("HARD_STOP", "TRAILING_STOP")
    ]
    if stop_orders:
        lines.extend(["", "## 关键止损条件单提醒"])
        for spec in stop_orders[:10]:
            kind_label = "硬止损" if spec.order_kind == "HARD_STOP" else "移动止盈"
            lines.append(
                f"- **[{kind_label}] {spec.name} (`{spec.code}`)** | "
                f"触发 `{_fmt_price(spec.trigger_price)}` / 限价 `{_fmt_price(spec.limit_price)}` | "
                f"股数 `{spec.shares}` | 距触发 `{spec.distance_pct:+.2%}`"
            )
        if len(stop_orders) > 10:
            lines.append(
                f"- 其余 {len(stop_orders) - 10} 笔止损条件单请通过 `astock conditional-orders` 查看。"
            )

    if report.daily_pnl is not None:
        dp = report.daily_pnl
        lines.extend(
            [
                "",
                "## 当日盈亏拆解与基准超额",
                f"- 当日盈亏: `{dp.total_daily_pnl:+,.2f}元` (`{_fmt_pct(dp.total_daily_return, signed=True)}`) | "
                f"基准(`{dp.benchmark_code}`): `{_fmt_pct(dp.benchmark_return, signed=True)}` | "
                f"超额收益: `{_fmt_pct(dp.excess_vs_benchmark, signed=True)}` | 手续费: `¥{dp.total_fees_today:.2f}`",
            ]
        )
        for pp in dp.positions[:8]:
            lines.append(
                f"  - `{pp.code}` {pp.name}: 净盈亏 `{pp.net_pnl:+,.2f}元` "
                f"(贡献 `{pp.contribution_bps:+.1f}bps` | 个股 `{_fmt_pct(pp.daily_return, signed=True)}`)"
            )

    if report.review_delta is not None:
        rd = report.review_delta
        delta_lines: list[str] = []
        for item in rd.new_top_candidates[:5]:
            delta_lines.append(
                f"- **[新进Top候选]** `{item.code}` {item.name}: 第{item.curr_rank}名 "
                f"(较昨日 `{'+' if item.delta_rank >= 0 else ''}{item.delta_rank}` 名, 评分 `{item.curr_score:.1f}` / `{item.delta_score:+.1f}`)"
            )
        for item in rd.action_transitions[:5]:
            delta_lines.append(
                f"- **[动作切换]** `{item.code}` {item.name}: `{item.prev_action} -> {item.curr_action}` "
                f"(评分 `{item.curr_score:.1f}`, 第{item.curr_rank}名)"
            )
        for item in rd.holding_deltas[:8]:
            cush = (
                f" | 距硬止损 `{item.hard_stop_cushion_pct:.1%}`"
                if item.hard_stop_cushion_pct is not None
                else ""
            )
            delta_lines.append(
                f"- **[持仓变化]** `{item.code}` {item.name}: 评分 `{item.curr_score:.1f}` (`{item.delta_score:+.1f}`) "
                f"| 排名第{item.curr_rank}名 (`{'+' if item.delta_rank >= 0 else ''}{item.delta_rank}`){cush}"
            )
        triggered_rev = [tr for tr in rd.trigger_reviews if tr.buy_triggered or tr.sell_triggered]
        for tr in triggered_rev[:5]:
            delta_lines.append(f"- **[昨日观察位触发]** `{tr.code}` {tr.name}: {tr.status_note}")
        if delta_lines:
            lines.extend(["", f"## 信号变化与观察位回顾 (对比 {rd.prev_report_date or '上日'})", *delta_lines])

    other_notes = [n for n in report.notes if "成交确认提醒" not in n]
    if other_notes:
        lines.extend(["", "## 补充说明"])
        for note in other_notes:
            lines.append(f"- {note}")

    return "\n".join(lines).strip() + "\n"


def format_decision_markdown(
    report: DecisionReport,
    *,
    max_watch_items: int = 10,
) -> str:
    """Format a DecisionReport into a concise Chinese Markdown briefing split by mode."""
    if report.mode == "preclose":
        return format_preclose_markdown(report)
    return format_review_markdown(report, max_watch_items=max_watch_items)


def format_dual_decision_markdown(
    reports: dict[str, DecisionReport],
    slot: str,
    *,
    max_watch_items: int = 8,
) -> str:
    """Combine multi-paper-account DecisionReports into a single concise daily notification card."""
    if not reports:
        return "# AStock Quant 每日简报\n\n- 暂无账本报告。\n"
    if len(reports) == 1:
        only_rep = next(iter(reports.values()))
        return format_decision_markdown(only_rep, max_watch_items=max_watch_items)

    first_rep = next(iter(reports.values()))
    mode_cn = "14:30 尾盘交易指南" if slot == "preclose" else "15:35 盘后自动复盘"
    regime_label = _REGIME_LABELS.get(first_rep.regime.regime, first_rep.regime.regime.value)

    lines: list[str] = [
        f"# AStock Quant {mode_cn} ({first_rep.as_of_date})",
        f"> 基准 (`{first_rep.regime.benchmark_code}`): **{regime_label}** | "
        f"现价 `{_fmt_price(first_rep.regime.close)}` | 仓位上限 `{_fmt_pct(first_rep.regime.max_total_exposure)}` | "
        f"买入阈值 `{first_rep.regime.buy_threshold:.1f}分`",
    ]
    if first_rep.is_intraday_preview:
        lines.append("> **盘中预览提示**: 当前早于 14:30，成交量按 U 型曲线折算，仅供参考。")

    all_alerts: list[str] = []
    for acct_name, rep in reports.items():
        actionable, held, _ = _split_orders(rep)
        for alert in _collect_risk_alerts(rep, actionable or held):
            tagged = f"[{acct_name}] {alert}"
            if tagged not in all_alerts:
                all_alerts.append(tagged)

    if all_alerts:
        lines.extend(["", "## ⚠ 风控与数据警报"])
        for alert in all_alerts[:10]:
            lines.append(f"- {alert}")

    for acct_name, rep in reports.items():
        actionable, held, _ = _split_orders(rep)
        lines.extend(
            [
                "",
                f"## 账本 · {rep.summary.label} (`{acct_name}`)",
                f"- 总资产: **¥{rep.summary.total_equity:,.2f}** | 可用现金: `¥{rep.summary.cash:,.2f}` | "
                f"仓位: `{_fmt_pct(rep.summary.position_ratio)}` | 累计盈亏: `{rep.summary.total_pnl:+,.2f}元` (`{_fmt_pct(rep.summary.total_pnl_pct, signed=True)}`)",
            ]
        )
        if slot == "review" and rep.daily_pnl is not None:
            dp = rep.daily_pnl
            lines.append(
                f"- 当日盈亏: `{dp.total_daily_pnl:+,.2f}元` (`{_fmt_pct(dp.total_daily_return, signed=True)}`) | "
                f"vs `{dp.benchmark_code}` 超额: `{_fmt_pct(dp.excess_vs_benchmark, signed=True)}`"
            )
        unconfirmed = [n for n in rep.notes if "成交确认提醒" in n]
        for un in unconfirmed:
            lines.append(f"- 💡 {un}")
        if actionable:
            budget_line = _format_cash_budget_line(rep, actionable)
            if budget_line:
                lines.append(budget_line)
            for order in actionable:
                lines.append(_format_order_line(order))
        else:
            lines.append("- 今日无买卖调仓指令。")
        if held:
            lines.append("- **持仓跟踪**:")
            for order in held[:10]:
                lines.append("  " + _format_watch_line(order))

    if slot == "review":
        _, _, watch = _split_orders(first_rep)
        if watch:
            lines.extend(["", "## Top 观察池"])
            top_watch = sorted(watch, key=lambda o: o.score, reverse=True)[: max(1, int(max_watch_items))]
            for order in top_watch:
                lines.append(_format_watch_line(order))
            if len(watch) > len(top_watch):
                lines.append(f"- *其余 {len(watch) - len(top_watch)} 只观察标的已折叠。*")

    return "\n".join(lines).strip() + "\n"


def truncate_utf8_bytes(text: str, max_bytes: int, suffix: str = _TRUNCATE_SUFFIX) -> str:
    """Truncate text safely so its UTF-8 byte length does not exceed max_bytes."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    budget = max(0, max_bytes - len(suffix_bytes))
    clipped = raw[:budget].decode("utf-8", errors="ignore").rstrip()
    return clipped + suffix


def truncate_chars(text: str, max_chars: int, suffix: str = _TRUNCATE_SUFFIX) -> str:
    """Truncate text safely so its character length does not exceed max_chars."""
    if len(text) <= max_chars:
        return text
    budget = max(0, max_chars - len(suffix))
    return text[:budget].rstrip() + suffix


def build_webhook_payload(
    provider: str,
    title: str,
    markdown_body: str,
    template_color: str = "blue",
) -> dict[str, Any]:
    """Build webhook JSON payload for feishu, wecom, or generic receivers."""
    kind = (provider or "generic").strip().lower()
    if kind == "feishu":
        body_text = markdown_body
        if len(body_text) > _FEISHU_MAX_CHARS:
            logger.warning(
                "Feishu webhook body truncated from %d to %d chars",
                len(body_text),
                _FEISHU_MAX_CHARS,
            )
            body_text = truncate_chars(body_text, _FEISHU_MAX_CHARS)
        return {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {
                    "title": {"tag": "plain_text", "content": title},
                    "template": template_color or "blue",
                },
                "elements": [
                    {"tag": "markdown", "content": body_text},
                ],
            },
        }
    if kind == "wecom":
        full_content = f"## {title}\n{markdown_body}"
        if len(full_content.encode("utf-8")) > _WECOM_MAX_BYTES:
            logger.warning(
                "WeCom webhook content truncated from %d to %d UTF-8 bytes",
                len(full_content.encode("utf-8")),
                _WECOM_MAX_BYTES,
            )
            full_content = truncate_utf8_bytes(full_content, _WECOM_MAX_BYTES)
        return {
            "msg_type": "markdown",
            "markdown": {
                "content": full_content,
            },
        }
    return {
        "title": title,
        "markdown": markdown_body,
        "content": markdown_body,
    }


def send_webhook(
    config: NotifyConfig,
    title: str,
    markdown_body: str,
    timeout: float = 10.0,
    template_color: str = "blue",
    max_retries: int = 3,
    backoff_base: float = 0.5,
) -> tuple[bool, str]:
    """Send a markdown briefing via configured webhook with exponential backoff retry."""
    if not config.enabled:
        return False, "通知未启用 (notify.enabled=false)"
    url = (config.webhook_url or "").strip()
    if not url:
        return False, "未配置 webhook_url"

    kind = (config.provider or "generic").strip().lower()
    payload = build_webhook_payload(
        kind,
        title,
        markdown_body,
        template_color=template_color,
    )
    attempts = max(1, int(max_retries))
    last_err = ""
    resp: httpx.Response | None = None

    for attempt in range(1, attempts + 1):
        try:
            resp = httpx.post(url, json=payload, timeout=timeout)
            if resp.status_code >= 500 or resp.status_code == 429:
                last_err = f"HTTP {resp.status_code}"
                logger.warning(
                    "Webhook transient failure (%s, provider=%s, attempt=%d/%d)",
                    last_err,
                    kind,
                    attempt,
                    attempts,
                )
                if attempt < attempts:
                    time.sleep(backoff_base * (2 ** (attempt - 1)))
                    continue
                return False, f"Webhook 请求失败 ({last_err}，已重试 {attempts} 次)"
            resp.raise_for_status()
            break
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code if exc.response is not None else 0
            last_err = f"HTTP {status_code}: {exc}"
            logger.error(
                "Webhook non-retryable HTTP error (provider=%s, status=%s): %s",
                kind,
                status_code,
                exc,
            )
            return False, f"Webhook 请求失败: {exc}"
        except httpx.HTTPError as exc:
            last_err = str(exc)
            logger.warning(
                "Webhook network error (provider=%s, attempt=%d/%d): %s",
                kind,
                attempt,
                attempts,
                exc,
            )
            if attempt < attempts:
                time.sleep(backoff_base * (2 ** (attempt - 1)))
                continue
            logger.error("Webhook failed after %d attempts (provider=%s): %s", attempts, kind, exc)
            return False, f"Webhook 请求失败 (已重试 {attempts} 次): {exc}"

    if resp is None:
        return False, f"Webhook 请求失败: {last_err}"

    try:
        body = resp.json()
    except ValueError:
        body = None

    if isinstance(body, dict):
        if kind == "feishu":
            code = body.get("code", body.get("StatusCode", 0))
            if code not in (0, "0", None):
                msg = body.get("msg") or body.get("StatusMessage") or str(body)
                logger.error("Feishu webhook business error (code=%s): %s", code, msg)
                return False, f"飞书 Webhook 返回错误 (code={code}): {msg}"
        elif kind == "wecom":
            errcode = body.get("errcode", 0)
            if errcode not in (0, "0", None):
                errmsg = body.get("errmsg") or str(body)
                logger.error("WeCom webhook business error (errcode=%s): %s", errcode, errmsg)
                return False, f"企微 Webhook 返回错误 (errcode={errcode}): {errmsg}"

    logger.info("Webhook sent successfully (provider=%s, status=%d, title=%s)", kind, resp.status_code, title)
    return True, f"推送成功 (HTTP {resp.status_code})"