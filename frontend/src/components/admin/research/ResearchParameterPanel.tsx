import React from "react";
import { ArrowRight, Calendar } from "lucide-react";
import type {
  AdminResearchDataRange,
  AlphaModelItemDTO,
  AsyncJobRecord,
} from "@/api/client";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { TAB_DEFS, type LabTab } from "./researchFormatters";

export interface ResearchParamsState {
  source: "release" | "draft";
  startDate: string;
  endDate: string;
  useLatestEnd: boolean;
  scoringMode: string;
  profileName: string;
  fillMode: "close" | "next_open";
  usePit: boolean;
  includeZoo: boolean;
  saveExperiment: boolean;
  expTag: string;
  wfTrainDays: number;
  wfTestDays: number;
  wfStepDays: number;
  wfMode: "expanding" | "rolling";
}

export interface ResearchParameterPanelProps {
  activeTab: LabTab;
  onTabChange: (tab: LabTab) => void;
  params: ResearchParamsState;
  onParamsChange: (patch: Partial<ResearchParamsState>) => void;
  expTagCustomized?: boolean;
  onResetExpTag?: () => void;
  availableDateRange?: AdminResearchDataRange;
  dateRangeLoading: boolean;
  dateRangeError: boolean;
  alphaModels: AlphaModelItemDTO[];
  isSubmitting: boolean;
  isCancelling?: boolean;
  onSubmit: () => void;
  onCancelJob?: () => void;
  activeJob: AsyncJobRecord | null;
}

const DATE_INPUT_CLASS =
  "w-[116px] bg-transparent font-mono text-xs text-slate-800 outline-none " +
  "[&::-webkit-calendar-picker-indicator]:cursor-pointer " +
  "[&::-webkit-calendar-picker-indicator]:opacity-40 " +
  "[&::-webkit-calendar-picker-indicator]:transition-opacity " +
  "[&::-webkit-calendar-picker-indicator]:hover:opacity-90 " +
  "disabled:cursor-default disabled:text-slate-400 " +
  "disabled:[&::-webkit-calendar-picker-indicator]:hidden";

export const ResearchParameterPanel: React.FC<ResearchParameterPanelProps> = ({
  activeTab,
  onTabChange,
  params,
  onParamsChange,
  expTagCustomized = false,
  onResetExpTag,
  availableDateRange,
  dateRangeLoading,
  dateRangeError,
  alphaModels,
  isSubmitting,
  isCancelling = false,
  onSubmit,
  onCancelJob,
  activeJob,
}) => {
  const earliestDate = availableDateRange?.earliest_date ?? "";
  const latestDate = availableDateRange?.latest_date ?? "";
  const deriveStartDate = (years: number) => {
    if (!latestDate) return "";
    const [year, month, day] = latestDate.split("-").map(Number);
    const targetYear = year - years;
    const maxDay = new Date(Date.UTC(targetYear, month, 0)).getUTCDate();
    const targetDay = Math.min(day, maxDay);
    const candidate = `${targetYear}-${String(month).padStart(2, "0")}-${String(targetDay).padStart(2, "0")}`;
    return earliestDate && candidate < earliestDate ? earliestDate : candidate;
  };
  const setDatePreset = (years?: number) => {
    const startDate = years === undefined ? earliestDate : deriveStartDate(years);
    if (startDate) {
      onParamsChange({ startDate, endDate: "", useLatestEnd: true });
    }
  };
  const toggleUseLatestEnd = () => {
    const next = !params.useLatestEnd;
    onParamsChange({
      useLatestEnd: next,
      endDate: next ? "" : params.endDate || latestDate,
    });
  };
  const dateError = !params.startDate
    ? "请选择起始日期。"
    : earliestDate && params.startDate < earliestDate
      ? `起始日期早于本地最早行情 ${earliestDate}。`
      : latestDate && params.startDate > latestDate
        ? `起始日期不能晚于最新行情 ${latestDate}。`
        : !params.useLatestEnd && !params.endDate
          ? "请选择结束日期，或开启“截至最新”。"
          : !params.useLatestEnd && params.endDate < params.startDate
            ? "结束日期不能早于起始日期。"
            : latestDate && !params.useLatestEnd && params.endDate > latestDate
              ? `结束日期不能晚于最新行情 ${latestDate}。`
              : "";
  const activePreset = params.useLatestEnd
    ? params.startDate === earliestDate && earliestDate
      ? "all"
      : [1, 3, 5].find((years) => params.startDate === deriveStartDate(years)) ?? null
    : null;

  return (
    <section className="rounded-lg border border-slate-200 bg-white p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-base font-bold text-slate-900">策略研究实验室</h1>
          <p className="text-xs text-slate-500">
            所有重计算均通过独立异步 Worker 执行，支持在生产版本与未发布草稿间无副作用切换验证。
          </p>
        </div>

        <div className="flex items-center gap-2">
          <span className="text-xs text-slate-500">研究上下文：</span>
          <div className="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs">
            <button
              type="button"
              onClick={() => onParamsChange({ source: "release" })}
              className={`rounded-md px-2.5 py-1 font-medium transition-colors ${
                params.source === "release"
                  ? "bg-white text-slate-900"
                  : "text-slate-600 hover:text-slate-900"
              }`}
            >
              生产发布版本
            </button>
            <button
              type="button"
              onClick={() => onParamsChange({ source: "draft" })}
              className={`rounded-md px-2.5 py-1 font-medium transition-colors ${
                params.source === "draft"
                  ? "bg-amber-500 text-white"
                  : "text-slate-600 hover:text-slate-900"
              }`}
            >
              未发布草稿
            </button>
          </div>
        </div>
      </div>

      {/* Tab Bar */}
      <div className="mt-3 flex flex-wrap gap-1 border-b border-slate-200 pb-2.5">
        {TAB_DEFS.map((t) => (
          <button
            key={t.id}
            type="button"
            onClick={() => onTabChange(t.id)}
            className={`rounded-md px-3 py-1.5 text-xs font-medium transition-colors ${
              activeTab === t.id
                ? "bg-slate-900 text-white"
                : "bg-slate-100 text-slate-700 hover:bg-slate-200"
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      {/* Row 1: Unified Date Range Toolbar */}
      <div className="mt-3.5 space-y-1.5">
        <div className="flex flex-wrap items-center justify-between gap-2.5">
          <div className="flex flex-wrap items-center gap-2.5">
            <span className="text-xs font-medium text-slate-600">回测区间</span>

            {/* Single-bar Range Input */}
            <div
              className={`inline-flex h-8.5 items-center rounded-lg border bg-white px-2.5 transition-[border-color,box-shadow] ${
                dateError
                  ? "border-red-300 ring-2 ring-red-100"
                  : "border-slate-200 hover:border-slate-300 focus-within:border-slate-900 focus-within:ring-2 focus-within:ring-slate-900/10"
              }`}
            >
              <Calendar className="mr-2 h-3.5 w-3.5 shrink-0 text-slate-400" />
              <input
                type="date"
                aria-label="起始日期"
                value={params.startDate}
                min={earliestDate || undefined}
                max={latestDate || undefined}
                onChange={(e) => onParamsChange({ startDate: e.target.value })}
                className={DATE_INPUT_CLASS}
              />
              <ArrowRight className="mx-1.5 h-3 w-3 shrink-0 text-slate-300" />
              <input
                id="research-end-date"
                type="date"
                aria-label="结束日期"
                value={params.useLatestEnd ? latestDate : params.endDate}
                min={params.startDate || earliestDate || undefined}
                max={latestDate || undefined}
                disabled={params.useLatestEnd}
                onChange={(e) => onParamsChange({ endDate: e.target.value })}
                className={DATE_INPUT_CLASS}
              />
              <div className="ml-1.5 border-l border-slate-200 pl-2">
                <button
                  type="button"
                  role="switch"
                  aria-checked={params.useLatestEnd}
                  onClick={toggleUseLatestEnd}
                  title={
                    params.useLatestEnd
                      ? "已锁定为最新行情日，点击可自定义结束日期"
                      : "点击锁定为最新行情日"
                  }
                  className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium transition-colors ${
                    params.useLatestEnd
                      ? "bg-slate-900 text-white"
                      : "bg-slate-100 text-slate-500 hover:bg-slate-200 hover:text-slate-700"
                  }`}
                >
                  <span
                    className={`h-1.5 w-1.5 rounded-full ${
                      params.useLatestEnd ? "bg-emerald-400" : "bg-slate-400"
                    }`}
                  />
                  截至最新
                </button>
              </div>
            </div>

            {/* Segmented Quick Presets */}
            <div
              className="inline-flex h-8.5 items-center rounded-lg border border-slate-200/80 bg-slate-100/80 p-0.5 text-[11px]"
              aria-label="常用回测区间"
            >
              {[
                { label: "近 1 年", years: 1 },
                { label: "近 3 年", years: 3 },
                { label: "近 5 年", years: 5 },
              ].map(({ label, years }) => (
                <button
                  key={years}
                  type="button"
                  disabled={!latestDate || !earliestDate}
                  aria-pressed={activePreset === years}
                  onClick={() => setDatePreset(years)}
                  className={`h-full rounded-md px-2.5 font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-40 ${
                    activePreset === years
                      ? "bg-white text-slate-900"
                      : "text-slate-500 hover:text-slate-900"
                  }`}
                >
                  {label}
                </button>
              ))}
              <button
                type="button"
                disabled={!latestDate || !earliestDate}
                aria-pressed={activePreset === "all"}
                onClick={() => setDatePreset()}
                className={`h-full rounded-md px-2.5 font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-40 ${
                  activePreset === "all"
                    ? "bg-white text-slate-900"
                    : "text-slate-500 hover:text-slate-900"
                }`}
              >
                全部
              </button>
            </div>
          </div>

          {/* Local Data Coverage Hint */}
          <span
            className="font-mono text-[11px] text-slate-400"
            aria-live="polite"
          >
            {dateRangeLoading
              ? "正在读取本地行情日期…"
              : dateRangeError
                ? "本地行情日期暂不可用"
                : earliestDate && latestDate
                  ? `本地行情 ${earliestDate} ~ ${latestDate}`
                  : "暂无本地日线行情"}
          </span>
        </div>

        {dateError && (
          <p role="alert" className="text-[11px] text-red-600">
            {dateError}
          </p>
        )}
      </div>

      {/* Row 2: Model, Risk Profile, Fill Mode & Submit — aligned single row */}
      <div className="mt-3 grid grid-cols-1 items-end gap-3 text-xs sm:grid-cols-2 lg:grid-cols-4">
        <div className="flex flex-col gap-1">
          <span className="text-[11px] font-medium text-slate-500">Alpha 模型</span>
          <Select
            value={params.scoringMode}
            onValueChange={(scoringMode) => onParamsChange({ scoringMode })}
          >
            <SelectTrigger aria-label="Alpha 模型">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {alphaModels.map((m) => (
                <SelectItem key={m.name} value={m.name}>
                  {m.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>

        <div className="flex flex-col gap-1">
          <span className="text-[11px] font-medium text-slate-500">风险档位</span>
          <Select
            value={params.profileName}
            onValueChange={(profileName) => onParamsChange({ profileName })}
          >
            <SelectTrigger aria-label="风险档位">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="aggressive">aggressive (进取)</SelectItem>
              <SelectItem value="balanced">balanced (均衡)</SelectItem>
              <SelectItem value="defensive">defensive (防守)</SelectItem>
            </SelectContent>
          </Select>
        </div>

        <div className="flex flex-col gap-1">
          <span className="text-[11px] font-medium text-slate-500">撮合模式</span>
          <Select
            value={params.fillMode}
            onValueChange={(v) => onParamsChange({ fillMode: v as "close" | "next_open" })}
          >
            <SelectTrigger aria-label="撮合模式">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="close">收盘成交 (close)</SelectItem>
              <SelectItem value="next_open">次日开盘 (next_open)</SelectItem>
            </SelectContent>
          </Select>
        </div>

        <button
          type="button"
          disabled={isSubmitting || Boolean(dateError)}
          onClick={onSubmit}
          className="h-8.5 w-full rounded-lg bg-slate-900 px-3.5 text-xs font-semibold text-white transition-colors hover:bg-slate-800 disabled:opacity-50"
        >
          {isSubmitting ? "正在提交..." : "提交异步研究任务"}
        </button>
      </div>

      {/* Row 3: Context-specific options */}
      <div className="mt-3 flex flex-wrap items-center gap-4 border-t border-slate-100 pt-2.5 text-xs text-slate-600">
        <label className="inline-flex cursor-pointer items-center gap-1.5">
          <input
            type="checkbox"
            checked={params.usePit}
            onChange={(e) => onParamsChange({ usePit: e.target.checked })}
            className="accent-slate-900"
          />
          启用 PIT 历史股票池快照
        </label>

        {activeTab === "factor_lab" && (
          <label className="inline-flex cursor-pointer items-center gap-1.5">
            <input
              type="checkbox"
              checked={params.includeZoo}
              onChange={(e) => onParamsChange({ includeZoo: e.target.checked })}
              className="accent-slate-900"
            />
            全量扫描经典因子储备库 (Zoo)
          </label>
        )}

        {(activeTab === "backtest" || activeTab === "walk_forward") && (
          <>
            <label className="inline-flex cursor-pointer items-center gap-1.5">
              <input
                type="checkbox"
                checked={params.saveExperiment}
                onChange={(e) => onParamsChange({ saveExperiment: e.target.checked })}
                className="accent-slate-900"
              />
              完成后写入实验库并计算 DSR
            </label>
            {params.saveExperiment && (
              <div className="inline-flex items-center gap-1.5">
                <input
                  type="text"
                  aria-label="实验标签"
                  value={params.expTag}
                  onChange={(e) => onParamsChange({ expTag: e.target.value })}
                  placeholder="实验标签（如 iter_v2）"
                  title={params.expTag}
                  className="w-72 rounded-md border border-slate-200 px-2 py-0.5 font-mono text-xs text-slate-800 focus:border-slate-900 focus:outline-none"
                />
                {expTagCustomized && onResetExpTag && (
                  <button
                    type="button"
                    onClick={onResetExpTag}
                    className="rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-[11px] text-slate-600 transition-colors hover:bg-slate-100 hover:text-slate-900"
                  >
                    恢复默认
                  </button>
                )}
              </div>
            )}
          </>
        )}

        {activeTab === "walk_forward" && (
          <div className="flex flex-wrap items-center gap-2">
            <span>训练</span>
            <input
              type="number"
              value={params.wfTrainDays}
              onChange={(e) => onParamsChange({ wfTrainDays: Number(e.target.value) })}
              className="w-16 rounded-md border border-slate-200 px-1.5 py-0.5 font-mono"
            />
            <span>测试</span>
            <input
              type="number"
              value={params.wfTestDays}
              onChange={(e) => onParamsChange({ wfTestDays: Number(e.target.value) })}
              className="w-16 rounded-md border border-slate-200 px-1.5 py-0.5 font-mono"
            />
            <span>步长</span>
            <input
              type="number"
              value={params.wfStepDays}
              onChange={(e) => onParamsChange({ wfStepDays: Number(e.target.value) })}
              className="w-16 rounded-md border border-slate-200 px-1.5 py-0.5 font-mono"
            />
            <Select
              value={params.wfMode}
              onValueChange={(v) => onParamsChange({ wfMode: v as "expanding" | "rolling" })}
            >
              <SelectTrigger aria-label="Walk-Forward 窗口模式" size="sm" className="w-28">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="expanding">expanding</SelectItem>
                <SelectItem value="rolling">rolling</SelectItem>
              </SelectContent>
            </Select>
          </div>
        )}
      </div>

      {/* Active Job Banner with visual progress bar & cancel action */}
      {activeJob && (
        <div className="mt-3 space-y-2 rounded-lg border border-slate-200 bg-slate-50 px-3.5 py-2.5 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-semibold text-slate-800">
                当前任务：{activeJob.job_type}
              </span>
              <span
                className={`rounded px-1.5 py-0.5 text-[11px] font-semibold ${
                  activeJob.status === "succeeded"
                    ? "bg-emerald-100 text-emerald-800"
                    : activeJob.status === "failed"
                      ? "bg-red-100 text-red-700"
                      : activeJob.status === "running" || activeJob.status === "queued"
                        ? "bg-amber-100 text-amber-800"
                        : "bg-slate-200 text-slate-700"
                }`}
              >
                {activeJob.status}
              </span>
              <span className="text-slate-500">
                阶段：{activeJob.stage || "-"} · 进度：
                <strong className="font-mono text-slate-800">{activeJob.progress_pct}%</strong>
              </span>
            </div>
            {(activeJob.status === "queued" || activeJob.status === "running") && onCancelJob && (
              <button
                type="button"
                disabled={isCancelling}
                onClick={onCancelJob}
                className="rounded border border-red-200 bg-white px-2.5 py-1 text-[11px] font-medium text-red-600 transition hover:bg-red-50 disabled:opacity-50"
              >
                {isCancelling ? "取消中..." : "取消任务"}
              </button>
            )}
          </div>
          {(activeJob.status === "queued" || activeJob.status === "running") && (
            <div className="h-1.5 overflow-hidden rounded-full bg-slate-200">
              <div
                className="h-full bg-slate-900 transition-all duration-300"
                style={{ width: `${Math.max(4, activeJob.progress_pct ?? 0)}%` }}
              />
            </div>
          )}
          {activeJob.error_message && (
            <div className="text-red-600">错误：{activeJob.error_message}</div>
          )}
        </div>
      )}
    </section>
  );
};
