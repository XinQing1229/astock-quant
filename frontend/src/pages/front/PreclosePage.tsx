import React, { Suspense, lazy, useCallback, useMemo, useState } from "react";
import { formatAgeSeconds, formatMoney, formatPct, normalizeAccountParam } from "@/lib/format";
import { MARKET_REGIME_LABELS } from "@/constants/labels";
import { useSearchParams } from "react-router-dom";
import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query";
import { RefreshCw, AlertCircle } from "lucide-react";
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
import { JOB_STAGE_LABELS } from "@/constants/labels";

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
  const [selectedSymbol, setSelectedSymbol] = useState<string | null>(null);
  const [modalState, setModalState] = useState<{
    order: ActionableOrderView;
    mode: "confirm" | "skip";
  } | null>(null);
  const [batchDialogOpen, setBatchDialogOpen] = useState<boolean>(false);
  const [batchUuid, setBatchUuid] = useState<string>("");
  const [batchSubmitting, setBatchSubmitting] = useState<boolean>(false);
  const { feedback, showSuccess, showError, clearFeedback } = useFeedback();

  const { activeJob, isRefreshing, refreshError, triggerRefresh } = usePrecloseRefreshJob(account);

  const { data, isLoading, isPlaceholderData, error } = useQuery({
    queryKey: queryKeys.front.decision(account, "preclose"),
    queryFn: ({ signal }) => fetchFrontDecision(account, "preclose", signal),
    placeholderData: keepPreviousData,
    retry: 1,
  });

  const summary = (data?.account_summary ?? EMPTY_SUMMARY) as Record<string, number | string>;
  const regime = (data?.market_regime ?? EMPTY_SUMMARY) as Record<string, number | string>;
  const ddGuard = (data?.dd_guard ?? null) as Record<string, string | number> | null;
  const orders = useMemo(() => data?.actionable_orders ?? [], [data?.actionable_orders]);
  const holdings = useMemo(() => data?.holdings ?? [], [data?.holdings]);
  const topCandidates = useMemo(() => data?.top_candidates ?? [], [data?.top_candidates]);

  const batchEligibleOrders = useMemo(() => getBatchEligibleOrders(orders), [orders]);

  const batchDialogDescription = useMemo(() => {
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
  }, [batchEligibleOrders]);

  const handleOpenBatchDialog = useCallback(() => {
    if (batchEligibleOrders.length === 0 || batchSubmitting) return;
    setBatchUuid(createBatchUuid());
    setBatchDialogOpen(true);
  }, [batchEligibleOrders.length, batchSubmitting]);

  const handleOpenModal = useCallback(
    (order: ActionableOrderView, mode: "confirm" | "skip") => {
      setModalState({ order, mode });
    },
    []
  );

  const handleCloseDrawer = useCallback(() => setSelectedSymbol(null), []);
  const handleCloseModal = useCallback(() => setModalState(null), []);
  const handleOrderSuccess = useCallback(() => {
    void invalidateAccountQueries(queryClient, account);
  }, [queryClient, account]);

  const handleConfirmBatchAll = async () => {
    if (!data || batchEligibleOrders.length === 0 || batchSubmitting) {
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
        setBatchDialogOpen(false);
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
      onRefreshForNewRelease={triggerRefresh}
    >
      <FeedbackBanner feedback={feedback} onDismiss={clearFeedback} />

      {/* Page Header — directly on canvas without card wrapper */}
      <section className="flex flex-wrap items-end justify-between gap-4 border-b border-slate-200/90 pb-4">
        <div>
          <h1 className="text-lg font-semibold tracking-tight text-slate-900">
            尾盘决策 14:30–14:55 · 持仓与调仓建议
          </h1>
          <p className="mt-1 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-xs text-slate-500">
            <span>
              行情截至{" "}
              <strong className="font-mono font-medium text-slate-800">
                {data?.as_of_date || "-"}
              </strong>
            </span>
            <span className="text-slate-300">/</span>
            <span>
              档位 <span className="font-mono text-slate-700">{data?.profile_name || "-"}</span>
            </span>
            <span className="text-slate-300">/</span>
            <span>
              大盘环境{" "}
              <strong className="font-medium text-slate-800">
                {regime.regime
                  ? `${MARKET_REGIME_LABELS[String(regime.regime)] || String(regime.regime)} (${String(regime.regime)})`
                  : "-"}
              </strong>
            </span>
            {regime.max_total_exposure !== undefined && (
              <>
                <span className="text-slate-300">/</span>
                <span>
                  总仓上限{" "}
                  <span className="font-mono text-slate-700">
                    {formatPct(Number(regime.max_total_exposure))}
                  </span>
                </span>
              </>
            )}
          </p>
        </div>

        <button
          type="button"
          onClick={triggerRefresh}
          disabled={isRefreshing}
          data-testid="refresh-preclose-btn"
          className="inline-flex cursor-pointer items-center gap-2 rounded-md bg-slate-900 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-slate-800 disabled:opacity-60"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${isRefreshing ? "animate-spin" : ""}`} />
          {isRefreshing ? "正在计算 14:30 实时盘口..." : "刷新最新 14:30 盘口"}
        </button>
      </section>

      {/* Async SSE progress bar */}
      {isRefreshing && activeJob && (
        <section
          data-testid="refresh-progress-bar"
          className="space-y-2 rounded-md border border-slate-200 bg-white px-4 py-3"
        >
          <div className="flex items-center justify-between text-xs font-medium text-slate-700">
            <span>
              {JOB_STAGE_LABELS[activeJob.stage || "running"] || activeJob.stage || "执行中"}
            </span>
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
            onClick={triggerRefresh}
            className="cursor-pointer rounded bg-red-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-red-700"
          >
            重试刷新
          </button>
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
          正在加载模拟盘 14:30 持仓建议...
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
            hasNewerRelease={Boolean(data.has_newer_release)}
            batchPending={batchSubmitting}
            batchEligibleCount={batchEligibleOrders.length}
            onRefreshForNewRelease={triggerRefresh}
            onBatchConfirm={handleOpenBatchDialog}
            onSelectSymbol={setSelectedSymbol}
            onOpenModal={handleOpenModal}
          />

          <CurrentHoldingsCard
            holdings={holdings}
            selectedSymbol={selectedSymbol}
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
            onRefreshForNewRelease={triggerRefresh}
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
