import React from "react";
import { formatPct } from "@/lib/format";
import { formatPrice } from "@/lib/format";
import { Link } from "react-router-dom";
import { AlertCircle, AlertTriangle, LineChart, RefreshCw, Shield } from "lucide-react";
import type { AccountType, FrontSymbolDetailDTO } from "@/api/client";
import { FACTOR_LABELS } from "@/constants/labels";
import { getStrategyCapabilities } from "@/constants/strategyCapabilities";

const ACTION_BADGE_STYLES: Record<string, string> = {
  BUY: "bg-red-50 text-red-700 ring-1 ring-inset ring-red-200/80",
  SELL: "bg-green-50 text-green-700 ring-1 ring-inset ring-green-200/80",
  HOLD: "bg-slate-100 text-slate-700 ring-1 ring-inset ring-slate-200",
  WAIT: "bg-slate-100 text-slate-600 ring-1 ring-inset ring-slate-200",
};

const ACTION_LABELS: Record<string, string> = {
  BUY: "建议买入",
  SELL: "建议卖出",
  HOLD: "继续持有",
  WAIT: "观望等待",
};

interface SymbolDetailPanelProps {
  detail: FrontSymbolDetailDTO;
  account: AccountType;
  isEtfRotation?: boolean;
  isFetching: boolean;
  onRefreshLiveQuote: () => void;
}

export const SymbolDetailPanel: React.FC<SymbolDetailPanelProps> = ({
  detail,
  account,
  isEtfRotation = true,
  isFetching,
  onRefreshLiveQuote,
}) => {
  const scoreTone =
    detail.score >= 85 ? "text-red-600" : detail.score >= 65 ? "text-amber-600" : "text-slate-700";

  return (
    <div data-testid="symbol-lookup-result" className="space-y-6">
      {/* Primary Flattened Summary Panel — single border, internal hairline bands */}
      <div className="overflow-hidden rounded-lg border border-[#e5e7eb] bg-white">
        {/* Band 1: Identity, Price & Score */}
        <div className="flex flex-wrap items-start justify-between gap-4 p-5">
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-lg font-semibold tracking-tight text-[#111317]">{detail.name}</h2>
              <span className="font-mono text-xs text-[#646a73]">{detail.code}</span>
              {detail.industry && (
                <span className="text-xs text-[#646a73]">· {detail.industry}</span>
              )}
              <span className="inline-flex items-center gap-1.5 text-[11px] text-[#4b525c]">
                <span
                  className={`h-1.5 w-1.5 rounded-full ${
                    detail.in_watchlist ? "bg-green-600" : "bg-[#d1d5db]"
                  }`}
                />
                {detail.in_watchlist
                  ? getStrategyCapabilities(isEtfRotation).poolInLabel
                  : getStrategyCapabilities(isEtfRotation).poolOutLabel}
              </span>
              {detail.protected_holding && (
                <span className="inline-flex items-center gap-1 rounded border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-[11px] font-medium text-amber-800">
                  <Shield className="h-3 w-3" />
                  脱池保护态
                </span>
              )}
            </div>
            <div className="mt-2.5 flex flex-wrap items-baseline gap-3">
              <span className="font-mono text-2xl font-semibold tracking-tight text-[#111317]">
                ¥{formatPrice(detail.price)}
              </span>
              <span
                className={`font-mono text-sm font-semibold ${
                  detail.change_pct >= 0 ? "text-red-600" : "text-green-600"
                }`}
              >
                {formatPct(detail.change_pct, true)}
              </span>
              {detail.as_of_date && (
                <span className="font-mono text-[11px] text-[#646a73]">{detail.as_of_date}</span>
              )}
            </div>
          </div>

          <div className="flex flex-col items-end gap-2.5">
            <div className="flex items-center gap-2">
              <span
                className={`rounded px-2.5 py-1 text-[11px] font-semibold ${
                  ACTION_BADGE_STYLES[detail.action] ||
                  "bg-[#f7f7f8] text-[#4b525c] ring-1 ring-inset ring-[#e5e7eb]"
                }`}
              >
                {ACTION_LABELS[detail.action] || detail.action} ({detail.action})
              </span>
              <button
                type="button"
                onClick={onRefreshLiveQuote}
                disabled={isFetching}
                data-testid="refresh-live-quote-btn"
                className="inline-flex h-7 cursor-pointer items-center gap-1.5 rounded-md border border-[#e5e7eb] bg-white px-2.5 text-[11px] font-medium text-[#111317] transition hover:border-[#d1d5db] hover:bg-[#f7f7f8] disabled:opacity-50"
              >
                <RefreshCw className={`h-3 w-3 ${isFetching ? "animate-spin" : ""}`} />
                {getStrategyCapabilities(isEtfRotation).refreshQuoteLabel}
              </button>
            </div>
            <div className="flex items-baseline gap-2.5">
              <div className="text-right">
                <span className="mr-1.5 text-[11px] text-[#646a73]">综合评分</span>
                <span className={`font-mono text-xl font-semibold ${scoreTone}`}>
                  {detail.score.toFixed(1)}
                </span>
              </div>
              {detail.rank != null && detail.universe_size ? (
                <span className="font-mono text-[11px] text-[#646a73]">
                  #{detail.rank} / {detail.universe_size}
                </span>
              ) : null}
            </div>
          </div>
        </div>

        {/* Band 2: Flat Limit Price & Order Book Band */}
        <div className="grid grid-cols-1 gap-4 border-t border-[#e5e7eb] bg-[#f7f7f8] px-5 py-4 sm:grid-cols-3">
          <div>
            <div className="text-[11px] font-medium text-[#646a73]">建议限价</div>
            <div className="mt-1 font-mono text-lg font-semibold text-[#111317]">
              {detail.suggested_limit_price != null
                ? `¥${formatPrice(detail.suggested_limit_price)}`
                : "—"}
            </div>
          </div>
          <div className="space-y-1.5 text-xs">
            <div className="flex items-center justify-between text-[#646a73]">
              <span>买入建议限价</span>
              <span className="font-mono font-semibold text-red-600">
                {detail.buy_limit_price != null ? `¥${formatPrice(detail.buy_limit_price)}` : "—"}
              </span>
            </div>
            <div className="flex items-center justify-between text-[#646a73]">
              <span>卖出建议限价</span>
              <span className="font-mono font-semibold text-green-600">
                {detail.sell_limit_price != null ? `¥${formatPrice(detail.sell_limit_price)}` : "—"}
              </span>
            </div>
          </div>
          <div className="space-y-1.5 text-xs">
            <div className="flex items-center justify-between text-[#646a73]">
              <span>L1 买一 / 卖一</span>
              <span className="font-mono text-[#111317]">
                {detail.bid1_price != null || detail.ask1_price != null
                  ? `${formatPrice(detail.bid1_price)} / ${formatPrice(detail.ask1_price)}`
                  : "未拉取实时盘口"}
              </span>
            </div>
            <div className="flex items-center justify-between text-[#646a73]">
              <span>盘口点差</span>
              <span className="font-mono text-[#111317]">
                {detail.spread_bps != null ? `${detail.spread_bps.toFixed(1)} bps` : "—"}
              </span>
            </div>
          </div>
        </div>

        {/* Band 3: Flat 4-Column Risk Stops or ETF Position/Rank Strip */}
        {isEtfRotation ? (
          <div className="grid grid-cols-2 divide-y divide-slate-200 border-t border-slate-200 sm:grid-cols-4 sm:divide-x sm:divide-y-0">
            <div className="px-4 py-3">
              <div className="text-[11px] text-slate-500">观察池排名</div>
              <div className="mt-1 font-mono text-sm font-semibold text-slate-900">
                {detail.rank != null && detail.universe_size
                  ? `#${detail.rank} / ${detail.universe_size}`
                  : detail.in_watchlist
                    ? "池内"
                    : "池外"}
              </div>
            </div>
            <div className="px-4 py-3">
              <div className="text-[11px] text-slate-500">目标仓位权重</div>
              <div className="mt-1 font-mono text-sm font-semibold text-slate-900">
                {detail.target_weight != null ? formatPct(detail.target_weight) : "—"}
              </div>
            </div>
            <div className="px-4 py-3">
              <div className="text-[11px] text-slate-500">当前持仓</div>
              <div className="mt-1 font-mono text-sm font-semibold text-slate-900">
                {(detail.position_shares ?? 0) > 0 ? `${detail.position_shares} 股` : "未持仓"}
              </div>
            </div>
            <div className="px-4 py-3">
              <div className="text-[11px] text-slate-500">建议调仓</div>
              <div className="mt-1 font-mono text-sm font-semibold text-slate-900">
                {(detail.suggested_shares ?? 0) > 0 && detail.order_side
                  ? `${detail.order_side === "BUY" ? "买入" : "卖出"} ${detail.suggested_shares} 股`
                  : "保持观望"}
              </div>
            </div>
          </div>
        ) : (
          <div className="grid grid-cols-2 divide-y divide-slate-200 border-t border-slate-200 sm:grid-cols-4 sm:divide-x sm:divide-y-0">
            <div className="px-4 py-3">
              <div className="text-[11px] text-slate-500">硬止损价</div>
              <div
                className={`mt-1 font-mono ${
                  detail.hard_stop_price && detail.hard_stop_price > 0
                    ? "text-sm font-semibold text-green-700"
                    : "text-xs text-slate-400"
                }`}
              >
                {detail.hard_stop_price && detail.hard_stop_price > 0
                  ? formatPrice(detail.hard_stop_price)
                  : "建仓后设置"}
              </div>
            </div>
            <div className="px-4 py-3">
              <div className="text-[11px] text-slate-500">移动止盈价</div>
              <div
                className={`mt-1 font-mono ${
                  detail.trailing_stop_price && detail.trailing_stop_price > 0
                    ? "text-sm font-semibold text-amber-700"
                    : "text-xs text-slate-400"
                }`}
              >
                {detail.trailing_stop_price && detail.trailing_stop_price > 0
                  ? formatPrice(detail.trailing_stop_price)
                  : "盈利后激活"}
              </div>
            </div>
            <div className="px-4 py-3">
              <div className="text-[11px] text-slate-500">临界买入触发价</div>
              <div
                className={`mt-1 font-mono ${
                  detail.next_buy_trigger_price
                    ? "text-sm font-semibold text-red-600"
                    : "text-xs text-slate-300"
                }`}
              >
                {detail.next_buy_trigger_price ? formatPrice(detail.next_buy_trigger_price) : "—"}
              </div>
            </div>
            <div className="px-4 py-3">
              <div className="text-[11px] text-slate-500">临界止损触发价</div>
              <div
                className={`mt-1 font-mono ${
                  detail.next_sell_trigger_price && detail.next_sell_trigger_price > 0
                    ? "text-sm font-semibold text-green-600"
                    : "text-xs text-slate-300"
                }`}
              >
                {detail.next_sell_trigger_price && detail.next_sell_trigger_price > 0
                  ? formatPrice(detail.next_sell_trigger_price)
                  : "—"}
              </div>
            </div>
          </div>
        )}

        {/* Band 4: Position & Order Footer Strip */}
        {((detail.position_shares ?? 0) > 0 || (detail.suggested_shares ?? 0) > 0) && (
          <div className="flex flex-wrap items-center justify-between gap-3 border-t border-slate-200 bg-slate-50/50 px-5 py-2.5 text-xs">
            {(detail.position_shares ?? 0) > 0 ? (
              <div className="flex flex-wrap items-center gap-4">
                <span className="font-medium text-slate-800">
                  当前持仓：{detail.position_shares} 股（可用 {detail.available_shares} 股）
                </span>
                {detail.avg_cost != null && (
                  <span className="text-slate-500">
                    成本价{" "}
                    <strong className="font-mono text-slate-800">
                      ¥{formatPrice(detail.avg_cost)}
                    </strong>
                  </span>
                )}
                {detail.unrealized_pnl_pct != null && (
                  <span
                    className={`font-mono font-semibold ${
                      detail.unrealized_pnl_pct >= 0 ? "text-red-600" : "text-green-600"
                    }`}
                  >
                    浮盈亏 {formatPct(detail.unrealized_pnl_pct, true)}
                  </span>
                )}
              </div>
            ) : (
              <span className="text-slate-500">当前账本未持有该标的</span>
            )}
            {(detail.suggested_shares ?? 0) > 0 && detail.order_side && (
              <span className="font-medium text-slate-800">
                今日建议：{detail.order_side === "BUY" ? "买入" : "卖出"}{" "}
                <span className="font-mono font-semibold">{detail.suggested_shares}</span> 股
                {detail.target_weight != null && (
                  <span className="text-slate-500">
                    （目标仓位 <span className="font-mono">{formatPct(detail.target_weight)}</span>
                    ）
                  </span>
                )}
              </span>
            )}
          </div>
        )}
      </div>

      {/* Factor Breakdown & Reasons */}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <div className="space-y-3 rounded-lg border border-[#e5e7eb] bg-white p-5">
          <h3 className="text-xs font-semibold text-[#111317]">
            {detail.component_scores && Object.keys(detail.component_scores).length > 0
              ? `${Object.keys(detail.component_scores).length} 维因子贡献分`
              : "多维因子贡献分"}
          </h3>
          {detail.component_scores && Object.keys(detail.component_scores).length > 0 ? (
            <div className="space-y-3">
              {Object.entries(detail.component_scores).map(([k, v]) => (
                <div key={k} className="grid grid-cols-[100px_1fr_44px] items-center gap-3 text-xs">
                  <span className="truncate text-[#4b525c]">{FACTOR_LABELS[k] || k}</span>
                  <div className="h-[5px] overflow-hidden rounded-full bg-[#eceef1]">
                    <div
                      className="h-full rounded-full bg-[#111317]"
                      style={{
                        width: `${Math.max(0, Math.min(100, Number(v)))}%`,
                      }}
                    />
                  </div>
                  <span className="text-right font-mono font-semibold text-[#111317]">
                    {Number(v).toFixed(1)}
                  </span>
                </div>
              ))}
            </div>
          ) : (
            <div className="text-xs text-[#646a73]">暂无因子拆解数据</div>
          )}
        </div>

        <div className="space-y-3 rounded-lg border border-[#e5e7eb] bg-white p-5">
          <div className="flex items-center justify-between">
            <h3 className="text-xs font-semibold text-[#111317]">信号理由与风控提示</h3>
            <Link
              to={`/admin/diagnostics?code=${encodeURIComponent(detail.code)}&account=${account}`}
              className="inline-flex items-center gap-1 text-xs font-medium text-[#4b525c] hover:text-[#111317]"
            >
              <LineChart className="h-3.5 w-3.5" />
              查看完整 K 线 →
            </Link>
          </div>

          {detail.reasons && detail.reasons.length > 0 && (
            <ul className="list-disc space-y-1.5 pl-4 text-xs text-[#4b525c]">
              {detail.reasons.map((r, idx) => (
                <li key={idx}>{r}</li>
              ))}
            </ul>
          )}

          {detail.block_reasons && detail.block_reasons.length > 0 && (
            <div className="space-y-1 rounded-md border border-red-200 bg-red-50/70 p-3">
              <div className="flex items-center gap-1.5 text-xs font-semibold text-red-800">
                <AlertCircle className="h-3.5 w-3.5" />
                风控阻断理由
              </div>
              <ul className="list-disc space-y-0.5 pl-4 text-xs text-red-700">
                {detail.block_reasons.map((r, idx) => (
                  <li key={idx}>{r}</li>
                ))}
              </ul>
            </div>
          )}

          {detail.warnings && detail.warnings.length > 0 && (
            <div className="space-y-1 rounded-md border border-amber-200 bg-amber-50/70 p-3">
              <div className="flex items-center gap-1.5 text-xs font-semibold text-amber-800">
                <AlertTriangle className="h-3.5 w-3.5" />
                盘口与风控提醒
              </div>
              <ul className="list-disc space-y-0.5 pl-4 text-xs text-amber-800">
                {detail.warnings.map((w, idx) => (
                  <li key={idx}>{w}</li>
                ))}
              </ul>
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
