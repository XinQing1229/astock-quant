import React, { useDeferredValue, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { observeElementRect, useVirtualizer } from "@tanstack/react-virtual";
import {
  addDraftUniverseSymbol,
  decoupleDraftUniverseEtfs,
  fetchAdminDraft,
  fetchAdminStrategies,
  removeDraftUniverseSymbol,
  submitAdminJob,
  toggleDraftUniverseRegime,
  type AdminHealthResponse,
  type DraftSymbolItem,
} from "@/api/client";
import { invalidateDraftUniverseQueries, queryKeys } from "@/api/queryKeys";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { FeedbackBanner } from "@/components/common/FeedbackBanner";
import { useFeedback } from "@/hooks/useFeedback";

const safeObserveElementRect: typeof observeElementRect = (instance, cb) =>
  observeElementRect(instance, (rect) => {
    if (rect.height > 0 || rect.width > 0) {
      cb(rect);
    }
  });

interface UniverseVirtualTableProps {
  items: DraftSymbolItem[];
  isLoading: boolean;
  isReadOnlyEtf?: boolean;
  togglePending: boolean;
  removePending: boolean;
  onToggleRegime: (code: string, nextVal: boolean) => void;
  onRequestRemove: (code: string, name?: string) => void;
}

const UniverseVirtualTable: React.FC<UniverseVirtualTableProps> = ({
  items,
  isLoading,
  isReadOnlyEtf = false,
  togglePending,
  removePending,
  onToggleRegime,
  onRequestRemove,
}) => {
  "use no memo";
  const scrollContainerRef = useRef<HTMLDivElement>(null);

  // eslint-disable-next-line react-hooks/incompatible-library
  const rowVirtualizer = useVirtualizer({
    count: items.length,
    getScrollElement: () => scrollContainerRef.current,
    estimateSize: () => 36,
    overscan: 8,
    initialRect: { width: 1000, height: 460 },
    observeElementRect: safeObserveElementRect,
  });

  const virtualRows = rowVirtualizer.getVirtualItems();
  const totalSize = rowVirtualizer.getTotalSize();
  const paddingTop = virtualRows.length > 0 ? virtualRows[0].start : 0;
  const paddingBottom =
    virtualRows.length > 0 ? Math.max(0, totalSize - virtualRows[virtualRows.length - 1].end) : 0;

  return (
    <div ref={scrollContainerRef} className="max-h-[460px] overflow-auto">
      <table className="w-full text-left text-xs">
        <thead className="sticky top-0 z-10 border-b border-slate-200 bg-slate-50 text-slate-600">
          <tr>
            <th className="px-3 py-2">代码</th>
            <th className="px-3 py-2">名称</th>
            <th className="px-3 py-2">类型</th>
            <th className="px-3 py-2">涨跌停</th>
            {!isReadOnlyEtf && <th className="px-3 py-2">大盘择时</th>}
            {!isReadOnlyEtf && <th className="px-3 py-2 text-right">操作</th>}
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100">
          {isLoading && items.length === 0 ? (
            <tr>
              <td colSpan={isReadOnlyEtf ? 4 : 6} className="px-3 py-8 text-center text-slate-400">
                {isReadOnlyEtf ? "正在加载 ETF 标的池..." : "正在加载草稿股票池..."}
              </td>
            </tr>
          ) : items.length === 0 ? (
            <tr>
              <td colSpan={isReadOnlyEtf ? 4 : 6} className="px-3 py-6 text-center text-slate-400">
                暂无匹配的标的
              </td>
            </tr>
          ) : (
            <>
              {paddingTop > 0 && (
                <tr aria-hidden="true" role="presentation">
                  <td
                    colSpan={isReadOnlyEtf ? 4 : 6}
                    style={{ height: `${paddingTop}px`, padding: 0, border: 0 }}
                  />
                </tr>
              )}
              {virtualRows.map((virtualRow) => {
                const it = items[virtualRow.index];
                if (!it) return null;
                return (
                  <tr
                    key={it.code}
                    data-index={virtualRow.index}
                    ref={rowVirtualizer.measureElement}
                    className="hover:bg-slate-50/70"
                  >
                    <td className="px-3 py-1.5 font-mono font-semibold text-slate-900">
                      {it.code}
                    </td>
                    <td className="px-3 py-1.5 text-slate-700">{it.name || "-"}</td>
                    <td className="px-3 py-1.5 font-mono text-slate-500">{it.asset_type || "-"}</td>
                    <td className="px-3 py-1.5 font-mono">
                      {it.limit_pct ? `${(it.limit_pct * 100).toFixed(0)}%` : "-"}
                    </td>
                    {!isReadOnlyEtf && (
                      <td className="px-3 py-1.5">
                        <button
                          type="button"
                          disabled={togglePending}
                          onClick={() => onToggleRegime(it.code, !it.use_market_regime)}
                          className={`rounded px-2 py-0.5 text-[11px] font-medium transition ${
                            it.use_market_regime
                              ? "bg-emerald-100 text-emerald-800 hover:bg-emerald-200/80"
                              : "bg-slate-100 text-slate-600 hover:bg-slate-200"
                          }`}
                        >
                          {it.use_market_regime ? "已开启" : "已关闭"}
                        </button>
                      </td>
                    )}
                    {!isReadOnlyEtf && (
                      <td className="px-3 py-1.5 text-right">
                        <button
                          type="button"
                          disabled={removePending}
                          onClick={() => onRequestRemove(it.code, it.name || undefined)}
                          className="text-xs text-red-600 hover:underline"
                        >
                          移除
                        </button>
                      </td>
                    )}
                  </tr>
                );
              })}
              {paddingBottom > 0 && (
                <tr aria-hidden="true" role="presentation">
                  <td
                    colSpan={isReadOnlyEtf ? 4 : 6}
                    style={{ height: `${paddingBottom}px`, padding: 0, border: 0 }}
                  />
                </tr>
              )}
            </>
          )}
        </tbody>
      </table>
    </div>
  );
};

export const UniversePage: React.FC = () => {
  const qc = useQueryClient();
  const cachedActiveStrategyKey =
    qc.getQueryData<AdminHealthResponse>(queryKeys.admin.health)?.active_strategy_key ?? "";
  const [selectedStrategyKey, setSelectedStrategyKey] = useState<string>(cachedActiveStrategyKey);
  const [search, setSearch] = useState("");
  const [newCode, setNewCode] = useState("");
  const [newName, setNewName] = useState("");
  const [newRegime, setNewRegime] = useState(true);
  const [presetInput, setPresetInput] = useState("hs300,zz500");
  const { feedback, showSuccess, showError, clearFeedback } = useFeedback();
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
    () =>
      strategies.find((s) => s.is_active_strategy)?.strategy_key ?? cachedActiveStrategyKey ?? "",
    [strategies, cachedActiveStrategyKey]
  );

  const effectiveStrategyKey =
    selectedStrategyKey || activeStrategyKey || strategies[0]?.strategy_key || undefined;
  const isEtfRotation = effectiveStrategyKey === "etf_rotation";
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
      showSuccess(
        `已加入策略 ${effectiveStrategyKey ?? ""} 草稿股票池（当前修订号 r${saved.revision}，需在发布中心发布后生效）。`
      );
      refreshAll();
    },
    onError: (err) => showError(err, "添加失败"),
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
      showSuccess(`已从草稿股票池移除（r${saved.revision}）。`);
      refreshAll();
    },
    onError: (err) => showError(err, "移除失败"),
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
      showSuccess(`已切换大盘择时标记（r${saved.revision}）。`);
      refreshAll();
    },
    onError: (err) => showError(err, "更新失败"),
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
      showSuccess(
        `ETF 解耦完成：移除 ${res.removed_count} 只权益 ETF，保留 ${res.kept_defensive_count} 只防御型 ETF（r${res.draft.revision}）。`
      );
      refreshAll();
    },
    onError: (err) => showError(err, "解耦失败"),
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
      showSuccess(
        `已提交后台任务 ${res.job.job_type}（${res.job.job_id}），可在「数据运维与任务」页查看进度。`
      );
      refreshAll();
    },
    onError: (err) => showError(err, "任务提交失败"),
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

  return (
    <div className="space-y-5">
      <FeedbackBanner feedback={feedback} onDismiss={clearFeedback} />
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
              {isEtfRotation ? "ETF 双引擎标的池" : "草稿股票池管理"}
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
              {isEtfRotation
                ? "ETF 双引擎标的池由 Core 底仓（红利 / 标普500 / 黄金）与 Satellite 候选池配置驱动，可在「发布治理中心」切换卫星候选池。"
                : "每个策略独立维护自己的草稿标的池，增删改仅作用于当前选中策略草稿，绝不影响其他策略。"}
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
                    onClick={() => setSelectedStrategyKey(s.strategy_key)}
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

        {!isEtfRotation && (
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
              <h3 className="mb-2 text-xs font-semibold text-slate-700">
                批量同步、ETF 解耦与排雷
              </h3>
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
                      payload: { draft_id: effectiveStrategyKey || "default" },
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
        )}
      </section>

      {/* Symbol List (Virtualized) */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
          <h3 className="text-sm font-semibold text-slate-800">
            当前草稿标的明细（共 {filtered.length} / {items.length} 只）
          </h3>
          <input
            type="search"
            placeholder="按代码或名称过滤..."
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            className="w-56 rounded-md border border-slate-200 px-3 py-1.5 text-xs focus:border-slate-900 focus:outline-none"
          />
        </div>

        <UniverseVirtualTable
          items={filtered}
          isLoading={draftQuery.isLoading}
          isReadOnlyEtf={isEtfRotation}
          togglePending={toggleMut.isPending}
          removePending={removeMut.isPending}
          onToggleRegime={(code, nextVal) => toggleMut.mutate({ code, nextVal })}
          onRequestRemove={(code, name) => setConfirmAction({ kind: "remove", code, name })}
        />
      </section>
    </div>
  );
};
