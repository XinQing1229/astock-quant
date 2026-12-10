import React, { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { RefreshCw, AlertCircle } from "lucide-react";
import {
  fetchFrontDecision,
  type AccountType,
  type ActionableOrderView,
} from "@/api/client";
import { FrontLayout } from "@/components/front/FrontLayout";
import { OrderConfirmModal } from "@/components/front/OrderConfirmModal";
import {
  ActionableOrdersCard,
  CurrentHoldingsCard,
  PrecloseKpiStrip,
  TopCandidatesCard,
} from "@/components/front/PrecloseSections";
import { SymbolDetailDrawer } from "@/components/front/SymbolDetailDrawer";
import { usePrecloseRefreshJob } from "@/hooks/usePrecloseRefreshJob";
import {
  JOB_STAGE_LABELS,
  MARKET_REGIME_LABELS,
  formatAgeSeconds,
  formatPct,
} from "@/theme/chartTokens";

export const PreclosePage: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  const account: AccountType =
    searchParams.get("account") === "live" ? "live" : "paper";

  const queryClient = useQueryClient();
  const [selectedSymbol, setSelectedSymbol] = useState<string | null>(null);
  const [modalState, setModalState] = useState<{
    order: ActionableOrderView;
    mode: "confirm" | "skip";
  } | null>(null);

  const { activeJob, isRefreshing, refreshError, triggerRefresh } =
    usePrecloseRefreshJob(account);

  const { data, isLoading, error } = useQuery({
    queryKey: ["front-decision", account, "preclose"],
    queryFn: ({ signal }) => fetchFrontDecision(account, "preclose", signal),
    retry: 1,
  });

  const summary = (data?.account_summary ?? {}) as Record<string, number | string>;
  const regime = (data?.market_regime ?? {}) as Record<string, number | string>;
  const ddGuard = (data?.dd_guard ?? null) as Record<string, string | number> | null;

  return (
    <FrontLayout
      account={account}
      onAccountChange={(next) => setSearchParams({ account: next })}
      versionTag={data?.version_tag}
      asOfDate={data?.as_of_date}
      generatedAt={data?.generated_at}
      ageSeconds={data?.age_seconds}
      hasNewerRelease={data?.has_newer_release}
      isIntradayPreview={data?.is_intraday_preview}
      pendingCorporateActions={data?.pending_corporate_actions}
      onRefreshForNewRelease={triggerRefresh}
    >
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
                  当前仍展示上一份有效快照（生成于 {formatAgeSeconds(data.age_seconds ?? 0)}），未清空页面。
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
          正在加载 {account === "live" ? "实盘" : "模拟盘"} 14:30 持仓建议...
        </div>
      )}

      {error && !data && (
        <div className="rounded-lg border border-red-200 bg-white p-6 text-xs text-red-700">
          无法加载决策快照：{error instanceof Error ? error.message : "未知错误"}
        </div>
      )}

      {data && (
        <>
          <PrecloseKpiStrip summary={summary} />

          <ActionableOrdersCard
            orders={data.actionable_orders ?? []}
            selectedSymbol={selectedSymbol}
            isIntradayPreview={Boolean(data.is_intraday_preview)}
            hasNewerRelease={Boolean(data.has_newer_release)}
            onRefreshForNewRelease={triggerRefresh}
            onSelectSymbol={setSelectedSymbol}
            onOpenModal={(order, mode) => setModalState({ order, mode })}
          />

          <CurrentHoldingsCard
            holdings={data.holdings ?? []}
            selectedSymbol={selectedSymbol}
            onSelectSymbol={setSelectedSymbol}
          />

          <TopCandidatesCard
            candidates={data.top_candidates ?? []}
            selectedSymbol={selectedSymbol}
            onSelectSymbol={setSelectedSymbol}
          />
        </>
      )}

      <SymbolDetailDrawer
        code={selectedSymbol}
        account={account}
        mode="preclose"
        onClose={() => setSelectedSymbol(null)}
      />

      <OrderConfirmModal
        open={Boolean(modalState)}
        mode={modalState?.mode ?? "confirm"}
        account={account}
        tradeDate={data?.as_of_date || ""}
        releaseId={data?.release_id ?? 1}
        versionTag={data?.version_tag || "v1"}
        isIntradayPreview={Boolean(data?.is_intraday_preview)}
        hasNewerRelease={Boolean(data?.has_newer_release)}
        onRefreshForNewRelease={triggerRefresh}
        order={modalState?.order ?? null}
        onClose={() => setModalState(null)}
        onSuccess={() => {
          void queryClient.invalidateQueries({
            queryKey: ["front-decision", account, "preclose"],
          });
        }}
      />
    </FrontLayout>
  );
};
