import React from "react";
import { formatPct } from "@/lib/format";
import { formatPrice } from "@/lib/format";
import { createPortal } from "react-dom";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { X, Shield, AlertCircle, LineChart } from "lucide-react";
import { fetchFrontSymbolDetail, type AccountType, type DecisionMode } from "@/api/client";
import { queryKeys } from "@/api/queryKeys";
import { useModalBehavior } from "@/hooks/useModalBehavior";
import { FACTOR_LABELS } from "@/constants/labels";
import { getStrategyCapabilities } from "@/constants/strategyCapabilities";

interface SymbolDetailDrawerProps {
  code: string | null;
  account: AccountType;
  mode: DecisionMode;
  isEtfRotation?: boolean;
  onClose: () => void;
}

export const SymbolDetailDrawer: React.FC<SymbolDetailDrawerProps> = ({
  code,
  account,
  mode,
  isEtfRotation = true,
  onClose,
}) => {
  const { data, isLoading, error } = useQuery({
    queryKey: queryKeys.front.symbolDetail(code ?? "", account, mode, "snapshot"),
    queryFn: ({ signal }) => fetchFrontSymbolDetail(code!, account, mode, signal),
    enabled: Boolean(code),
    staleTime: 60_000,
  });

  const drawerRef = React.useRef<HTMLDivElement | null>(null);
  useModalBehavior(Boolean(code), onClose, false, drawerRef);

  if (!code) return null;

  const drawerContent = (
    <div className="fixed inset-0 z-50 flex justify-end">
      <div
        className="fixed inset-0 bg-slate-900/25 transition-opacity"
        onClick={onClose}
        aria-hidden="true"
      />
      <div
        ref={drawerRef}
        tabIndex={-1}
        data-testid="symbol-detail-drawer"
        role="dialog"
        aria-modal="true"
        aria-label={data?.name ? `${data.name} 标的诊断详情` : "标的诊断详情"}
        className="relative z-10 h-full w-full max-w-md bg-white shadow-2xl border-l border-slate-200 flex flex-col focus:outline-none"
      >
        <div className="px-5 py-4 border-b border-slate-200 flex items-center justify-between bg-slate-50">
          <div>
            <div className="text-xs text-slate-500 font-mono">{code}</div>
            <h3 className="text-base font-bold text-slate-900">{data?.name || "标的诊断详情"}</h3>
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
          {isLoading && (
            <div className="text-slate-500">
              {getStrategyCapabilities(isEtfRotation).drawerLoadingText}
            </div>
          )}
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

              {data.suggested_limit_price != null && (
                <div className="rounded-xl border border-sky-200 bg-sky-50/70 p-3 space-y-1.5">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-sky-900">建议限价</span>
                    <span className="text-lg font-bold font-mono text-sky-900">
                      ¥{formatPrice(data.suggested_limit_price)}
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-sky-800">
                    <span>{data.limit_price_note || "参考最新价估算"}</span>
                    {(data.buy_limit_price != null || data.sell_limit_price != null) && (
                      <span className="font-mono">
                        买 {formatPrice(data.buy_limit_price)} / 卖{" "}
                        {formatPrice(data.sell_limit_price)}
                      </span>
                    )}
                  </div>
                </div>
              )}

              {isEtfRotation ? (
                <div className="grid grid-cols-2 gap-3">
                  <div className="rounded-xl border border-slate-200 p-3">
                    <div className="text-xs text-slate-500">观察池排名</div>
                    <div className="text-base font-bold font-mono text-slate-900 mt-0.5">
                      {data.rank != null && data.universe_size
                        ? `#${data.rank} / ${data.universe_size}`
                        : data.in_watchlist
                          ? "池内标的"
                          : "池外标的"}
                    </div>
                  </div>
                  <div className="rounded-xl border border-slate-200 p-3">
                    <div className="text-xs text-slate-500">目标仓位权重</div>
                    <div className="text-base font-bold font-mono text-slate-900 mt-0.5">
                      {data.target_weight != null ? formatPct(data.target_weight) : "—"}
                    </div>
                  </div>
                  <div className="rounded-xl border border-slate-200 p-3">
                    <div className="text-xs text-slate-500">当前持仓</div>
                    <div className="text-base font-bold font-mono text-slate-900 mt-0.5">
                      {(data.position_shares ?? 0) > 0 ? `${data.position_shares} 股` : "未持仓"}
                    </div>
                  </div>
                  <div className="rounded-xl border border-slate-200 p-3">
                    <div className="text-xs text-slate-500">建议调仓</div>
                    <div className="text-base font-bold font-mono text-slate-900 mt-0.5">
                      {(data.suggested_shares ?? 0) > 0 && data.order_side
                        ? `${data.order_side === "BUY" ? "买入" : "卖出"} ${data.suggested_shares} 股`
                        : "保持观望"}
                    </div>
                  </div>
                </div>
              ) : (
                <div className="grid grid-cols-2 gap-3">
                  <div className="rounded-xl border border-slate-200 p-3">
                    <div className="text-xs text-slate-500">硬止损价</div>
                    {data.hard_stop_price && data.hard_stop_price > 0 ? (
                      <div className="text-base font-bold text-green-700 mt-0.5">
                        {formatPrice(data.hard_stop_price)}
                      </div>
                    ) : (
                      <div className="text-xs font-medium text-slate-500 mt-1">
                        {data.action === "BUY" ? "建仓后按成本设置" : "未持仓 / 暂无"}
                      </div>
                    )}
                  </div>
                  <div className="rounded-xl border border-slate-200 p-3">
                    <div className="text-xs text-slate-500">移动止盈价</div>
                    {data.trailing_stop_price && data.trailing_stop_price > 0 ? (
                      <div className="text-base font-bold text-amber-700 mt-0.5">
                        {formatPrice(data.trailing_stop_price)}
                      </div>
                    ) : (
                      <div className="text-xs font-medium text-slate-500 mt-1">
                        {data.action === "BUY" ? "建仓盈利后激活" : "未触发移动止盈"}
                      </div>
                    )}
                  </div>
                  <div className="rounded-xl border border-slate-200 p-3">
                    <div className="text-xs text-slate-500">临界买入触发价</div>
                    <div className="text-base font-bold text-red-600 mt-0.5">
                      {formatPrice(data.next_buy_trigger_price)}
                    </div>
                  </div>
                  <div className="rounded-xl border border-slate-200 p-3">
                    <div className="text-xs text-slate-500">临界止损触发价</div>
                    {data.next_sell_trigger_price && data.next_sell_trigger_price > 0 ? (
                      <div className="text-base font-bold text-green-600 mt-0.5">
                        {formatPrice(data.next_sell_trigger_price)}
                      </div>
                    ) : (
                      <div className="text-xs font-medium text-slate-500 mt-1">
                        {data.action === "BUY" ? "建仓后生效" : "暂无触发价"}
                      </div>
                    )}
                  </div>
                </div>
              )}

              {data.component_scores && Object.keys(data.component_scores).length > 0 && (
                <div className="space-y-2">
                  <h4 className="font-semibold text-slate-800">
                    {Object.keys(data.component_scores).length} 维因子贡献分
                  </h4>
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

        <div className="px-5 py-3 border-t border-slate-200 bg-slate-50 flex items-center justify-between">
          <Link
            to={`/admin/diagnostics?code=${encodeURIComponent(code)}&account=${account}`}
            onClick={onClose}
            className="inline-flex items-center gap-1.5 text-xs font-semibold text-sky-700 hover:text-sky-900 transition"
          >
            <LineChart className="w-4 h-4" />
            前往诊断工作台查看完整 K 线与技术指标 →
          </Link>
        </div>
      </div>
    </div>
  );

  return typeof document !== "undefined"
    ? createPortal(drawerContent, document.body)
    : drawerContent;
};
