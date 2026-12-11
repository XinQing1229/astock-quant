import React from "react";
import type { FrontSymbolSearchItemDTO } from "@/api/client";
import { formatPrice } from "@/lib/format";

interface SymbolSearchListProps {
  queryInput: string;
  candidates: FrontSymbolSearchItemDTO[];
  selectedCode: string;
  isFetching: boolean;
  onSelectSymbol: (code: string) => void;
}

export const SymbolSearchList: React.FC<SymbolSearchListProps> = ({
  queryInput,
  candidates,
  selectedCode,
  isFetching,
  onSelectSymbol,
}) => (
  <section className="flex max-h-[700px] flex-col overflow-hidden rounded-lg border border-slate-200 bg-white lg:col-span-4">
    <div className="flex items-center justify-between border-b border-slate-200 bg-slate-50/80 px-3.5 py-2.5">
      <span className="text-[11px] font-medium text-slate-600">
        {queryInput.trim()
          ? `匹配结果（${candidates.length}）`
          : `快捷选股 · 持仓与高分标的（${candidates.length}）`}
      </span>
      {isFetching && <span className="text-[11px] text-slate-400">检索中...</span>}
    </div>
    <div className="flex-1 divide-y divide-slate-100 overflow-y-auto">
      {candidates.length === 0 ? (
        <div className="p-6 text-center text-xs text-slate-400">
          未找到匹配的本地标的，可直接输入完整 6 位代码按回车查询。
        </div>
      ) : (
        candidates.map((item) => {
          const isSelected = selectedCode.toUpperCase() === item.code.toUpperCase();
          return (
            <button
              key={item.code}
              type="button"
              data-testid={`lookup-candidate-${item.code}`}
              onClick={() => onSelectSymbol(item.code)}
              className={`flex w-full cursor-pointer items-center justify-between gap-2 px-3.5 py-2.5 text-left transition ${
                isSelected ? "bg-slate-900 text-white" : "text-slate-900 hover:bg-slate-50"
              }`}
            >
              <div className="min-w-0">
                <div className="flex items-center gap-1.5">
                  <span className="truncate text-xs font-semibold">{item.name}</span>
                  <span
                    className={`font-mono text-[11px] ${
                      isSelected ? "text-slate-300" : "text-slate-400"
                    }`}
                  >
                    {item.code}
                  </span>
                  {item.is_held && (
                    <span
                      className={`rounded px-1 py-0.5 text-[10px] font-medium ${
                        isSelected ? "bg-white/20 text-white" : "bg-slate-100 text-slate-700"
                      }`}
                    >
                      持仓
                    </span>
                  )}
                </div>
                <div
                  className={`mt-0.5 flex items-center gap-2 text-[11px] ${
                    isSelected ? "text-slate-300" : "text-slate-500"
                  }`}
                >
                  {item.industry && <span>{item.industry}</span>}
                  {item.suggested_limit_price != null && (
                    <span className="font-mono">
                      限价 {formatPrice(item.suggested_limit_price)}
                    </span>
                  )}
                </div>
              </div>
              <div className="shrink-0 text-right">
                {item.score != null ? (
                  <div
                    className={`font-mono text-xs font-semibold ${
                      isSelected
                        ? "text-amber-300"
                        : item.score >= 85
                          ? "text-red-600"
                          : "text-slate-800"
                    }`}
                  >
                    {item.score.toFixed(1)}
                  </div>
                ) : (
                  <div className="text-xs text-slate-400">-</div>
                )}
                {item.rank != null && (
                  <div className="font-mono text-[10px] text-slate-400">#{item.rank}</div>
                )}
              </div>
            </button>
          );
        })
      )}
    </div>
  </section>
);
