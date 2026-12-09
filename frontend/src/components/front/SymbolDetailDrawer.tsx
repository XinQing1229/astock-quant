import React from "react";
import { useQuery } from "@tanstack/react-query";
import { X, Shield, AlertCircle } from "lucide-react";
import {
  fetchFrontSymbolDetail,
  type AccountType,
  type DecisionMode,
} from "../../api/client";
import { formatPct, formatPrice } from "../../theme/chartTokens";

interface SymbolDetailDrawerProps {
  code: string | null;
  account: AccountType;
  mode: DecisionMode;
  onClose: () => void;
}

const FACTOR_LABELS: Record<string, string> = {
  trend_quality: "趋势质量",
  tail_stability: "尾部稳定",
  volume_price_alpha: "量价 Alpha",
  pullback_control: "回撤控制",
};

export const SymbolDetailDrawer: React.FC<SymbolDetailDrawerProps> = ({
  code,
  account,
  mode,
  onClose,
}) => {
  const { data, isLoading, error } = useQuery({
    queryKey: ["front-symbol-detail", code, account, mode],
    queryFn: () => fetchFrontSymbolDetail(code!, account, mode),
    enabled: Boolean(code),
  });

  if (!code) return null;

  return (
    <div
      data-testid="symbol-detail-drawer"
      className="fixed inset-y-0 right-0 z-40 w-full max-w-md bg-white shadow-2xl border-l border-slate-200 flex flex-col"
    >
      <div className="px-5 py-4 border-b border-slate-200 flex items-center justify-between bg-slate-50">
        <div>
          <div className="text-xs text-slate-500 font-mono">{code}</div>
          <h3 className="text-base font-bold text-slate-900">
            {data?.name || "标的诊断详情"}
          </h3>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="p-1.5 rounded-lg hover:bg-slate-200 text-slate-600 cursor-pointer"
          aria-label="关闭详情"
        >
          <X className="w-5 h-5" />
        </button>
      </div>

      <div className="p-5 overflow-y-auto flex-1 space-y-5 text-sm">
        {isLoading && <div className="text-slate-500">正在加载标的止损位与因子详情...</div>}
        {error && (
          <div className="rounded-lg bg-red-50 border border-red-200 p-3 text-red-700 text-xs">
            加载失败：{error instanceof Error ? error.message : "未知错误"}
          </div>
        )}
        {data && (
          <>
            <div className="flex items-center justify-between">
              <div>
                <div className="text-2xl font-bold text-slate-900">
                  ¥{formatPrice(data.price)}
                </div>
                <div
                  className={`text-xs font-medium ${
                    data.change_pct >= 0 ? "text-red-600" : "text-green-600"
                  }`}
                >
                  日涨跌 {formatPct(data.change_pct, true)} · 综合评分 {data.score.toFixed(1)}
                </div>
              </div>
              <div className="flex items-center gap-1.5">
                {data.protected_holding && (
                  <span className="inline-flex items-center gap-1 px-2 py-1 rounded-md bg-amber-100 text-amber-800 text-xs font-semibold">
                    <Shield className="w-3.5 h-3.5" />
                    脱池保护态
                  </span>
                )}
                <span
                  className={`px-2.5 py-1 rounded-md text-xs font-bold ${
                    data.action === "BUY"
                      ? "bg-red-100 text-red-700"
                      : data.action === "SELL"
                        ? "bg-green-100 text-green-700"
                        : "bg-slate-100 text-slate-700"
                  }`}
                >
                  {data.action}
                </span>
              </div>
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div className="rounded-xl border border-slate-200 p-3">
                <div className="text-xs text-slate-500">硬止损价</div>
                <div className="text-base font-bold text-green-700 mt-0.5">
                  {formatPrice(data.hard_stop_price)}
                </div>
              </div>
              <div className="rounded-xl border border-slate-200 p-3">
                <div className="text-xs text-slate-500">移动止盈价</div>
                <div className="text-base font-bold text-amber-700 mt-0.5">
                  {formatPrice(data.trailing_stop_price)}
                </div>
              </div>
              <div className="rounded-xl border border-slate-200 p-3">
                <div className="text-xs text-slate-500">临界买入触发价</div>
                <div className="text-base font-bold text-red-600 mt-0.5">
                  {formatPrice(data.next_buy_trigger_price)}
                </div>
              </div>
              <div className="rounded-xl border border-slate-200 p-3">
                <div className="text-xs text-slate-500">临界止损触发价</div>
                <div className="text-base font-bold text-green-600 mt-0.5">
                  {formatPrice(data.next_sell_trigger_price)}
                </div>
              </div>
            </div>

            {data.component_scores && Object.keys(data.component_scores).length > 0 && (
              <div className="space-y-2">
                <h4 className="font-semibold text-slate-800">4 维因子贡献分</h4>
                <div className="space-y-2">
                  {Object.entries(data.component_scores).map(([k, v]) => (
                    <div key={k} className="space-y-1">
                      <div className="flex justify-between text-xs">
                        <span className="text-slate-600">{FACTOR_LABELS[k] || k}</span>
                        <span className="font-mono font-semibold">{Number(v).toFixed(1)}</span>
                      </div>
                      <div className="h-2 rounded-full bg-slate-100 overflow-hidden">
                        <div
                          className="h-full rounded-full bg-slate-700"
                          style={{ width: `${Math.max(0, Math.min(100, Number(v)))}%` }}
                        />
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            )}

            {data.reasons && data.reasons.length > 0 && (
              <div className="space-y-1.5">
                <h4 className="font-semibold text-slate-800">推荐理由</h4>
                <ul className="list-disc pl-5 space-y-1 text-xs text-slate-700">
                  {data.reasons.map((r, i) => (
                    <li key={i}>{r}</li>
                  ))}
                </ul>
              </div>
            )}

            {data.block_reasons && data.block_reasons.length > 0 && (
              <div className="rounded-xl bg-red-50 border border-red-200 p-3 space-y-1">
                <div className="flex items-center gap-1.5 text-xs font-bold text-red-800">
                  <AlertCircle className="w-4 h-4" />
                  风控阻断理由
                </div>
                <ul className="list-disc pl-5 space-y-0.5 text-xs text-red-700">
                  {data.block_reasons.map((r, i) => (
                    <li key={i}>{r}</li>
                  ))}
                </ul>
              </div>
            )}
          </>
        )}
      </div>
    </div>
  );
};
