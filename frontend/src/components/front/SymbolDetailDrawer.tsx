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
        className="fixed inset-0 bg-[#111317]/28 transition-opacity"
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
        className="relative z-10 flex h-full w-full max-w-[440px] flex-col border-l border-[#e5e7eb] bg-white shadow-[0_18px_44px_-14px_rgba(17,19,23,0.16)] focus:outline-none"
      >
        <div className="flex items-center justify-between border-b border-[#e5e7eb] bg-white px-5 py-4">
          <div>
            <div className="font-mono text-[11px] text-[#646a73]">{code}</div>
            <h3 className="mt-0.5 text-base font-semibold tracking-tight text-[#111317]">
              {data?.name || "标的诊断详情"}
            </h3>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="cursor-pointer rounded-md p-1.5 text-[#646a73] transition hover:bg-[#f7f7f8] hover:text-[#111317]"
            aria-label="关闭详情"
          >
            <X className="h-4 w-4" />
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
                <div className="space-y-1.5 border-y border-[#e5e7eb] py-3">
                  <div className="flex items-center justify-between">
                    <span className="text-xs text-[#646a73]">建议限价</span>
                    <span className="font-mono text-base font-semibold text-[#111317]">
                      ¥{formatPrice(data.suggested_limit_price)}
                    </span>
                  </div>
                  {(data.buy_limit_price != null || data.sell_limit_price != null) && (
                    <div className="flex items-center justify-between text-xs text-[#646a73]">
                      <span>买 / 卖限价</span>
                      <span className="font-mono text-[#111317]">
                        {formatPrice(data.buy_limit_price)} / {formatPrice(data.sell_limit_price)}
                      </span>
                    </div>
                  )}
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
                <div className="space-y-2.5">
                  <h4 className="text-xs font-semibold text-[#111317]">
                    {Object.keys(data.component_scores).length} 维因子贡献分
                  </h4>
                  <div className="space-y-2.5">
                    {Object.entries(data.component_scores).map(([k, v]) => (
                      <div
                        key={k}
                        className="grid grid-cols-[96px_1fr_40px] items-center gap-3 text-xs"
                      >
                        <span className="truncate text-[#4b525c]">{FACTOR_LABELS[k] || k}</span>
                        <div className="h-[5px] overflow-hidden rounded-full bg-[#eceef1]">
                          <div
                            className="h-full rounded-full bg-[#111317]"
                            style={{ width: `${Math.max(0, Math.min(100, Number(v)))}%` }}
                          />
                        </div>
                        <span className="text-right font-mono font-semibold text-[#111317]">
                          {Number(v).toFixed(1)}
                        </span>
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

        <div className="flex items-center justify-between border-t border-[#e5e7eb] bg-white px-5 py-3.5">
          <Link
            to={`/admin/diagnostics?code=${encodeURIComponent(code)}&account=${account}`}
            onClick={onClose}
            className="inline-flex h-8 w-full items-center justify-center gap-1.5 rounded-md bg-[#111317] px-3 text-xs font-medium text-white transition hover:bg-[#262a33]"
          >
            <LineChart className="h-3.5 w-3.5" />
            前往诊断工作台查看完整 K 线 →
          </Link>
        </div>
      </div>
    </div>
  );

  return typeof document !== "undefined"
    ? createPortal(drawerContent, document.body)
    : drawerContent;
};
