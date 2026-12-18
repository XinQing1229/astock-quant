import React from "react";
import type { EtfPoolOverviewItem, EtfPoolOverviewView, EtfPoolStatus } from "@/api/client";
import { formatPct, formatPrice } from "@/lib/format";

const STATUS_STYLE: Record<EtfPoolStatus, { pill: string; dot: string }> = {
  buy: {
    pill: "border-red-200 bg-red-50 text-red-600 font-semibold",
    dot: "bg-red-600",
  },
  sell: {
    pill: "border-green-200 bg-green-50 text-green-600 font-semibold",
    dot: "bg-green-600",
  },
  hold: {
    pill: "border-[#111317] bg-[#111317] text-white font-semibold",
    dot: "bg-green-400",
  },
  watch: {
    pill: "border-[#d1d5db] bg-white text-[#111317] font-medium",
    dot: "bg-[#111317]",
  },
  warn: {
    pill: "border-amber-200 bg-amber-50 text-amber-700 font-medium",
    dot: "bg-amber-600",
  },
  muted: {
    pill: "border-[#e5e7eb] bg-[#f7f7f8] text-[#646a73] font-medium",
    dot: "bg-slate-300",
  },
};

function renderStatusPill(status: EtfPoolStatus, label: string) {
  const st = STATUS_STYLE[status] ?? STATUS_STYLE.muted;
  return (
    <span
      className={`inline-flex items-center gap-1.5 whitespace-nowrap rounded-full border px-2.5 py-0.5 text-[11px] ${st.pill}`}
    >
      <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${st.dot}`} />
      {label}
    </span>
  );
}

function isDimStatus(status: EtfPoolStatus): boolean {
  return status === "warn" || status === "muted";
}

function getPriceChangeClass(chg: number): string {
  if (chg > 0) return "text-red-600";
  if (chg < 0) return "text-green-600";
  return "text-[#646a73]";
}

export const EtfPoolOverviewCard: React.FC<{
  overview: EtfPoolOverviewView;
  selectedSymbol: string | null;
  onSelectSymbol: (code: string) => void;
}> = ({ overview, selectedSymbol, onSelectSymbol }) => {
  const coreRows: EtfPoolOverviewItem[] = overview.core ?? [];
  const satRows: EtfPoolOverviewItem[] = overview.satellite ?? [];
  const totalCount = overview.total_count ?? coreRows.length + satRows.length;

  if (totalCount === 0) return null;

  return (
    <section className="space-y-3">
      <div className="flex items-baseline gap-2">
        <h2 className="text-sm font-semibold tracking-tight text-[#111317]">
          ETF 池
        </h2>
        <span className="font-mono text-xs text-[#646a73]">{totalCount} 只</span>
      </div>

      <div className="space-y-[18px]">
        {coreRows.length > 0 && (
          <div className="space-y-2">
            <div className="flex items-center gap-2">
              <span className="inline-flex items-center justify-center rounded border border-[#d1d5db] bg-[#f3f4f6] px-1.5 py-0.5 text-[10px] font-semibold tracking-[0.01em] text-[#111317]">
                Core
              </span>
              <span className="text-[13px] font-semibold text-[#111317]">底仓池</span>
              <span className="font-mono text-[11px] text-[#646a73]">{coreRows.length} 只</span>
            </div>

            <div className="quant-table-wrap">
              <table className="quant-table min-w-[860px] table-fixed">
                <colgroup>
                  <col style={{ width: "17%" }} />
                  <col style={{ width: "13%" }} />
                  <col style={{ width: "11%" }} />
                  <col style={{ width: "10%" }} />
                  <col style={{ width: "17%" }} />
                  <col style={{ width: "32%" }} />
                </colgroup>
                <thead>
                  <tr>
                    <th>标的</th>
                    <th>状态</th>
                    <th className="text-right">目标权重</th>
                    <th className="text-right">溢价率</th>
                    <th className="text-right">现价 / 涨跌</th>
                    <th className="!pl-6">说明</th>
                  </tr>
                </thead>
                <tbody>
                  {coreRows.map((item) => {
                    const dim = isDimStatus(item.status);
                    const selected = selectedSymbol === item.code;
                    const prem = item.premium_rate;
                    const premClass =
                      typeof prem === "number" && Number.isFinite(prem)
                        ? prem > 0.03
                          ? "text-red-600"
                          : prem < 0
                            ? "text-green-600"
                            : ""
                        : "text-[#646a73]";
                    const tgtW =
                      typeof item.target_weight_pct === "number" &&
                      Number.isFinite(item.target_weight_pct)
                        ? `${item.target_weight_pct.toFixed(1)}%`
                        : "0.0%";

                    return (
                      <tr
                        key={item.code}
                        tabIndex={0}
                        aria-selected={selected}
                        onClick={() => onSelectSymbol(item.code)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter" || e.key === " ") {
                            e.preventDefault();
                            onSelectSymbol(item.code);
                          }
                        }}
                        className={`cursor-pointer focus:outline-none focus-visible:bg-[#f3f4f6] ${
                          selected ? "bg-[#eceef1]" : "hover:bg-[#f7f7f8]"
                        }`}
                      >
                        <td
                          className={`truncate font-medium ${
                            dim ? "text-[#4b525c]" : "text-[#111317]"
                          }`}
                        >
                          {item.name}
                        </td>
                        <td>{renderStatusPill(item.status, item.status_label)}</td>
                        <td
                          className={`text-right font-mono ${
                            dim ? "font-normal text-[#646a73]" : "font-semibold text-[#111317]"
                          }`}
                        >
                          {tgtW}
                        </td>
                        <td className={`text-right font-mono ${premClass}`}>
                          {typeof prem === "number" && Number.isFinite(prem)
                            ? formatPct(prem, true)
                            : "—"}
                        </td>
                        <td
                          className={`text-right font-mono ${getPriceChangeClass(item.change_pct)}`}
                        >
                          <span className="pnl-pair">
                            <span>{formatPrice(item.price)}</span>
                            <span className="pnl-pct">({formatPct(item.change_pct, true)})</span>
                          </span>
                        </td>
                        <td
                          className={`!pl-6 text-xs ${
                            dim ? "text-[#646a73]" : "text-[#4b525c]"
                          }`}
                        >
                          {item.reason}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>
        )}

        {satRows.length > 0 && (
          <div className="space-y-2">
            <div className="flex items-center gap-2">
              <span className="inline-flex items-center justify-center rounded border border-[#e5e7eb] bg-[#f7f7f8] px-1.5 py-0.5 text-[10px] font-semibold tracking-[0.01em] text-[#4b525c]">
                Sat
              </span>
              <span className="text-[13px] font-semibold text-[#111317]">轮动池</span>
              <span className="font-mono text-[11px] text-[#646a73]">{satRows.length} 只</span>
            </div>

            <div className="quant-table-wrap">
              <table className="quant-table min-w-[860px] table-fixed">
                <colgroup>
                  <col style={{ width: "17%" }} />
                  <col style={{ width: "13%" }} />
                  <col style={{ width: "11%" }} />
                  <col style={{ width: "17%" }} />
                  <col style={{ width: "42%" }} />
                </colgroup>
                <thead>
                  <tr>
                    <th>标的</th>
                    <th>状态</th>
                    <th className="text-right">动量 Z</th>
                    <th className="text-right">现价 / 涨跌</th>
                    <th className="!pl-6">说明</th>
                  </tr>
                </thead>
                <tbody>
                  {satRows.map((item) => {
                    const dim = isDimStatus(item.status);
                    const selected = selectedSymbol === item.code;
                    const zText =
                      typeof item.sat_zscore === "number" && Number.isFinite(item.sat_zscore)
                        ? `${item.sat_zscore >= 0 ? "+" : ""}${item.sat_zscore.toFixed(2)}`
                        : "—";

                    return (
                      <tr
                        key={item.code}
                        tabIndex={0}
                        aria-selected={selected}
                        onClick={() => onSelectSymbol(item.code)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter" || e.key === " ") {
                            e.preventDefault();
                            onSelectSymbol(item.code);
                          }
                        }}
                        className={`cursor-pointer focus:outline-none focus-visible:bg-[#f3f4f6] ${
                          selected ? "bg-[#eceef1]" : "hover:bg-[#f7f7f8]"
                        }`}
                      >
                        <td
                          className={`truncate font-medium ${
                            dim ? "text-[#4b525c]" : "text-[#111317]"
                          }`}
                        >
                          {item.name}
                        </td>
                        <td>{renderStatusPill(item.status, item.status_label)}</td>
                        <td
                          className={`text-right font-mono ${
                            dim ? "font-normal text-[#646a73]" : "font-semibold text-[#111317]"
                          }`}
                        >
                          {zText}
                        </td>
                        <td
                          className={`text-right font-mono ${getPriceChangeClass(item.change_pct)}`}
                        >
                          <span className="pnl-pair">
                            <span>{formatPrice(item.price)}</span>
                            <span className="pnl-pct">({formatPct(item.change_pct, true)})</span>
                          </span>
                        </td>
                        <td
                          className={`!pl-6 text-xs ${
                            dim ? "text-[#646a73]" : "text-[#4b525c]"
                          }`}
                        >
                          {item.reason}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </div>
    </section>
  );
};
