import React, { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { AlertCircle, Search } from "lucide-react";
import {
  fetchFrontDecision,
  fetchFrontSymbolDetail,
  searchFrontSymbols,
  type AccountType,
  type DecisionMode,
} from "@/api/client";
import { queryKeys } from "@/api/queryKeys";
import { normalizeAccountParam } from "@/lib/format";
import { FrontLayout } from "@/components/front/FrontLayout";
import { SymbolDetailPanel } from "@/components/front/lookup/SymbolDetailPanel";
import { SymbolSearchList } from "@/components/front/lookup/SymbolSearchList";
import { useDebouncedValue } from "@/hooks/useDebouncedValue";

export const SymbolLookupPage: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  const account: AccountType = normalizeAccountParam(searchParams.get("account"));
  const urlCode = (searchParams.get("code") || "").trim();

  const [queryInput, setQueryInput] = useState("");
  const debouncedQuery = useDebouncedValue(queryInput.trim(), 250);
  const selectedCode = urlCode;
  const [mode, setMode] = useState<DecisionMode>("preclose");
  const [liveQuoteState, setLiveQuoteState] = useState<{ key: string; enabled: boolean }>({
    key: `${urlCode}:${mode}`,
    enabled: false,
  });
  const liveKey = `${urlCode}:${mode}`;
  const useLiveQuote = liveQuoteState.key === liveKey ? liveQuoteState.enabled : false;
  const setUseLiveQuote = (enabled: boolean) => setLiveQuoteState({ key: liveKey, enabled });

  const decisionQuery = useQuery({
    queryKey: queryKeys.front.decision(account, mode),
    queryFn: ({ signal }) => fetchFrontDecision(account, mode, signal),
    placeholderData: keepPreviousData,
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    select: (d) => ({
      strategy_key: d.strategy_key,
      version_tag: d.version_tag,
      as_of_date: d.as_of_date,
      generated_at: d.generated_at,
      age_seconds: d.age_seconds,
      has_newer_release: d.has_newer_release,
      is_intraday_preview: d.is_intraday_preview,
      pending_corporate_actions: d.pending_corporate_actions,
    }),
    retry: 1,
  });
  const headerMeta = decisionQuery.data;
  const isEtfRotation = headerMeta ? headerMeta.strategy_key === "etf_rotation" : true;

  const searchQuery = useQuery({
    queryKey: queryKeys.front.symbolSearch(debouncedQuery, account, mode),
    queryFn: ({ signal }) => searchFrontSymbols(debouncedQuery, account, mode, 24, signal),
    placeholderData: keepPreviousData,
    staleTime: 15_000,
  });

  const detailQuery = useQuery({
    queryKey: queryKeys.front.symbolDetail(
      selectedCode,
      account,
      mode,
      useLiveQuote ? "live" : "snapshot"
    ),
    queryFn: ({ signal }) =>
      fetchFrontSymbolDetail(selectedCode, account, mode, signal, useLiveQuote),
    enabled: Boolean(selectedCode.trim()),
    staleTime: useLiveQuote ? 0 : 60_000,
    retry: 0,
  });

  const candidates = searchQuery.data ?? [];
  const detail = detailQuery.data;

  const updateUrl = (nextAccount: AccountType, nextCode: string) => {
    const params: Record<string, string> = { account: nextAccount };
    if (nextCode.trim()) {
      params.code = nextCode.trim();
    }
    setSearchParams(params);
  };

  const handleSelectSymbol = (code: string) => {
    const clean = code.trim();
    if (!clean) return;
    setUseLiveQuote(false);
    updateUrl(account, clean);
  };

  const handleSubmitSearch = (e: React.FormEvent) => {
    e.preventDefault();
    const raw = queryInput.trim();
    if (!raw) return;
    if (candidates.length > 0) {
      const exact = candidates.find(
        (c) =>
          c.code.toUpperCase() === raw.toUpperCase() ||
          c.code.slice(2).toUpperCase() === raw.toUpperCase() ||
          c.name.toUpperCase() === raw.toUpperCase()
      );
      if (exact) {
        handleSelectSymbol(exact.code);
        return;
      }
      if (!/^[A-Za-z]{0,2}\d{6}/.test(raw)) {
        handleSelectSymbol(candidates[0].code);
        return;
      }
    }
    handleSelectSymbol(raw);
  };

  const handleRefreshLiveQuote = () => {
    if (!selectedCode) return;
    if (useLiveQuote) {
      void detailQuery.refetch();
    } else {
      setUseLiveQuote(true);
    }
  };

  return (
    <FrontLayout
      account={account}
      onAccountChange={(next) => updateUrl(next, selectedCode)}
      versionTag={headerMeta?.version_tag}
      asOfDate={headerMeta?.as_of_date}
      generatedAt={headerMeta?.generated_at}
      ageSeconds={headerMeta?.age_seconds}
      hasNewerRelease={headerMeta?.has_newer_release}
      isIntradayPreview={mode === "preclose" ? headerMeta?.is_intraday_preview : false}
      pendingCorporateActions={headerMeta?.pending_corporate_actions}
    >
      {/* Compact Header & Search Toolbar — directly on canvas */}
      <section className="space-y-3 border-b border-slate-200/90 pb-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
            <h1 className="text-lg font-semibold tracking-tight text-slate-900">
              {isEtfRotation ? "ETF 诊断" : "个股查询"}
            </h1>
            <span className="text-xs text-slate-500">
              {isEtfRotation
                ? "评分、参考限价、目标仓位与多维因子拆解"
                : "评分、建议限价、风控止损位与多维因子拆解"}
            </span>
          </div>
          {!isEtfRotation && (
            <div className="inline-flex rounded-md border border-slate-200 bg-white p-0.5 text-xs font-medium">
              <button
                type="button"
                onClick={() => {
                  setMode("preclose");
                  setUseLiveQuote(false);
                }}
                className={`cursor-pointer rounded px-2.5 py-1 transition ${
                  mode === "preclose"
                    ? "bg-slate-900 text-white"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                14:30 尾盘口径
              </button>
              <button
                type="button"
                onClick={() => {
                  setMode("review");
                  setUseLiveQuote(false);
                }}
                className={`cursor-pointer rounded px-2.5 py-1 transition ${
                  mode === "review"
                    ? "bg-slate-900 text-white"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                盘后复盘口径
              </button>
            </div>
          )}
        </div>

        <form onSubmit={handleSubmitSearch} className="flex flex-wrap gap-2">
          <div className="relative min-w-[240px] flex-1">
            <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
            <input
              type="text"
              value={queryInput}
              onChange={(e) => setQueryInput(e.target.value)}
              placeholder={
                isEtfRotation
                  ? "输入 ETF 代码或名称（例如：510880 / 红利ETF / 标普500）"
                  : "输入代码、名称或行业（例如：601595 / 上海电影 / 银行）"
              }
              data-testid="symbol-lookup-input"
              className="w-full rounded-md border border-slate-200 bg-white py-2 pl-9 pr-3.5 text-xs text-slate-900 placeholder:text-slate-400 focus:border-slate-900 focus:outline-none focus:ring-1 focus:ring-slate-900"
            />
          </div>
          <button
            type="submit"
            data-testid="symbol-lookup-submit"
            className="inline-flex cursor-pointer items-center gap-1.5 rounded-md bg-slate-900 px-4 py-2 text-xs font-medium text-white transition hover:bg-slate-800"
          >
            <Search className="h-3.5 w-3.5" />
            {isEtfRotation ? "查询 ETF" : "查询个股"}
          </button>
        </form>
      </section>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
        <SymbolSearchList
          queryInput={queryInput}
          candidates={candidates}
          selectedCode={selectedCode}
          isFetching={searchQuery.isFetching}
          onSelectSymbol={handleSelectSymbol}
        />

        {/* Right: Detailed Stock Snapshot */}
        <section className="space-y-4 lg:col-span-8">
          {!selectedCode && (
            <div className="space-y-2 rounded-lg border border-dashed border-slate-300 bg-white p-12 text-center">
              <Search className="mx-auto h-6 w-6 text-slate-300" />
              <div className="text-sm font-medium text-slate-700">
                {isEtfRotation
                  ? "在左侧选择一只 ETF，或上方输入代码/名称开始诊断"
                  : "在左侧选择一只股票，或上方输入代码/名称开始查询"}
              </div>
              <p className="text-xs text-slate-400">
                {isEtfRotation
                  ? "可查看该 ETF 的综合评分、观察池排名、买卖参考限价、目标仓位权重及多维因子拆解。"
                  : "可查看该股的综合评分、股池排名、买卖建议限价、硬止损/移动止盈位及多维因子拆解。"}
              </p>
            </div>
          )}

          {selectedCode && detailQuery.isLoading && (
            <div className="rounded-lg border border-slate-200 bg-white p-10 text-center text-xs text-slate-500">
              {isEtfRotation
                ? `正在计算 ${selectedCode} 的评分、参考限价与因子拆解...`
                : `正在计算 ${selectedCode} 的评分、建议限价与风控参数...`}
            </div>
          )}

          {selectedCode && detailQuery.error && (
            <div
              data-testid="lookup-error"
              className="flex items-start gap-2.5 rounded-lg border border-red-200 border-l-2 border-l-red-600 bg-red-50/80 p-4 text-xs text-red-800"
            >
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-red-600" />
              <div>
                <div className="font-semibold">查询 {selectedCode} 失败</div>
                <div className="mt-0.5">
                  {detailQuery.error instanceof Error
                    ? detailQuery.error.message
                    : "未找到该标的的本地行情数据"}
                </div>
              </div>
            </div>
          )}

          {detail && (
            <SymbolDetailPanel
              detail={detail}
              account={account}
              isEtfRotation={isEtfRotation}
              isFetching={detailQuery.isFetching}
              onRefreshLiveQuote={handleRefreshLiveQuote}
            />
          )}
        </section>
      </div>
    </FrontLayout>
  );
};
