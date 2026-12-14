import React from "react";
import type { AdminResearchDataRange, AlphaModelItemDTO, AsyncJobRecord } from "@/api/client";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { TAB_DEFS, validateResearchDateRange, type LabTab } from "./researchFormatters";
import { ResearchDateRangeBar } from "./ResearchDateRangeBar";
import { ResearchJobProgressBanner } from "./ResearchJobProgressBanner";

export interface ResearchParamsState {
  source: "release" | "draft";
  startDate: string;
  endDate: string;
  useLatestEnd: boolean;
  scoringMode: string;
  profileName: string;
  fillMode: "next_open" | "next_vwap";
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
  const dateError = validateResearchDateRange(
    params,
    availableDateRange?.earliest_date ?? "",
    availableDateRange?.latest_date ?? ""
  );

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
      <ResearchDateRangeBar
        startDate={params.startDate}
        endDate={params.endDate}
        useLatestEnd={params.useLatestEnd}
        availableDateRange={availableDateRange}
        dateRangeLoading={dateRangeLoading}
        dateRangeError={dateRangeError}
        dateError={dateError}
        onChange={onParamsChange}
      />

      {/* Row 2: Model, Risk Profile, Fill Mode & Submit */}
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
            onValueChange={(v) => onParamsChange({ fillMode: v as "next_open" | "next_vwap" })}
          >
            <SelectTrigger aria-label="撮合模式">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="next_open">次日开盘 (next_open)</SelectItem>
              <SelectItem value="next_vwap">次日均价 (next_vwap)</SelectItem>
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

      {activeJob && (
        <ResearchJobProgressBanner
          activeJob={activeJob}
          isCancelling={isCancelling}
          onCancelJob={onCancelJob}
        />
      )}
    </section>
  );
};
