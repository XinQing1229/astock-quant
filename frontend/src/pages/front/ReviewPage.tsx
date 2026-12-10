import React, { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
import {
  fetchFrontDecision,
  type AccountType,
  type ConditionalOrderSpec,
  type HoldingView,
} from "../../api/client";
import { FrontLayout } from "../../components/front/FrontLayout";
import { SymbolDetailDrawer } from "../../components/front/SymbolDetailDrawer";
import {
  ORDER_KIND_LABELS,
  formatMoney,
  formatPct,
  formatPrice,
} from "../../theme/chartTokens";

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
  const queryClient = useQueryClient();

  const { data, isLoading, error } = useQuery({
    queryKey: ["front-decision", account, "review"],
    queryFn: ({ signal }) => fetchFrontDecision(account, "review", signal),
    retry: 1,
  });

  const precloseCached = queryClient.getQueryData<{ as_of_date?: string }>([
    "front-decision",
    account,
    "preclose",
  ]);
  const latestKnownMarketDate = precloseCached?.as_of_date || "";
  const isBehindPreclose =
    Boolean(data?.as_of_date) &&
    Boolean(latestKnownMarketDate) &&
    String(data?.as_of_date) < latestKnownMarketDate;
  const generatedDate = data?.generated_at ? data.generated_at.slice(0, 10) : "";
  const isGeneratedOnLaterDay =
    Boolean(data?.as_of_date) &&
    Boolean(generatedDate) &&
    String(data?.as_of_date) < generatedDate;

  const pnl = (data?.daily_pnl_breakdown ?? null) as
    | (Record<string, number | string> & { positions?: DailyPnlPos[] })
    | null;
  const delta = (data?.review_delta ?? null) as ReviewDeltaView | null;
  const ddGuard = (data?.dd_guard ?? null) as Record<string, string | number> | null;
  const holdings: HoldingView[] = data?.holdings ?? [];
  const conditionalOrders = (data?.conditional_orders ?? []) as ConditionalOrderSpec[];

  const staleNotice =
    (isBehindPreclose || isGeneratedOnLaterDay) && data?.as_of_date ? (
      <section
        data-testid="review-stale-date-banner"
        className="flex items-start gap-2 rounded-md border border-amber-200/90 border-l-2 border-l-amber-500 bg-amber-50/70 px-3.5 py-2.5 text-xs text-amber-900"
      >
        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" />
        <div>
          <strong>当前展示为上一交易日（{data.as_of_date}）的盘后复盘数据</strong>
          <span className="ml-1">
            {isBehindPreclose
              ? `（最新盘口行情已更新至 ${latestKnownMarketDate}，当日收盘并执行盘后复盘前，此处仅展示上一交易日归因）。`
              : `（报告生成日期 ${generatedDate} 晚于复盘行情截至日，请勿与当日盘后数据混淆）。`}
          </span>
        </div>
      </section>
    ) : null;

  return (
    <FrontLayout
      account={account}
      onAccountChange={(next) => setSearchParams({ account: next })}
      versionTag={data?.version_tag}
      asOfDate={data?.as_of_date}
      generatedAt={data?.generated_at}
      ageSeconds={data?.age_seconds}
      hasNewerRelease={data?.has_newer_release}
      isIntradayPreview={false}
      pendingCorporateActions={data?.pending_corporate_actions}
      topNotice={staleNotice}
    >
      {/* Page Header — directly on canvas */}
      <section className="border-b border-slate-200/90 pb-4">
        <h1 className="text-lg font-semibold tracking-tight text-slate-900">
          盘后复盘（15:35+）· 盈亏归因与次日观察价
        </h1>
        <p className="mt-1 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-xs text-slate-500">
          <span>
            复盘行情截至{" "}
            <strong className="font-mono font-medium text-slate-800">
              {data?.as_of_date || "-"}
            </strong>
          </span>
          <span className="text-slate-300">/</span>
          <span>
            对比上日{" "}
            <span className="font-mono text-slate-700">
              {delta?.prev_report_date || "-"}
            </span>
          </span>
          {data?.generated_at && (
            <>
              <span className="text-slate-300">/</span>
              <span>
                报告生成于{" "}
                <span className="font-mono text-slate-700">
                  {data.generated_at.slice(0, 19).replace("T", " ")}
                </span>
              </span>
            </>
          )}
        </p>
      </section>

      {ddGuard && ddGuard.active_level && ddGuard.active_level !== "NORMAL" && (
        <section className="rounded-md border border-amber-200 border-l-2 border-l-amber-500 bg-amber-50/70 px-3.5 py-2.5 text-xs text-amber-900">
          <strong>回撤风控护栏 ({String(ddGuard.active_level)})：</strong>
          {String(ddGuard.message || "")}
        </section>
      )}

      {isLoading && !data && (
        <div className="rounded-lg border border-slate-200 bg-white p-8 text-center text-xs text-slate-500">
          正在加载盘后复盘报告...
        </div>
      )}

      {error && !data && (
        <div className="rounded-lg border border-red-200 bg-white p-6 text-xs text-red-700">
          无法加载盘后复盘：{error instanceof Error ? error.message : "未知错误"}
        </div>
      )}

      {data && (
        <>
          {/* Daily PnL Breakdown */}
          {pnl && (
            <section className="overflow-hidden rounded-lg border border-slate-200 bg-white">
              <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3">
                <div className="flex items-center gap-3">
                  <h2 className="text-sm font-semibold text-slate-900">
                    当日盈亏拆解与基准超额
                  </h2>
                  {(!pnl.positions || pnl.positions.length === 0) && (
                    <span className="text-xs text-slate-400">
                      当日无持仓或成交盈亏明细
                    </span>
                  )}
                </div>
                <div className="flex items-center gap-4 font-mono text-xs">
                  <span
                    className={`font-semibold ${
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
              {pnl.positions && pnl.positions.length > 0 && (
                <div className="overflow-x-auto border-t border-slate-200">
                  <table className="w-full text-left text-xs">
                    <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-medium text-slate-500">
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
                          className={`cursor-pointer transition ${
                            selectedSymbol === p.code
                              ? "bg-slate-100/90"
                              : "hover:bg-slate-50/80"
                          }`}
                        >
                          <td className="px-4 py-2.5 font-medium text-slate-900">
                            {p.name}{" "}
                            <span className="font-mono text-[11px] text-slate-400">
                              {p.code}
                            </span>
                          </td>
                          <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                            {p.prev_shares} → {p.curr_shares}
                          </td>
                          <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                            {formatMoney(p.holding_pnl, true)}
                          </td>
                          <td
                            className={`px-4 py-2.5 text-right font-mono font-semibold ${
                              p.net_pnl >= 0 ? "text-red-600" : "text-green-600"
                            }`}
                          >
                            {formatMoney(p.net_pnl, true)}
                          </td>
                          <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                            {p.contribution_bps >= 0 ? "+" : ""}
                            {p.contribution_bps.toFixed(1)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          )}

          {/* Signal Delta vs Previous Day — aligned side-by-side mini tables */}
          {delta && (
            <section className="overflow-hidden rounded-lg border border-slate-200 bg-white">
              <div className="border-b border-slate-200 px-4 py-3">
                <h2 className="text-sm font-semibold text-slate-900">
                  信号变化
                  <span className="ml-1.5 font-mono text-xs font-normal text-slate-500">
                    Delta vs {delta.prev_report_date || "上日"}
                  </span>
                </h2>
              </div>
              <div className="grid grid-cols-1 divide-y divide-slate-200 md:grid-cols-2 md:divide-x md:divide-y-0">
                <div>
                  <div className="border-b border-slate-100 bg-slate-50/80 px-4 py-2 text-[11px] font-medium text-slate-500">
                    新进 Top 观察候选
                  </div>
                  {delta.new_top_candidates && delta.new_top_candidates.length > 0 ? (
                    <table className="w-full text-left text-xs">
                      <tbody className="divide-y divide-slate-100">
                        {delta.new_top_candidates.slice(0, 6).map((it) => (
                          <tr
                            key={it.code}
                            onClick={() => setSelectedSymbol(it.code)}
                            className={`cursor-pointer transition ${
                              selectedSymbol === it.code
                                ? "bg-slate-100/90"
                                : "hover:bg-slate-50/80"
                            }`}
                          >
                            <td className="px-4 py-2 font-medium text-slate-900">
                              {it.name}{" "}
                              <span className="font-mono text-[11px] text-slate-400">
                                {it.code}
                              </span>
                            </td>
                            <td className="px-3 py-2 text-right font-mono text-[11px] text-slate-500">
                              #{it.curr_rank}
                            </td>
                            <td className="px-4 py-2 text-right font-mono font-semibold text-slate-800">
                              {it.curr_score.toFixed(1)}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  ) : (
                    <div className="px-4 py-4 text-xs text-slate-400">暂无新进候选</div>
                  )}
                </div>

                <div>
                  <div className="border-b border-slate-100 bg-slate-50/80 px-4 py-2 text-[11px] font-medium text-slate-500">
                    动作状态切换
                  </div>
                  {delta.action_transitions && delta.action_transitions.length > 0 ? (
                    <table className="w-full text-left text-xs">
                      <tbody className="divide-y divide-slate-100">
                        {delta.action_transitions.slice(0, 6).map((it) => (
                          <tr
                            key={it.code}
                            onClick={() => setSelectedSymbol(it.code)}
                            className={`cursor-pointer transition ${
                              selectedSymbol === it.code
                                ? "bg-slate-100/90"
                                : "hover:bg-slate-50/80"
                            }`}
                          >
                            <td className="px-4 py-2 font-medium text-slate-900">
                              {it.name}{" "}
                              <span className="font-mono text-[11px] text-slate-400">
                                {it.code}
                              </span>
                            </td>
                            <td className="px-4 py-2 text-right font-mono text-[11px]">
                              <span className="text-slate-400">{it.prev_action}</span>
                              <span className="mx-1.5 text-slate-300">→</span>
                              <span
                                className={
                                  it.curr_action === "BUY"
                                    ? "font-semibold text-red-600"
                                    : it.curr_action === "SELL"
                                      ? "font-semibold text-green-600"
                                      : "font-medium text-slate-600"
                                }
                              >
                                {it.curr_action}
                              </span>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  ) : (
                    <div className="px-4 py-4 text-xs text-slate-400">暂无动作切换</div>
                  )}
                </div>
              </div>
            </section>
          )}

          {/* Conditional Orders / Next-Day Trigger Watchlist */}
          <section className="overflow-hidden rounded-lg border border-slate-200 bg-white">
            <div className="border-b border-slate-200 px-4 py-3">
              <h2 className="text-sm font-semibold text-slate-900">
                次日临界观察价与止损警戒单
                <span className="ml-1.5 font-mono text-xs font-normal text-slate-500">
                  {conditionalOrders.length} 笔
                </span>
              </h2>
            </div>
            {conditionalOrders.length === 0 ? (
              <div className="px-4 py-4 text-xs text-slate-500">
                当前无次日条件观察单。
              </div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-left text-xs">
                  <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-medium text-slate-500">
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
                        className={`cursor-pointer transition ${
                          selectedSymbol === co.code
                            ? "bg-slate-100/90"
                            : "hover:bg-slate-50/80"
                        }`}
                      >
                        <td className="px-4 py-2.5 font-medium text-slate-900">
                          {co.name}{" "}
                          <span className="font-mono text-[11px] text-slate-400">
                            {co.code}
                          </span>
                        </td>
                        <td className="px-4 py-2.5">
                          <span
                            className={`inline-block rounded px-1.5 py-0.5 text-[11px] font-semibold ${
                              co.side === "BUY"
                                ? "bg-red-50 text-red-700 ring-1 ring-inset ring-red-200/80"
                                : "bg-green-50 text-green-700 ring-1 ring-inset ring-green-200/80"
                            }`}
                          >
                            {ORDER_KIND_LABELS[co.order_kind] || co.order_kind} ·{" "}
                            {co.side === "BUY" ? "买入" : "卖出"}
                          </span>
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono text-slate-800">
                          {formatPrice(co.current_price)}
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono text-slate-800">
                          {formatPrice(co.trigger_price)} / {formatPrice(co.limit_price)}
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                          {co.shares}
                        </td>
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
            <section className="overflow-hidden rounded-lg border border-slate-200 bg-white">
              <div className="border-b border-slate-200 px-4 py-3">
                <h2 className="text-sm font-semibold text-slate-900">
                  持仓止损警戒一览
                </h2>
              </div>
              <div className="overflow-x-auto">
                <table className="w-full text-left text-xs">
                  <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-medium text-slate-500">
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
                        className={`cursor-pointer transition ${
                          selectedSymbol === h.code
                            ? "bg-slate-100/90"
                            : "hover:bg-slate-50/80"
                        }`}
                      >
                        <td className="px-4 py-2.5 font-medium text-slate-900">
                          {h.name}{" "}
                          <span className="font-mono text-[11px] text-slate-400">
                            {h.code}
                          </span>
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                          {h.total_shares}
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                          {formatPrice(h.avg_cost)} / {formatPrice(h.last_price)}
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono font-semibold text-green-700">
                          {formatPrice(h.hard_stop_price)}
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono font-semibold text-amber-700">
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
