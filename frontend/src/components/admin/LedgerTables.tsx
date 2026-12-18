import React from "react";
import type { CashFlowRecord, Position, TradeRecord } from "@/api/client";

interface LedgerPositionsTableProps {
  positions: Position[];
  hardStops: Record<string, number | null | undefined>;
  hideHardStop?: boolean;
}

export const LedgerPositionsTable: React.FC<LedgerPositionsTableProps> = React.memo(
  ({ positions, hardStops, hideHardStop = false }) => (
    <section className="space-y-3">
      <div className="flex items-baseline gap-2">
        <h3 className="text-sm font-semibold tracking-tight text-[#111317]">当前持仓明细</h3>
        <span className="font-mono text-xs text-[#646a73]">{positions.length} 只</span>
      </div>
      <div className="quant-table-wrap">
        <table className="quant-table min-w-[780px]">
          <thead>
            <tr>
              <th>标的</th>
              <th className="text-right">{hideHardStop ? "总份 / 可卖" : "总股 / 可卖"}</th>
              <th className="text-right">成本价</th>
              <th className="text-right">现价</th>
              {!hideHardStop && <th className="text-right">硬止损价</th>}
              <th className="text-right">浮盈亏</th>
              <th className="text-right">建仓日</th>
            </tr>
          </thead>
          <tbody>
            {positions.map((p) => (
              <tr key={p.code} className="hover:bg-[#f7f7f8]">
                <td className="font-medium text-[#111317]">
                  <span>{p.name}</span>{" "}
                  <span className="font-mono text-[11px] font-normal text-[#646a73]">{p.code}</span>
                </td>
                <td className="text-right font-mono text-[#111317]">
                  {p.total_shares.toLocaleString()} / {p.available_shares.toLocaleString()}
                </td>
                <td className="text-right font-mono text-[#111317]">¥{p.avg_cost.toFixed(3)}</td>
                <td className="text-right font-mono text-[#111317]">¥{p.last_price.toFixed(3)}</td>
                {!hideHardStop && (
                  <td className="text-right font-mono text-amber-700">
                    {hardStops[p.code] != null ? `¥${Number(hardStops[p.code]).toFixed(3)}` : "—"}
                  </td>
                )}
                <td
                  className={`text-right font-mono font-semibold ${
                    p.unrealized_pnl >= 0 ? "text-red-600" : "text-green-600"
                  }`}
                >
                  <span className="pnl-pair">
                    <span>
                      {p.unrealized_pnl >= 0 ? "+" : ""}
                      {p.unrealized_pnl.toFixed(2)}
                    </span>
                    <span className="pnl-pct">
                      ({p.unrealized_pnl_pct >= 0 ? "+" : ""}
                      {(p.unrealized_pnl_pct * 100).toFixed(2)}%)
                    </span>
                  </span>
                </td>
                <td className="text-right font-mono text-[#646a73]">{p.entry_date}</td>
              </tr>
            ))}
            {positions.length === 0 && (
              <tr>
                <td
                  colSpan={hideHardStop ? 6 : 7}
                  className="py-6 text-center text-xs text-[#646a73]"
                >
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
  isEtfRotation?: boolean;
}

export const LedgerHistoryTables: React.FC<LedgerHistoryTablesProps> = React.memo(
  ({ trades, cashflows, isEtfRotation = false }) => (
    <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
      <section className="space-y-3 lg:col-span-6">
        <h3 className="text-sm font-semibold tracking-tight text-[#111317]">最近成交流水</h3>
        <div className="quant-table-wrap max-h-72 overflow-y-auto">
          <table className="quant-table">
            <thead className="sticky top-0 z-10">
              <tr>
                <th>日期</th>
                <th>标的</th>
                <th>方向</th>
                <th className="text-right">{isEtfRotation ? "份数" : "股数"}</th>
                <th className="text-right">成交价</th>
              </tr>
            </thead>
            <tbody>
              {trades.slice(0, 50).map((t, i) => (
                <tr key={t.id ?? i} className="hover:bg-[#f7f7f8]">
                  <td className="font-mono text-[#646a73]">{t.trade_date}</td>
                  <td className="font-mono text-[#111317]">{t.code}</td>
                  <td
                    className={`font-semibold ${
                      t.side === "BUY" ? "text-red-600" : "text-green-600"
                    }`}
                  >
                    {t.side}
                  </td>
                  <td className="text-right font-mono text-[#111317]">
                    {t.shares.toLocaleString()}
                  </td>
                  <td className="text-right font-mono text-[#111317]">¥{t.price.toFixed(3)}</td>
                </tr>
              ))}
              {trades.length === 0 && (
                <tr>
                  <td colSpan={5} className="py-6 text-center text-xs text-[#646a73]">
                    暂无成交流水
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>

      <section className="space-y-3 lg:col-span-6">
        <h3 className="text-sm font-semibold tracking-tight text-[#111317]">出入金记录</h3>
        <div className="quant-table-wrap max-h-72 overflow-y-auto">
          <table className="quant-table">
            <thead className="sticky top-0 z-10">
              <tr>
                <th>日期</th>
                <th className="text-right">金额</th>
                <th className="text-right">单位净值</th>
                <th className="!pl-6">备注</th>
              </tr>
            </thead>
            <tbody>
              {cashflows.slice(0, 50).map((cf, i) => (
                <tr key={cf.id ?? i} className="hover:bg-[#f7f7f8]">
                  <td className="font-mono text-[#646a73]">{cf.flow_date}</td>
                  <td
                    className={`text-right font-mono font-semibold ${
                      cf.amount >= 0 ? "text-red-600" : "text-green-600"
                    }`}
                  >
                    {cf.amount >= 0 ? "+" : ""}¥{cf.amount.toFixed(2)}
                  </td>
                  <td className="text-right font-mono text-[#111317]">
                    {cf.unit_nav != null ? cf.unit_nav.toFixed(4) : "—"}
                  </td>
                  <td className="!pl-6 text-[#4b525c]">{cf.note || "—"}</td>
                </tr>
              ))}
              {cashflows.length === 0 && (
                <tr>
                  <td colSpan={4} className="py-6 text-center text-xs text-[#646a73]">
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
