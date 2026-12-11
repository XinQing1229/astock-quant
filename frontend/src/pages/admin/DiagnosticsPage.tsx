import React, { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
  fetchAdminAccountSummary,
  fetchAdminDiagnostics,
  fetchAdminDraft,
  type AccountType,
} from "@/api/client";
import { queryKeys } from "@/api/queryKeys";
import { fmtDiagPct, fmtDiagPrice } from "@/components/admin/diagnostics/diagnosticsChartOptions";
import { DiagnosticsChartPanel } from "@/components/admin/diagnostics/DiagnosticsChartPanel";
import { DiagnosticsEmptyState } from "@/components/admin/diagnostics/DiagnosticsEmptyState";
import { DiagnosticsSidePanels } from "@/components/admin/diagnostics/DiagnosticsSidePanels";
import { DiagnosticsSymbolCombobox } from "@/components/admin/diagnostics/DiagnosticsSymbolCombobox";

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
  const urlCode = searchParams.get("code")?.trim().toUpperCase() || "";
  const urlAccount: AccountType = searchParams.get("account") === "live" ? "live" : "paper";

  const [selectedCode, setSelectedCode] = useState<string>(urlCode);
  const [range, setRange] = useState<"120d" | "250d" | "all">("120d");
  const [source, setSource] = useState<"release" | "draft">("release");
  const [account, setAccount] = useState<AccountType>(urlAccount);
  const [showMA, setShowMA] = useState<boolean>(true);
  const [showBoll, setShowBoll] = useState<boolean>(false);

  useEffect(() => {
    setSelectedCode(urlCode);
  }, [urlCode]);

  useEffect(() => {
    setAccount(urlAccount);
  }, [urlAccount]);

  const accountSummaryQuery = useQuery({
    queryKey: queryKeys.admin.accountSummary(account),
    queryFn: ({ signal }) => fetchAdminAccountSummary(account, signal),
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
    setSelectedCode(cleaned);
    setSearchParams({ code: cleaned, account });
  };

  const effectiveCode = selectedCode.trim().toUpperCase();

  const diagQuery = useQuery({
    queryKey: queryKeys.admin.diagnostics(effectiveCode, range, source, account),
    queryFn: ({ signal }) =>
      fetchAdminDiagnostics(effectiveCode, { range, source, account, signal }),
    enabled: Boolean(effectiveCode),
    retry: false,
  });

  const data = diagQuery.data;
  const allBars = data?.bars ?? [];

  return (
    <div className="space-y-4">
      {/* Control Bar */}
      <section className="rounded-lg border border-slate-200 bg-white p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="text-base font-bold text-slate-900">个股 / ETF 交互诊断工作台</h1>
            <p className="text-xs text-slate-500">
              TradingView 日K线与 ECharts MACD/RSI 联动，支持生产版本与草稿配置对比诊断。
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <div className="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs">
              <button
                type="button"
                onClick={() => setSource("release")}
                className={`rounded-md px-2.5 py-1 font-medium transition ${
                  source === "release"
                    ? "bg-white text-slate-900"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                生产版本
              </button>
              <button
                type="button"
                onClick={() => setSource("draft")}
                className={`rounded-md px-2.5 py-1 font-medium transition ${
                  source === "draft"
                    ? "bg-amber-500 text-white"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                未发布草稿
              </button>
            </div>

            <div className="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs">
              {(["paper", "live"] as const).map((acct) => (
                <button
                  key={acct}
                  type="button"
                  onClick={() => {
                    setAccount(acct);
                    setSearchParams(
                      effectiveCode ? { code: effectiveCode, account: acct } : { account: acct }
                    );
                  }}
                  className={`rounded-md px-2.5 py-1 font-medium transition ${
                    account === acct
                      ? acct === "live"
                        ? "bg-red-600 text-white"
                        : "bg-white text-slate-900"
                      : "text-slate-600 hover:text-slate-900"
                  }`}
                >
                  {acct === "paper" ? "模拟盘" : "实盘"}
                </button>
              ))}
            </div>
          </div>
        </div>

        <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-slate-100 pt-3">
          <DiagnosticsSymbolCombobox
            options={universeOptions}
            selectedCode={effectiveCode}
            onSelect={selectSymbol}
          />

          <div className="ml-auto flex flex-wrap items-center gap-2 text-xs">
            <div className="inline-flex rounded-md border border-slate-200 bg-slate-50 p-0.5">
              {(["120d", "250d", "all"] as const).map((r) => (
                <button
                  key={r}
                  type="button"
                  onClick={() => setRange(r)}
                  className={`rounded px-2 py-1 font-medium transition ${
                    range === r ? "bg-slate-900 text-white" : "text-slate-600 hover:text-slate-900"
                  }`}
                >
                  {r === "all" ? "全部" : r.toUpperCase()}
                </button>
              ))}
            </div>

            <label className="inline-flex cursor-pointer items-center gap-1 text-slate-700">
              <input
                type="checkbox"
                checked={showMA}
                onChange={(e) => setShowMA(e.target.checked)}
                className="accent-slate-900"
              />
              MA 均线
            </label>
            <label className="inline-flex cursor-pointer items-center gap-1 text-slate-700">
              <input
                type="checkbox"
                checked={showBoll}
                onChange={(e) => setShowBoll(e.target.checked)}
                className="accent-slate-900"
              />
              BOLL 布林带
            </label>
          </div>
        </div>
      </section>

      {!effectiveCode && (
        <DiagnosticsEmptyState
          account={account}
          holdingOptions={holdingOptions}
          quickUniverseOptions={quickUniverseOptions}
          isLoadingOptions={draftQuery.isLoading}
          onSelectSymbol={selectSymbol}
        />
      )}

      {effectiveCode && diagQuery.isLoading && (
        <div className="rounded-lg border border-slate-200 bg-white p-8 text-center text-xs text-slate-500">
          正在计算 {effectiveCode} 技术指标与信号拆解...
        </div>
      )}

      {effectiveCode && diagQuery.isError && (
        <div className="rounded-lg border border-red-200 border-l-2 border-l-red-600 bg-red-50/80 p-4 text-xs text-red-700">
          诊断加载失败：{(diagQuery.error as Error).message}
        </div>
      )}

      {effectiveCode && data && (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
          <div className="space-y-4 lg:col-span-8">
            <section className="rounded-lg border border-slate-200 bg-white p-4">
              <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <span className="text-base font-bold text-slate-900">
                    {data.name} ({data.code})
                  </span>
                  <span className="rounded bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-600">
                    {data.asset_type}
                  </span>
                  <span className="rounded bg-slate-100 px-2 py-0.5 text-[11px] text-slate-600">
                    上下文：{data.version_tag || data.source}
                  </span>
                </div>
                {data.signal && (
                  <div className="flex items-center gap-3 text-xs">
                    <span className="font-mono text-sm font-bold text-slate-900">
                      ¥{fmtDiagPrice(data.signal.price)}
                    </span>
                    <span
                      className={`font-semibold ${
                        data.signal.change_pct >= 0 ? "text-red-600" : "text-green-600"
                      }`}
                    >
                      {fmtDiagPct(data.signal.change_pct)}
                    </span>
                    <span
                      className={`rounded-full px-2 py-0.5 font-semibold ${
                        data.signal.action === "BUY"
                          ? "bg-red-100 text-red-700"
                          : data.signal.action === "SELL"
                            ? "bg-green-100 text-green-700"
                            : "bg-slate-100 text-slate-700"
                      }`}
                    >
                      {data.signal.action} · {data.signal.score.toFixed(1)} 分
                    </span>
                  </div>
                )}
              </div>

              <DiagnosticsChartPanel
                bars={allBars}
                totalBars={data.total_bars}
                signal={data.signal}
                showMA={showMA}
                showBoll={showBoll}
              />
            </section>
          </div>

          <DiagnosticsSidePanels data={data} account={account} />
        </div>
      )}
    </div>
  );
};
