import React, { useDeferredValue, useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  addDraftUniverseSymbol,
  decoupleDraftUniverseEtfs,
  fetchAdminDraft,
  fetchAdminStrategies,
  removeDraftUniverseSymbol,
  submitAdminJob,
  toggleDraftUniverseRegime,
  type DraftSymbolItem,
} from "@/api/client";
import { invalidateDraftUniverseQueries, queryKeys } from "@/api/queryKeys";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { FeedbackBanner, type FeedbackMessage } from "@/components/common/FeedbackBanner";

const PAGE_SIZE = 100;

export const UniversePage: React.FC = () => {
  const qc = useQueryClient();
  const [selectedStrategyKey, setSelectedStrategyKey] = useState<string>("");
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [newCode, setNewCode] = useState("");
  const [newName, setNewName] = useState("");
  const [newRegime, setNewRegime] = useState(true);
  const [presetInput, setPresetInput] = useState("hs300,zz500");
  const [feedback, setFeedback] = useState<FeedbackMessage | null>(null);
  const [confirmAction, setConfirmAction] = useState<
    { kind: "decouple" } | { kind: "remove"; code: string; name?: string } | null
  >(null);

  const strategiesQuery = useQuery({
    queryKey: queryKeys.admin.strategies,
    queryFn: ({ signal }) => fetchAdminStrategies(signal),
  });
  const strategies = useMemo(
    () => (Array.isArray(strategiesQuery.data) ? strategiesQuery.data : []),
    [strategiesQuery.data]
  );
  const activeStrategyKey = useMemo(
    () => strategies.find((s) => s.is_active_strategy)?.strategy_key ?? "",
    [strategies]
  );

  useEffect(() => {
    if (!selectedStrategyKey && strategies.length > 0) {
      setSelectedStrategyKey(activeStrategyKey || strategies[0].strategy_key);
    }
  }, [selectedStrategyKey, activeStrategyKey, strategies]);

  const effectiveStrategyKey = selectedStrategyKey || activeStrategyKey || undefined;
  const strategyReady = Boolean(effectiveStrategyKey) || strategiesQuery.isFetched;

  const draftQuery = useQuery({
    queryKey: queryKeys.admin.draftByStrategy(effectiveStrategyKey),
    queryFn: ({ signal }) => fetchAdminDraft(signal, effectiveStrategyKey),
    enabled: strategyReady,
  });

  const refreshAll = () => {
    void invalidateDraftUniverseQueries(qc);
  };

  const addMut = useMutation({
    mutationFn: () =>
      addDraftUniverseSymbol(
        {
          expected_revision: draftQuery.data?.revision ?? 1,
          code: newCode.trim(),
          name: newName.trim(),
          use_market_regime: newRegime,
          benchmark_code: "",
          notes: "",
        },
        effectiveStrategyKey
      ),
    onSuccess: (saved) => {
      setNewCode("");
      setNewName("");
      setFeedback({
        kind: "ok",
        text: `已加入策略 ${effectiveStrategyKey ?? ""} 草稿股票池（当前修订号 r${saved.revision}，需在发布中心发布后生效）。`,
      });
      refreshAll();
    },
    onError: (err) => {
      setFeedback({ kind: "err", text: err instanceof Error ? err.message : "添加失败" });
    },
  });

  const removeMut = useMutation({
    mutationFn: (code: string) =>
      removeDraftUniverseSymbol(
        {
          expected_revision: draftQuery.data?.revision ?? 1,
          code,
        },
        effectiveStrategyKey
      ),
    onSuccess: (saved) => {
      setFeedback({ kind: "ok", text: `已从草稿股票池移除（r${saved.revision}）。` });
      refreshAll();
    },
    onError: (err) => {
      setFeedback({ kind: "err", text: err instanceof Error ? err.message : "移除失败" });
    },
  });

  const toggleMut = useMutation({
    mutationFn: ({ code, nextVal }: { code: string; nextVal: boolean }) =>
      toggleDraftUniverseRegime(
        {
          expected_revision: draftQuery.data?.revision ?? 1,
          code,
          use_market_regime: nextVal,
        },
        effectiveStrategyKey
      ),
    onSuccess: (saved) => {
      setFeedback({ kind: "ok", text: `已切换大盘择时标记（r${saved.revision}）。` });
      refreshAll();
    },
    onError: (err) => {
      setFeedback({ kind: "err", text: err instanceof Error ? err.message : "更新失败" });
    },
  });

  const decoupleMut = useMutation({
    mutationFn: () =>
      decoupleDraftUniverseEtfs(
        {
          expected_revision: draftQuery.data?.revision ?? 1,
          keep_defensive_only: true,
        },
        effectiveStrategyKey
      ),
    onSuccess: (res) => {
      setFeedback({
        kind: "ok",
        text: `ETF 解耦完成：移除 ${res.removed_count} 只权益 ETF，保留 ${res.kept_defensive_count} 只防御型 ETF（r${res.draft.revision}）。`,
      });
      refreshAll();
    },
    onError: (err) => {
      setFeedback({ kind: "err", text: err instanceof Error ? err.message : "解耦失败" });
    },
  });

  const jobMut = useMutation({
    mutationFn: (req: { job_type: string; payload: Record<string, unknown> }) =>
      submitAdminJob({
        ...req,
        payload: {
          ...req.payload,
          ...(effectiveStrategyKey ? { strategy_key: effectiveStrategyKey } : {}),
        },
        cooldown_sec: 0,
      }),
    onSuccess: (res) => {
      setFeedback({
        kind: "ok",
        text: `已提交后台任务 ${res.job.job_type}（${res.job.job_id}），可在「数据运维与任务」页查看进度。`,
      });
      refreshAll();
    },
    onError: (err) => {
      setFeedback({ kind: "err", text: err instanceof Error ? err.message : "任务提交失败" });
    },
  });

  const items: DraftSymbolItem[] = useMemo(
    () => draftQuery.data?.resolved_universe_json ?? [],
    [draftQuery.data?.resolved_universe_json]
  );
  const deferredSearch = useDeferredValue(search);
  const filtered = useMemo(() => {
    const q = deferredSearch.trim().toLowerCase();
    if (!q) return items;
    return items.filter(
      (it) =>
        String(it.code).toLowerCase().includes(q) ||
        String(it.name ?? "")
          .toLowerCase()
          .includes(q)
    );
  }, [items, deferredSearch]);

  const totalPages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const safePage = Math.min(page, totalPages);
  const pageStart = (safePage - 1) * PAGE_SIZE;
  const pageItems = filtered.slice(pageStart, pageStart + PAGE_SIZE);

  return (
    <div className="space-y-5">
      <FeedbackBanner feedback={feedback} onDismiss={() => setFeedback(null)} />
      <ConfirmDialog
        open={Boolean(confirmAction)}
        title={
          confirmAction?.kind === "decouple"
            ? "确认批量解耦非防御 ETF"
            : `确认移除草稿标的 ${confirmAction?.code ?? ""}`
        }
        description={
          confirmAction?.kind === "decouple"
            ? "该操作将从草稿股票池中批量移除所有非防御型权益 ETF（仅保留防御型 ETF）。变更仅作用于草稿，发布前不会影响生产。"
            : `确认从草稿股票池中移除 ${confirmAction?.code ?? ""}${
                confirmAction?.name ? ` (${confirmAction.name})` : ""
              } 吗？若当前持有该标的，发布后将自动进入保护态。`
        }
        confirmLabel={confirmAction?.kind === "decouple" ? "确认解耦" : "确认移除"}
        tone="danger"
        pending={decoupleMut.isPending || removeMut.isPending}
        onCancel={() => setConfirmAction(null)}
        onConfirm={() => {
          if (!confirmAction) return;
          const action = confirmAction;
          setConfirmAction(null);
          if (action.kind === "decouple") {
            decoupleMut.mutate();
          } else {
            removeMut.mutate(action.code);
          }
        }}
      />

      {/* Batch Operations & Async Jobs */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-base font-bold text-slate-900">
              草稿股票池管理
              {effectiveStrategyKey && (
                <span className="ml-2 rounded bg-slate-100 px-2 py-0.5 font-mono text-xs font-semibold text-slate-700">
                  {effectiveStrategyKey}
                </span>
              )}
              <span className="ml-2 text-xs font-normal text-slate-500">
                共 {items.length} 只 · 修订号 r{draftQuery.data?.revision ?? "-"}
              </span>
            </h2>
            <p className="mt-0.5 text-xs text-slate-500">
              每个策略独立维护自己的草稿标的池，增删改仅作用于当前选中策略草稿，绝不影响其他策略。
            </p>
          </div>
          {strategies.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5">
              {strategies.map((s) => {
                const selected = s.strategy_key === effectiveStrategyKey;
                return (
                  <button
                    key={s.strategy_key}
                    type="button"
                    onClick={() => {
                      setSelectedStrategyKey(s.strategy_key);
                      setPage(1);
                    }}
                    className={`rounded-md border px-2.5 py-1 text-xs font-medium transition ${
                      selected
                        ? "border-slate-900 bg-slate-900 text-white"
                        : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"
                    }`}
                  >
                    {s.strategy_key}
                    {s.is_active_strategy ? " (生产)" : ""}
                  </button>
                );
              })}
            </div>
          )}
        </div>

        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          {/* Manual Add */}
          <div className="rounded-lg border border-slate-200/80 bg-slate-50/70 p-3.5">
            <h3 className="mb-2 text-xs font-semibold text-slate-700">手动添加标的到草稿池</h3>
            <div className="flex flex-wrap items-center gap-2">
              <input
                type="text"
                placeholder="代码 (如 600519)"
                value={newCode}
                onChange={(e) => setNewCode(e.target.value)}
                className="w-32 rounded-md border border-slate-200 bg-white px-2.5 py-1.5 font-mono text-xs focus:border-slate-900 focus:outline-none"
              />
              <input
                type="text"
                placeholder="名称 (可选)"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                className="w-36 rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-xs focus:border-slate-900 focus:outline-none"
              />
              <label className="flex items-center gap-1.5 text-xs text-slate-700">
                <input
                  type="checkbox"
                  checked={newRegime}
                  onChange={(e) => setNewRegime(e.target.checked)}
                  className="accent-slate-900"
                />
                跟随大盘择时
              </label>
              <button
                type="button"
                disabled={addMut.isPending || !newCode.trim()}
                onClick={() => addMut.mutate()}
                className="rounded-md bg-slate-900 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-slate-800 disabled:opacity-40"
              >
                加入草稿池
              </button>
            </div>
          </div>

          {/* Preset Sync & Screening */}
          <div className="rounded-lg border border-slate-200/80 bg-slate-50/70 p-3.5">
            <h3 className="mb-2 text-xs font-semibold text-slate-700">批量同步、ETF 解耦与排雷</h3>
            <div className="flex flex-wrap items-center gap-2">
              <input
                type="text"
                value={presetInput}
                onChange={(e) => setPresetInput(e.target.value)}
                className="w-36 rounded-md border border-slate-200 bg-white px-2.5 py-1.5 font-mono text-xs focus:border-slate-900 focus:outline-none"
                placeholder="hs300,zz500"
              />
              <button
                type="button"
                disabled={jobMut.isPending}
                onClick={() =>
                  jobMut.mutate({
                    job_type: "sync_universe",
                    payload: {
                      presets: presetInput
                        .split(",")
                        .map((s) => s.trim())
                        .filter(Boolean),
                      update_draft: true,
                    },
                  })
                }
                className="rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-100"
              >
                同步预设到草稿
              </button>
              <button
                type="button"
                disabled={decoupleMut.isPending}
                onClick={() => setConfirmAction({ kind: "decouple" })}
                className="rounded-md border border-amber-200 bg-amber-50 px-2.5 py-1.5 text-xs font-medium text-amber-800 transition hover:bg-amber-100"
              >
                解耦非防御 ETF
              </button>
              <button
                type="button"
                disabled={jobMut.isPending}
                onClick={() =>
                  jobMut.mutate({
                    job_type: "screen_fundamentals",
                    payload: { draft_id: "default" },
                  })
                }
                className="rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-100"
              >
                基本面排雷
              </button>
              <button
                type="button"
                disabled={jobMut.isPending}
                onClick={() =>
                  jobMut.mutate({
                    job_type: "backfill_snapshots",
                    payload: { start_date: "2020-01-01" },
                  })
                }
                className="rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-100"
              >
                回填 PIT 快照
              </button>
            </div>
          </div>
        </div>
      </section>

      {/* Symbol List */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
          <h3 className="text-sm font-semibold text-slate-800">
            当前草稿标的明细（共 {filtered.length} / {items.length} 只，第 {safePage}/{totalPages}{" "}
            页）
          </h3>
          <input
            type="search"
            placeholder="按代码或名称过滤..."
            value={search}
            onChange={(e) => {
              setSearch(e.target.value);
              setPage(1);
            }}
            className="w-56 rounded-md border border-slate-200 px-3 py-1.5 text-xs focus:border-slate-900 focus:outline-none"
          />
        </div>

        <div className="max-h-[460px] overflow-auto">
          <table className="w-full text-left text-xs">
            <thead className="sticky top-0 border-b border-slate-200 bg-slate-50 text-slate-600">
              <tr>
                <th className="px-3 py-2">代码</th>
                <th className="px-3 py-2">名称</th>
                <th className="px-3 py-2">类型</th>
                <th className="px-3 py-2">涨跌停</th>
                <th className="px-3 py-2">大盘择时</th>
                <th className="px-3 py-2 text-right">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {draftQuery.isLoading && items.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-3 py-8 text-center text-slate-400">
                    正在加载草稿股票池...
                  </td>
                </tr>
              ) : (
                pageItems.map((it) => (
                  <tr key={it.code} className="hover:bg-slate-50/70">
                    <td className="px-3 py-1.5 font-mono font-semibold text-slate-900">
                      {it.code}
                    </td>
                    <td className="px-3 py-1.5 text-slate-700">{it.name || "-"}</td>
                    <td className="px-3 py-1.5 font-mono text-slate-500">{it.asset_type || "-"}</td>
                    <td className="px-3 py-1.5 font-mono">
                      {it.limit_pct ? `${(it.limit_pct * 100).toFixed(0)}%` : "-"}
                    </td>
                    <td className="px-3 py-1.5">
                      <button
                        type="button"
                        disabled={toggleMut.isPending}
                        onClick={() =>
                          toggleMut.mutate({ code: it.code, nextVal: !it.use_market_regime })
                        }
                        className={`rounded px-2 py-0.5 text-[11px] font-medium transition ${
                          it.use_market_regime
                            ? "bg-emerald-100 text-emerald-800 hover:bg-emerald-200/80"
                            : "bg-slate-100 text-slate-600 hover:bg-slate-200"
                        }`}
                      >
                        {it.use_market_regime ? "已开启" : "已关闭"}
                      </button>
                    </td>
                    <td className="px-3 py-1.5 text-right">
                      <button
                        type="button"
                        disabled={removeMut.isPending}
                        onClick={() =>
                          setConfirmAction({
                            kind: "remove",
                            code: it.code,
                            name: it.name || undefined,
                          })
                        }
                        className="text-xs text-red-600 hover:underline"
                      >
                        移除
                      </button>
                    </td>
                  </tr>
                ))
              )}
              {!draftQuery.isLoading && filtered.length === 0 && (
                <tr>
                  <td colSpan={6} className="px-3 py-6 text-center text-slate-400">
                    暂无匹配的标的
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>

        {totalPages > 1 && (
          <div className="mt-3 flex items-center justify-between border-t border-slate-100 pt-3 text-xs text-slate-600">
            <span>
              当前展示第 {pageStart + 1}–{Math.min(pageStart + PAGE_SIZE, filtered.length)} 条，共{" "}
              {filtered.length} 条
            </span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={safePage <= 1}
                onClick={() => setPage((p) => Math.max(1, p - 1))}
                className="rounded border border-slate-200 px-2.5 py-1 hover:bg-slate-50 disabled:opacity-40"
              >
                上一页
              </button>
              <button
                type="button"
                disabled={safePage >= totalPages}
                onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                className="rounded border border-slate-200 px-2.5 py-1 hover:bg-slate-50 disabled:opacity-40"
              >
                下一页
              </button>
            </div>
          </div>
        )}
      </section>
    </div>
  );
};
