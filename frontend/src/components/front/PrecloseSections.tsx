import React from "react";
import { ChevronRight, Shield, CheckCircle2, CheckCheck, Lock, RefreshCw } from "lucide-react";
import type { AccountType, ActionableOrderView, HoldingView, TopCandidateView } from "@/api/client";
import { formatMoney, formatPct, formatPrice } from "@/lib/format";
import { getBatchEligibleOrders } from "@/lib/orders";

export const PrecloseKpiStrip: React.FC<{
  summary: Record<string, number | string>;
}> = React.memo(({ summary }) => (
  <section className="grid grid-cols-2 divide-y divide-slate-200 overflow-hidden rounded-lg border border-slate-200 bg-white sm:grid-cols-4 sm:divide-x sm:divide-y-0">
    <div className="px-4 py-3">
      <div className="text-[11px] font-medium text-slate-500">总资产</div>
      <div className="mt-1 font-mono text-base font-semibold text-slate-900">
        {formatMoney(Number(summary.total_equity))}
      </div>
    </div>
    <div className="px-4 py-3">
      <div className="text-[11px] font-medium text-slate-500">可用现金</div>
      <div className="mt-1 font-mono text-base font-semibold text-slate-900">
        {formatMoney(Number(summary.cash))}
      </div>
    </div>
    <div className="px-4 py-3">
      <div className="text-[11px] font-medium text-slate-500">当前仓位</div>
      <div className="mt-1 font-mono text-base font-semibold text-slate-900">
        {formatPct(Number(summary.position_ratio))}
      </div>
    </div>
    <div className="px-4 py-3">
      <div className="text-[11px] font-medium text-slate-500">累计盈亏</div>
      <div
        className={`mt-1 font-mono text-base font-semibold ${
          Number(summary.total_pnl) >= 0 ? "text-red-600" : "text-green-600"
        }`}
      >
        {formatMoney(Number(summary.total_pnl), true)}{" "}
        <span className="text-xs font-medium">
          ({formatPct(Number(summary.total_pnl_pct), true)})
        </span>
      </div>
    </div>
  </section>
));

export const ActionableOrdersCard: React.FC<{
  account?: AccountType;
  orders: ActionableOrderView[];
  selectedSymbol: string | null;
  isIntradayPreview: boolean;
  hasNewerRelease?: boolean;
  batchPending?: boolean;
  batchEligibleCount?: number;
  onRefreshForNewRelease?: () => void;
  onBatchConfirm?: () => void;
  onSelectSymbol: (code: string) => void;
  onOpenModal: (order: ActionableOrderView, mode: "confirm" | "skip") => void;
}> = React.memo(
  ({
    orders,
    selectedSymbol,
    isIntradayPreview,
    hasNewerRelease = false,
    batchPending = false,
    batchEligibleCount,
    onRefreshForNewRelease,
    onBatchConfirm,
    onSelectSymbol,
    onOpenModal,
  }) => {
    const orderLocked = isIntradayPreview || hasNewerRelease;
    const resolvedBatchCount = batchEligibleCount ?? getBatchEligibleOrders(orders).length;
    const showPaperBatchBtn =
      !hasNewerRelease &&
      resolvedBatchCount > 0 &&
      Boolean(onBatchConfirm);

    return (
      <section className="overflow-hidden rounded-lg border border-slate-200 bg-white">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-4 py-3">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-sm font-semibold text-slate-900">
              今日可执行建议单
              <span className="ml-1.5 font-mono text-xs font-normal text-slate-500">
                {orders.length} 笔 · 先卖后买
              </span>
            </h2>
            {hasNewerRelease && (
              <span className="inline-flex items-center gap-1 rounded bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-800 ring-1 ring-inset ring-amber-200">
                <Lock className="h-3 w-3" />
                旧版本快照已锁定
              </span>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2.5">
            {hasNewerRelease && onRefreshForNewRelease ? (
              <button
                type="button"
                onClick={onRefreshForNewRelease}
                className="inline-flex cursor-pointer items-center gap-1.5 rounded bg-amber-600 px-2.5 py-1 text-[11px] font-medium text-white transition hover:bg-amber-700"
              >
                <RefreshCw className="h-3 w-3" />
                按新版本重算
              </button>
            ) : (
              <>
                <span className="text-[11px] text-slate-400">
                  红买绿卖 · 点击标的查看止损位与推荐理由
                </span>
                {showPaperBatchBtn && (
                  <button
                    type="button"
                    onClick={onBatchConfirm}
                    disabled={isIntradayPreview || batchPending}
                    data-testid="batch-confirm-paper-btn"
                    title={
                      isIntradayPreview
                        ? "14:30 前盘中预览态已锁定，禁止入账"
                        : "按建议限价/参考价一键入账今日全部待确认建议单（先卖后买）"
                    }
                    className={`inline-flex items-center gap-1.5 rounded px-2.5 py-1 text-[11px] font-medium transition ${
                      isIntradayPreview
                        ? "cursor-not-allowed border border-slate-200 bg-slate-100 text-slate-400"
                        : "cursor-pointer bg-slate-900 text-white hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-50"
                    }`}
                  >
                    {isIntradayPreview ? (
                      <Lock className="h-3 w-3 opacity-75" />
                    ) : (
                      <CheckCheck className="h-3.5 w-3.5" />
                    )}
                    {batchPending
                      ? "入账中..."
                      : isIntradayPreview
                        ? "预览锁定"
                        : `一键全部入账 (${resolvedBatchCount} 笔)`}
                  </button>
                )}
              </>
            )}
          </div>
        </div>

        {orders.length === 0 ? (
          <div className="px-4 py-5 text-xs text-slate-500">今日暂无需要执行的调仓建议单。</div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-medium text-slate-500">
                <tr>
                  <th className="w-20 whitespace-nowrap px-4 py-2.5">方向</th>
                  <th className="px-3 py-2.5">标的</th>
                  <th className="px-3 py-2.5 text-right">评分</th>
                  <th className="px-3 py-2.5 text-right">建议限价</th>
                  <th className="px-3 py-2.5 text-right">硬止损 / 移动止盈</th>
                  <th className="px-3 py-2.5 text-right">预估金额</th>
                  <th className="px-3 py-2.5 text-right">剩余 / 建议股数</th>
                  <th className="px-4 py-2.5 text-right">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {orders.map((o) => {
                  const isBuy = o.side === "BUY";
                  const done = o.status === "filled" || o.status === "skipped";
                  const isNewPositionBuy = isBuy && (o.current_shares ?? 0) === 0;
                  const unitPrice = o.suggested_limit_price || o.ref_price || 0;
                  const displayShares =
                    !done && o.remaining_shares > 0 ? o.remaining_shares : o.suggested_shares;
                  const orderAmount =
                    unitPrice > 0 && displayShares > 0 ? unitPrice * displayShares : 0;
                  const hardStopText = o.hard_stop_price
                    ? formatPrice(o.hard_stop_price)
                    : isNewPositionBuy
                      ? "建仓后设"
                      : "—";
                  const trailingStopText = o.trailing_stop_price
                    ? formatPrice(o.trailing_stop_price)
                    : isNewPositionBuy
                      ? "建仓激活"
                      : "—";
                  const statusText =
                    o.status === "filled"
                      ? "已全部成交"
                      : o.status === "partial"
                        ? `部分成交 (${o.confirmed_shares})`
                        : o.status === "skipped"
                          ? "已跳过"
                          : "待确认";

                  return (
                    <tr
                      key={`${o.code}-${o.side}`}
                      data-testid={`order-row-${o.code}`}
                      className={`transition ${
                        selectedSymbol === o.code ? "bg-slate-100/90" : "hover:bg-slate-50/80"
                      }`}
                    >
                      <td className="whitespace-nowrap px-4 py-2.5">
                        <span
                          className={`inline-flex items-center whitespace-nowrap rounded px-2 py-0.5 text-[11px] font-semibold ${
                            isBuy
                              ? "bg-red-50 text-red-700 ring-1 ring-inset ring-red-200/80"
                              : "bg-green-50 text-green-700 ring-1 ring-inset ring-green-200/80"
                          }`}
                        >
                          {isBuy ? "买入" : "卖出"}
                        </span>
                      </td>

                      <td className="px-3 py-2.5">
                        <button
                          type="button"
                          onClick={() => onSelectSymbol(o.code)}
                          className="group inline-flex cursor-pointer items-center gap-1.5 text-left"
                        >
                          <span className="font-medium text-slate-900 group-hover:text-slate-600">
                            {o.name}
                          </span>
                          <span className="font-mono text-[11px] text-slate-400">{o.code}</span>
                          {o.protected_holding && (
                            <span className="inline-flex items-center gap-0.5 rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 ring-1 ring-inset ring-amber-200">
                              <Shield className="h-2.5 w-2.5" />
                              保护态
                            </span>
                          )}
                          <ChevronRight className="h-3 w-3 text-slate-300 transition group-hover:text-slate-500" />
                        </button>
                      </td>

                      <td className="px-3 py-2.5 text-right font-mono font-medium text-slate-800">
                        {o.score.toFixed(1)}
                      </td>

                      <td className="px-3 py-2.5 text-right font-mono font-semibold text-slate-900">
                        {formatPrice(o.suggested_limit_price || o.ref_price)}
                      </td>

                      <td className="px-3 py-2.5 text-right font-mono text-[11px] text-slate-500">
                        <span className={o.hard_stop_price ? "text-slate-700" : "text-slate-400"}>
                          {hardStopText}
                        </span>
                        <span className="mx-1 text-slate-300">/</span>
                        <span
                          className={o.trailing_stop_price ? "text-slate-700" : "text-slate-400"}
                        >
                          {trailingStopText}
                        </span>
                      </td>

                      <td
                        className={`px-3 py-2.5 text-right font-mono font-semibold ${
                          isBuy ? "text-red-600" : "text-green-700"
                        }`}
                      >
                        {formatMoney(orderAmount)}
                      </td>

                      <td className="px-3 py-2.5 text-right">
                        <div className="font-mono font-medium text-slate-900">
                          {o.remaining_shares} / {o.suggested_shares} 股
                        </div>
                        <div className="text-[11px] text-slate-400">{statusText}</div>
                      </td>

                      <td className="px-4 py-2.5 text-right">
                        <div className="inline-flex items-center justify-end gap-1.5">
                          {done ? (
                            <span className="inline-flex items-center gap-1 rounded bg-slate-100 px-2.5 py-1 text-[11px] font-medium text-slate-500">
                              <CheckCircle2 className="h-3 w-3" />
                              {o.status === "filled" ? "已入账" : "已跳过"}
                            </span>
                          ) : (
                            <>
                              <button
                                type="button"
                                onClick={() => onOpenModal(o, "confirm")}
                                data-testid={`confirm-order-btn-${o.code}`}
                                className={`inline-flex cursor-pointer items-center gap-1 rounded px-2.5 py-1.5 text-[11px] font-medium transition ${
                                  orderLocked
                                    ? "border border-slate-200 bg-slate-100 text-slate-500 hover:bg-slate-200/70"
                                    : isBuy
                                      ? "bg-red-600 text-white hover:bg-red-700"
                                      : "bg-green-600 text-white hover:bg-green-700"
                                }`}
                              >
                                {orderLocked && <Lock className="h-3 w-3 opacity-75" />}
                                {hasNewerRelease
                                  ? "需重算新版本"
                                  : isIntradayPreview
                                    ? "预览锁定"
                                    : "确认成交"}
                              </button>
                              {!orderLocked && (
                                <button
                                  type="button"
                                  onClick={() => onOpenModal(o, "skip")}
                                  data-testid={`quick-skip-btn-${o.code}`}
                                  className="cursor-pointer rounded border border-slate-200 bg-white px-2.5 py-1.5 text-[11px] font-medium text-slate-600 transition hover:bg-slate-50 hover:text-slate-900"
                                >
                                  跳过
                                </button>
                              )}
                            </>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    );
  }
);

export const CurrentHoldingsCard: React.FC<{
  holdings: HoldingView[];
  selectedSymbol: string | null;
  onSelectSymbol: (code: string) => void;
}> = React.memo(({ holdings, selectedSymbol, onSelectSymbol }) => {
  if (holdings.length === 0) {
    return (
      <section className="flex items-center justify-between rounded-lg border border-slate-200 bg-white px-4 py-3">
        <h2 className="text-sm font-semibold text-slate-900">
          当前持仓
          <span className="ml-1.5 font-mono text-xs font-normal text-slate-500">0 只</span>
        </h2>
        <span className="text-xs text-slate-400">当前空仓</span>
      </section>
    );
  }

  return (
    <section className="overflow-hidden rounded-lg border border-slate-200 bg-white">
      <div className="border-b border-slate-200 px-4 py-3">
        <h2 className="text-sm font-semibold text-slate-900">
          当前持仓
          <span className="ml-1.5 font-mono text-xs font-normal text-slate-500">
            {holdings.length} 只
          </span>
        </h2>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-left text-xs">
          <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-medium text-slate-500">
            <tr>
              <th className="px-4 py-2.5">标的</th>
              <th className="px-4 py-2.5 text-right">总股 / 可卖</th>
              <th className="px-4 py-2.5 text-right">成本 / 现价</th>
              <th className="px-4 py-2.5 text-right">浮盈亏</th>
              <th className="px-4 py-2.5 text-right">硬止损 / 移动止盈</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {holdings.map((h) => (
              <tr
                key={h.code}
                onClick={() => onSelectSymbol(h.code)}
                className={`cursor-pointer transition ${
                  selectedSymbol === h.code ? "bg-slate-100/90" : "hover:bg-slate-50/80"
                }`}
              >
                <td className="px-4 py-2.5 font-medium text-slate-900">
                  {h.name} <span className="font-mono text-[11px] text-slate-400">{h.code}</span>
                  {h.protected_holding && (
                    <span className="ml-1.5 rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 ring-1 ring-inset ring-amber-200">
                      保护态
                    </span>
                  )}
                </td>
                <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                  {h.total_shares} / {h.available_shares}
                </td>
                <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                  {formatPrice(h.avg_cost)} / {formatPrice(h.last_price)}
                </td>
                <td
                  className={`px-4 py-2.5 text-right font-mono font-semibold ${
                    h.unrealized_pnl >= 0 ? "text-red-600" : "text-green-600"
                  }`}
                >
                  {formatMoney(h.unrealized_pnl, true)} ({formatPct(h.unrealized_pnl_pct, true)})
                </td>
                <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                  {formatPrice(h.hard_stop_price)} / {formatPrice(h.trailing_stop_price)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
});

export const TopCandidatesCard: React.FC<{
  candidates: TopCandidateView[];
  selectedSymbol: string | null;
  onSelectSymbol: (code: string) => void;
}> = React.memo(({ candidates, selectedSymbol, onSelectSymbol }) => {
  if (candidates.length === 0) return null;
  return (
    <section className="overflow-hidden rounded-lg border border-slate-200 bg-white">
      <div className="border-b border-slate-200 px-4 py-3">
        <h2 className="text-sm font-semibold text-slate-900">Top {candidates.length} 观察候选</h2>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-left text-xs">
          <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-medium text-slate-500">
            <tr>
              <th className="px-4 py-2.5">标的</th>
              <th className="px-4 py-2.5 text-right">评分</th>
              <th className="px-4 py-2.5 text-right">现价 / 涨跌</th>
              <th className="px-4 py-2.5">核心理由</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {candidates.map((c) => (
              <tr
                key={c.code}
                onClick={() => onSelectSymbol(c.code)}
                className={`cursor-pointer transition ${
                  selectedSymbol === c.code ? "bg-slate-100/90" : "hover:bg-slate-50/80"
                }`}
              >
                <td className="px-4 py-2.5 font-medium text-slate-900">
                  {c.name} <span className="font-mono text-[11px] text-slate-400">{c.code}</span>
                </td>
                <td className="px-4 py-2.5 text-right font-mono font-semibold text-slate-900">
                  {c.score.toFixed(1)}
                </td>
                <td
                  className={`px-4 py-2.5 text-right font-mono ${
                    c.change_pct >= 0 ? "text-red-600" : "text-green-600"
                  }`}
                >
                  {formatPrice(c.price)} ({formatPct(c.change_pct, true)})
                </td>
                <td className="px-4 py-2.5 text-slate-600">
                  {c.reasons?.slice(0, 2).join("；") || "-"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
});
