import React, { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
  fetchFrontDecision,
  type AccountType,
  type ConditionalOrderSpec,
  type HoldingView,
} from "../../api/client";
import { FrontLayout } from "../../components/front/FrontLayout";
import { SymbolDetailDrawer } from "../../components/front/SymbolDetailDrawer";
import { formatMoney, formatPct, formatPrice } from "../../theme/chartTokens";

interface DailyPnlPos {
  code: string;
  name: string;
  prev_shares: number;
  curr_shares: number;
  holding_pnl: number;
  intraday_trade_pnl: number;
  fees: number;
  net_pnl: number;
  contribution_bps: number;
}

interface ReviewDeltaView {
  prev_report_date?: string;
  new_top_candidates?: Array<{
    code: string;
    name: string;
    curr_rank: number;
    delta_rank: number;
    curr_score: number;
  }>;
  action_transitions?: Array<{
    code: string;
    name: string;
    prev_action: string;
    curr_action: string;
    curr_score: number;
  }>;
  trigger_reviews?: Array<{
    code: string;
    name: string;
    status_note: string;
    buy_triggered: boolean;
    sell_triggered: boolean;
  }>;
}

export const ReviewPage: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  const account: AccountType =
    searchParams.get("account") === "live" ? "live" : "paper";
  const [selectedSymbol, setSelectedSymbol] = useState<string | null>(null);

  const { data, isLoading, error } = useQuery({
    queryKey: ["front-decision", account, "review"],
    queryFn: () => fetchFrontDecision(account, "review"),
    retry: 1,
  });

  const pnl = (data?.daily_pnl_breakdown ?? null) as
    | (Record<string, number | string> & { positions?: DailyPnlPos[] })
    | null;
  const delta = (data?.review_delta ?? null) as ReviewDeltaView | null;
  const ddGuard = (data?.dd_guard ?? null) as Record<string, string | number> | null;
  const holdings = (data?.holdings ?? []) as unknown as HoldingView[];
  const conditionalOrders = (data?.conditional_orders ?? []) as ConditionalOrderSpec[];

  return (
    <FrontLayout
      account={account}
      onAccountChange={(next) => setSearchParams({ account: next })}
      versionTag={data?.version_tag}
      generatedAt={data?.generated_at}
      ageSeconds={data?.age_seconds}
      hasNewerRelease={data?.has_newer_release}
      isIntradayPreview={false}
      pendingCorporateActions={data?.pending_corporate_actions}
    >
      <section className="rounded-2xl bg-white border border-slate-200 p-4 shadow-sm">
        <h1 className="text-lg font-bold text-slate-900">
          盘后复盘（15:35+）· 盈亏归因与次日观察价
        </h1>
        <p className="text-xs text-slate-500 mt-0.5">
          复盘基准日：{data?.as_of_date || "-"} · 对比上日：{delta?.prev_report_date || "-"}
        </p>
      </section>

      {ddGuard && ddGuard.active_level && ddGuard.active_level !== "NORMAL" && (
        <section className="rounded-xl border border-amber-300 bg-amber-50 px-4 py-3 text-xs text-amber-900">
          <strong>回撤风控护栏 ({String(ddGuard.active_level)})：</strong>
          {String(ddGuard.message || "")}
        </section>
      )}

      {isLoading && !data && (
        <div className="rounded-2xl bg-white border border-slate-200 p-8 text-center text-sm text-slate-500">
          正在加载盘后复盘报告...
        </div>
      )}

      {error && !data && (
        <div className="rounded-2xl bg-white border border-red-200 p-6 text-sm text-red-700">
          无法加载盘后复盘：{error instanceof Error ? error.message : "未知错误"}
        </div>
      )}

      {data && (
        <>
          {/* Daily PnL Breakdown */}
          {pnl && (
            <section className="rounded-2xl bg-white border border-slate-200 shadow-sm overflow-hidden">
              <div className="px-5 py-3.5 border-b border-slate-200 flex flex-wrap items-center justify-between gap-2">
                <h2 className="font-bold text-slate-900">当日盈亏拆解与基准超额</h2>
                <div className="text-xs flex items-center gap-4 font-mono">
                  <span
                    className={`font-bold ${
                      Number(pnl.total_daily_pnl) >= 0 ? "text-red-600" : "text-green-600"
                    }`}
                  >
                    当日净盈亏 {formatMoney(Number(pnl.total_daily_pnl), true)} (
                    {formatPct(Number(pnl.total_daily_return), true)})
                  </span>
                  <span className="text-slate-600">
                    基准超额 {formatPct(Number(pnl.excess_vs_benchmark), true)}
                  </span>
                </div>
              </div>
              {pnl.positions && pnl.positions.length > 0 ? (
                <div className="overflow-x-auto">
                  <table className="w-full text-xs text-left">
                    <thead className="bg-slate-50 text-slate-500 border-b border-slate-200">
                      <tr>
                        <th className="px-4 py-2.5">标的</th>
                        <th className="px-4 py-2.5 text-right">前→今股数</th>
                        <th className="px-4 py-2.5 text-right">持有盈亏</th>
                        <th className="px-4 py-2.5 text-right">净盈亏</th>
                        <th className="px-4 py-2.5 text-right">贡献 (bps)</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100">
                      {pnl.positions.map((p) => (
                        <tr
                          key={p.code}
                          onClick={() => setSelectedSymbol(p.code)}
                          className="hover:bg-slate-50 cursor-pointer"
                        >
                          <td className="px-4 py-2.5 font-medium text-slate-900">
                            {p.name}{" "}
                            <span className="font-mono text-slate-500">{p.code}</span>
                          </td>
                          <td className="px-4 py-2.5 text-right font-mono">
                            {p.prev_shares} → {p.curr_shares}
                          </td>
                          <td className="px-4 py-2.5 text-right font-mono">
                            {formatMoney(p.holding_pnl, true)}
                          </td>
                          <td
                            className={`px-4 py-2.5 text-right font-mono font-semibold ${
                              p.net_pnl >= 0 ? "text-red-600" : "text-green-600"
                            }`}
                          >
                            {formatMoney(p.net_pnl, true)}
                          </td>
                          <td className="px-4 py-2.5 text-right font-mono">
                            {p.contribution_bps >= 0 ? "+" : ""}
                            {p.contribution_bps.toFixed(1)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <div className="p-5 text-xs text-slate-500">当日无持仓或成交盈亏明细。</div>
              )}
            </section>
          )}

          {/* Signal Delta vs Previous Day */}
          {delta && (
            <section className="rounded-2xl bg-white border border-slate-200 p-5 shadow-sm space-y-3">
              <h2 className="font-bold text-slate-900">
                信号变化（Delta vs {delta.prev_report_date || "上日"}）
              </h2>
              <div className="grid grid-cols-1 md:grid-cols-2 gap-4 text-xs">
                <div>
                  <div className="font-semibold text-slate-700 mb-1.5">新进 Top 观察候选</div>
                  {delta.new_top_candidates && delta.new_top_candidates.length > 0 ? (
                    <ul className="space-y-1">
                      {delta.new_top_candidates.slice(0, 6).map((it) => (
                        <li key={it.code}>
                          <button
                            type="button"
                            onClick={() => setSelectedSymbol(it.code)}
                            className="text-left hover:text-sky-700 cursor-pointer"
                          >
                            <strong>{it.name}</strong> ({it.code}) · 第 {it.curr_rank} 名 ·{" "}
                            {it.curr_score.toFixed(1)} 分
                          </button>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <div className="text-slate-400">暂无新进候选</div>
                  )}
                </div>

                <div>
                  <div className="font-semibold text-slate-700 mb-1.5">动作状态切换</div>
                  {delta.action_transitions && delta.action_transitions.length > 0 ? (
                    <ul className="space-y-1">
                      {delta.action_transitions.slice(0, 6).map((it) => (
                        <li key={it.code}>
                          <button
                            type="button"
                            onClick={() => setSelectedSymbol(it.code)}
                            className="text-left hover:text-sky-700 cursor-pointer"
                          >
                            <strong>{it.name}</strong> ({it.code})：{it.prev_action} →{" "}
                            <span
                              className={
                                it.curr_action === "BUY"
                                  ? "text-red-600 font-bold"
                                  : it.curr_action === "SELL"
                                    ? "text-green-600 font-bold"
                                    : "font-semibold"
                              }
                            >
                              {it.curr_action}
                            </span>
                          </button>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <div className="text-slate-400">暂无动作切换</div>
                  )}
                </div>
              </div>
            </section>
          )}

          {/* Conditional Orders / Next-Day Trigger Watchlist */}
          <section className="rounded-2xl bg-white border border-slate-200 shadow-sm overflow-hidden">
            <div className="px-5 py-3.5 border-b border-slate-200">
              <h2 className="font-bold text-slate-900">
                次日临界观察价与止损警戒单（{conditionalOrders.length} 笔）
              </h2>
            </div>
            {conditionalOrders.length === 0 ? (
              <div className="p-5 text-xs text-slate-500">当前无次日条件观察单。</div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-xs text-left">
                  <thead className="bg-slate-50 text-slate-500 border-b border-slate-200">
                    <tr>
                      <th className="px-4 py-2.5">标的</th>
                      <th className="px-4 py-2.5">类型 / 方向</th>
                      <th className="px-4 py-2.5 text-right">现价</th>
                      <th className="px-4 py-2.5 text-right">触发价 / 限价</th>
                      <th className="px-4 py-2.5 text-right">股数</th>
                      <th className="px-4 py-2.5">说明</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100">
                    {conditionalOrders.map((co, idx) => (
                      <tr
                        key={`${co.code}-${co.order_kind}-${idx}`}
                        onClick={() => setSelectedSymbol(co.code)}
                        className="hover:bg-slate-50 cursor-pointer"
                      >
                        <td className="px-4 py-2.5 font-medium text-slate-900">
                          {co.name}{" "}
                          <span className="font-mono text-slate-500">{co.code}</span>
                        </td>
                        <td className="px-4 py-2.5">
                          <span
                            className={`px-2 py-0.5 rounded font-bold ${
                              co.side === "BUY"
                                ? "bg-red-100 text-red-700"
                                : "bg-green-100 text-green-700"
                            }`}
                          >
                            {co.order_kind} · {co.side === "BUY" ? "买" : "卖"}
                          </span>
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono">
                          {formatPrice(co.current_price)}
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono">
                          {formatPrice(co.trigger_price)} / {formatPrice(co.limit_price)}
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono">{co.shares}</td>
                        <td className="px-4 py-2.5 text-slate-600">{co.reason || "-"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          {/* Holdings Stop-Loss Overview */}
          {holdings.length > 0 && (
            <section className="rounded-2xl bg-white border border-slate-200 shadow-sm overflow-hidden">
              <div className="px-5 py-3.5 border-b border-slate-200">
                <h2 className="font-bold text-slate-900">持仓止损警戒一览</h2>
              </div>
              <div className="overflow-x-auto">
                <table className="w-full text-xs text-left">
                  <thead className="bg-slate-50 text-slate-500 border-b border-slate-200">
                    <tr>
                      <th className="px-4 py-2.5">标的</th>
                      <th className="px-4 py-2.5 text-right">持股</th>
                      <th className="px-4 py-2.5 text-right">成本 / 现价</th>
                      <th className="px-4 py-2.5 text-right">硬止损价</th>
                      <th className="px-4 py-2.5 text-right">移动止盈价</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100">
                    {holdings.map((h) => (
                      <tr
                        key={h.code}
                        onClick={() => setSelectedSymbol(h.code)}
                        className="hover:bg-slate-50 cursor-pointer"
                      >
                        <td className="px-4 py-2.5 font-medium text-slate-900">
                          {h.name}{" "}
                          <span className="font-mono text-slate-500">{h.code}</span>
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono">{h.total_shares}</td>
                        <td className="px-4 py-2.5 text-right font-mono">
                          {formatPrice(h.avg_cost)} / {formatPrice(h.last_price)}
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono text-green-700 font-semibold">
                          {formatPrice(h.hard_stop_price)}
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono text-amber-700 font-semibold">
                          {formatPrice(h.trailing_stop_price)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}
        </>
      )}

      <SymbolDetailDrawer
        code={selectedSymbol}
        account={account}
        mode="review"
        onClose={() => setSelectedSymbol(null)}
      />
    </FrontLayout>
  );
};
