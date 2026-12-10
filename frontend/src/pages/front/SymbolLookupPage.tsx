import React, { useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import {
  AlertCircle,
  AlertTriangle,
  LineChart,
  RefreshCw,
  Search,
  Shield,
} from "lucide-react";
import {
  fetchFrontDecision,
  fetchFrontSymbolDetail,
  searchFrontSymbols,
  type AccountType,
  type DecisionMode,
  type FrontSymbolSearchItemDTO,
} from "@/api/client";
import { FrontLayout } from "@/components/front/FrontLayout";
import { useDebouncedValue } from "@/hooks/useDebouncedValue";
import { formatPct, formatPrice } from "@/theme/chartTokens";

const FACTOR_LABELS: Record<string, string> = {
  trend_quality: "趋势质量",
  tail_stability: "尾部稳定",
  volume_price_alpha: "量价 Alpha",
  pullback_control: "回撤控制",
};

const ACTION_BADGE_STYLES: Record<string, string> = {
  BUY: "bg-red-50 text-red-700 ring-1 ring-inset ring-red-200/80",
  SELL: "bg-green-50 text-green-700 ring-1 ring-inset ring-green-200/80",
  HOLD: "bg-slate-100 text-slate-700 ring-1 ring-inset ring-slate-200",
  WAIT: "bg-slate-100 text-slate-600 ring-1 ring-inset ring-slate-200",
};

const ACTION_LABELS: Record<string, string> = {
  BUY: "建议买入",
  SELL: "建议卖出",
  HOLD: "继续持有",
  WAIT: "观望等待",
};

export const SymbolLookupPage: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  const account: AccountType =
    searchParams.get("account") === "live" ? "live" : "paper";
  const initialCode = searchParams.get("code") || "";

  const [queryInput, setQueryInput] = useState(initialCode);
  const debouncedQuery = useDebouncedValue(queryInput.trim(), 250);
  const [selectedCode, setSelectedCode] = useState(initialCode);
  const [mode, setMode] = useState<DecisionMode>("preclose");
  const [useLiveQuote, setUseLiveQuote] = useState(false);

  const decisionQuery = useQuery({
    queryKey: ["front-decision", account, mode],
    queryFn: ({ signal }) => fetchFrontDecision(account, mode, signal),
    retry: 1,
  });
  const headerMeta = decisionQuery.data;

  const searchQuery = useQuery({
    queryKey: ["front-symbol-search", debouncedQuery, account, mode],
    queryFn: ({ signal }) =>
      searchFrontSymbols(debouncedQuery, account, mode, 24, signal),
    placeholderData: keepPreviousData,
    staleTime: 15_000,
  });

  const detailQuery = useQuery({
    queryKey: [
      "front-symbol-detail",
      selectedCode,
      account,
      mode,
      useLiveQuote ? "live" : "snapshot",
    ],
    queryFn: ({ signal }) =>
      fetchFrontSymbolDetail(selectedCode, account, mode, signal, useLiveQuote),
    enabled: Boolean(selectedCode.trim()),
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
    setSelectedCode(clean);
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

  const scoreTone = useMemo(() => {
    if (!detail) return "text-slate-900";
    if (detail.score >= 85) return "text-red-600";
    if (detail.score >= 65) return "text-amber-600";
    return "text-slate-700";
  }, [detail]);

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
              个股查询
            </h1>
            <span className="text-xs text-slate-500">
              评分、建议限价、风控止损位与 4 维因子拆解
            </span>
          </div>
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
        </div>

        <form onSubmit={handleSubmitSearch} className="flex flex-wrap gap-2">
          <div className="relative min-w-[240px] flex-1">
            <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
            <input
              type="text"
              value={queryInput}
              onChange={(e) => setQueryInput(e.target.value)}
              placeholder="输入代码、名称或行业（例如：601595 / 上海电影 / 银行）"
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
            查询个股
          </button>
        </form>
      </section>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
        {/* Left: Candidate & Quick-Pick List */}
        <section className="flex max-h-[700px] flex-col overflow-hidden rounded-lg border border-slate-200 bg-white lg:col-span-4">
          <div className="flex items-center justify-between border-b border-slate-200 bg-slate-50/80 px-3.5 py-2.5">
            <span className="text-[11px] font-medium text-slate-600">
              {queryInput.trim()
                ? `匹配结果（${candidates.length}）`
                : `快捷选股 · 持仓与高分标的（${candidates.length}）`}
            </span>
            {searchQuery.isFetching && (
              <span className="text-[11px] text-slate-400">检索中...</span>
            )}
          </div>
          <div className="flex-1 divide-y divide-slate-100 overflow-y-auto">
            {candidates.length === 0 ? (
              <div className="p-6 text-center text-xs text-slate-400">
                未找到匹配的本地标的，可直接输入完整 6 位代码按回车查询。
              </div>
            ) : (
              candidates.map((item: FrontSymbolSearchItemDTO) => {
                const isSelected =
                  selectedCode.toUpperCase() === item.code.toUpperCase();
                return (
                  <button
                    key={item.code}
                    type="button"
                    data-testid={`lookup-candidate-${item.code}`}
                    onClick={() => handleSelectSymbol(item.code)}
                    className={`flex w-full cursor-pointer items-center justify-between gap-2 px-3.5 py-2.5 text-left transition ${
                      isSelected
                        ? "bg-slate-900 text-white"
                        : "text-slate-900 hover:bg-slate-50"
                    }`}
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-1.5">
                        <span className="truncate text-xs font-semibold">
                          {item.name}
                        </span>
                        <span
                          className={`font-mono text-[11px] ${
                            isSelected ? "text-slate-300" : "text-slate-400"
                          }`}
                        >
                          {item.code}
                        </span>
                        {item.is_held && (
                          <span
                            className={`rounded px-1 py-0.5 text-[10px] font-medium ${
                              isSelected
                                ? "bg-white/20 text-white"
                                : "bg-slate-100 text-slate-700"
                            }`}
                          >
                            持仓
                          </span>
                        )}
                      </div>
                      <div
                        className={`mt-0.5 flex items-center gap-2 text-[11px] ${
                          isSelected ? "text-slate-300" : "text-slate-500"
                        }`}
                      >
                        {item.industry && <span>{item.industry}</span>}
                        {item.suggested_limit_price != null && (
                          <span className="font-mono">
                            限价 {formatPrice(item.suggested_limit_price)}
                          </span>
                        )}
                      </div>
                    </div>
                    <div className="shrink-0 text-right">
                      {item.score != null ? (
                        <div
                          className={`font-mono text-xs font-semibold ${
                            isSelected
                              ? "text-amber-300"
                              : item.score >= 85
                                ? "text-red-600"
                                : "text-slate-800"
                          }`}
                        >
                          {item.score.toFixed(1)}
                        </div>
                      ) : (
                        <div className="text-xs text-slate-400">-</div>
                      )}
                      {item.rank != null && (
                        <div
                          className={`font-mono text-[10px] ${
                            isSelected ? "text-slate-400" : "text-slate-400"
                          }`}
                        >
                          #{item.rank}
                        </div>
                      )}
                    </div>
                  </button>
                );
              })
            )}
          </div>
        </section>

        {/* Right: Detailed Stock Snapshot */}
        <section className="space-y-4 lg:col-span-8">
          {!selectedCode && (
            <div className="space-y-2 rounded-lg border border-dashed border-slate-300 bg-white p-12 text-center">
              <Search className="mx-auto h-6 w-6 text-slate-300" />
              <div className="text-sm font-medium text-slate-700">
                在左侧选择一只股票，或上方输入代码/名称开始查询
              </div>
              <p className="text-xs text-slate-400">
                可查看该股的综合评分、股池排名、买卖建议限价、硬止损/移动止盈位及 4 维因子拆解。
              </p>
            </div>
          )}

          {selectedCode && detailQuery.isLoading && (
            <div className="rounded-lg border border-slate-200 bg-white p-10 text-center text-xs text-slate-500">
              正在计算 {selectedCode} 的评分、建议限价与风控参数...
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
            <div data-testid="symbol-lookup-result" className="space-y-4">
              {/* Primary Flattened Summary Panel — single border, internal hairline bands */}
              <div className="overflow-hidden rounded-lg border border-slate-200 bg-white">
                {/* Band 1: Identity, Price & Score */}
                <div className="flex flex-wrap items-start justify-between gap-4 p-5">
                  <div>
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-lg font-semibold text-slate-900">
                        {detail.name}
                      </h2>
                      <span className="font-mono text-xs text-slate-500">
                        {detail.code}
                      </span>
                      {detail.industry && (
                        <span className="text-xs text-slate-400">
                          · {detail.industry}
                        </span>
                      )}
                      <span className="inline-flex items-center gap-1 text-[11px] text-slate-500">
                        <span
                          className={`h-1.5 w-1.5 rounded-full ${
                            detail.in_watchlist ? "bg-emerald-500" : "bg-slate-300"
                          }`}
                        />
                        {detail.in_watchlist ? "生产股池内" : "股池外标的"}
                      </span>
                      {detail.protected_holding && (
                        <span className="inline-flex items-center gap-1 rounded bg-amber-50 px-1.5 py-0.5 text-[11px] font-medium text-amber-800 ring-1 ring-inset ring-amber-200">
                          <Shield className="h-3 w-3" />
                          脱池保护态
                        </span>
                      )}
                    </div>
                    <div className="mt-2.5 flex flex-wrap items-baseline gap-3">
                      <span className="font-mono text-2xl font-bold text-slate-900">
                        ¥{formatPrice(detail.price)}
                      </span>
                      <span
                        className={`font-mono text-sm font-semibold ${
                          detail.change_pct >= 0
                            ? "text-red-600"
                            : "text-green-600"
                        }`}
                      >
                        {formatPct(detail.change_pct, true)}
                      </span>
                      {detail.as_of_date && (
                        <span className="font-mono text-[11px] text-slate-400">
                          {detail.as_of_date}
                        </span>
                      )}
                    </div>
                  </div>

                  <div className="flex flex-col items-end gap-2">
                    <div className="flex items-center gap-2">
                      <span
                        className={`rounded px-2.5 py-1 text-[11px] font-semibold ${
                          ACTION_BADGE_STYLES[detail.action] ||
                          "bg-slate-100 text-slate-700 ring-1 ring-inset ring-slate-200"
                        }`}
                      >
                        {ACTION_LABELS[detail.action] || detail.action} ({detail.action})
                      </span>
                      <button
                        type="button"
                        onClick={handleRefreshLiveQuote}
                        disabled={detailQuery.isFetching}
                        data-testid="refresh-live-quote-btn"
                        className="inline-flex cursor-pointer items-center gap-1.5 rounded border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-50"
                      >
                        <RefreshCw
                          className={`h-3 w-3 ${
                            detailQuery.isFetching ? "animate-spin" : ""
                          }`}
                        />
                        刷新实时盘口限价
                      </button>
                    </div>
                    <div className="flex items-baseline gap-2.5">
                      <div className="text-right">
                        <span className="mr-1.5 text-[11px] text-slate-500">
                          综合评分
                        </span>
                        <span className={`font-mono text-xl font-bold ${scoreTone}`}>
                          {detail.score.toFixed(1)}
                        </span>
                      </div>
                      {detail.rank != null && detail.universe_size ? (
                        <span className="font-mono text-[11px] text-slate-500">
                          #{detail.rank} / {detail.universe_size}
                        </span>
                      ) : null}
                    </div>
                  </div>
                </div>

                {/* Band 2: Flat Limit Price & Order Book Band */}
                <div className="grid grid-cols-1 gap-4 border-t border-slate-200 bg-slate-50/70 px-5 py-3.5 sm:grid-cols-3">
                  <div>
                    <div className="text-[11px] font-medium text-slate-500">
                      建议限价
                    </div>
                    <div className="mt-0.5 font-mono text-lg font-bold text-slate-900">
                      {detail.suggested_limit_price != null
                        ? `¥${formatPrice(detail.suggested_limit_price)}`
                        : "—"}
                    </div>
                    <div className="mt-0.5 text-[11px] text-slate-500">
                      {detail.limit_price_note || "基于最新价估算"}
                    </div>
                  </div>
                  <div className="space-y-1.5 text-xs">
                    <div className="flex items-center justify-between text-slate-500">
                      <span>买入建议限价</span>
                      <span className="font-mono font-semibold text-red-600">
                        {detail.buy_limit_price != null
                          ? `¥${formatPrice(detail.buy_limit_price)}`
                          : "—"}
                      </span>
                    </div>
                    <div className="flex items-center justify-between text-slate-500">
                      <span>卖出建议限价</span>
                      <span className="font-mono font-semibold text-green-700">
                        {detail.sell_limit_price != null
                          ? `¥${formatPrice(detail.sell_limit_price)}`
                          : "—"}
                      </span>
                    </div>
                  </div>
                  <div className="space-y-1.5 text-xs">
                    <div className="flex items-center justify-between text-slate-500">
                      <span>L1 买一 / 卖一</span>
                      <span className="font-mono text-slate-800">
                        {detail.bid1_price != null || detail.ask1_price != null
                          ? `${formatPrice(detail.bid1_price)} / ${formatPrice(detail.ask1_price)}`
                          : "未拉取实时盘口"}
                      </span>
                    </div>
                    <div className="flex items-center justify-between text-slate-500">
                      <span>盘口点差</span>
                      <span className="font-mono text-slate-800">
                        {detail.spread_bps != null
                          ? `${detail.spread_bps.toFixed(1)} bps`
                          : "—"}
                      </span>
                    </div>
                  </div>
                </div>

                {/* Band 3: Flat 4-Column Risk Stops & Trigger Strip */}
                <div className="grid grid-cols-2 divide-y divide-slate-200 border-t border-slate-200 sm:grid-cols-4 sm:divide-x sm:divide-y-0">
                  <div className="px-4 py-3">
                    <div className="text-[11px] text-slate-500">硬止损价</div>
                    <div
                      className={`mt-1 font-mono ${
                        detail.hard_stop_price && detail.hard_stop_price > 0
                          ? "text-sm font-semibold text-green-700"
                          : "text-xs text-slate-400"
                      }`}
                    >
                      {detail.hard_stop_price && detail.hard_stop_price > 0
                        ? formatPrice(detail.hard_stop_price)
                        : "建仓后设置"}
                    </div>
                  </div>
                  <div className="px-4 py-3">
                    <div className="text-[11px] text-slate-500">移动止盈价</div>
                    <div
                      className={`mt-1 font-mono ${
                        detail.trailing_stop_price && detail.trailing_stop_price > 0
                          ? "text-sm font-semibold text-amber-700"
                          : "text-xs text-slate-400"
                      }`}
                    >
                      {detail.trailing_stop_price && detail.trailing_stop_price > 0
                        ? formatPrice(detail.trailing_stop_price)
                        : "盈利后激活"}
                    </div>
                  </div>
                  <div className="px-4 py-3">
                    <div className="text-[11px] text-slate-500">临界买入触发价</div>
                    <div
                      className={`mt-1 font-mono ${
                        detail.next_buy_trigger_price
                          ? "text-sm font-semibold text-red-600"
                          : "text-xs text-slate-300"
                      }`}
                    >
                      {detail.next_buy_trigger_price
                        ? formatPrice(detail.next_buy_trigger_price)
                        : "—"}
                    </div>
                  </div>
                  <div className="px-4 py-3">
                    <div className="text-[11px] text-slate-500">临界止损触发价</div>
                    <div
                      className={`mt-1 font-mono ${
                        detail.next_sell_trigger_price &&
                        detail.next_sell_trigger_price > 0
                          ? "text-sm font-semibold text-green-600"
                          : "text-xs text-slate-300"
                      }`}
                    >
                      {detail.next_sell_trigger_price &&
                      detail.next_sell_trigger_price > 0
                        ? formatPrice(detail.next_sell_trigger_price)
                        : "—"}
                    </div>
                  </div>
                </div>

                {/* Band 4: Position & Order Footer Strip */}
                {((detail.position_shares ?? 0) > 0 ||
                  (detail.suggested_shares ?? 0) > 0) && (
                  <div className="flex flex-wrap items-center justify-between gap-3 border-t border-slate-200 bg-slate-50/50 px-5 py-2.5 text-xs">
                    {(detail.position_shares ?? 0) > 0 ? (
                      <div className="flex flex-wrap items-center gap-4">
                        <span className="font-medium text-slate-800">
                          当前持仓：{detail.position_shares} 股（可用 {detail.available_shares} 股）
                        </span>
                        {detail.avg_cost != null && (
                          <span className="text-slate-500">
                            成本价{" "}
                            <strong className="font-mono text-slate-800">
                              ¥{formatPrice(detail.avg_cost)}
                            </strong>
                          </span>
                        )}
                        {detail.unrealized_pnl_pct != null && (
                          <span
                            className={`font-mono font-semibold ${
                              detail.unrealized_pnl_pct >= 0
                                ? "text-red-600"
                                : "text-green-600"
                            }`}
                          >
                            浮盈亏 {formatPct(detail.unrealized_pnl_pct, true)}
                          </span>
                        )}
                      </div>
                    ) : (
                      <span className="text-slate-500">当前账本未持有该标的</span>
                    )}
                    {(detail.suggested_shares ?? 0) > 0 && detail.order_side && (
                      <span className="font-medium text-slate-800">
                        今日建议：{detail.order_side === "BUY" ? "买入" : "卖出"}{" "}
                        <span className="font-mono font-semibold">
                          {detail.suggested_shares}
                        </span>{" "}
                        股
                        {detail.target_weight != null && (
                          <span className="text-slate-500">
                            （目标仓位{" "}
                            <span className="font-mono">
                              {formatPct(detail.target_weight)}
                            </span>
                            ）
                          </span>
                        )}
                      </span>
                    )}
                  </div>
                )}
              </div>

              {/* Factor Breakdown & Reasons */}
              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                <div className="space-y-3 rounded-lg border border-slate-200 bg-white p-4">
                  <h3 className="text-xs font-semibold text-slate-900">
                    4 维因子贡献分
                  </h3>
                  {detail.component_scores &&
                  Object.keys(detail.component_scores).length > 0 ? (
                    <div className="space-y-2.5">
                      {Object.entries(detail.component_scores).map(([k, v]) => (
                        <div key={k} className="space-y-1">
                          <div className="flex justify-between text-xs">
                            <span className="text-slate-600">
                              {FACTOR_LABELS[k] || k}
                            </span>
                            <span className="font-mono font-semibold text-slate-900">
                              {Number(v).toFixed(1)}
                            </span>
                          </div>
                          <div className="h-1.5 overflow-hidden rounded-full bg-slate-100">
                            <div
                              className="h-full rounded-full bg-slate-800"
                              style={{
                                width: `${Math.max(0, Math.min(100, Number(v)))}%`,
                              }}
                            />
                          </div>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <div className="text-xs text-slate-400">暂无因子拆解数据</div>
                  )}
                </div>

                <div className="space-y-3 rounded-lg border border-slate-200 bg-white p-4">
                  <div className="flex items-center justify-between">
                    <h3 className="text-xs font-semibold text-slate-900">
                      信号理由与风控提示
                    </h3>
                    <Link
                      to={`/admin/diagnostics?code=${encodeURIComponent(detail.code)}&account=${account}`}
                      className="inline-flex items-center gap-1 text-xs font-medium text-slate-600 hover:text-slate-900"
                    >
                      <LineChart className="h-3.5 w-3.5" />
                      查看完整 K 线 →
                    </Link>
                  </div>

                  {detail.reasons && detail.reasons.length > 0 && (
                    <ul className="list-disc space-y-1 pl-4 text-xs text-slate-700">
                      {detail.reasons.map((r, idx) => (
                        <li key={idx}>{r}</li>
                      ))}
                    </ul>
                  )}

                  {detail.block_reasons && detail.block_reasons.length > 0 && (
                    <div className="space-y-1 rounded-md border border-red-200 border-l-2 border-l-red-600 bg-red-50/70 p-3">
                      <div className="flex items-center gap-1.5 text-xs font-semibold text-red-800">
                        <AlertCircle className="h-3.5 w-3.5" />
                        风控阻断理由
                      </div>
                      <ul className="list-disc space-y-0.5 pl-4 text-xs text-red-700">
                        {detail.block_reasons.map((r, idx) => (
                          <li key={idx}>{r}</li>
                        ))}
                      </ul>
                    </div>
                  )}

                  {detail.warnings && detail.warnings.length > 0 && (
                    <div className="space-y-1 rounded-md border border-amber-200 border-l-2 border-l-amber-500 bg-amber-50/70 p-3">
                      <div className="flex items-center gap-1.5 text-xs font-semibold text-amber-800">
                        <AlertTriangle className="h-3.5 w-3.5" />
                        盘口与风控提醒
                      </div>
                      <ul className="list-disc space-y-0.5 pl-4 text-xs text-amber-800">
                        {detail.warnings.map((w, idx) => (
                          <li key={idx}>{w}</li>
                        ))}
                      </ul>
                    </div>
                  )}
                </div>
              </div>
            </div>
          )}
        </section>
      </div>
    </FrontLayout>
  );
};
