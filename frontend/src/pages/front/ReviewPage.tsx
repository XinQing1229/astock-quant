import React, { Suspense, lazy, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
import {
  fetchFrontDecision,
  type AccountType,
  type ConditionalOrderSpec,
  type HoldingView,
} from "@/api/client";
import { queryKeys } from "@/api/queryKeys";
import { normalizeAccountParam } from "@/lib/format";
import { FrontLayout } from "@/components/front/FrontLayout";
import {
  ReviewPnlSection,
  type DailyPnlBreakdownView,
} from "@/components/front/review/ReviewPnlSection";
import {
  ReviewSignalDeltaSection,
  type ReviewDeltaView,
} from "@/components/front/review/ReviewSignalDeltaSection";
import { ReviewWatchlistSections } from "@/components/front/review/ReviewWatchlistSections";

const SymbolDetailDrawer = lazy(() =>
  import("@/components/front/SymbolDetailDrawer").then((m) => ({ default: m.SymbolDetailDrawer }))
);

export const ReviewPage: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  const account: AccountType = normalizeAccountParam(searchParams.get("account"));
  const [selectedSymbol, setSelectedSymbol] = useState<string | null>(null);
  const queryClient = useQueryClient();

  const { data, isLoading, isPlaceholderData, error } = useQuery({
    queryKey: queryKeys.front.decision(account, "review"),
    queryFn: ({ signal }) => fetchFrontDecision(account, "review", signal),
    placeholderData: keepPreviousData,
    retry: 1,
  });

  const handleCloseDrawer = () => setSelectedSymbol(null);

  const precloseCached = queryClient.getQueryData<{ as_of_date?: string }>(
    queryKeys.front.decision(account, "preclose")
  );
  const latestKnownMarketDate = precloseCached?.as_of_date || "";
  const isBehindPreclose =
    Boolean(data?.as_of_date) &&
    Boolean(latestKnownMarketDate) &&
    String(data?.as_of_date) < latestKnownMarketDate;
  const generatedDate = data?.generated_at ? data.generated_at.slice(0, 10) : "";
  const isGeneratedOnLaterDay =
    Boolean(data?.as_of_date) && Boolean(generatedDate) && String(data?.as_of_date) < generatedDate;

  const pnl = (data?.daily_pnl_breakdown ?? null) as DailyPnlBreakdownView | null;
  const delta = (data?.review_delta ?? null) as ReviewDeltaView | null;
  const ddGuard = (data?.dd_guard ?? null) as Record<string, string | number> | null;
  const holdings: HoldingView[] = data?.holdings ?? [];
  const conditionalOrders = (data?.conditional_orders ?? []) as ConditionalOrderSpec[];

  const staleNotice =
    (isBehindPreclose || isGeneratedOnLaterDay) && data?.as_of_date ? (
      <section
        data-testid="review-stale-date-banner"
        className="flex items-start gap-2 rounded-md border border-amber-200/90 border-l-2 border-l-amber-500 bg-amber-50/70 px-3.5 py-2.5 text-xs text-amber-900"
      >
        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" />
        <div>
          <strong>当前展示为上一交易日（{data.as_of_date}）的盘后复盘数据</strong>
          <span className="ml-1">
            {isBehindPreclose
              ? `（最新盘口行情已更新至 ${latestKnownMarketDate}，当日收盘并执行盘后复盘前，此处仅展示上一交易日归因）。`
              : `（报告生成日期 ${generatedDate} 晚于复盘行情截至日，请勿与当日盘后数据混淆）。`}
          </span>
        </div>
      </section>
    ) : null;

  return (
    <FrontLayout
      account={account}
      onAccountChange={(next) => setSearchParams({ account: next })}
      accountLabel={data?.account_label}
      autoFillMode={data?.auto_fill_mode}
      versionTag={data?.version_tag}
      asOfDate={data?.as_of_date}
      generatedAt={data?.generated_at}
      ageSeconds={data?.age_seconds}
      hasNewerRelease={data?.has_newer_release}
      isIntradayPreview={false}
      pendingCorporateActions={data?.pending_corporate_actions}
      topNotice={staleNotice}
    >
      {/* Page Header — directly on canvas */}
      <section className="border-b border-slate-200/90 pb-4">
        <h1 className="text-lg font-semibold tracking-tight text-slate-900">
          盘后复盘（15:35+）· 盈亏归因与次日观察价
        </h1>
        <p className="mt-1 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-xs text-slate-500">
          <span>
            复盘行情截至{" "}
            <strong className="font-mono font-medium text-slate-800">
              {data?.as_of_date || "-"}
            </strong>
          </span>
          <span className="text-slate-300">/</span>
          <span>
            对比上日{" "}
            <span className="font-mono text-slate-700">{delta?.prev_report_date || "-"}</span>
          </span>
          {data?.generated_at && (
            <>
              <span className="text-slate-300">/</span>
              <span>
                报告生成于{" "}
                <span className="font-mono text-slate-700">
                  {data.generated_at.slice(0, 19).replace("T", " ")}
                </span>
              </span>
            </>
          )}
        </p>
      </section>

      {ddGuard && ddGuard.active_level && ddGuard.active_level !== "NORMAL" && (
        <section className="rounded-md border border-amber-200 border-l-2 border-l-amber-500 bg-amber-50/70 px-3.5 py-2.5 text-xs text-amber-900">
          <strong>回撤风控护栏 ({String(ddGuard.active_level)})：</strong>
          {String(ddGuard.message || "")}
        </section>
      )}

      {isLoading && !data && (
        <div className="rounded-lg border border-slate-200 bg-white p-8 text-center text-xs text-slate-500">
          正在加载盘后复盘报告...
        </div>
      )}

      {error && !data && (
        <div className="rounded-lg border border-red-200 bg-white p-6 text-xs text-red-700">
          无法加载盘后复盘：{error instanceof Error ? error.message : "未知错误"}
        </div>
      )}

      {data && (
        <div
          className={`space-y-4 transition-opacity ${
            isPlaceholderData ? "opacity-65" : "opacity-100"
          }`}
        >
          {pnl && (
            <ReviewPnlSection
              pnl={pnl}
              selectedSymbol={selectedSymbol}
              onSelectSymbol={setSelectedSymbol}
            />
          )}

          {delta && (
            <ReviewSignalDeltaSection
              delta={delta}
              selectedSymbol={selectedSymbol}
              onSelectSymbol={setSelectedSymbol}
            />
          )}

          <ReviewWatchlistSections
            conditionalOrders={conditionalOrders}
            holdings={holdings}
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
            mode="review"
            onClose={handleCloseDrawer}
          />
        </Suspense>
      )}
    </FrontLayout>
  );
};
