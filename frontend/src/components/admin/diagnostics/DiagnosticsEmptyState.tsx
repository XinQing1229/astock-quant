import React from "react";
import { Search } from "lucide-react";
import type { AccountType } from "@/api/client";
import { fmtDiagPct } from "./diagnosticsChartOptions";
import type { DiagnosticsSymbolOption } from "./DiagnosticsSymbolCombobox";

interface DiagnosticsHoldingOption {
  code: string;
  name: string;
  pnlPct: number;
}

interface DiagnosticsEmptyStateProps {
  account: AccountType;
  isEtfRotation?: boolean;
  holdingOptions: DiagnosticsHoldingOption[];
  quickUniverseOptions: DiagnosticsSymbolOption[];
  isLoadingOptions: boolean;
  onSelectSymbol: (code: string) => void;
}

export const DiagnosticsEmptyState: React.FC<DiagnosticsEmptyStateProps> = ({
  isEtfRotation = false,
  holdingOptions,
  quickUniverseOptions,
  isLoadingOptions,
  onSelectSymbol,
}) => (
  <section className="space-y-5 rounded-lg border border-slate-200 bg-white p-6">
    <div className="flex items-start gap-3">
      <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-slate-100 text-slate-500">
        <Search className="h-4 w-4" />
      </div>
      <div>
        <h2 className="text-sm font-semibold text-slate-900">请选择要诊断的标的</h2>
        <p className="mt-0.5 text-xs text-slate-500">
          在上方搜索代码或名称，或点击下方快捷标签开始计算日 K 线、技术指标与信号拆解。
        </p>
      </div>
    </div>

    {holdingOptions.length > 0 && (
      <div className="space-y-2">
        <div className="text-[11px] font-medium text-slate-500">
          模拟盘当前持仓（{holdingOptions.length}）
        </div>
        <div className="flex flex-wrap gap-2">
          {holdingOptions.map((item) => (
            <button
              key={item.code}
              type="button"
              onClick={() => onSelectSymbol(item.code)}
              className="inline-flex items-center gap-1.5 rounded-md border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs text-slate-800 transition-colors hover:border-slate-400 hover:bg-white"
            >
              <span className="font-mono font-semibold text-slate-900">{item.code}</span>
              <span>{item.name}</span>
              {typeof item.pnlPct === "number" && (
                <span
                  className={`font-mono text-[11px] font-medium ${
                    item.pnlPct >= 0 ? "text-red-600" : "text-green-600"
                  }`}
                >
                  {fmtDiagPct(item.pnlPct)}
                </span>
              )}
            </button>
          ))}
        </div>
      </div>
    )}

    {quickUniverseOptions.length > 0 && (
      <div className="space-y-2">
        <div className="text-[11px] font-medium text-slate-500">
          {isEtfRotation ? "ETF 标的池快捷入口" : "股票池快捷入口"}
        </div>
        <div className="flex flex-wrap gap-2">
          {quickUniverseOptions.map((opt) => (
            <button
              key={opt.code}
              type="button"
              onClick={() => onSelectSymbol(opt.code)}
              className="inline-flex items-center gap-1.5 rounded-md border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-700 transition-colors hover:border-slate-400 hover:bg-slate-50 hover:text-slate-900"
            >
              <span className="font-mono font-medium text-slate-900">{opt.code}</span>
              <span>{opt.name}</span>
            </button>
          ))}
        </div>
      </div>
    )}

    {holdingOptions.length === 0 && quickUniverseOptions.length === 0 && isLoadingOptions && (
      <div className="text-xs text-slate-400">正在加载快捷标的列表...</div>
    )}
  </section>
);
