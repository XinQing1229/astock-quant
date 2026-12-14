import React, { useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { observeElementRect, useVirtualizer } from "@tanstack/react-virtual";

const safeObserveElementRect: typeof observeElementRect = (instance, cb) =>
  observeElementRect(instance, (rect) => {
    if (rect.height > 0 || rect.width > 0) {
      cb(rect);
    }
  });
import { deleteAdminExperiment, fetchAdminExperiments, type ExperimentRecord } from "@/api/client";
import { queryKeys } from "@/api/queryKeys";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { fmtNum, fmtPct, formatRunAt } from "./researchFormatters";

type ExpSortField =
  | "run_at"
  | "annual_return"
  | "sharpe_ratio"
  | "calmar_ratio"
  | "max_drawdown"
  | "excess_return"
  | "annual_turnover"
  | "win_rate"
  | "dsr";
type SortDir = "desc" | "asc";

const EXP_SORT_OPTIONS: Array<{ value: ExpSortField; label: string }> = [
  { value: "run_at", label: "实验时间" },
  { value: "annual_return", label: "年化收益" },
  { value: "sharpe_ratio", label: "夏普比率" },
  { value: "calmar_ratio", label: "卡玛比率" },
  { value: "max_drawdown", label: "最大回撤" },
  { value: "excess_return", label: "基准超额" },
  { value: "annual_turnover", label: "年化换手" },
  { value: "win_rate", label: "胜率" },
  { value: "dsr", label: "DSR" },
];

function toFiniteNum(v: unknown): number | null {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function fmtTurnover(v: unknown): string {
  const n = toFiniteNum(v);
  if (n === null) return "-";
  return `${n.toFixed(2)}x`;
}

function fmtDays(v: unknown, digits = 0): string {
  const n = toFiniteNum(v);
  if (n === null) return "-";
  return `${n.toFixed(digits)} 天`;
}

function fmtCount(v: unknown): string {
  const n = toFiniteNum(v);
  if (n === null) return "-";
  return `${Math.round(n)} 笔`;
}

function getExpSortValue(exp: ExperimentRecord, field: ExpSortField): number | null {
  const m = (exp.metrics as Record<string, unknown> | undefined) ?? {};
  switch (field) {
    case "run_at": {
      if (!exp.run_at) return null;
      const ts = Date.parse(exp.run_at);
      return Number.isFinite(ts) ? ts : null;
    }
    case "annual_return":
    case "sharpe_ratio":
    case "calmar_ratio":
    case "max_drawdown":
    case "excess_return":
    case "annual_turnover":
    case "win_rate":
      return toFiniteNum(m[field]);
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

interface ExperimentGroupTableProps {
  experiments: ExperimentRecord[];
  expSortField: ExpSortField;
  expSortDir: SortDir;
  expandedIds: Record<number, boolean>;
  onSortColumn: (field: ExpSortField) => void;
  onToggleExpand: (expId: number | null | undefined) => void;
  onRequestDelete: (exp: { id: number; tag?: string }) => void;
}

const ExperimentGroupTable: React.FC<ExperimentGroupTableProps> = ({
  experiments,
  expSortField,
  expSortDir,
  expandedIds,
  onSortColumn,
  onToggleExpand,
  onRequestDelete,
}) => {
  "use no memo";
  const scrollContainerRef = useRef<HTMLDivElement>(null);

  // eslint-disable-next-line react-hooks/incompatible-library
  const rowVirtualizer = useVirtualizer({
    count: experiments.length,
    getScrollElement: () => scrollContainerRef.current,
    estimateSize: (index) => {
      const exp = experiments[index];
      return exp?.id != null && expandedIds[exp.id] ? 168 : 54;
    },
    overscan: 6,
    initialRect: { width: 1000, height: 480 },
    observeElementRect: safeObserveElementRect,
  });

  const virtualRows = rowVirtualizer.getVirtualItems();
  const totalSize = rowVirtualizer.getTotalSize();
  const paddingTop = virtualRows.length > 0 ? virtualRows[0].start : 0;
  const paddingBottom =
    virtualRows.length > 0 ? Math.max(0, totalSize - virtualRows[virtualRows.length - 1].end) : 0;

  const renderSortTh = (
    field: ExpSortField,
    label: string,
    align: "left" | "center" | "right" = "left",
    widthClass = ""
  ) => {
    const active = expSortField === field;
    const arrow = active ? (expSortDir === "desc" ? "↓" : "↑") : "↕";
    const ariaSort = active ? (expSortDir === "desc" ? "descending" : "ascending") : "none";
    const alignCls =
      align === "center" ? "text-center" : align === "right" ? "text-right" : "text-left";
    const btnAlignCls =
      align === "center"
        ? "justify-center pl-2.5"
        : align === "right"
          ? "flex-row-reverse justify-start"
          : "justify-start";
    return (
      <th
        scope="col"
        aria-sort={ariaSort}
        className={`whitespace-nowrap px-2 py-1.5 ${alignCls} ${widthClass}`}
      >
        <button
          type="button"
          onClick={() => onSortColumn(field)}
          className={`inline-flex w-full items-center gap-0.5 transition-colors hover:text-slate-900 ${btnAlignCls} ${
            active ? "font-semibold text-slate-900" : "text-slate-500"
          }`}
        >
          <span>{label}</span>
          <span className={`text-[10px] ${active ? "text-slate-900" : "text-slate-300"}`}>
            {arrow}
          </span>
        </button>
      </th>
    );
  };

  return (
    <div ref={scrollContainerRef} className="max-h-[480px] overflow-auto">
      <table className="w-full table-fixed text-left text-xs tabular-nums">
        <thead className="sticky top-0 z-10 border-b border-slate-200 bg-white/95 text-slate-500 backdrop-blur-xs">
          <tr>
            {renderSortTh("run_at", "实验 / 时间", "left", "w-auto")}
            <th scope="col" className="w-[152px] whitespace-nowrap px-2 py-1.5">
              区间
            </th>
            <th scope="col" className="w-[138px] whitespace-nowrap px-2 py-1.5">
              模型 / 口径
            </th>
            {renderSortTh("annual_return", "年化", "center", "w-[74px]")}
            {renderSortTh("sharpe_ratio", "夏普", "center", "w-[58px]")}
            {renderSortTh("calmar_ratio", "卡玛", "center", "w-[58px]")}
            {renderSortTh("max_drawdown", "回撤", "center", "w-[66px]")}
            {renderSortTh("excess_return", "超额", "center", "w-[80px]")}
            {renderSortTh("annual_turnover", "换手", "center", "w-[64px]")}
            {renderSortTh("dsr", "DSR", "center", "w-[64px]")}
            <th scope="col" className="w-[48px] whitespace-nowrap px-2 py-1.5 text-center">
              操作
            </th>
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100">
          {paddingTop > 0 && (
            <tr aria-hidden="true" role="presentation">
              <td colSpan={11} style={{ height: `${paddingTop}px`, padding: 0, border: 0 }} />
            </tr>
          )}
          {virtualRows.map((virtualRow) => {
            const exp = experiments[virtualRow.index];
            if (!exp) return null;
            const m = (exp.metrics as Record<string, unknown>) ?? {};
            const isExpanded = exp.id != null ? Boolean(expandedIds[exp.id]) : false;
            const excessNum = toFiniteNum(m.excess_return);
            const turnoverNum = toFiniteNum(m.annual_turnover);
            const fillMode = exp.fill_mode || "";
            const profileName = exp.profile_name || "";

            return (
              <React.Fragment key={String(exp.id)}>
                <tr
                  data-index={virtualRow.index}
                  ref={rowVirtualizer.measureElement}
                  onClick={() => onToggleExpand(exp.id)}
                  className={`cursor-pointer transition-colors hover:bg-white/80 ${
                    isExpanded ? "bg-white/90" : ""
                  }`}
                >
                  <td className="px-2 py-2 align-top">
                    <div className="flex items-start gap-1">
                      <button
                        type="button"
                        aria-expanded={isExpanded}
                        aria-label={`展开或收起实验 ${exp.tag || formatRunAt(exp.run_at)} 详情`}
                        onClick={(e) => {
                          e.stopPropagation();
                          onToggleExpand(exp.id);
                        }}
                        className="mt-0.5 inline-flex h-4 w-4 shrink-0 items-center justify-center rounded text-[10px] text-slate-400 hover:bg-slate-200/70 hover:text-slate-700"
                      >
                        {isExpanded ? "▾" : "▸"}
                      </button>
                      <div className="min-w-0 flex-1">
                        <div
                          className="truncate font-medium leading-5 text-slate-900"
                          title={exp.tag || undefined}
                        >
                          {exp.tag || "-"}
                        </div>
                        <div
                          className="mt-0.5 font-mono text-[10px] text-slate-400"
                          title={exp.run_at || undefined}
                        >
                          {formatRunAt(exp.run_at)}
                        </div>
                      </div>
                    </div>
                  </td>
                  <td className="whitespace-nowrap px-2 py-2 align-top">
                    <div className="font-mono text-[11px] leading-5 text-slate-700">
                      {exp.start_date}~{exp.end_date}
                    </div>
                    {exp.split_type && (
                      <div className="mt-0.5">
                        <span className="inline-block rounded bg-slate-100 px-1 py-0.5 text-[10px] leading-none text-slate-600">
                          {exp.split_type === "walk_forward" ? "WF" : exp.split_type}
                        </span>
                      </div>
                    )}
                  </td>
                  <td className="whitespace-nowrap px-2 py-2 align-top">
                    <div className="font-medium leading-5 text-slate-800">{exp.scoring_mode}</div>
                    <div className="mt-0.5 flex items-center gap-1">
                      {fillMode && (
                        <span
                          className={`rounded px-1 py-0.5 text-[10px] font-medium leading-none ${
                            fillMode === "next_open"
                              ? "bg-sky-100 text-sky-800"
                              : "bg-slate-100 text-slate-600"
                          }`}
                        >
                          {fillMode}
                        </span>
                      )}
                      {profileName && (
                        <span className="rounded bg-slate-100 px-1 py-0.5 text-[10px] leading-none text-slate-600">
                          {profileName}
                        </span>
                      )}
                    </div>
                  </td>
                  <td className="whitespace-nowrap px-2 py-2 text-center align-top font-mono leading-5">
                    {fmtPct(m.annual_return, true)}
                  </td>
                  <td className="whitespace-nowrap px-2 py-2 text-center align-top font-mono leading-5">
                    {fmtNum(m.sharpe_ratio)}
                  </td>
                  <td className="whitespace-nowrap px-2 py-2 text-center align-top font-mono leading-5 text-slate-700">
                    {fmtNum(m.calmar_ratio)}
                  </td>
                  <td className="whitespace-nowrap px-2 py-2 text-center align-top font-mono leading-5">
                    {fmtPct(m.max_drawdown)}
                  </td>
                  <td
                    className={`whitespace-nowrap px-2 py-2 text-center align-top font-mono leading-5 ${
                      excessNum !== null
                        ? excessNum >= 0
                          ? "text-emerald-700"
                          : "text-rose-600"
                        : "text-slate-500"
                    }`}
                  >
                    {fmtPct(m.excess_return, true)}
                  </td>
                  <td
                    className={`whitespace-nowrap px-2 py-2 text-center align-top font-mono leading-5 ${
                      turnoverNum !== null && turnoverNum > 5.0
                        ? "font-medium text-amber-700"
                        : "text-slate-700"
                    }`}
                    title={
                      turnoverNum !== null && turnoverNum > 5.0
                        ? "高于 L3 单边年化换手合格线 (5.0x)"
                        : undefined
                    }
                  >
                    {fmtTurnover(m.annual_turnover)}
                  </td>
                  <td className="whitespace-nowrap px-2 py-2 text-center align-top font-mono">
                    {exp.dsr != null ? (
                      <div>
                        <div className="leading-5">{exp.dsr.toFixed(3)}</div>
                        <div className="mt-0.5 text-[10px] text-slate-400">m={exp.trial_count}</div>
                      </div>
                    ) : (
                      <span className="leading-5">-</span>
                    )}
                  </td>
                  <td
                    className="whitespace-nowrap px-2 py-2 text-center align-top leading-5"
                    onClick={(e) => e.stopPropagation()}
                  >
                    {exp.id != null && (
                      <button
                        type="button"
                        onClick={() =>
                          onRequestDelete({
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
                {isExpanded && (
                  <tr className="bg-slate-50/90">
                    <td colSpan={11} className="px-4 py-2.5">
                      <div className="grid grid-cols-2 gap-x-6 gap-y-2 text-[11px] sm:grid-cols-3 lg:grid-cols-6">
                        <div>
                          <span className="text-slate-400">总收益率</span>
                          <div className="font-mono font-medium text-slate-800">
                            {fmtPct(m.total_return, true)}
                          </div>
                        </div>
                        <div>
                          <span className="text-slate-400">胜率 / 盈亏比</span>
                          <div className="font-mono font-medium text-slate-800">
                            {fmtPct(m.win_rate)} / {fmtNum(m.profit_loss_ratio)}
                          </div>
                        </div>
                        <div>
                          <span className="text-slate-400">盈利因子 (PF)</span>
                          <div className="font-mono font-medium text-slate-800">
                            {fmtNum(m.profit_factor)}
                          </div>
                        </div>
                        <div>
                          <span className="text-slate-400">交易笔数 / 均持</span>
                          <div className="font-mono font-medium text-slate-800">
                            {fmtCount(m.trade_count)} / {fmtDays(m.avg_holding_days, 1)}
                          </div>
                        </div>
                        <div>
                          <span className="text-slate-400">Sortino / 年化波动</span>
                          <div className="font-mono font-medium text-slate-800">
                            {fmtNum(m.sortino_ratio)} / {fmtPct(m.annual_volatility)}
                          </div>
                        </div>
                        <div>
                          <span className="text-slate-400">信息比率 (IR)</span>
                          <div className="font-mono font-medium text-slate-800">
                            {fmtNum(m.information_ratio)}
                          </div>
                        </div>
                        <div>
                          <span className="text-slate-400">Alpha / Beta</span>
                          <div className="font-mono font-medium text-slate-800">
                            {fmtPct(m.alpha, true)} / {fmtNum(m.beta)}
                          </div>
                        </div>
                        <div>
                          <span className="text-slate-400">最长水下修复</span>
                          <div className="font-mono font-medium text-slate-800">
                            {fmtDays(m.max_drawdown_recovery_days)}
                          </div>
                        </div>
                        <div>
                          <span className="text-slate-400">费用拖累占比</span>
                          <div className="font-mono font-medium text-slate-800">
                            {fmtPct(m.fee_drag_pct)}
                          </div>
                        </div>
                        <div>
                          <span className="text-slate-400">估测全收益超额</span>
                          <div className="font-mono font-medium text-slate-800">
                            {fmtPct(m.estimated_tr_excess_return, true)}
                          </div>
                        </div>
                        <div>
                          <span className="text-slate-400">最大连亏</span>
                          <div className="font-mono font-medium text-slate-800">
                            {fmtCount(m.max_consecutive_losses)}
                          </div>
                        </div>
                        <div>
                          <span className="text-slate-400">配置哈希</span>
                          <div
                            className="truncate font-mono text-slate-600"
                            title={String(
                              (exp.params as Record<string, unknown> | undefined)
                                ?.config_content_hash ?? "-"
                            )}
                          >
                            {String(
                              (exp.params as Record<string, unknown> | undefined)
                                ?.config_content_hash ?? "-"
                            ).slice(0, 12)}
                          </div>
                        </div>
                      </div>
                      {exp.scoring_mode === "etf_rotation" &&
                        exp.params &&
                        typeof exp.params === "object" && (
                          <div className="mt-2 flex flex-wrap items-center gap-2 border-t border-slate-200/70 pt-2 font-mono text-[11px] text-slate-600">
                            <span className="rounded bg-slate-200/70 px-1.5 py-0.5 text-slate-800">
                              配比{" "}
                              {String((exp.params as Record<string, unknown>).allocation_mode ?? "static") ===
                              "inv_vol"
                                ? "动态 inv_vol"
                                : `${Math.round(Number((exp.params as Record<string, unknown>).core_weight ?? 0.6) * 100)}/${Math.round(Number((exp.params as Record<string, unknown>).satellite_weight ?? 0.4) * 100)}`}
                            </span>
                            {(exp.params as Record<string, unknown>).core_max_asset_weight != null && (
                              <span className="rounded bg-white px-1.5 py-0.5 ring-1 ring-slate-200">
                                Core上限{" "}
                                {Math.round(
                                  Number((exp.params as Record<string, unknown>).core_max_asset_weight) *
                                    100
                                )}
                                %
                              </span>
                            )}
                            {(exp.params as Record<string, unknown>).satellite_top_k != null && (
                              <span className="rounded bg-white px-1.5 py-0.5 ring-1 ring-slate-200">
                                Sat Top-{String((exp.params as Record<string, unknown>).satellite_top_k)} ·{" "}
                                {String(
                                  (exp.params as Record<string, unknown>).satellite_rebalance_freq ??
                                    "weekly"
                                )}
                              </span>
                            )}
                            {(exp.params as Record<string, unknown>).etf_gate_score != null && (
                              <span
                                className={`rounded px-1.5 py-0.5 font-semibold ${
                                  (exp.params as Record<string, unknown>).etf_gate_passed
                                    ? "bg-emerald-100 text-emerald-800"
                                    : "bg-amber-100 text-amber-800"
                                }`}
                              >
                                门禁 {String((exp.params as Record<string, unknown>).etf_gate_score)}
                              </span>
                            )}
                          </div>
                        )}
                    </td>
                  </tr>
                )}
              </React.Fragment>
            );
          })}
          {paddingBottom > 0 && (
            <tr aria-hidden="true" role="presentation">
              <td colSpan={11} style={{ height: `${paddingBottom}px`, padding: 0, border: 0 }} />
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
};

export const ExperimentTrackerSection: React.FC = React.memo(() => {
  const queryClient = useQueryClient();
  const [currentDatasetOnly, setCurrentDatasetOnly] = useState<boolean>(false);
  const [expSortField, setExpSortField] = useState<ExpSortField>("run_at");
  const [expSortDir, setExpSortDir] = useState<SortDir>("desc");
  const [expandedIds, setExpandedIds] = useState<Record<number, boolean>>({});
  const [pendingDeleteExp, setPendingDeleteExp] = useState<{ id: number; tag?: string } | null>(
    null
  );

  const experimentsQuery = useQuery({
    queryKey: queryKeys.admin.experiments(currentDatasetOnly),
    queryFn: ({ signal }) => fetchAdminExperiments({ limit: 50, currentDatasetOnly, signal }),
  });

  const deleteExpMutation = useMutation({
    mutationFn: (expId: number) => deleteAdminExperiment(expId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.admin.allExperiments });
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

  const toggleExpand = (expId: number | null | undefined) => {
    if (expId == null) return;
    setExpandedIds((prev) => ({ ...prev, [expId]: !prev[expId] }));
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
        title="确认删除历史实验"
        description={`确认永久删除实验${
          pendingDeleteExp?.tag ? `「${pendingDeleteExp.tag}」` : ""
        }吗？删除后将无法恢复，同组 DSR 试验计数也将重新计算。`}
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
            <span className="ml-2 text-[11px] text-slate-400">
              点击任意行可展开完整量化归因指标
            </span>
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-3 text-xs text-slate-700">
          <div className="flex items-center gap-1.5">
            <span className="text-slate-500">排序：</span>
            <Select value={expSortField} onValueChange={(v) => setExpSortField(v as ExpSortField)}>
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
          暂无已保存的研究实验。勾选上方「完成后写入实验库并计算 DSR」后运行回测或 Walk-Forward
          即可记录。
        </p>
      ) : (
        <div className="mt-3 space-y-3">
          {sortedGroups.map((grp) => (
            <div
              key={grp.dataset_hash || "unknown"}
              className={`rounded-lg border p-3 ${
                !grp.dataset_hash || grp.dataset_hash === "unknown"
                  ? "border-amber-200 bg-amber-50/40"
                  : grp.is_current_dataset
                    ? "border-emerald-200 bg-emerald-50/25"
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
                <div className="tabular-nums text-slate-600">
                  最高 DSR：{grp.best_dsr != null ? grp.best_dsr.toFixed(3) : "-"} · 最高夏普：
                  {grp.best_sharpe != null ? grp.best_sharpe.toFixed(2) : "-"}
                </div>
              </div>

              <ExperimentGroupTable
                experiments={grp.sortedExperiments}
                expSortField={expSortField}
                expSortDir={expSortDir}
                expandedIds={expandedIds}
                onSortColumn={handleSortColumn}
                onToggleExpand={toggleExpand}
                onRequestDelete={setPendingDeleteExp}
              />
            </div>
          ))}
        </div>
      )}
    </section>
  );
});

ExperimentTrackerSection.displayName = "ExperimentTrackerSection";
