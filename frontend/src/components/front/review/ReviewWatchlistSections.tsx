import React from "react";
import type { ConditionalOrderSpec, HoldingView } from "@/api/client";
import { ORDER_KIND_LABELS } from "@/constants/labels";
import { formatPrice } from "@/lib/format";

interface ReviewWatchlistSectionsProps {
  conditionalOrders: ConditionalOrderSpec[];
  holdings: HoldingView[];
  selectedSymbol: string | null;
  onSelectSymbol: (code: string) => void;
}

export const ReviewWatchlistSections: React.FC<ReviewWatchlistSectionsProps> = ({
  conditionalOrders,
  holdings,
  selectedSymbol,
  onSelectSymbol,
}) => (
  <>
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
        <div className="px-4 py-4 text-xs text-slate-500">当前无次日条件观察单。</div>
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
                  onClick={() => onSelectSymbol(co.code)}
                  className={`cursor-pointer transition ${
                    selectedSymbol === co.code ? "bg-slate-100/90" : "hover:bg-slate-50/80"
                  }`}
                >
                  <td className="px-4 py-2.5 font-medium text-slate-900">
                    {co.name}{" "}
                    <span className="font-mono text-[11px] text-slate-400">{co.code}</span>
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
                  <td className="px-4 py-2.5 text-right font-mono text-slate-700">{co.shares}</td>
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
          <h2 className="text-sm font-semibold text-slate-900">持仓止损警戒一览</h2>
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
                  onClick={() => onSelectSymbol(h.code)}
                  className={`cursor-pointer transition ${
                    selectedSymbol === h.code ? "bg-slate-100/90" : "hover:bg-slate-50/80"
                  }`}
                >
                  <td className="px-4 py-2.5 font-medium text-slate-900">
                    {h.name} <span className="font-mono text-[11px] text-slate-400">{h.code}</span>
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
);
