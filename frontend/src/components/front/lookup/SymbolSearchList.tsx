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
  <section className="flex max-h-[700px] flex-col overflow-hidden rounded-lg border border-[#e5e7eb] bg-white lg:col-span-4">
    <div className="flex items-center justify-between border-b border-[#e5e7eb] bg-[#f7f7f8] px-4 py-2.5">
      <span className="text-[11px] font-medium text-[#646a73]">
        {queryInput.trim()
          ? `匹配结果（${candidates.length}）`
          : `观察池标的（${candidates.length}）`}
      </span>
      {isFetching && <span className="text-[11px] text-[#646a73]">检索中...</span>}
    </div>
    <div className="flex-1 divide-y divide-[#eff0f3] overflow-y-auto">
      {candidates.length === 0 ? (
        <div className="p-6 text-center text-xs text-[#646a73]">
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
              className={`flex w-full cursor-pointer items-center justify-between gap-2 px-4 py-3 text-left transition ${
                isSelected ? "bg-[#eceef1] text-[#111317]" : "text-[#111317] hover:bg-[#f7f7f8]"
              }`}
            >
              <div className="min-w-0">
                <div className="flex items-center gap-1.5">
                  <span className="truncate text-[13px] font-medium">{item.name}</span>
                  <span className="font-mono text-[11px] text-[#646a73]">{item.code}</span>
                  {item.is_held && (
                    <span className="rounded border border-[#e5e7eb] bg-white px-1.5 py-0.2 text-[10px] font-medium text-[#4b525c]">
                      持仓
                    </span>
                  )}
                </div>
                {(item.industry || item.suggested_limit_price != null) && (
                  <div className="mt-0.5 flex items-center gap-2 text-[11px] text-[#646a73]">
                    {item.industry && <span>{item.industry}</span>}
                    {item.suggested_limit_price != null && (
                      <span className="font-mono">
                        限价 {formatPrice(item.suggested_limit_price)}
                      </span>
                    )}
                  </div>
                )}
              </div>
              <div className="shrink-0 text-right">
                {item.score != null ? (
                  <div className="font-mono text-[13px] font-semibold text-[#111317]">
                    {item.score.toFixed(1)}
                  </div>
                ) : (
                  <div className="text-xs text-[#646a73]">-</div>
                )}
                {item.rank != null && (
                  <div className="font-mono text-[10px] text-[#646a73]">#{item.rank}</div>
                )}
              </div>
            </button>
          );
        })
      )}
    </div>
  </section>
);
