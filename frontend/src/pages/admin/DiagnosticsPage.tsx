import React, { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
  fetchAdminDiagnostics,
  fetchAdminDraft,
  type AccountType,
} from "@/api/client";
import { CandlestickChart } from "@/components/charts/CandlestickChart";
import { StatChart } from "@/components/charts/StatChart";
import {
  buildMacdRsiOption,
  buildPriceLines,
  fmtDiagPct,
  fmtDiagPrice,
} from "@/components/admin/diagnostics/diagnosticsChartOptions";
import { DiagnosticsSidePanels } from "@/components/admin/diagnostics/DiagnosticsSidePanels";

export const DiagnosticsPage: React.FC = () => {
  const draftQuery = useQuery({
    queryKey: ["admin-draft"],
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

  const [selectedCode, setSelectedCode] = useState<string>(urlCode || "SH600519");
  const [searchInput, setSearchInput] = useState<string>("");
  const [dropdownOpen, setDropdownOpen] = useState<boolean>(false);
  const [range, setRange] = useState<"120d" | "250d" | "all">("120d");
  const [source, setSource] = useState<"release" | "draft">("release");
  const [account, setAccount] = useState<AccountType>(urlAccount);
  const [showMA, setShowMA] = useState<boolean>(true);
  const [showBoll, setShowBoll] = useState<boolean>(false);
  const [visibleRange, setVisibleRange] = useState<{ from: string; to: string } | null>(null);

  useEffect(() => {
    if (urlCode && urlCode !== selectedCode) {
      setSelectedCode(urlCode);
      setVisibleRange(null);
    }
  }, [urlCode]);

  useEffect(() => {
    if (urlAccount !== account) {
      setAccount(urlAccount);
    }
  }, [urlAccount]);

  const filteredOptions = useMemo(() => {
    const q = searchInput.trim().toLowerCase();
    if (!q) return universeOptions.slice(0, 30);
    return universeOptions
      .filter(
        (opt) =>
          opt.code.toLowerCase().includes(q) || opt.name.toLowerCase().includes(q)
      )
      .slice(0, 30);
  }, [universeOptions, searchInput]);

  const selectSymbol = (code: string) => {
    const cleaned = code.trim().toUpperCase();
    if (!cleaned) return;
    setSelectedCode(cleaned);
    setSearchInput("");
    setDropdownOpen(false);
    setVisibleRange(null);
    setSearchParams({ code: cleaned, account });
  };

  const effectiveCode = selectedCode || universeOptions[0]?.code || "SH600519";

  const diagQuery = useQuery({
    queryKey: ["admin-diagnostics", effectiveCode, range, source, account],
    queryFn: ({ signal }) =>
      fetchAdminDiagnostics(effectiveCode, { range, source, account, signal }),
    enabled: Boolean(effectiveCode),
    retry: false,
  });

  const data = diagQuery.data;
  const allBars = data?.bars ?? [];

  const syncedBars = useMemo(() => {
    if (!visibleRange || allBars.length === 0) return allBars;
    const filtered = allBars.filter(
      (b) => b.trade_date >= visibleRange.from && b.trade_date <= visibleRange.to
    );
    return filtered.length >= 5 ? filtered : allBars;
  }, [allBars, visibleRange]);

  const priceLines = useMemo(() => buildPriceLines(data?.signal), [data?.signal]);
  const macdRsiOption = useMemo(() => buildMacdRsiOption(syncedBars), [syncedBars]);

  const handleSearchSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = searchInput.trim().toUpperCase();
    if (!cleaned) return;
    selectSymbol(filteredOptions.length === 1 ? filteredOptions[0].code : cleaned);
  };

  return (
    <div className="space-y-4">
      {/* Control Bar */}
      <section className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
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
                className={`rounded-md px-2.5 py-1 font-medium ${
                  source === "release"
                    ? "bg-white text-slate-900 shadow-xs"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                生产版本
              </button>
              <button
                type="button"
                onClick={() => setSource("draft")}
                className={`rounded-md px-2.5 py-1 font-medium ${
                  source === "draft"
                    ? "bg-amber-500 text-white shadow-xs"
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
                    setSearchParams({ code: effectiveCode, account: acct });
                  }}
                  className={`rounded-md px-2.5 py-1 font-medium ${
                    account === acct
                      ? "bg-white text-slate-900 shadow-xs"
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
          <form onSubmit={handleSearchSubmit} className="relative flex items-center gap-1.5">
            <div className="relative">
              <input
                type="text"
                aria-label="搜索或输入标的代码或名称"
                value={searchInput}
                onFocus={() => setDropdownOpen(true)}
                onBlur={() => {
                  window.setTimeout(() => setDropdownOpen(false), 150);
                }}
                onChange={(e) => {
                  setSearchInput(e.target.value);
                  setDropdownOpen(true);
                }}
                placeholder="搜索代码或名称（如 600519 / 茅台）"
                className="w-64 rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs focus:border-slate-900 focus:outline-none"
              />
              {dropdownOpen && filteredOptions.length > 0 && (
                <ul className="absolute left-0 top-full z-20 mt-1 max-h-60 w-72 overflow-y-auto rounded-lg border border-slate-200 bg-white py-1 text-xs shadow-lg">
                  {filteredOptions.map((opt) => (
                    <li key={opt.code}>
                      <button
                        type="button"
                        onMouseDown={(e) => {
                          e.preventDefault();
                          selectSymbol(opt.code);
                        }}
                        className={`flex w-full items-center justify-between px-3 py-1.5 text-left hover:bg-slate-100 ${
                          opt.code === effectiveCode
                            ? "bg-sky-50 font-semibold text-sky-800"
                            : "text-slate-800"
                        }`}
                      >
                        <span>
                          <span className="font-mono font-medium">{opt.code}</span> · {opt.name}
                        </span>
                        {opt.assetType && (
                          <span className="text-[10px] text-slate-400">{opt.assetType}</span>
                        )}
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </div>
            <button
              type="submit"
              className="rounded-lg bg-slate-900 px-3 py-1.5 text-xs font-medium text-white hover:bg-slate-800"
            >
              诊断
            </button>
          </form>

          <div className="ml-auto flex flex-wrap items-center gap-2 text-xs">
            <div className="inline-flex rounded-lg border border-slate-200 bg-slate-50 p-0.5">
              {(["120d", "250d", "all"] as const).map((r) => (
                <button
                  key={r}
                  type="button"
                  onClick={() => {
                    setRange(r);
                    setVisibleRange(null);
                  }}
                  className={`rounded-md px-2 py-1 font-medium ${
                    range === r ? "bg-slate-900 text-white" : "text-slate-600"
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
              />
              MA 均线
            </label>
            <label className="inline-flex cursor-pointer items-center gap-1 text-slate-700">
              <input
                type="checkbox"
                checked={showBoll}
                onChange={(e) => setShowBoll(e.target.checked)}
              />
              BOLL 布林带
            </label>
          </div>
        </div>
      </section>

      {diagQuery.isLoading && (
        <div className="rounded-xl border border-slate-200 bg-white p-8 text-center text-xs text-slate-500">
          正在计算 {effectiveCode} 技术指标与信号拆解...
        </div>
      )}

      {diagQuery.isError && (
        <div className="rounded-xl border border-red-200 bg-red-50 p-4 text-xs text-red-700">
          诊断加载失败：{(diagQuery.error as Error).message}
        </div>
      )}

      {data && (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
          <div className="space-y-4 lg:col-span-8">
            <section className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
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

              <CandlestickChart
                bars={allBars}
                height={360}
                showMA={showMA}
                showBoll={showBoll}
                priceLines={priceLines}
                onVisibleRangeChange={(from, to) => setVisibleRange({ from, to })}
              />

              <div className="mt-3">
                <div className="mb-1 flex items-center justify-between text-[11px] text-slate-500">
                  <span>MACD (12,26,9) &amp; RSI14 联动副图</span>
                  <span>
                    展示 {syncedBars.length} / {data.total_bars} 根日线
                  </span>
                </div>
                <StatChart option={macdRsiOption} height={240} testId="diag-macd-rsi-chart" />
              </div>
            </section>
          </div>

          <DiagnosticsSidePanels data={data} account={account} />
        </div>
      )}
    </div>
  );
};
