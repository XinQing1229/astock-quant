import React, { Suspense, lazy, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import {
  DEFAULT_PAPER_ACCOUNT_ID,
  PAPER_ACCOUNT_TYPE,
  fetchAdminAccounts,
  fetchAdminAccountSummary,
  fetchAdminDiagnostics,
  fetchAdminDraft,
  type AccountType,
} from "@/api/client";
import { queryKeys } from "@/api/queryKeys";
import { normalizeAccountParam } from "@/lib/format";
import { fmtDiagPct, fmtDiagPrice } from "@/components/admin/diagnostics/diagnosticsChartOptions";
import { DiagnosticsEmptyState } from "@/components/admin/diagnostics/DiagnosticsEmptyState";
import { DiagnosticsSidePanels } from "@/components/admin/diagnostics/DiagnosticsSidePanels";
import { DiagnosticsSymbolCombobox } from "@/components/admin/diagnostics/DiagnosticsSymbolCombobox";

const DiagnosticsChartPanel = lazy(() =>
  import("@/components/admin/diagnostics/DiagnosticsChartPanel").then((m) => ({
    default: m.DiagnosticsChartPanel,
  }))
);

export const DiagnosticsPage: React.FC = () => {
  const draftQuery = useQuery({
    queryKey: queryKeys.admin.draft,
    queryFn: ({ signal }) => fetchAdminDraft(signal),
  });

  const universeOptions = useMemo(() => {
    const raw = draftQuery.data?.resolved_universe_json ?? [];
    return raw
      .map((item) => ({
        code: String(item.code ?? ""),
        name: String(item.name ?? item.code ?? ""),
        assetType: String(item.asset_type ?? ""),
      }))
      .filter((x) => x.code.length > 0);
  }, [draftQuery.data]);

  const [searchParams, setSearchParams] = useSearchParams();
  const effectiveCode = searchParams.get("code")?.trim().toUpperCase() || "";
  const account: AccountType = normalizeAccountParam(searchParams.get("account"));

  const accountsQuery = useQuery({
    queryKey: queryKeys.admin.accounts,
    queryFn: ({ signal }) => fetchAdminAccounts(false, undefined, signal),
    staleTime: 30_000,
    retry: false,
  });
  const accountOptions = useMemo(() => {
    const rows = Array.isArray(accountsQuery.data) ? accountsQuery.data : [];
    if (rows.length === 0) {
      return [
        {
          account: DEFAULT_PAPER_ACCOUNT_ID,
          label: "模拟盘",
          account_type: PAPER_ACCOUNT_TYPE,
        },
      ];
    }
    return rows;
  }, [accountsQuery.data]);

  const isEtfRotation = useMemo(() => {
    const currentAcct = accountOptions.find((a) => a.account === account);
    if (
      currentAcct &&
      "resolved_strategy_key" in currentAcct &&
      currentAcct.resolved_strategy_key
    ) {
      return currentAcct.resolved_strategy_key === "etf_rotation";
    }
    return draftQuery.data?.strategy_key === "etf_rotation";
  }, [accountOptions, account, draftQuery.data?.strategy_key]);

  const range = "all" as const;
  const [source, setSource] = useState<"release" | "draft">("release");
  const [showMA, setShowMA] = useState<boolean>(true);
  const [showBoll, setShowBoll] = useState<boolean>(false);

  const accountSummaryQuery = useQuery({
    queryKey: queryKeys.admin.accountSummary(account),
    queryFn: ({ signal }) => fetchAdminAccountSummary(account, signal),
    placeholderData: keepPreviousData,
    retry: false,
  });

  const holdingOptions = useMemo(() => {
    const positions = accountSummaryQuery.data?.summary?.positions ?? [];
    return positions
      .filter((p) => p.total_shares > 0)
      .map((p) => ({
        code: p.code,
        name: p.name || p.code,
        pnlPct: p.unrealized_pnl_pct,
      }));
  }, [accountSummaryQuery.data]);

  const quickUniverseOptions = useMemo(() => {
    const heldSet = new Set(holdingOptions.map((h) => h.code));
    return universeOptions.filter((opt) => !heldSet.has(opt.code)).slice(0, 12);
  }, [universeOptions, holdingOptions]);

  const selectSymbol = (code: string) => {
    const cleaned = code.trim().toUpperCase();
    if (!cleaned) return;
    setSearchParams({ code: cleaned, account });
  };

  const diagQuery = useQuery({
    queryKey: queryKeys.admin.diagnostics(effectiveCode, range, source, account),
    queryFn: ({ signal }) =>
      fetchAdminDiagnostics(effectiveCode, { range, source, account, signal }),
    enabled: Boolean(effectiveCode),
    placeholderData: keepPreviousData,
    retry: false,
  });

  const data = diagQuery.data;
  const allBars = data?.bars ?? [];

  return (
    <div className="space-y-6">
      {/* Header & Controls — directly on canvas */}
      <section className="space-y-3 border-b border-[#e5e7eb] pb-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h1 className="text-lg font-semibold tracking-tight text-[#111317]">
            {isEtfRotation ? "ETF 交互诊断工作台" : "个股 / ETF 交互诊断工作台"}
          </h1>

          <div className="flex flex-wrap items-center gap-2">
            <div className="inline-flex rounded-md border border-[#eff0f3] bg-[#f7f7f8] p-0.5 text-xs">
              <button
                type="button"
                onClick={() => setSource("release")}
                className={`rounded px-2.5 py-1 transition ${
                  source === "release"
                    ? "bg-white font-semibold text-[#111317] shadow-[0_1px_2px_rgba(17,19,23,0.06)]"
                    : "font-medium text-[#4b525c] hover:text-[#111317]"
                }`}
              >
                生产版本
              </button>
              <button
                type="button"
                onClick={() => setSource("draft")}
                className={`rounded px-2.5 py-1 transition ${
                  source === "draft"
                    ? "bg-white font-semibold text-[#111317] shadow-[0_1px_2px_rgba(17,19,23,0.06)]"
                    : "font-medium text-[#4b525c] hover:text-[#111317]"
                }`}
              >
                未发布草稿
              </button>
            </div>

            <div className="inline-flex flex-wrap rounded-md border border-[#eff0f3] bg-[#f7f7f8] p-0.5 text-xs">
              {accountOptions.map((item) => {
                const acct = item.account;
                return (
                  <button
                    key={acct}
                    type="button"
                    onClick={() => {
                      setSearchParams(
                        effectiveCode ? { code: effectiveCode, account: acct } : { account: acct }
                      );
                    }}
                    className={`rounded px-2.5 py-1 transition ${
                      account === acct
                        ? "bg-white font-semibold text-[#111317] shadow-[0_1px_2px_rgba(17,19,23,0.06)]"
                        : "font-medium text-[#4b525c] hover:text-[#111317]"
                    }`}
                  >
                    {acct === "paper" ? "模拟盘" : item.label}
                  </button>
                );
              })}
            </div>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-3 pt-1">
          <DiagnosticsSymbolCombobox
            options={universeOptions}
            selectedCode={effectiveCode}
            onSelect={selectSymbol}
          />

          <div className="ml-auto flex flex-wrap items-center gap-4 text-xs text-[#4b525c]">
            <label className="inline-flex cursor-pointer items-center gap-1.5">
              <input
                type="checkbox"
                checked={showMA}
                onChange={(e) => setShowMA(e.target.checked)}
                className="accent-[#111317]"
              />
              MA 均线
            </label>
            <label className="inline-flex cursor-pointer items-center gap-1.5">
              <input
                type="checkbox"
                checked={showBoll}
                onChange={(e) => setShowBoll(e.target.checked)}
                className="accent-[#111317]"
              />
              BOLL 布林带
            </label>
          </div>
        </div>
      </section>

      {!effectiveCode && (
        <DiagnosticsEmptyState
          account={account}
          isEtfRotation={isEtfRotation}
          holdingOptions={holdingOptions}
          quickUniverseOptions={quickUniverseOptions}
          isLoadingOptions={draftQuery.isLoading}
          onSelectSymbol={selectSymbol}
        />
      )}

      {effectiveCode && diagQuery.isLoading && (
        <div className="rounded-lg border border-[#e5e7eb] bg-white p-8 text-center text-xs text-[#646a73]">
          正在计算 {effectiveCode} 技术指标与信号拆解...
        </div>
      )}

      {effectiveCode && diagQuery.isError && (
        <div className="rounded-lg border border-red-200 bg-red-50/70 p-4 text-xs text-red-700">
          诊断加载失败：{(diagQuery.error as Error).message}
        </div>
      )}

      {effectiveCode && data && (
        <div
          className={`grid grid-cols-1 gap-6 transition-opacity lg:grid-cols-12 ${
            diagQuery.isPlaceholderData ? "opacity-60" : "opacity-100"
          }`}
        >
          <div className="space-y-4 lg:col-span-8">
            <section className="rounded-lg border border-[#e5e7eb] bg-white p-5">
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <span className="text-base font-semibold tracking-tight text-[#111317]">
                    {data.name} ({data.code})
                  </span>
                  <span className="rounded border border-[#e5e7eb] bg-[#f7f7f8] px-1.5 py-0.5 text-[11px] font-medium text-[#4b525c]">
                    {data.asset_type}
                  </span>
                  <span className="font-mono text-[11px] text-[#646a73]">
                    {data.version_tag || data.source}
                  </span>
                </div>
                {data.signal && (
                  <div className="flex items-center gap-3 text-xs">
                    <span className="font-mono text-sm font-semibold text-[#111317]">
                      ¥{fmtDiagPrice(data.signal.price)}
                    </span>
                    <span
                      className={`font-mono font-semibold ${
                        data.signal.change_pct >= 0 ? "text-red-600" : "text-green-600"
                      }`}
                    >
                      {fmtDiagPct(data.signal.change_pct)}
                    </span>
                    <span
                      className={`rounded border px-2 py-0.5 font-mono text-[11px] font-semibold ${
                        data.signal.action === "BUY"
                          ? "border-red-200/80 bg-red-50 text-red-700"
                          : data.signal.action === "SELL"
                            ? "border-green-200/80 bg-green-50 text-green-700"
                            : "border-[#e5e7eb] bg-[#f7f7f8] text-[#4b525c]"
                      }`}
                    >
                      {data.signal.action} · {data.signal.score.toFixed(1)}
                    </span>
                  </div>
                )}
              </div>

              <Suspense
                fallback={
                  <div className="flex h-[360px] items-center justify-center rounded-md border border-slate-100 bg-slate-50/70 text-xs text-slate-400">
                    正在加载 K 线与技术指标图表组件...
                  </div>
                }
              >
                <DiagnosticsChartPanel
                  bars={allBars}
                  totalBars={data.total_bars}
                  signal={data.signal}
                  isEtfRotation={isEtfRotation}
                  showMA={showMA}
                  showBoll={showBoll}
                />
              </Suspense>
            </section>
          </div>

          <DiagnosticsSidePanels data={data} account={account} isEtfRotation={isEtfRotation} />
        </div>
      )}
    </div>
  );
};
