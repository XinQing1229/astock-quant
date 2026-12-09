import React, { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  addDraftUniverseSymbol,
  decoupleDraftUniverseEtfs,
  fetchAdminDraft,
  removeDraftUniverseSymbol,
  submitAdminJob,
  toggleDraftUniverseRegime,
} from "../../api/client";

interface DraftSymbolItem {
  code: string;
  name?: string;
  asset_type?: string;
  limit_pct?: number;
  use_market_regime?: boolean;
  enabled?: boolean;
  benchmark_code?: string;
  notes?: string;
}

export const UniversePage: React.FC = () => {
  const qc = useQueryClient();
  const [search, setSearch] = useState("");
  const [newCode, setNewCode] = useState("");
  const [newName, setNewName] = useState("");
  const [newRegime, setNewRegime] = useState(true);
  const [presetInput, setPresetInput] = useState("hs300,zz500");
  const [feedback, setFeedback] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

  const draftQuery = useQuery({
    queryKey: ["admin-draft"],
    queryFn: fetchAdminDraft,
  });

  const refreshAll = () => {
    void qc.invalidateQueries({ queryKey: ["admin-draft"] });
    void qc.invalidateQueries({ queryKey: ["admin-draft-diff"] });
    void qc.invalidateQueries({ queryKey: ["admin-jobs"] });
  };

  const addMut = useMutation({
    mutationFn: () =>
      addDraftUniverseSymbol({
        expected_revision: draftQuery.data?.revision ?? 1,
        code: newCode.trim(),
        name: newName.trim(),
        use_market_regime: newRegime,
        benchmark_code: "",
        notes: "",
      }),
    onSuccess: (saved) => {
      setNewCode("");
      setNewName("");
      setFeedback({
        kind: "ok",
        text: `已加入草稿股票池（当前修订号 r${saved.revision}，需在发布中心发布后生效）。`,
      });
      refreshAll();
    },
    onError: (err) => {
      setFeedback({ kind: "err", text: err instanceof Error ? err.message : "添加失败" });
    },
  });

  const removeMut = useMutation({
    mutationFn: (code: string) =>
      removeDraftUniverseSymbol({
        expected_revision: draftQuery.data?.revision ?? 1,
        code,
      }),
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
      toggleDraftUniverseRegime({
        expected_revision: draftQuery.data?.revision ?? 1,
        code,
        use_market_regime: nextVal,
      }),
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
      decoupleDraftUniverseEtfs({
        expected_revision: draftQuery.data?.revision ?? 1,
        keep_defensive_only: true,
      }),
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
      submitAdminJob({ ...req, cooldown_sec: 0 }),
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

  const items = (draftQuery.data?.resolved_universe_json ?? []) as unknown as DraftSymbolItem[];
  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return items;
    return items.filter(
      (it) =>
        String(it.code).toLowerCase().includes(q) ||
        String(it.name ?? "")
          .toLowerCase()
          .includes(q)
    );
  }, [items, search]);

  return (
    <div className="space-y-6">
      {feedback && (
        <div
          role="status"
          className={`flex items-center justify-between rounded-xl border px-4 py-3 text-sm ${
            feedback.kind === "ok"
              ? "border-emerald-200 bg-emerald-50 text-emerald-800"
              : "border-red-200 bg-red-50 text-red-700"
          }`}
        >
          <span>{feedback.text}</span>
          <button
            type="button"
            onClick={() => setFeedback(null)}
            className="text-xs underline opacity-75"
          >
            关闭
          </button>
        </div>
      )}

      {/* Batch Operations & Async Jobs */}
      <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
        <h2 className="mb-1 text-base font-bold text-slate-900">
          草稿股票池管理（共 {items.length} 只 · 修订号 r{draftQuery.data?.revision ?? "-"}）
        </h2>
        <p className="mb-4 text-xs text-slate-500">
          所有增删改操作仅更新草稿表，绝不污染旧版 watchlist；变更需前往「发布治理中心」显式发布后方才作用于生产决策。
        </p>

        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          {/* Manual Add */}
          <div className="rounded-lg border border-slate-200 bg-slate-50 p-3.5">
            <h3 className="mb-2 text-xs font-semibold text-slate-700">手动添加标的到草稿池</h3>
            <div className="flex flex-wrap items-center gap-2">
              <input
                type="text"
                placeholder="代码 (如 600519)"
                value={newCode}
                onChange={(e) => setNewCode(e.target.value)}
                className="w-32 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-xs"
              />
              <input
                type="text"
                placeholder="名称 (可选)"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                className="w-36 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs"
              />
              <label className="flex items-center gap-1.5 text-xs text-slate-700">
                <input
                  type="checkbox"
                  checked={newRegime}
                  onChange={(e) => setNewRegime(e.target.checked)}
                />
                跟随大盘择时
              </label>
              <button
                type="button"
                disabled={addMut.isPending || !newCode.trim()}
                onClick={() => addMut.mutate()}
                className="rounded-lg bg-slate-900 px-3 py-1.5 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-40"
              >
                加入草稿池
              </button>
            </div>
          </div>

          {/* Preset Sync & Screening */}
          <div className="rounded-lg border border-slate-200 bg-slate-50 p-3.5">
            <h3 className="mb-2 text-xs font-semibold text-slate-700">批量同步、ETF 解耦与排雷</h3>
            <div className="flex flex-wrap items-center gap-2">
              <input
                type="text"
                value={presetInput}
                onChange={(e) => setPresetInput(e.target.value)}
                className="w-36 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-xs"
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
                className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100"
              >
                同步预设到草稿
              </button>
              <button
                type="button"
                disabled={decoupleMut.isPending}
                onClick={() => decoupleMut.mutate()}
                className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100"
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
                className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100"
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
                className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100"
              >
                回填 PIT 快照
              </button>
            </div>
          </div>
        </div>
      </section>

      {/* Symbol List */}
      <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
        <div className="mb-3 flex items-center justify-between gap-3">
          <h3 className="text-sm font-semibold text-slate-800">
            当前草稿标的明细（显示 {filtered.length} / {items.length}）
          </h3>
          <input
            type="search"
            placeholder="按代码或名称过滤..."
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            className="w-56 rounded-lg border border-slate-300 px-3 py-1.5 text-xs"
          />
        </div>

        <div className="max-h-[460px] overflow-auto">
          <table className="w-full text-left text-xs">
            <thead className="sticky top-0 bg-slate-50 text-slate-600">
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
              {filtered.slice(0, 200).map((it) => (
                <tr key={it.code}>
                  <td className="px-3 py-1.5 font-mono font-semibold text-slate-900">{it.code}</td>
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
                      className={`rounded px-2 py-0.5 text-[11px] font-medium ${
                        it.use_market_regime
                          ? "bg-emerald-100 text-emerald-800"
                          : "bg-slate-100 text-slate-600"
                      }`}
                    >
                      {it.use_market_regime ? "已开启" : "已关闭"}
                    </button>
                  </td>
                  <td className="px-3 py-1.5 text-right">
                    <button
                      type="button"
                      disabled={removeMut.isPending}
                      onClick={() => removeMut.mutate(it.code)}
                      className="text-xs text-red-600 hover:underline"
                    >
                      移除
                    </button>
                  </td>
                </tr>
              ))}
              {filtered.length === 0 && (
                <tr>
                  <td colSpan={6} className="px-3 py-6 text-center text-slate-400">
                    暂无匹配的标的
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
};
