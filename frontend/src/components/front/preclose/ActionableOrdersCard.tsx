import React from "react";
import {
  ChevronRight,
  Shield,
  CheckCircle2,
  CheckCheck,
  Clock,
  Lock,
  RefreshCw,
} from "lucide-react";
import type { AccountType, ActionableOrderView } from "@/api/client";
import { formatMoney, formatPrice } from "@/lib/format";
import { getBatchEligibleOrders } from "@/lib/orders";
import { getStrategyCapabilities } from "@/constants/strategyCapabilities";
import { renderEtfEngineAndPremiumCell } from "./etfHelpers";

export const ActionableOrdersCard: React.FC<{
  account?: AccountType;
  orders: ActionableOrderView[];
  selectedSymbol: string | null;
  isIntradayPreview: boolean;
  isAccountSwitching?: boolean;
  isEtfRotation?: boolean;
  isCatchupMode?: boolean;
  isRebalanceDay?: boolean;
  hasNewerRelease?: boolean;
  batchPending?: boolean;
  batchEligibleCount?: number;
  onRefreshForNewRelease?: () => void;
  onBatchConfirm?: () => void;
  onSelectSymbol: (code: string) => void;
  onOpenModal: (order: ActionableOrderView, mode: "confirm" | "skip") => void;
}> = ({
  orders,
  selectedSymbol,
  isIntradayPreview,
  isAccountSwitching = false,
  isEtfRotation = false,
  isCatchupMode = false,
  isRebalanceDay = true,
  hasNewerRelease = false,
  batchPending = false,
  batchEligibleCount,
  onRefreshForNewRelease,
  onBatchConfirm,
  onSelectSymbol,
  onOpenModal,
}) => {
  const orderLocked = isIntradayPreview || hasNewerRelease || isAccountSwitching;
  const resolvedBatchCount = batchEligibleCount ?? getBatchEligibleOrders(orders).length;
  const showPaperBatchBtn =
    !isCatchupMode && !hasNewerRelease && resolvedBatchCount > 0 && Boolean(onBatchConfirm);

  return (
    <section className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-baseline gap-2">
          <h2 className="text-sm font-semibold tracking-tight text-[#111317]">
            {isCatchupMode ? "待下一交易日开盘自动执行" : "今日可执行建议单"}
          </h2>
          <span className="font-mono text-xs text-[#646a73]">{orders.length} 笔</span>
          {hasNewerRelease && (
            <span className="inline-flex items-center gap-1 rounded border border-amber-200 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-800">
              <Lock className="h-3 w-3" />
              旧版本快照已锁定
            </span>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {hasNewerRelease && onRefreshForNewRelease ? (
            <button
              type="button"
              onClick={onRefreshForNewRelease}
              disabled={isAccountSwitching}
              className="inline-flex h-7 cursor-pointer items-center gap-1.5 rounded-md border border-amber-300 bg-amber-50 px-2.5 text-[11px] font-medium text-amber-900 transition hover:bg-amber-100 disabled:cursor-not-allowed disabled:opacity-50"
            >
              <RefreshCw className="h-3 w-3" />
              按新版本重算
            </button>
          ) : (
            showPaperBatchBtn && (
              <button
                type="button"
                onClick={onBatchConfirm}
                disabled={isIntradayPreview || isAccountSwitching || batchPending}
                data-testid="batch-confirm-paper-btn"
                title={
                  isAccountSwitching
                    ? "正在切换模拟盘账号，请稍候"
                    : isIntradayPreview
                      ? "盘中实时预览态已锁定，禁止入账"
                      : "按建议限价/参考价一键入账今日全部待确认建议单（先卖后买）"
                }
                className={`inline-flex h-7 items-center gap-1.5 rounded-md px-2.5 text-[11px] font-medium transition ${
                  isIntradayPreview || isAccountSwitching
                    ? "cursor-not-allowed border border-[#e5e7eb] bg-[#f7f7f8] text-[#646a73]"
                    : "cursor-pointer bg-[#111317] text-white hover:bg-[#262a33] disabled:cursor-not-allowed disabled:opacity-50"
                }`}
              >
                {isIntradayPreview || isAccountSwitching ? (
                  <Lock className="h-3 w-3 opacity-75" />
                ) : (
                  <CheckCheck className="h-3.5 w-3.5" />
                )}
                {isAccountSwitching
                  ? "切换账本中..."
                  : batchPending
                    ? "入账中..."
                    : isIntradayPreview
                      ? "预览锁定"
                      : `一键全部入账 (${resolvedBatchCount} 笔)`}
              </button>
            )
          )}
        </div>
      </div>

      {orders.length === 0 ? (
        <div className="rounded-lg border border-[#e5e7eb] bg-white px-5 py-4 text-xs text-[#646a73]">
          {isCatchupMode
            ? "当前持仓已自动追平至最新完整交易日，暂无待开盘执行挂单。"
            : isEtfRotation
              ? isRebalanceDay
                ? "当前持仓已与最新目标权重对齐，暂无需要执行的调仓单。"
                : "当前为非调仓观察日，暂无常规调仓单。"
              : "今日暂无需要执行的调仓建议单。"}
        </div>
      ) : (
        <div className="quant-table-wrap">
          <table className="quant-table min-w-[1040px] table-fixed">
            <colgroup>
              <col style={{ width: "7%" }} />
              <col style={{ width: "18%" }} />
              <col style={{ width: "7%" }} />
              <col style={{ width: "9%" }} />
              <col style={{ width: "19%" }} />
              <col style={{ width: "12%" }} />
              <col style={{ width: "14%" }} />
              <col style={{ width: "14%" }} />
            </colgroup>
            <thead>
              <tr>
                <th>方向</th>
                <th>标的</th>
                <th className="text-right">评分</th>
                <th className="text-right">建议限价</th>
                <th className="text-right">
                  {getStrategyCapabilities(isEtfRotation).riskColumnHeader}
                </th>
                <th className="text-right">预估金额</th>
                <th className="text-right">剩余 / 建议股数</th>
                <th className="text-right">操作</th>
              </tr>
            </thead>
            <tbody>
              {orders.map((o) => {
                const isBuy = o.side === "BUY";
                const done = o.status === "filled" || o.status === "skipped";
                const isNewPositionBuy = isBuy && (o.current_shares ?? 0) === 0;
                const unitPrice = o.suggested_limit_price || o.ref_price || 0;
                const displayShares =
                  !done && o.remaining_shares > 0 ? o.remaining_shares : o.suggested_shares;
                const orderAmount =
                  unitPrice > 0 && displayShares > 0 ? unitPrice * displayShares : 0;
                const hardStopText = o.hard_stop_price
                  ? formatPrice(o.hard_stop_price)
                  : isNewPositionBuy
                    ? "建仓后设"
                    : "—";
                const trailingStopText = o.trailing_stop_price
                  ? formatPrice(o.trailing_stop_price)
                  : isNewPositionBuy
                    ? "建仓激活"
                    : "—";

                return (
                  <tr
                    key={`${o.code}-${o.side}`}
                    data-testid={`order-row-${o.code}`}
                    className={selectedSymbol === o.code ? "bg-[#eceef1]" : "hover:bg-[#f7f7f8]"}
                  >
                    <td className="whitespace-nowrap">
                      <span
                        className={`inline-flex min-w-[40px] items-center justify-center whitespace-nowrap rounded border px-1.5 py-0.5 text-[11px] font-semibold ${
                          isBuy
                            ? "border-red-200/80 bg-red-50 text-red-700"
                            : "border-green-200/80 bg-green-50 text-green-700"
                        }`}
                      >
                        {isBuy ? "买入" : "卖出"}
                      </span>
                    </td>

                    <td className="truncate">
                      <button
                        type="button"
                        onClick={() => onSelectSymbol(o.code)}
                        className="group inline-flex max-w-full cursor-pointer items-center gap-1.5 text-left"
                      >
                        <span className="truncate font-medium text-[#111317] group-hover:text-[#4b525c]">
                          {o.name}
                        </span>
                        <span className="shrink-0 font-mono text-[11px] text-[#646a73]">
                          {o.code}
                        </span>
                        {o.protected_holding && (
                          <span className="inline-flex shrink-0 items-center gap-0.5 rounded border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-800">
                            <Shield className="h-2.5 w-2.5" />
                            保护态
                          </span>
                        )}
                        <ChevronRight className="h-3 w-3 shrink-0 text-[#d1d5db] transition group-hover:translate-x-0.5 group-hover:text-[#4b525c]" />
                      </button>
                    </td>

                    <td className="text-right font-mono text-[#111317]">{o.score.toFixed(1)}</td>

                    <td className="text-right font-mono font-semibold text-[#111317]">
                      {formatPrice(o.suggested_limit_price || o.ref_price)}
                    </td>

                    <td className="text-right font-mono text-xs text-[#646a73]">
                      {isEtfRotation ? (
                        renderEtfEngineAndPremiumCell(
                          o.engine_type,
                          o.engine_label,
                          o.target_weight,
                          o.etf_premium_rate
                        )
                      ) : (
                        <>
                          <span className={o.hard_stop_price ? "text-[#111317]" : "text-[#646a73]"}>
                            {hardStopText}
                          </span>
                          <span className="mx-1 text-[#d1d5db]">/</span>
                          <span
                            className={o.trailing_stop_price ? "text-[#111317]" : "text-[#646a73]"}
                          >
                            {trailingStopText}
                          </span>
                        </>
                      )}
                    </td>

                    <td
                      className={`text-right font-mono font-semibold ${
                        isBuy ? "text-red-600" : "text-green-600"
                      }`}
                    >
                      {formatMoney(orderAmount)}
                    </td>

                    <td className="text-right font-mono font-medium text-[#111317]">
                      {o.remaining_shares.toLocaleString()} / {o.suggested_shares.toLocaleString()}{" "}
                      股
                    </td>

                    <td className="text-right">
                      <div className="inline-flex items-center justify-end gap-1.5">
                        {isCatchupMode ? (
                          <span
                            title="无需手动确认，下一交易日收盘后刷新自动按真实开盘价 ± 4bps 成交"
                            className="inline-flex items-center gap-1 rounded border border-[#e5e7eb] bg-[#f7f7f8] px-2.5 py-1 text-[11px] font-medium text-[#4b525c]"
                          >
                            <Clock className="h-3 w-3 text-[#646a73]" />
                            待开盘自动执行
                          </span>
                        ) : done ? (
                          <span className="inline-flex items-center gap-1 text-xs text-[#646a73]">
                            <CheckCircle2 className="h-3.5 w-3.5" />
                            {o.status === "filled" ? "已入账" : "已跳过"}
                          </span>
                        ) : (
                          <>
                            <button
                              type="button"
                              disabled={isAccountSwitching}
                              onClick={() => onOpenModal(o, "confirm")}
                              data-testid={`confirm-order-btn-${o.code}`}
                              className={`inline-flex h-7 items-center gap-1 rounded-md px-2.5 text-[11px] font-medium transition ${
                                isAccountSwitching
                                  ? "cursor-not-allowed border border-[#e5e7eb] bg-[#f7f7f8] text-[#646a73]"
                                  : orderLocked
                                    ? "cursor-pointer border border-[#e5e7eb] bg-[#f7f7f8] text-[#4b525c] hover:bg-[#eceef1]"
                                    : "cursor-pointer border border-[#e5e7eb] bg-white text-[#111317] hover:border-[#d1d5db] hover:bg-[#f7f7f8]"
                              }`}
                            >
                              {orderLocked && <Lock className="h-3 w-3 opacity-75" />}
                              {isAccountSwitching
                                ? "切换中..."
                                : hasNewerRelease
                                  ? "需重算新版本"
                                  : isIntradayPreview
                                    ? "预览锁定"
                                    : "确认成交"}
                            </button>
                            {!orderLocked && (
                              <button
                                type="button"
                                onClick={() => onOpenModal(o, "skip")}
                                data-testid={`quick-skip-btn-${o.code}`}
                                className="inline-flex h-7 cursor-pointer items-center rounded-md px-2 text-[11px] font-medium text-[#4b525c] transition hover:bg-[#f7f7f8] hover:text-[#111317]"
                              >
                                跳过
                              </button>
                            )}
                          </>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
};
