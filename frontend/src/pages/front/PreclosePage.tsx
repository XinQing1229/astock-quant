import React, { useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  RefreshCw,
  ChevronRight,
  Shield,
  AlertCircle,
  CheckCircle2,
} from "lucide-react";
import {
  fetchFrontDecision,
  subscribeJobEvents,
  triggerPrecloseRefresh,
  type AccountType,
  type ActionableOrderView,
  type AsyncJobRecord,
  type HoldingView,
  type TopCandidateView,
} from "../../api/client";
import { FrontLayout } from "../../components/front/FrontLayout";
import { OrderConfirmModal } from "../../components/front/OrderConfirmModal";
import { SymbolDetailDrawer } from "../../components/front/SymbolDetailDrawer";
import {
  JOB_STAGE_LABELS,
  formatAgeSeconds,
  formatMoney,
  formatPct,
  formatPrice,
} from "../../theme/chartTokens";

export const PreclosePage: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  const account: AccountType =
    searchParams.get("account") === "live" ? "live" : "paper";

  const queryClient = useQueryClient();
  const [activeJob, setActiveJob] = useState<AsyncJobRecord | null>(null);
  const [refreshError, setRefreshError] = useState<string>("");
  const [selectedSymbol, setSelectedSymbol] = useState<string | null>(null);
  const [confirmOrder, setConfirmOrder] = useState<ActionableOrderView | null>(null);
  const unsubRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    return () => {
      unsubRef.current?.();
    };
  }, []);

  useEffect(() => {
    unsubRef.current?.();
    unsubRef.current = null;
    setActiveJob(null);
    setRefreshError("");
  }, [account]);

  const handleAccountChange = (next: AccountType) => {
    setSearchParams({ account: next });
  };

  const { data, isLoading, error } = useQuery({
    queryKey: ["front-decision", account, "preclose"],
    queryFn: () => fetchFrontDecision(account, "preclose"),
    retry: 1,
  });

  const handleTriggerRefresh = async () => {
    setRefreshError("");
    unsubRef.current?.();
    try {
      const res = await triggerPrecloseRefresh(account);
      setActiveJob({
        job_id: res.job_id,
        job_type: "preclose_refresh",
        lock_class: "DATA_WRITE",
        status: res.status,
        progress_pct: res.status === "succeeded" ? 100 : 5,
        stage: res.reused ? "running" : "queued",
        error_message: "",
        created_at: new Date().toISOString(),
      });
      if (res.status === "succeeded") {
        await queryClient.invalidateQueries({
          queryKey: ["front-decision", account, "preclose"],
        });
        return;
      }
      unsubRef.current = subscribeJobEvents(
        res.job_id,
        (job) => {
          setActiveJob(job);
          if (job.status === "succeeded") {
            void queryClient.invalidateQueries({
              queryKey: ["front-decision", account, "preclose"],
            });
          } else if (job.status === "failed" || job.status === "cancelled") {
            setRefreshError(job.error_message || "14:30 盘口刷新失败，已保留上一份有效快照。");
          }
        },
        (err) => {
          setRefreshError(`进度连接异常：${err.message}`);
        }
      );
    } catch (err) {
      setRefreshError(
        err instanceof Error ? err.message : "提交 14:30 刷新任务失败"
      );
    }
  };

  const summary = (data?.account_summary ?? {}) as Record<string, number | string>;
  const regime = (data?.market_regime ?? {}) as Record<string, number | string>;
  const ddGuard = (data?.dd_guard ?? null) as Record<string, string | number> | null;
  const actionableOrders = (data?.actionable_orders ?? []) as unknown as ActionableOrderView[];
  const holdings = (data?.holdings ?? []) as unknown as HoldingView[];
  const topCandidates = (data?.top_candidates ?? []) as unknown as TopCandidateView[];

  const isRefreshing =
    activeJob !== null &&
    (activeJob.status === "queued" || activeJob.status === "running");

  return (
    <FrontLayout
      account={account}
      onAccountChange={handleAccountChange}
      versionTag={data?.version_tag}
      generatedAt={data?.generated_at}
      ageSeconds={data?.age_seconds}
      hasNewerRelease={data?.has_newer_release}
      isIntradayPreview={data?.is_intraday_preview}
      pendingCorporateActions={data?.pending_corporate_actions}
      onRefreshForNewRelease={handleTriggerRefresh}
    >
      {/* Top action bar */}
      <section className="rounded-2xl bg-white border border-slate-200 p-4 shadow-sm flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-lg font-bold text-slate-900">
            尾盘决策 14:30–14:55 · 持仓与调仓建议
          </h1>
          <p className="text-xs text-slate-500 mt-0.5">
            基准日：{data?.as_of_date || "-"} · 档位：{data?.profile_name || "-"} · 大盘环境：
            <strong className="text-slate-800">{String(regime.regime || "-")}</strong>
            {regime.max_total_exposure !== undefined && (
              <> · 总仓上限 {formatPct(Number(regime.max_total_exposure))}</>
            )}
          </p>
        </div>

        <button
          type="button"
          onClick={handleTriggerRefresh}
          disabled={isRefreshing}
          data-testid="refresh-preclose-btn"
          className="inline-flex items-center gap-2 px-4 py-2.5 rounded-xl bg-slate-900 text-white text-sm font-semibold hover:bg-slate-800 disabled:opacity-60 cursor-pointer transition shadow-sm"
        >
          <RefreshCw className={`w-4 h-4 ${isRefreshing ? "animate-spin" : ""}`} />
          {isRefreshing ? "正在计算 14:30 实时盘口..." : "刷新最新 14:30 盘口"}
        </button>
      </section>

      {/* Async SSE progress bar */}
      {isRefreshing && activeJob && (
        <section
          data-testid="refresh-progress-bar"
          className="rounded-xl border border-sky-200 bg-sky-50 p-4 space-y-2"
        >
          <div className="flex items-center justify-between text-xs text-sky-900 font-medium">
            <span>
              {JOB_STAGE_LABELS[activeJob.stage || "running"] || activeJob.stage || "执行中"}
            </span>
            <span className="font-mono">{activeJob.progress_pct ?? 0}%</span>
          </div>
          <div className="h-2 rounded-full bg-sky-200 overflow-hidden">
            <div
              className="h-full bg-sky-600 transition-all duration-300"
              style={{ width: `${Math.max(5, activeJob.progress_pct ?? 0)}%` }}
            />
          </div>
        </section>
      )}

      {/* Refresh failure retains previous valid snapshot */}
      {refreshError && (
        <section
          data-testid="refresh-error-banner"
          className="rounded-xl border border-red-300 bg-red-50 p-4 flex flex-wrap items-center justify-between gap-3 text-sm text-red-900"
        >
          <div className="flex items-start gap-2.5">
            <AlertCircle className="w-5 h-5 text-red-600 shrink-0 mt-0.5" />
            <div>
              <div className="font-semibold">{refreshError}</div>
              {data?.generated_at && (
                <div className="text-xs text-red-700 mt-0.5">
                  当前仍展示上一份有效快照（生成于 {formatAgeSeconds(data.age_seconds ?? 0)}），未清空页面。
                </div>
              )}
            </div>
          </div>
          <button
            type="button"
            onClick={handleTriggerRefresh}
            className="px-3 py-1.5 rounded-lg bg-red-600 text-white text-xs font-semibold hover:bg-red-700 cursor-pointer"
          >
            重试刷新
          </button>
        </section>
      )}

      {/* Drawdown guard alert */}
      {ddGuard && ddGuard.active_level && ddGuard.active_level !== "NORMAL" && (
        <section className="rounded-xl border border-amber-300 bg-amber-50 px-4 py-3 text-xs text-amber-900">
          <strong>回撤风控护栏 ({String(ddGuard.active_level)})：</strong>
          {String(ddGuard.message || "")}
        </section>
      )}

      {isLoading && !data && (
        <div className="rounded-2xl bg-white border border-slate-200 p-8 text-center text-sm text-slate-500">
          正在加载 {account === "live" ? "实盘" : "模拟盘"} 14:30 持仓建议...
        </div>
      )}

      {error && !data && (
        <div className="rounded-2xl bg-white border border-red-200 p-6 text-sm text-red-700">
          无法加载决策快照：{error instanceof Error ? error.message : "未知错误"}
        </div>
      )}

      {data && (
        <>
          {/* Compact KPI Strip */}
          <section className="grid grid-cols-2 sm:grid-cols-4 gap-3">
            <div className="rounded-xl bg-white border border-slate-200 p-3.5 shadow-xs">
              <div className="text-xs text-slate-500">总资产</div>
              <div className="text-lg font-bold text-slate-900 mt-0.5">
                {formatMoney(Number(summary.total_equity))}
              </div>
            </div>
            <div className="rounded-xl bg-white border border-slate-200 p-3.5 shadow-xs">
              <div className="text-xs text-slate-500">可用现金</div>
              <div className="text-lg font-bold text-slate-900 mt-0.5">
                {formatMoney(Number(summary.cash))}
              </div>
            </div>
            <div className="rounded-xl bg-white border border-slate-200 p-3.5 shadow-xs">
              <div className="text-xs text-slate-500">当前仓位</div>
              <div className="text-lg font-bold text-slate-900 mt-0.5">
                {formatPct(Number(summary.position_ratio))}
              </div>
            </div>
            <div className="rounded-xl bg-white border border-slate-200 p-3.5 shadow-xs">
              <div className="text-xs text-slate-500">累计盈亏</div>
              <div
                className={`text-lg font-bold mt-0.5 ${
                  Number(summary.total_pnl) >= 0 ? "text-red-600" : "text-green-600"
                }`}
              >
                {formatMoney(Number(summary.total_pnl), true)} (
                {formatPct(Number(summary.total_pnl_pct), true)})
              </div>
            </div>
          </section>

          {/* Actionable Orders */}
          <section className="rounded-2xl bg-white border border-slate-200 shadow-sm overflow-hidden">
            <div className="px-5 py-3.5 border-b border-slate-200 flex items-center justify-between">
              <h2 className="font-bold text-slate-900">
                今日可执行建议单（{actionableOrders.length} 笔，先卖后买）
              </h2>
              <span className="text-xs text-slate-500">
                红买绿卖 · 点击标的查看止损位与推荐理由
              </span>
            </div>

            {actionableOrders.length === 0 ? (
              <div className="p-6 text-center text-sm text-slate-500">
                今日暂无需要执行的调仓建议单。
              </div>
            ) : (
              <div className="divide-y divide-slate-100">
                {actionableOrders.map((o) => {
                  const isBuy = o.side === "BUY";
                  const done = o.status === "filled" || o.status === "skipped";
                  return (
                    <div
                      key={`${o.code}-${o.side}`}
                      data-testid={`order-row-${o.code}`}
                      className="px-5 py-3.5 flex flex-wrap items-center justify-between gap-3 hover:bg-slate-50/80 transition"
                    >
                      <button
                        type="button"
                        onClick={() => setSelectedSymbol(o.code)}
                        className="flex items-center gap-3 text-left cursor-pointer group"
                      >
                        <span
                          className={`px-2.5 py-1 rounded-md text-xs font-bold ${
                            isBuy
                              ? "bg-red-100 text-red-700"
                              : "bg-green-100 text-green-700"
                          }`}
                        >
                          {isBuy ? "买入" : "卖出"}
                        </span>
                        <div>
                          <div className="font-semibold text-slate-900 group-hover:text-sky-700 flex items-center gap-1.5">
                            <span>{o.name}</span>
                            <span className="text-xs font-mono text-slate-500">
                              {o.code}
                            </span>
                            {o.protected_holding && (
                              <span className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 text-[10px] font-semibold">
                                <Shield className="w-3 h-3" />
                                保护态
                              </span>
                            )}
                            <ChevronRight className="w-3.5 h-3.5 text-slate-400" />
                          </div>
                          <div className="text-xs text-slate-500 mt-0.5">
                            评分 {o.score.toFixed(1)} · 建议限价{" "}
                            <strong className="text-slate-700">
                              {formatPrice(o.suggested_limit_price || o.ref_price)}
                            </strong>{" "}
                            · 止损 {formatPrice(o.hard_stop_price)} · 移动止盈{" "}
                            {formatPrice(o.trailing_stop_price)}
                          </div>
                        </div>
                      </button>

                      <div className="flex items-center gap-4">
                        <div className="text-right text-xs">
                          <div className="font-bold text-slate-900">
                            剩余 {o.remaining_shares} / {o.suggested_shares} 股
                          </div>
                          <div className="text-slate-500">
                            状态：
                            {o.status === "filled"
                              ? "已全部成交"
                              : o.status === "partial"
                                ? `部分成交（已录 ${o.confirmed_shares} 股）`
                                : o.status === "skipped"
                                  ? "已跳过"
                                  : "待确认"}
                          </div>
                        </div>

                        {done ? (
                          <span className="inline-flex items-center gap-1 px-3 py-1.5 rounded-lg bg-slate-100 text-slate-500 text-xs font-medium">
                            <CheckCircle2 className="w-3.5 h-3.5" />
                            {o.status === "filled" ? "已入账" : "已跳过"}
                          </span>
                        ) : (
                          <button
                            type="button"
                            onClick={() => setConfirmOrder(o)}
                            data-testid={`confirm-order-btn-${o.code}`}
                            className={`px-3.5 py-2 rounded-lg text-xs font-semibold text-white cursor-pointer transition ${
                              isBuy
                                ? "bg-red-600 hover:bg-red-700"
                                : "bg-green-600 hover:bg-green-700"
                            }`}
                          >
                            {data.is_intraday_preview ? "预览锁定" : "确认成交 / 跳过"}
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </section>

          {/* Current Holdings */}
          <section className="rounded-2xl bg-white border border-slate-200 shadow-sm overflow-hidden">
            <div className="px-5 py-3.5 border-b border-slate-200">
              <h2 className="font-bold text-slate-900">
                当前持仓（{holdings.length} 只）
              </h2>
            </div>
            {holdings.length === 0 ? (
              <div className="p-6 text-center text-sm text-slate-500">当前空仓。</div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-xs text-left">
                  <thead className="bg-slate-50 text-slate-500 border-b border-slate-200">
                    <tr>
                      <th className="px-4 py-2.5">标的</th>
                      <th className="px-4 py-2.5 text-right">总股 / 可卖</th>
                      <th className="px-4 py-2.5 text-right">成本 / 现价</th>
                      <th className="px-4 py-2.5 text-right">浮盈亏</th>
                      <th className="px-4 py-2.5 text-right">硬止损 / 移动止盈</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100">
                    {holdings.map((h) => (
                      <tr
                        key={h.code}
                        onClick={() => setSelectedSymbol(h.code)}
                        className="hover:bg-slate-50 cursor-pointer"
                      >
                        <td className="px-4 py-2.5 font-medium text-slate-900">
                          {h.name}{" "}
                          <span className="font-mono text-slate-500">{h.code}</span>
                          {h.protected_holding && (
                            <span className="ml-1.5 px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 text-[10px] font-semibold">
                              保护态
                            </span>
                          )}
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono">
                          {h.total_shares} / {h.available_shares}
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono">
                          {formatPrice(h.avg_cost)} / {formatPrice(h.last_price)}
                        </td>
                        <td
                          className={`px-4 py-2.5 text-right font-mono font-semibold ${
                            h.unrealized_pnl >= 0 ? "text-red-600" : "text-green-600"
                          }`}
                        >
                          {formatMoney(h.unrealized_pnl, true)} (
                          {formatPct(h.unrealized_pnl_pct, true)})
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                          {formatPrice(h.hard_stop_price)} / {formatPrice(h.trailing_stop_price)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          {/* Top 15 Candidates */}
          {topCandidates.length > 0 && (
            <section className="rounded-2xl bg-white border border-slate-200 shadow-sm overflow-hidden">
              <div className="px-5 py-3.5 border-b border-slate-200">
                <h2 className="font-bold text-slate-900">
                  Top {topCandidates.length} 观察候选
                </h2>
              </div>
              <div className="overflow-x-auto">
                <table className="w-full text-xs text-left">
                  <thead className="bg-slate-50 text-slate-500 border-b border-slate-200">
                    <tr>
                      <th className="px-4 py-2.5">标的</th>
                      <th className="px-4 py-2.5 text-right">评分</th>
                      <th className="px-4 py-2.5 text-right">现价 / 涨跌</th>
                      <th className="px-4 py-2.5">核心理由</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100">
                    {topCandidates.map((c) => (
                      <tr
                        key={c.code}
                        onClick={() => setSelectedSymbol(c.code)}
                        className="hover:bg-slate-50 cursor-pointer"
                      >
                        <td className="px-4 py-2.5 font-medium text-slate-900">
                          {c.name}{" "}
                          <span className="font-mono text-slate-500">{c.code}</span>
                        </td>
                        <td className="px-4 py-2.5 text-right font-mono font-semibold">
                          {c.score.toFixed(1)}
                        </td>
                        <td
                          className={`px-4 py-2.5 text-right font-mono ${
                            c.change_pct >= 0 ? "text-red-600" : "text-green-600"
                          }`}
                        >
                          {formatPrice(c.price)} ({formatPct(c.change_pct, true)})
                        </td>
                        <td className="px-4 py-2.5 text-slate-600">
                          {c.reasons?.slice(0, 2).join("；") || "-"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}
        </>
      )}

      <SymbolDetailDrawer
        code={selectedSymbol}
        account={account}
        mode="preclose"
        onClose={() => setSelectedSymbol(null)}
      />

      <OrderConfirmModal
        open={Boolean(confirmOrder)}
        account={account}
        tradeDate={data?.as_of_date || ""}
        releaseId={data?.release_id ?? 1}
        versionTag={data?.version_tag || "v1"}
        isIntradayPreview={Boolean(data?.is_intraday_preview)}
        order={confirmOrder}
        onClose={() => setConfirmOrder(null)}
        onSuccess={() => {
          void queryClient.invalidateQueries({
            queryKey: ["front-decision", account, "preclose"],
          });
        }}
      />
    </FrontLayout>
  );
};
