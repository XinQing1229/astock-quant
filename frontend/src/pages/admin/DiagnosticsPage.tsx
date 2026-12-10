import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { Search } from "lucide-react";
import {
  fetchAdminAccountSummary,
  fetchAdminDiagnostics,
  fetchAdminDraft,
  type AccountType,
  type DiagnosticBarDTO,
  type SignalResult,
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

interface DiagnosticsChartPanelProps {
  bars: DiagnosticBarDTO[];
  totalBars: number;
  signal?: SignalResult | null;
  showMA: boolean;
  showBoll: boolean;
}

const DiagnosticsChartPanel: React.FC<DiagnosticsChartPanelProps> = React.memo(
  ({ bars, totalBars, signal, showMA, showBoll }) => {
    const [visibleRange, setVisibleRange] = useState<{ from: string; to: string } | null>(null);

    useEffect(() => {
      setVisibleRange(null);
    }, [bars]);

    const handleVisibleRangeChange = useCallback((from: string, to: string) => {
      setVisibleRange((prev) =>
        prev && prev.from === from && prev.to === to ? prev : { from, to }
      );
    }, []);

    const syncedBars = useMemo(() => {
      if (!visibleRange || bars.length === 0) return bars;
      const filtered = bars.filter(
        (b) => b.trade_date >= visibleRange.from && b.trade_date <= visibleRange.to
      );
      return filtered.length >= 5 ? filtered : bars;
    }, [bars, visibleRange]);

    const priceLines = useMemo(() => buildPriceLines(signal), [signal]);
    const macdRsiOption = useMemo(() => buildMacdRsiOption(syncedBars), [syncedBars]);

    return (
      <>
        <CandlestickChart
          bars={bars}
          height={360}
          showMA={showMA}
          showBoll={showBoll}
          priceLines={priceLines}
          onVisibleRangeChange={handleVisibleRangeChange}
        />

        <div className="mt-3">
          <div className="mb-1 flex items-center justify-between text-[11px] text-slate-500">
            <span>MACD (12,26,9) &amp; RSI14 联动副图</span>
            <span>
              展示 {syncedBars.length} / {totalBars} 根日线
            </span>
          </div>
          <StatChart option={macdRsiOption} height={240} testId="diag-macd-rsi-chart" />
        </div>
      </>
    );
  }
);
DiagnosticsChartPanel.displayName = "DiagnosticsChartPanel";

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

  const [selectedCode, setSelectedCode] = useState<string>(urlCode);
  const [searchInput, setSearchInput] = useState<string>("");
  const [dropdownOpen, setDropdownOpen] = useState<boolean>(false);
  const [activeOptionIndex, setActiveOptionIndex] = useState<number>(-1);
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
    queryKey: ["admin-account-summary", account],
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
    setActiveOptionIndex(-1);
    setSearchParams({ code: cleaned, account });
  };

  const effectiveCode = selectedCode.trim().toUpperCase();

  const diagQuery = useQuery({
    queryKey: ["admin-diagnostics", effectiveCode, range, source, account],
    queryFn: ({ signal }) =>
      fetchAdminDiagnostics(effectiveCode, { range, source, account, signal }),
    enabled: Boolean(effectiveCode),
    retry: false,
  });

  const data = diagQuery.data;
  const allBars = data?.bars ?? [];

  const handleSearchSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = searchInput.trim().toUpperCase();
    if (!cleaned) return;
    selectSymbol(filteredOptions.length === 1 ? filteredOptions[0].code : cleaned);
  };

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
          <form onSubmit={handleSearchSubmit} className="relative flex items-center gap-1.5">
            <div className="relative">
              <input
                type="text"
                role="combobox"
                aria-expanded={dropdownOpen && filteredOptions.length > 0}
                aria-autocomplete="list"
                aria-label="搜索或输入标的代码或名称"
                value={searchInput}
                onFocus={() => setDropdownOpen(true)}
                onBlur={() => {
                  window.setTimeout(() => setDropdownOpen(false), 150);
                }}
                onChange={(e) => {
                  setSearchInput(e.target.value);
                  setDropdownOpen(true);
                  setActiveOptionIndex(0);
                }}
                onKeyDown={(e) => {
                  if (e.key === "Escape") {
                    setDropdownOpen(false);
                    setActiveOptionIndex(-1);
                    return;
                  }
                  if (!dropdownOpen || filteredOptions.length === 0) return;
                  if (e.key === "ArrowDown") {
                    e.preventDefault();
                    setActiveOptionIndex((prev) =>
                      prev < filteredOptions.length - 1 ? prev + 1 : 0
                    );
                  } else if (e.key === "ArrowUp") {
                    e.preventDefault();
                    setActiveOptionIndex((prev) =>
                      prev > 0 ? prev - 1 : filteredOptions.length - 1
                    );
                  } else if (e.key === "Enter" && activeOptionIndex >= 0) {
                    e.preventDefault();
                    const target = filteredOptions[activeOptionIndex];
                    if (target) selectSymbol(target.code);
                  }
                }}
                placeholder="搜索代码或名称（↑↓ 选择，Enter 确认）"
                className="w-64 rounded-md border border-slate-200 px-2.5 py-1.5 text-xs focus:border-slate-900 focus:outline-none"
              />
              {dropdownOpen && filteredOptions.length > 0 && (
                <ul
                  role="listbox"
                  className="absolute left-0 top-full z-20 mt-1 max-h-60 w-72 overflow-y-auto rounded-lg border border-slate-200 bg-white py-1 text-xs shadow-lg"
                >
                  {filteredOptions.map((opt, idx) => (
                    <li key={opt.code} role="option" aria-selected={idx === activeOptionIndex}>
                      <button
                        type="button"
                        onMouseEnter={() => setActiveOptionIndex(idx)}
                        onMouseDown={(e) => {
                          e.preventDefault();
                          selectSymbol(opt.code);
                        }}
                        className={`flex w-full items-center justify-between px-3 py-1.5 text-left ${
                          idx === activeOptionIndex
                            ? "bg-slate-900 text-white"
                            : opt.code === effectiveCode
                              ? "bg-sky-50 font-semibold text-sky-800"
                              : "text-slate-800 hover:bg-slate-100"
                        }`}
                      >
                        <span>
                          <span className="font-mono font-medium">{opt.code}</span> · {opt.name}
                        </span>
                        {opt.assetType && (
                          <span
                            className={`text-[10px] ${
                              idx === activeOptionIndex ? "text-slate-300" : "text-slate-400"
                            }`}
                          >
                            {opt.assetType}
                          </span>
                        )}
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </div>
            <button
              type="submit"
              className="rounded-md bg-slate-900 px-3 py-1.5 text-xs font-medium text-white transition hover:bg-slate-800"
            >
              诊断
            </button>
          </form>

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
        <section className="space-y-5 rounded-lg border border-slate-200 bg-white p-6">
          <div className="flex items-start gap-3">
            <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-slate-100 text-slate-500">
              <Search className="h-4 w-4" />
            </div>
            <div>
              <h2 className="text-sm font-semibold text-slate-900">请选择要诊断的标的</h2>
              <p className="mt-0.5 text-xs text-slate-500">
                在上方搜索代码或名称，或点击下方快捷标签开始计算日 K 线、技术指标与信号拆解。
              </p>
            </div>
          </div>

          {holdingOptions.length > 0 && (
            <div className="space-y-2">
              <div className="text-[11px] font-medium text-slate-500">
                {account === "live" ? "实盘" : "模拟盘"}当前持仓（{holdingOptions.length}）
              </div>
              <div className="flex flex-wrap gap-2">
                {holdingOptions.map((item) => (
                  <button
                    key={item.code}
                    type="button"
                    onClick={() => selectSymbol(item.code)}
                    className="inline-flex items-center gap-1.5 rounded-md border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs text-slate-800 transition-colors hover:border-slate-400 hover:bg-white"
                  >
                    <span className="font-mono font-semibold text-slate-900">{item.code}</span>
                    <span>{item.name}</span>
                    {typeof item.pnlPct === "number" && (
                      <span
                        className={`font-mono text-[11px] font-medium ${
                          item.pnlPct >= 0 ? "text-red-600" : "text-green-600"
                        }`}
                      >
                        {fmtDiagPct(item.pnlPct)}
                      </span>
                    )}
                  </button>
                ))}
              </div>
            </div>
          )}

          {quickUniverseOptions.length > 0 && (
            <div className="space-y-2">
              <div className="text-[11px] font-medium text-slate-500">股票池快捷入口</div>
              <div className="flex flex-wrap gap-2">
                {quickUniverseOptions.map((opt) => (
                  <button
                    key={opt.code}
                    type="button"
                    onClick={() => selectSymbol(opt.code)}
                    className="inline-flex items-center gap-1.5 rounded-md border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-700 transition-colors hover:border-slate-400 hover:bg-slate-50 hover:text-slate-900"
                  >
                    <span className="font-mono font-medium text-slate-900">{opt.code}</span>
                    <span>{opt.name}</span>
                  </button>
                ))}
              </div>
            </div>
          )}

          {holdingOptions.length === 0 && quickUniverseOptions.length === 0 && draftQuery.isLoading && (
            <div className="text-xs text-slate-400">正在加载快捷标的列表...</div>
          )}
        </section>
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
