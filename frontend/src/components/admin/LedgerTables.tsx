import React from "react";
import type { CashFlowRecord, Position, TradeRecord } from "@/api/client";

interface LedgerPositionsTableProps {
  positions: Position[];
  hardStops: Record<string, number | null | undefined>;
  hideHardStop?: boolean;
}

export const LedgerPositionsTable: React.FC<LedgerPositionsTableProps> = React.memo(
  ({ positions, hardStops, hideHardStop = false }) => (
    <section className="rounded-lg border border-slate-200 bg-white p-5">
      <h3 className="mb-3 text-sm font-bold text-slate-900">
        当前持仓明细（{positions.length} 只）
      </h3>
      <div className="overflow-x-auto">
        <table className="w-full text-left text-xs">
          <thead className="border-b border-slate-200 text-slate-500">
            <tr>
              <th className="py-2 pr-3">标的</th>
              <th className="py-2 pr-3">总股 / 可卖</th>
              <th className="py-2 pr-3">成本价</th>
              <th className="py-2 pr-3">现价</th>
              {!hideHardStop && <th className="py-2 pr-3">硬止损价</th>}
              <th className="py-2 pr-3">浮盈亏</th>
              <th className="py-2">建仓日</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {positions.map((p) => (
              <tr key={p.code} className="hover:bg-slate-50/70">
                <td className="py-2 pr-3 font-medium">
                  <span className="font-mono font-semibold">{p.code}</span> {p.name}
                </td>
                <td className="py-2 pr-3 font-mono">
                  {p.total_shares} / {p.available_shares}
                </td>
                <td className="py-2 pr-3 font-mono">¥{p.avg_cost.toFixed(3)}</td>
                <td className="py-2 pr-3 font-mono">¥{p.last_price.toFixed(3)}</td>
                {!hideHardStop && (
                  <td className="py-2 pr-3 font-mono text-amber-700">
                    {hardStops[p.code] != null ? `¥${Number(hardStops[p.code]).toFixed(3)}` : "-"}
                  </td>
                )}
                <td
                  className={`py-2 pr-3 font-mono font-semibold ${
                    p.unrealized_pnl >= 0 ? "text-red-600" : "text-green-600"
                  }`}
                >
                  {p.unrealized_pnl >= 0 ? "+" : ""}
                  {p.unrealized_pnl.toFixed(2)} ({(p.unrealized_pnl_pct * 100).toFixed(2)}%)
                </td>
                <td className="py-2 font-mono text-slate-500">{p.entry_date}</td>
              </tr>
            ))}
            {positions.length === 0 && (
              <tr>
                <td colSpan={hideHardStop ? 6 : 7} className="py-5 text-center text-slate-400">
                  当前空仓
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </section>
  )
);

interface LedgerHistoryTablesProps {
  trades: TradeRecord[];
  cashflows: CashFlowRecord[];
}

export const LedgerHistoryTables: React.FC<LedgerHistoryTablesProps> = React.memo(
  ({ trades, cashflows }) => (
    <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <h3 className="mb-3 text-sm font-bold text-slate-900">最近成交流水</h3>
        <div className="max-h-64 overflow-y-auto">
          <table className="w-full text-left text-xs">
            <thead className="sticky top-0 border-b border-slate-200 bg-white text-slate-500">
              <tr>
                <th className="py-1.5 pr-2">日期</th>
                <th className="py-1.5 pr-2">标的</th>
                <th className="py-1.5 pr-2">方向</th>
                <th className="py-1.5 pr-2">股数</th>
                <th className="py-1.5">成交价</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {trades.slice(0, 50).map((t, i) => (
                <tr key={t.id ?? i} className="hover:bg-slate-50/70">
                  <td className="py-1.5 pr-2 font-mono text-slate-500">{t.trade_date}</td>
                  <td className="py-1.5 pr-2 font-mono">{t.code}</td>
                  <td
                    className={`py-1.5 pr-2 font-semibold ${
                      t.side === "BUY" ? "text-red-600" : "text-green-600"
                    }`}
                  >
                    {t.side}
                  </td>
                  <td className="py-1.5 pr-2 font-mono">{t.shares}</td>
                  <td className="py-1.5 font-mono">¥{t.price.toFixed(3)}</td>
                </tr>
              ))}
              {trades.length === 0 && (
                <tr>
                  <td colSpan={5} className="py-5 text-center text-slate-400">
                    暂无成交流水
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>

      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <h3 className="mb-3 text-sm font-bold text-slate-900">出入金记录</h3>
        <div className="max-h-64 overflow-y-auto">
          <table className="w-full text-left text-xs">
            <thead className="sticky top-0 border-b border-slate-200 bg-white text-slate-500">
              <tr>
                <th className="py-1.5 pr-2">日期</th>
                <th className="py-1.5 pr-2">金额</th>
                <th className="py-1.5 pr-2">单位净值</th>
                <th className="py-1.5">备注</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {cashflows.slice(0, 50).map((cf, i) => (
                <tr key={cf.id ?? i} className="hover:bg-slate-50/70">
                  <td className="py-1.5 pr-2 font-mono text-slate-500">{cf.flow_date}</td>
                  <td
                    className={`py-1.5 pr-2 font-mono font-semibold ${
                      cf.amount >= 0 ? "text-red-600" : "text-green-600"
                    }`}
                  >
                    {cf.amount >= 0 ? "+" : ""}¥{cf.amount.toFixed(2)}
                  </td>
                  <td className="py-1.5 pr-2 font-mono">{(cf.unit_nav ?? 1).toFixed(4)}</td>
                  <td className="py-1.5 text-slate-600">{cf.note || "-"}</td>
                </tr>
              ))}
              {cashflows.length === 0 && (
                <tr>
                  <td colSpan={4} className="py-5 text-center text-slate-400">
                    暂无出入金记录
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  )
);
