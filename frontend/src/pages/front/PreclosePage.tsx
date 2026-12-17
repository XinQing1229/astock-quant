import React, { Suspense, lazy, useState } from "react";
import { formatAgeSeconds, formatMoney, formatPct, normalizeAccountParam } from "@/lib/format";
import { MARKET_REGIME_LABELS } from "@/constants/labels";
import { useSearchParams } from "react-router-dom";
import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query";
import { RefreshCw, AlertCircle, CheckCircle2, ChevronDown, ChevronUp } from "lucide-react";
import {
  confirmFrontTrades,
  createBatchUuid,
  fetchFrontDecision,
  type AccountType,
  type ActionableOrderView,
} from "@/api/client";
import { invalidateAccountQueries, queryKeys } from "@/api/queryKeys";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { FeedbackBanner } from "@/components/common/FeedbackBanner";
import { FrontLayout } from "@/components/front/FrontLayout";
import {
  ActionableOrdersCard,
  CurrentHoldingsCard,
  PrecloseKpiStrip,
  TopCandidatesCard,
} from "@/components/front/PrecloseSections";
import { getBatchEligibleOrders } from "@/lib/orders";
import { useFeedback } from "@/hooks/useFeedback";
import { usePrecloseRefreshJob } from "@/hooks/usePrecloseRefreshJob";
import { formatJobStageLabel } from "@/constants/labels";

const OrderConfirmModal = lazy(() =>
  import("@/components/front/OrderConfirmModal").then((m) => ({ default: m.OrderConfirmModal }))
);
const SymbolDetailDrawer = lazy(() =>
  import("@/components/front/SymbolDetailDrawer").then((m) => ({ default: m.SymbolDetailDrawer }))
);

const EMPTY_SUMMARY: Record<string, number | string> = {};

export const PreclosePage: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  const account: AccountType = normalizeAccountParam(searchParams.get("account"));

  const queryClient = useQueryClient();
  const [prevAccount, setPrevAccount] = useState<AccountType>(account);
  const [selectedSymbol, setSelectedSymbol] = useState<string | null>(null);
  const [modalState, setModalState] = useState<{
    order: ActionableOrderView;
    mode: "confirm" | "skip";
  } | null>(null);
  const [batchDialogOpen, setBatchDialogOpen] = useState<boolean>(false);
  const [batchUuid, setBatchUuid] = useState<string>("");
  const [batchSubmitting, setBatchSubmitting] = useState<boolean>(false);
  const [catchupExpanded, setCatchupExpanded] = useState<boolean>(false);
  const { feedback, showSuccess, showError, clearFeedback } = useFeedback();

  if (prevAccount !== account) {
    setPrevAccount(account);
    setSelectedSymbol(null);
    setModalState(null);
    setBatchDialogOpen(false);
    setCatchupExpanded(false);
  }

  const { activeJob, isRefreshing, refreshError, triggerRefresh } = usePrecloseRefreshJob(account);

  const { data, isLoading, isPlaceholderData, error } = useQuery({
    queryKey: queryKeys.front.decision(account, "preclose"),
    queryFn: () => fetchFrontDecision(account, "preclose"),
    placeholderData: keepPreviousData,
    retry: 1,
  });

  const summary = (data?.account_summary ?? EMPTY_SUMMARY) as Record<string, number | string>;
  const regime = (data?.market_regime ?? EMPTY_SUMMARY) as Record<
    string,
    number | string | boolean
  >;
  const ddGuard = (data?.dd_guard ?? null) as Record<string, string | number> | null;
  const isEtfRotation = data ? data.strategy_key === "etf_rotation" : true;
  const isCatchupMode = isEtfRotation && data?.auto_fill_mode === "next_open_catchup";
  const catchupSummary = data?.catchup_summary ?? null;
  const isRebalanceDay = Boolean(regime.is_rebalance_day);
  const signalTradeDate = typeof regime.trade_date === "string" ? regime.trade_date : "";
  const orders = data?.actionable_orders ?? [];
  const holdings = data?.holdings ?? [];
  const topCandidates = data?.top_candidates ?? [];
  const batchEligibleOrders = getBatchEligibleOrders(orders);

  const buildBatchDialogDescription = () => {
    const sells = batchEligibleOrders.filter((o) => o.side === "SELL");
    const buys = batchEligibleOrders.filter((o) => o.side === "BUY");
    const sellAmt = sells.reduce(
      (acc, o) => acc + o.remaining_shares * Number(o.suggested_limit_price || o.ref_price || 0),
      0
    );
    const buyAmt = buys.reduce(
      (acc, o) => acc + o.remaining_shares * Number(o.suggested_limit_price || o.ref_price || 0),
      0
    );
    const lines = [
      "将按「先卖后买」顺序，以各标的建议限价（无则取参考价）一次性入账 PAPER 模拟盘账本：",
    ];
    if (sells.length > 0) {
      lines.push(`• 卖出 ${sells.length} 笔，预估回笼 ${formatMoney(sellAmt)}`);
    }
    if (buys.length > 0) {
      lines.push(`• 买入 ${buys.length} 笔，预估支出 ${formatMoney(buyAmt)}`);
    }
    lines.push("确认后将原子写入模拟盘流水与持仓，单笔失败会自动回滚。");
    return lines.join("\n");
  };
  const batchDialogDescription = buildBatchDialogDescription();

  const handleOpenBatchDialog = () => {
    if (isPlaceholderData || batchEligibleOrders.length === 0 || batchSubmitting) return;
    setBatchUuid(createBatchUuid());
    setBatchDialogOpen(true);
  };

  const handleOpenModal = (order: ActionableOrderView, mode: "confirm" | "skip") => {
    if (isPlaceholderData) return;
    setModalState({ order, mode });
  };

  const handleCloseDrawer = () => setSelectedSymbol(null);
  const handleCloseModal = () => setModalState(null);
  const handleOrderSuccess = () => {
    void invalidateAccountQueries(queryClient, account);
  };

  const handleConfirmBatchAll = async () => {
    if (!data || isPlaceholderData || batchEligibleOrders.length === 0 || batchSubmitting) {
      return;
    }
    setBatchSubmitting(true);
    clearFeedback();
    const sellsCount = batchEligibleOrders.filter((o) => o.side === "SELL").length;
    const buysCount = batchEligibleOrders.filter((o) => o.side === "BUY").length;
    try {
      await confirmFrontTrades({
        account,
        trade_date: data.as_of_date,
        expected_active_release_id: data.release_id ?? 1,
        submission_batch_uuid: batchUuid || createBatchUuid(),
        entries: batchEligibleOrders.map((o) => ({
          code: o.code,
          side: o.side,
          shares: o.remaining_shares,
          price: Number(o.suggested_limit_price || o.ref_price),
          note: `模拟盘一键入账 (${data.version_tag || "v1"})`,
          name: o.name,
          entry_atr: 0,
        })),
      });
      setBatchDialogOpen(false);
      await invalidateAccountQueries(queryClient, account);
      showSuccess(
        `模拟盘已一键入账 ${batchEligibleOrders.length} 笔建议单（卖 ${sellsCount} 笔 / 买 ${buysCount} 笔）。`
      );
    } catch (err) {
      setBatchDialogOpen(false);
      showError(err, "批量入账失败", "一键入账失败：");
    } finally {
      setBatchSubmitting(false);
    }
  };

  return (
    <FrontLayout
      account={account}
      onAccountChange={(next) => {
        setSearchParams({ account: next });
      }}
      accountLabel={data?.account_label}
      autoFillMode={data?.auto_fill_mode}
      versionTag={data?.version_tag}
      asOfDate={data?.as_of_date}
      generatedAt={data?.generated_at}
      ageSeconds={data?.age_seconds}
      hasNewerRelease={data?.has_newer_release}
      isIntradayPreview={data?.is_intraday_preview}
      pendingCorporateActions={data?.pending_corporate_actions}
      onRefreshForNewRelease={() => void triggerRefresh()}
    >
      <FeedbackBanner feedback={feedback} onDismiss={clearFeedback} />

      {/* Page Header — directly on canvas without card wrapper */}
      <section className="flex flex-wrap items-end justify-between gap-4 border-b border-slate-200/90 pb-4">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="text-lg font-semibold tracking-tight text-slate-900">
              {isEtfRotation
                ? "ETF 双引擎决策 · 持仓与调仓建议"
                : "尾盘决策 14:30–14:55 · 持仓与调仓建议"}
            </h1>
            {isEtfRotation && data && (
              <span
                className={`inline-flex items-center rounded px-2 py-0.5 text-[11px] font-medium ring-1 ring-inset ${
                  isRebalanceDay
                    ? "bg-emerald-50 text-emerald-700 ring-emerald-200"
                    : "bg-slate-100 text-slate-600 ring-slate-200"
                }`}
              >
                {isCatchupMode
                  ? isRebalanceDay
                    ? "已生成明日开盘自动挂单"
                    : "自动追平 · 观察日"
                  : isRebalanceDay
                    ? "调仓日 · 次日开盘执行"
                    : "观察日 · Core月末 / Sat周五"}
              </span>
            )}
          </div>
          <p className="mt-1 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-xs text-slate-500">
            <span>
              行情截至{" "}
              <strong className="font-mono font-medium text-slate-800">
                {data?.as_of_date || "-"}
              </strong>
            </span>
            {isEtfRotation && signalTradeDate && signalTradeDate !== data?.as_of_date && (
              <>
                <span className="text-slate-300">/</span>
                <span>
                  信号基准{" "}
                  <strong className="font-mono font-medium text-slate-700">
                    {signalTradeDate}
                  </strong>
                </span>
              </>
            )}
            <span className="text-slate-300">/</span>
            <span>
              档位 <span className="font-mono text-slate-700">{data?.profile_name || "-"}</span>
            </span>
            <span className="text-slate-300">/</span>
            {isEtfRotation ? (
              <span>
                引擎状态{" "}
                <strong className="font-medium text-slate-800">
                  {typeof regime.summary === "string" && regime.summary ? regime.summary : "-"}
                </strong>
              </span>
            ) : (
              <span>
                大盘环境{" "}
                <strong className="font-medium text-slate-800">
                  {regime.regime
                    ? `${MARKET_REGIME_LABELS[String(regime.regime)] || String(regime.regime)} (${String(regime.regime)})`
                    : "-"}
                </strong>
              </span>
            )}
            {regime.max_total_exposure !== undefined && (
              <>
                <span className="text-slate-300">/</span>
                <span>
                  {isEtfRotation ? "目标总仓" : "总仓上限"}{" "}
                  <span className="font-mono text-slate-700">
                    {formatPct(Number(regime.max_total_exposure))}
                  </span>
                </span>
              </>
            )}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {isEtfRotation && !isCatchupMode && (
            <button
              type="button"
              onClick={() => void triggerRefresh({ forceRebalance: true })}
              disabled={isRefreshing}
              data-testid="force-rebalance-etf-btn"
              title="忽略周频/月频防抖，立即按最新收盘重算目标调仓单"
              className="inline-flex cursor-pointer items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-700 transition hover:bg-slate-50 hover:text-slate-900 disabled:opacity-60"
            >
              强制重算调仓
            </button>
          )}
          <button
            type="button"
            onClick={() => void triggerRefresh()}
            disabled={isRefreshing}
            data-testid="refresh-preclose-btn"
            className="inline-flex cursor-pointer items-center gap-2 rounded-md bg-slate-900 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-slate-800 disabled:opacity-60"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${isRefreshing ? "animate-spin" : ""}`} />
            {isCatchupMode
              ? isRefreshing
                ? "正在同步并自动追平策略..."
                : "刷新行情与信号"
              : isEtfRotation
                ? isRefreshing
                  ? "正在同步 ETF 行情与信号..."
                  : "刷新行情与信号"
                : isRefreshing
                  ? "正在计算 14:30 实时盘口..."
                  : "刷新最新 14:30 盘口"}
          </button>
        </div>
      </section>

      {/* Async SSE progress bar */}
      {isRefreshing && activeJob && (
        <section
          data-testid="refresh-progress-bar"
          className="space-y-2 rounded-md border border-slate-200 bg-white px-4 py-3"
        >
          <div className="flex items-center justify-between text-xs font-medium text-slate-700">
            <span>{formatJobStageLabel(activeJob.stage)}</span>
            <span className="font-mono">{activeJob.progress_pct ?? 0}%</span>
          </div>
          <div className="h-1.5 overflow-hidden rounded-full bg-slate-100">
            <div
              className="h-full bg-slate-900 transition-all duration-300"
              style={{ width: `${Math.max(5, activeJob.progress_pct ?? 0)}%` }}
            />
          </div>
        </section>
      )}

      {/* Refresh failure retains previous valid snapshot */}
      {refreshError && (
        <section
          data-testid="refresh-error-banner"
          className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-red-200 border-l-2 border-l-red-600 bg-red-50/80 px-4 py-3 text-xs text-red-900"
        >
          <div className="flex items-start gap-2.5">
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-red-600" />
            <div>
              <div className="font-semibold">{refreshError}</div>
              {data?.generated_at && (
                <div className="mt-0.5 text-red-700">
                  当前仍展示上一份有效快照（生成于 {formatAgeSeconds(data.age_seconds ?? 0)}
                  ），未清空页面。
                </div>
              )}
            </div>
          </div>
          <button
            type="button"
            onClick={() => void triggerRefresh()}
            className="cursor-pointer rounded bg-red-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-red-700"
          >
            重试刷新
          </button>
        </section>
      )}

      {/* ETF Catch-up summary & incomplete data alert */}
      {isCatchupMode && catchupSummary && catchupSummary.days_replayed > 0 && (
        <section
          data-testid="catchup-summary-banner"
          className="rounded-md border border-emerald-200 border-l-2 border-l-emerald-600 bg-emerald-50/70 px-4 py-3 text-xs text-emerald-950"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
              <span>
                已自动追平 <strong className="font-mono">{catchupSummary.days_replayed}</strong>{" "}
                个交易日（
                <span className="font-mono">
                  {catchupSummary.from_date} ~ {catchupSummary.to_date}
                </span>
                ），按真实开盘价自动成交{" "}
                <strong className="font-mono">{catchupSummary.trades_executed}</strong> 笔（卖{" "}
                {catchupSummary.sell_count} / 买 {catchupSummary.buy_count}）。
              </span>
            </div>
            {(catchupSummary.executed_trades?.length ?? 0) > 0 && (
              <button
                type="button"
                onClick={() => setCatchupExpanded((v) => !v)}
                className="inline-flex cursor-pointer items-center gap-1 rounded px-2 py-0.5 text-[11px] font-medium text-emerald-800 hover:bg-emerald-100/80"
              >
                {catchupExpanded ? "收起明细" : "查看成交明细"}
                {catchupExpanded ? (
                  <ChevronUp className="h-3.5 w-3.5" />
                ) : (
                  <ChevronDown className="h-3.5 w-3.5" />
                )}
              </button>
            )}
          </div>
          {catchupExpanded && (catchupSummary.executed_trades?.length ?? 0) > 0 && (
            <div className="mt-2.5 overflow-x-auto rounded border border-emerald-200/80 bg-white">
              <table className="w-full text-left text-[11px]">
                <thead className="border-b border-emerald-100 bg-emerald-50/50 text-slate-500">
                  <tr>
                    <th className="px-3 py-1.5">成交日期</th>
                    <th className="px-3 py-1.5">方向</th>
                    <th className="px-3 py-1.5">标的</th>
                    <th className="px-3 py-1.5 text-right">股数</th>
                    <th className="px-3 py-1.5 text-right">开盘成交价</th>
                    <th className="px-3 py-1.5 text-right">佣金</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 font-mono">
                  {catchupSummary.executed_trades!.map((t, idx) => (
                    <tr key={`${t.trade_date}-${t.code}-${t.side}-${idx}`}>
                      <td className="px-3 py-1.5 text-slate-600">{t.trade_date}</td>
                      <td className="px-3 py-1.5 font-sans">
                        <span
                          className={
                            t.side === "BUY"
                              ? "font-semibold text-red-600"
                              : "font-semibold text-green-700"
                          }
                        >
                          {t.side === "BUY" ? "买入" : "卖出"}
                        </span>
                      </td>
                      <td className="px-3 py-1.5 font-sans text-slate-800">
                        {t.name} <span className="font-mono text-slate-400">{t.code}</span>
                      </td>
                      <td className="px-3 py-1.5 text-right text-slate-800">{t.shares}</td>
                      <td className="px-3 py-1.5 text-right text-slate-900">
                        {Number(t.price).toFixed(3)}
                      </td>
                      <td className="px-3 py-1.5 text-right text-slate-500">
                        ¥{Number(t.fee).toFixed(2)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}

      {isCatchupMode && (catchupSummary?.incomplete_codes?.length ?? 0) > 0 && (
        <section className="rounded-md border border-amber-200 border-l-2 border-l-amber-500 bg-amber-50/70 px-3.5 py-2.5 text-xs text-amber-900">
          <strong>数据完整性保护：</strong>
          {catchupSummary!.incomplete_codes!.join("、")}{" "}
          尚未同步到最新交易日日线，已安全停留在完整日{" "}
          <span className="font-mono font-medium">{catchupSummary!.last_settled_date}</span>
          ，避免误判停牌；稍后再次点击「刷新行情与信号」即可自动补齐。
        </section>
      )}

      {/* Drawdown guard alert */}
      {ddGuard && ddGuard.active_level && ddGuard.active_level !== "NORMAL" && (
        <section className="rounded-md border border-amber-200 border-l-2 border-l-amber-500 bg-amber-50/70 px-3.5 py-2.5 text-xs text-amber-900">
          <strong>回撤风控护栏 ({String(ddGuard.active_level)})：</strong>
          {String(ddGuard.message || "")}
        </section>
      )}

      {isLoading && !data && (
        <div className="rounded-lg border border-slate-200 bg-white p-8 text-center text-xs text-slate-500">
          {isEtfRotation ? "正在加载 ETF 轮动持仓与调仓建议..." : "正在加载模拟盘持仓建议..."}
        </div>
      )}

      {error && !data && (
        <div className="rounded-lg border border-red-200 bg-white p-6 text-xs text-red-700">
          无法加载决策快照：{error instanceof Error ? error.message : "未知错误"}
        </div>
      )}

      {data && (
        <div
          className={`space-y-4 transition-opacity ${
            isPlaceholderData ? "opacity-65" : "opacity-100"
          }`}
        >
          <PrecloseKpiStrip summary={summary} />

          <ActionableOrdersCard
            account={account}
            orders={orders}
            selectedSymbol={selectedSymbol}
            isIntradayPreview={Boolean(data.is_intraday_preview)}
            isAccountSwitching={isPlaceholderData}
            isEtfRotation={isEtfRotation}
            isCatchupMode={isCatchupMode}
            isRebalanceDay={isRebalanceDay}
            hasNewerRelease={Boolean(data.has_newer_release)}
            batchPending={batchSubmitting}
            batchEligibleCount={batchEligibleOrders.length}
            onRefreshForNewRelease={() => void triggerRefresh()}
            onBatchConfirm={handleOpenBatchDialog}
            onSelectSymbol={setSelectedSymbol}
            onOpenModal={handleOpenModal}
          />

          <CurrentHoldingsCard
            holdings={holdings}
            selectedSymbol={selectedSymbol}
            isEtfRotation={isEtfRotation}
            onSelectSymbol={setSelectedSymbol}
          />

          <TopCandidatesCard
            candidates={topCandidates}
            selectedSymbol={selectedSymbol}
            onSelectSymbol={setSelectedSymbol}
          />
        </div>
      )}

      {selectedSymbol && (
        <Suspense fallback={null}>
          <SymbolDetailDrawer
            code={selectedSymbol}
            account={account}
            mode="preclose"
            isEtfRotation={isEtfRotation}
            onClose={handleCloseDrawer}
          />
        </Suspense>
      )}

      {modalState && (
        <Suspense fallback={null}>
          <OrderConfirmModal
            open
            mode={modalState.mode}
            account={account}
            tradeDate={data?.as_of_date || ""}
            releaseId={data?.release_id ?? 1}
            versionTag={data?.version_tag || "v1"}
            isIntradayPreview={Boolean(data?.is_intraday_preview)}
            hasNewerRelease={Boolean(data?.has_newer_release)}
            onRefreshForNewRelease={() => void triggerRefresh()}
            order={modalState.order}
            onClose={handleCloseModal}
            onSuccess={handleOrderSuccess}
          />
        </Suspense>
      )}

      <ConfirmDialog
        open={batchDialogOpen}
        title={`模拟盘一键全部入账（${batchEligibleOrders.length} 笔）`}
        description={batchDialogDescription}
        confirmLabel={`确认入账 (${batchEligibleOrders.length} 笔)`}
        pending={batchSubmitting}
        onConfirm={() => {
          void handleConfirmBatchAll();
        }}
        onCancel={() => setBatchDialogOpen(false)}
      />
    </FrontLayout>
  );
};
