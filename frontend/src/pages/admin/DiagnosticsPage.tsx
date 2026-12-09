import React, { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import type { EChartsCoreOption } from "echarts/core";
import {
  fetchAdminDiagnostics,
  fetchAdminDraft,
  type AccountType,
} from "../../api/client";
import {
  CandlestickChart,
  type PriceLineMarker,
} from "../../components/charts/CandlestickChart";
import { StatChart } from "../../components/charts/StatChart";
import { CHART_TOKENS } from "../../theme/chartTokens";

function fmtPrice(v: number | null | undefined): string {
  if (v == null || v <= 0) return "-";
  return v < 10 ? v.toFixed(3) : v.toFixed(2);
}

function fmtPct(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return "-";
  const sign = v > 0 ? "+" : "";
  return `${sign}${(v * 100).toFixed(2)}%`;
}

export const DiagnosticsPage: React.FC = () => {
  const draftQuery = useQuery({
    queryKey: ["admin-draft"],
    queryFn: fetchAdminDraft,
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

  const [selectedCode, setSelectedCode] = useState<string>("SH600519");
  const [searchInput, setSearchInput] = useState<string>("");
  const [range, setRange] = useState<"120d" | "250d" | "all">("120d");
  const [source, setSource] = useState<"release" | "draft">("release");
  const [account, setAccount] = useState<AccountType>("paper");
  const [showMA, setShowMA] = useState<boolean>(true);
  const [showBoll, setShowBoll] = useState<boolean>(false);
  const [visibleRange, setVisibleRange] = useState<{ from: string; to: string } | null>(null);

  const effectiveCode = useMemo(() => {
    if (selectedCode) return selectedCode;
    return universeOptions[0]?.code ?? "SH600519";
  }, [selectedCode, universeOptions]);

  const diagQuery = useQuery({
    queryKey: ["admin-diagnostics", effectiveCode, range, source, account],
    queryFn: () =>
      fetchAdminDiagnostics(effectiveCode, {
        range,
        source,
        account,
      }),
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

  const priceLines = useMemo<PriceLineMarker[]>(() => {
    const sig = data?.signal;
    if (!sig) return [];
    const lines: PriceLineMarker[] = [];
    if (sig.risk.hard_stop_price && sig.risk.hard_stop_price > 0) {
      lines.push({
        price: sig.risk.hard_stop_price,
        title: "硬止损",
        color: CHART_TOKENS.down,
        dashed: false,
      });
    }
    if (sig.risk.trailing_stop_price && sig.risk.trailing_stop_price > 0) {
      lines.push({
        price: sig.risk.trailing_stop_price,
        title: "移动止盈",
        color: CHART_TOKENS.warning,
        dashed: true,
      });
    }
    if (sig.next_buy_trigger_price && sig.next_buy_trigger_price > 0) {
      lines.push({
        price: sig.next_buy_trigger_price,
        title: "买点观察",
        color: CHART_TOKENS.up,
        dashed: true,
      });
    }
    if (sig.next_sell_trigger_price && sig.next_sell_trigger_price > 0) {
      lines.push({
        price: sig.next_sell_trigger_price,
        title: "卖点警戒",
        color: CHART_TOKENS.secondary,
        dashed: true,
      });
    }
    return lines;
  }, [data?.signal]);

  const macdRsiOption = useMemo<EChartsCoreOption>(() => {
    const dates = syncedBars.map((b) => b.trade_date);
    return {
      animation: false,
      tooltip: { trigger: "axis", axisPointer: { type: "cross" } },
      legend: {
        top: 4,
        left: 12,
        textStyle: { fontSize: 11, color: CHART_TOKENS.text },
        data: ["DIF", "DEA", "MACD柱", "RSI14"],
      },
      grid: [
        { left: 52, right: 24, top: 30, height: "38%" },
        { left: 52, right: 24, top: "62%", height: "28%" },
      ],
      xAxis: [
        { type: "category", data: dates, gridIndex: 0, axisLabel: { show: false } },
        {
          type: "category",
          data: dates,
          gridIndex: 1,
          axisLabel: { fontSize: 10, color: CHART_TOKENS.mutedText },
        },
      ],
      yAxis: [
        {
          type: "value",
          gridIndex: 0,
          splitLine: { lineStyle: { color: CHART_TOKENS.grid } },
          axisLabel: { fontSize: 10, color: CHART_TOKENS.mutedText },
        },
        {
          type: "value",
          gridIndex: 1,
          min: 0,
          max: 100,
          splitLine: { lineStyle: { color: CHART_TOKENS.grid } },
          axisLabel: { fontSize: 10, color: CHART_TOKENS.mutedText },
        },
      ],
      series: [
        {
          name: "MACD柱",
          type: "bar",
          xAxisIndex: 0,
          yAxisIndex: 0,
          data: syncedBars.map((b) => ({
            value: b.macd_hist ?? 0,
            itemStyle: {
              color: (b.macd_hist ?? 0) >= 0 ? CHART_TOKENS.up : CHART_TOKENS.down,
            },
          })),
        },
        {
          name: "DIF",
          type: "line",
          showSymbol: false,
          xAxisIndex: 0,
          yAxisIndex: 0,
          lineStyle: { width: 1.5, color: CHART_TOKENS.macdDif },
          data: syncedBars.map((b) => b.macd_dif ?? null),
        },
        {
          name: "DEA",
          type: "line",
          showSymbol: false,
          xAxisIndex: 0,
          yAxisIndex: 0,
          lineStyle: { width: 1.5, color: CHART_TOKENS.macdDea },
          data: syncedBars.map((b) => b.macd_dea ?? null),
        },
        {
          name: "RSI14",
          type: "line",
          showSymbol: false,
          xAxisIndex: 1,
          yAxisIndex: 1,
          lineStyle: { width: 1.5, color: CHART_TOKENS.rsi },
          data: syncedBars.map((b) => b.rsi14 ?? null),
          markLine: {
            silent: true,
            symbol: "none",
            lineStyle: { type: "dashed", color: CHART_TOKENS.mutedText },
            data: [{ yAxis: 70 }, { yAxis: 30 }],
          },
        },
      ],
    };
  }, [syncedBars]);

  const factorBarOption = useMemo<EChartsCoreOption>(() => {
    const bd = data?.signal?.breakdown;
    const scores = bd?.component_scores ?? {};
    const labels = bd?.component_labels ?? {};
    const keys = Object.keys(scores);
    return {
      animation: false,
      tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
      grid: { left: 96, right: 24, top: 12, bottom: 20 },
      xAxis: {
        type: "value",
        min: 0,
        max: 100,
        splitLine: { lineStyle: { color: CHART_TOKENS.grid } },
        axisLabel: { fontSize: 10 },
      },
      yAxis: {
        type: "category",
        data: keys.map((k) => labels[k] ?? k),
        axisLabel: { fontSize: 11, color: CHART_TOKENS.text },
      },
      series: [
        {
          type: "bar",
          barWidth: 16,
          data: keys.map((k) => {
            const v = Number(scores[k] ?? 0);
            return {
              value: Number(v.toFixed(1)),
              itemStyle: {
                color: v >= 60 ? CHART_TOKENS.up : v <= 40 ? CHART_TOKENS.down : CHART_TOKENS.primary,
                borderRadius: [0, 4, 4, 0],
              },
            };
          }),
        },
      ],
    };
  }, [data?.signal]);

  const handleSearchSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = searchInput.trim().toUpperCase();
    if (cleaned) {
      setSelectedCode(cleaned);
      setVisibleRange(null);
    }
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
                  onClick={() => setAccount(acct)}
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
          <form onSubmit={handleSearchSubmit} className="flex items-center gap-1.5">
            <input
              type="text"
              value={searchInput}
              onChange={(e) => setSearchInput(e.target.value)}
              placeholder="输入代码如 600519 / SH510300"
              className="w-48 rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs focus:border-slate-900 focus:outline-none"
            />
            <button
              type="submit"
              className="rounded-lg bg-slate-900 px-3 py-1.5 text-xs font-medium text-white hover:bg-slate-800"
            >
              诊断
            </button>
          </form>

          {universeOptions.length > 0 && (
            <select
              aria-label="选择股票池标的"
              value={selectedCode}
              onChange={(e) => {
                setSelectedCode(e.target.value);
                setVisibleRange(null);
              }}
              className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-800"
            >
              {universeOptions.map((opt) => (
                <option key={opt.code} value={opt.code}>
                  {opt.code} · {opt.name}
                </option>
              ))}
            </select>
          )}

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
          {/* Left: K-line + Linked MACD/RSI */}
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
                      ¥{fmtPrice(data.signal.price)}
                    </span>
                    <span
                      className={`font-semibold ${
                        data.signal.change_pct >= 0 ? "text-red-600" : "text-green-600"
                      }`}
                    >
                      {fmtPct(data.signal.change_pct)}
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

          {/* Right: Factor Breakdown & Risk Panel */}
          <div className="space-y-4 lg:col-span-4">
            <section className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
              <h2 className="text-sm font-bold text-slate-900">多维因子拆解</h2>
              {data.signal ? (
                <>
                  <div className="mt-2">
                    <StatChart option={factorBarOption} height={190} testId="diag-factor-chart" />
                  </div>
                  <div className="mt-3 space-y-1.5 text-xs">
                    <div className="font-semibold text-slate-700">核心打分理由</div>
                    {(data.signal.breakdown.reasons ?? []).length > 0 ? (
                      <ul className="list-disc space-y-1 pl-4 text-slate-600">
                        {(data.signal.breakdown.reasons ?? []).map((r, idx) => (
                          <li key={idx}>{r}</li>
                        ))}
                      </ul>
                    ) : (
                      <p className="text-slate-400">暂无额外文字理由</p>
                    )}
                  </div>
                </>
              ) : (
                <p className="mt-2 text-xs text-slate-500">暂无信号评分数据</p>
              )}
            </section>

            <section className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
              <h2 className="text-sm font-bold text-slate-900">风控止损与观察价位</h2>
              <dl className="mt-2 grid grid-cols-2 gap-2 text-xs">
                <div className="rounded-lg bg-slate-50 p-2">
                  <dt className="text-slate-500">硬止损价</dt>
                  <dd className="mt-0.5 font-mono font-bold text-green-700">
                    {fmtPrice(data.signal?.risk.hard_stop_price)}
                  </dd>
                </div>
                <div className="rounded-lg bg-slate-50 p-2">
                  <dt className="text-slate-500">移动止盈价</dt>
                  <dd className="mt-0.5 font-mono font-bold text-amber-700">
                    {fmtPrice(data.signal?.risk.trailing_stop_price)}
                  </dd>
                </div>
                <div className="rounded-lg bg-slate-50 p-2">
                  <dt className="text-slate-500">明日买点触发</dt>
                  <dd className="mt-0.5 font-mono font-bold text-red-600">
                    {fmtPrice(data.signal?.next_buy_trigger_price)}
                  </dd>
                </div>
                <div className="rounded-lg bg-slate-50 p-2">
                  <dt className="text-slate-500">明日卖点警戒</dt>
                  <dd className="mt-0.5 font-mono font-bold text-purple-700">
                    {fmtPrice(data.signal?.next_sell_trigger_price)}
                  </dd>
                </div>
              </dl>

              {data.signal && (data.signal.risk.block_reasons ?? []).length > 0 && (
                <div className="mt-3 rounded-lg border border-red-200 bg-red-50 p-2.5 text-xs text-red-700">
                  <div className="font-semibold">风控拦截原因</div>
                  <ul className="mt-1 list-disc pl-4">
                    {(data.signal.risk.block_reasons ?? []).map((b, i) => (
                      <li key={i}>{b}</li>
                    ))}
                  </ul>
                </div>
              )}

              {data.position && (
                <div className="mt-3 rounded-lg border border-slate-200 bg-slate-50 p-2.5 text-xs">
                  <div className="font-semibold text-slate-800">当前账本持仓 ({account})</div>
                  <div className="mt-1 grid grid-cols-2 gap-1 text-slate-600">
                    <span>持股：{data.position.total_shares} 股</span>
                    <span>可卖：{data.position.available_shares} 股</span>
                    <span>成本：¥{fmtPrice(data.position.avg_cost)}</span>
                    <span
                      className={
                        data.position.unrealized_pnl >= 0 ? "text-red-600" : "text-green-600"
                      }
                    >
                      浮盈：{fmtPct(data.position.unrealized_pnl_pct)}
                    </span>
                  </div>
                </div>
              )}
            </section>
          </div>
        </div>
      )}
    </div>
  );
};
