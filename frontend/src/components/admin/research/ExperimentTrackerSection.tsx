import React, { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  deleteAdminExperiment,
  fetchAdminExperiments,
  type ExperimentRecord,
} from "@/api/client";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { fmtNum, fmtPct, formatRunAt } from "./researchFormatters";

type ExpSortField = "run_at" | "id" | "annual_return" | "sharpe_ratio" | "max_drawdown" | "dsr";
type SortDir = "desc" | "asc";

const EXP_SORT_OPTIONS: Array<{ value: ExpSortField; label: string }> = [
  { value: "run_at", label: "实验时间" },
  { value: "annual_return", label: "年化收益" },
  { value: "sharpe_ratio", label: "夏普比率" },
  { value: "max_drawdown", label: "最大回撤" },
  { value: "dsr", label: "DSR" },
  { value: "id", label: "ID" },
];

function getExpSortValue(exp: ExperimentRecord, field: ExpSortField): number | null {
  const m = (exp.metrics as Record<string, unknown> | undefined) ?? {};
  switch (field) {
    case "id":
      return exp.id != null && Number.isFinite(exp.id) ? exp.id : null;
    case "run_at": {
      if (!exp.run_at) return null;
      const ts = Date.parse(exp.run_at);
      return Number.isFinite(ts) ? ts : null;
    }
    case "annual_return": {
      const n = Number(m.annual_return);
      return Number.isFinite(n) ? n : null;
    }
    case "sharpe_ratio": {
      const n = Number(m.sharpe_ratio);
      return Number.isFinite(n) ? n : null;
    }
    case "max_drawdown": {
      const n = Number(m.max_drawdown);
      return Number.isFinite(n) ? n : null;
    }
    case "dsr":
      return exp.dsr != null && Number.isFinite(exp.dsr) ? exp.dsr : null;
  }
}

function sortExperiments(
  list: ExperimentRecord[],
  field: ExpSortField,
  dir: SortDir
): ExperimentRecord[] {
  return [...list].sort((a, b) => {
    const va = getExpSortValue(a, field);
    const vb = getExpSortValue(b, field);
    if (va === null && vb === null) return (b.id ?? 0) - (a.id ?? 0);
    if (va === null) return 1;
    if (vb === null) return -1;
    if (va !== vb) return dir === "asc" ? va - vb : vb - va;
    return (b.id ?? 0) - (a.id ?? 0);
  });
}

export const ExperimentTrackerSection: React.FC = () => {
  const queryClient = useQueryClient();
  const [currentDatasetOnly, setCurrentDatasetOnly] = useState<boolean>(false);
  const [expSortField, setExpSortField] = useState<ExpSortField>("run_at");
  const [expSortDir, setExpSortDir] = useState<SortDir>("desc");
  const [pendingDeleteExp, setPendingDeleteExp] = useState<{ id: number; tag?: string } | null>(
    null
  );

  const experimentsQuery = useQuery({
    queryKey: ["admin-experiments", currentDatasetOnly],
    queryFn: ({ signal }) => fetchAdminExperiments({ limit: 50, currentDatasetOnly, signal }),
  });

  const deleteExpMutation = useMutation({
    mutationFn: (expId: number) => deleteAdminExperiment(expId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["admin-experiments"] });
    },
  });

  const handleSortColumn = (field: ExpSortField) => {
    if (expSortField === field) {
      setExpSortDir((prev) => (prev === "desc" ? "asc" : "desc"));
    } else {
      setExpSortField(field);
      setExpSortDir("desc");
    }
  };

  const sortedGroups = useMemo(() => {
    const groups = experimentsQuery.data?.groups ?? [];
    return groups.map((grp) => ({
      ...grp,
      sortedExperiments: sortExperiments(grp.experiments ?? [], expSortField, expSortDir),
    }));
  }, [experimentsQuery.data?.groups, expSortField, expSortDir]);

  return (
    <section className="rounded-lg border border-slate-200 bg-white p-4">
      <ConfirmDialog
        open={Boolean(pendingDeleteExp)}
        title={`确认删除实验 #${pendingDeleteExp?.id ?? ""}`}
        description={`确认永久删除历史实验 #${pendingDeleteExp?.id ?? ""}${
          pendingDeleteExp?.tag ? ` (${pendingDeleteExp.tag})` : ""
        } 吗？删除后将无法恢复，同组 DSR 试验计数也将重新计算。`}
        confirmLabel="确认删除"
        tone="danger"
        pending={deleteExpMutation.isPending}
        onCancel={() => setPendingDeleteExp(null)}
        onConfirm={() => {
          if (!pendingDeleteExp) return;
          const id = pendingDeleteExp.id;
          setPendingDeleteExp(null);
          deleteExpMutation.mutate(id);
        }}
      />

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-sm font-bold text-slate-900">
              实验追踪台（按 dataset_hash 分组与 DSR）
            </h2>
            <span
              className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${
                currentDatasetOnly
                  ? "bg-emerald-100 text-emerald-800"
                  : "bg-slate-100 text-slate-700"
              }`}
            >
              {currentDatasetOnly
                ? "汇总范围：仅当前数据集"
                : "汇总范围：全部数据集（含历史/无指纹实验）"}
            </span>
          </div>
          <p className="mt-0.5 text-xs text-slate-500">
            当前数据集指纹：
            <code className="ml-1 rounded bg-slate-100 px-1.5 py-0.5 font-mono">
              {experimentsQuery.data?.current_dataset_hash || "-"}
            </code>
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-3 text-xs text-slate-700">
          <div className="flex items-center gap-1.5">
            <span className="text-slate-500">排序：</span>
            <Select
              value={expSortField}
              onValueChange={(v) => setExpSortField(v as ExpSortField)}
            >
              <SelectTrigger aria-label="历史实验排序字段" size="sm" className="w-28">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {EXP_SORT_OPTIONS.map((opt) => (
                  <SelectItem key={opt.value} value={opt.value}>
                    {opt.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <button
              type="button"
              aria-label="切换排序方向"
              onClick={() => setExpSortDir((prev) => (prev === "desc" ? "asc" : "desc"))}
              className="rounded-md border border-slate-200 bg-white px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              {expSortDir === "desc" ? "降序 ↓" : "升序 ↑"}
            </button>
          </div>
          <label className="inline-flex cursor-pointer items-center gap-1.5">
            <input
              type="checkbox"
              checked={currentDatasetOnly}
              onChange={(e) => setCurrentDatasetOnly(e.target.checked)}
              className="accent-slate-900"
            />
            仅看当前数据集实验
          </label>
        </div>
      </div>

      {sortedGroups.length === 0 ? (
        <p className="mt-3 text-xs text-slate-500">
          暂无已保存的研究实验。勾选上方「完成后写入实验库并计算 DSR」后运行回测或 Walk-Forward 即可记录。
        </p>
      ) : (
        <div className="mt-3 space-y-3">
          {sortedGroups.map((grp) => {
            const sortedExps = grp.sortedExperiments;
            const renderSortTh = (
              field: ExpSortField,
              label: string,
              align: "left" | "right" = "left"
            ) => {
              const active = expSortField === field;
              const arrow = active ? (expSortDir === "desc" ? "↓" : "↑") : "↕";
              return (
                <th className={`py-1 ${align === "right" ? "text-right" : "text-left"}`}>
                  <button
                    type="button"
                    onClick={() => handleSortColumn(field)}
                    className={`inline-flex items-center gap-1 transition-colors hover:text-slate-900 ${
                      align === "right" ? "flex-row-reverse" : ""
                    } ${active ? "font-semibold text-slate-900" : "text-slate-500"}`}
                  >
                    <span>{label}</span>
                    <span className={active ? "text-slate-900" : "text-slate-300"}>{arrow}</span>
                  </button>
                </th>
              );
            };
            return (
              <div
                key={grp.dataset_hash || "unknown"}
                className={`rounded-lg border p-3 ${
                  !grp.dataset_hash || grp.dataset_hash === "unknown"
                    ? "border-amber-200 bg-amber-50/40"
                    : "border-slate-200 bg-slate-50/50"
                }`}
              >
                <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-xs">
                  <div className="flex flex-wrap items-center gap-2">
                    {!grp.dataset_hash || grp.dataset_hash === "unknown" ? (
                      <>
                        <span className="font-semibold text-amber-900">
                          历史实验（缺少数据集指纹）
                        </span>
                        <span className="rounded-full bg-amber-100 px-2 py-0.5 text-[11px] font-medium text-amber-800">
                          无指纹 · 历史归档
                        </span>
                      </>
                    ) : (
                      <>
                        <span className="font-mono font-semibold text-slate-800">
                          dataset: {grp.dataset_hash}
                        </span>
                        {grp.is_current_dataset ? (
                          <span className="rounded-full bg-emerald-100 px-2 py-0.5 text-[11px] font-medium text-emerald-700">
                            当前数据集
                          </span>
                        ) : (
                          <span className="rounded-full bg-slate-200 px-2 py-0.5 text-[11px] font-medium text-slate-700">
                            历史数据集
                          </span>
                        )}
                      </>
                    )}
                    <span className="text-slate-500">共 {grp.count} 项</span>
                  </div>
                  <div className="text-slate-600">
                    最高 DSR：{grp.best_dsr != null ? grp.best_dsr.toFixed(3) : "-"} · 最高夏普：
                    {grp.best_sharpe != null ? grp.best_sharpe.toFixed(2) : "-"}
                  </div>
                </div>

                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead className="border-b border-slate-200 text-slate-500">
                      <tr>
                        {renderSortTh("id", "ID")}
                        {renderSortTh("run_at", "实验时间")}
                        <th className="py-1">标签</th>
                        <th className="py-1">区间</th>
                        <th className="py-1">模型</th>
                        {renderSortTh("annual_return", "年化", "right")}
                        {renderSortTh("sharpe_ratio", "夏普", "right")}
                        {renderSortTh("max_drawdown", "回撤", "right")}
                        {renderSortTh("dsr", "DSR (试验数)", "right")}
                        <th className="py-1 text-right">操作</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100">
                      {sortedExps.map((exp) => {
                        const m = (exp.metrics as Record<string, unknown>) ?? {};
                        return (
                          <tr key={String(exp.id)} className="hover:bg-white/70">
                            <td className="py-1.5 font-mono text-slate-500">#{exp.id}</td>
                            <td
                              className="whitespace-nowrap py-1.5 pr-3 font-mono text-slate-600"
                              title={exp.run_at || undefined}
                            >
                              {formatRunAt(exp.run_at)}
                            </td>
                            <td className="py-1.5 font-medium text-slate-900">
                              {exp.tag || "-"}
                            </td>
                            <td className="py-1.5 text-slate-600">
                              {exp.start_date}~{exp.end_date} ({exp.split_type})
                            </td>
                            <td className="py-1.5 text-slate-600">{exp.scoring_mode}</td>
                            <td className="py-1.5 text-right font-mono">
                              {fmtPct(m.annual_return, true)}
                            </td>
                            <td className="py-1.5 text-right font-mono">
                              {fmtNum(m.sharpe_ratio)}
                            </td>
                            <td className="py-1.5 text-right font-mono">
                              {fmtPct(m.max_drawdown)}
                            </td>
                            <td className="py-1.5 text-right font-mono">
                              {exp.dsr != null
                                ? `${exp.dsr.toFixed(3)} (m=${exp.trial_count})`
                                : "-"}
                            </td>
                            <td className="py-1.5 text-right">
                              {exp.id != null && (
                                <button
                                  type="button"
                                  onClick={() =>
                                    setPendingDeleteExp({
                                      id: exp.id!,
                                      tag: exp.tag || undefined,
                                    })
                                  }
                                  className="text-red-600 hover:underline"
                                >
                                  删除
                                </button>
                              )}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
};
