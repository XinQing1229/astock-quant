import React from "react";
import type { AdminResearchDataRange, AlphaModelItemDTO, AsyncJobRecord } from "@/api/client";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  ETF_SWEEP_PRESETS,
  ETF_TAB_DEFS,
  TAB_DEFS,
  validateResearchDateRange,
  type LabTab,
} from "./researchFormatters";
import { ResearchDateRangeBar } from "./ResearchDateRangeBar";
import { ResearchJobProgressBanner } from "./ResearchJobProgressBanner";
import { getStrategyCapabilities } from "@/constants/strategyCapabilities";

export interface ResearchParamsState {
  source: "release" | "draft";
  startDate: string;
  endDate: string;
  useLatestEnd: boolean;
  scoringMode: string;
  profileName: string;
  fillMode: "next_open" | "next_vwap" | "same_close_approx";
  usePit: boolean;
  includeZoo: boolean;
  saveExperiment: boolean;
  expTag: string;
  wfTrainDays: number;
  wfTestDays: number;
  wfStepDays: number;
  wfMode: "expanding" | "rolling";
  // ETF-specific research controls
  etfSweepPreset: string;
  etfUseCustomOverrides: boolean;
  etfAllocationMode: "static" | "inv_vol";
  etfCoreWeight: number;
  etfSatelliteWeight: number;
  etfCoreMaxAssetWeight: number;
  etfSatelliteTopK: number;
  etfSatelliteRebalanceFreq: "weekly" | "biweekly" | "monthly" | "daily_trigger";
  etfSlippageBps: number;
  etfUseSplice: boolean;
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
  const strategyCaps = getStrategyCapabilities(params.scoringMode);
  const isEtfRotation = strategyCaps.isEtfRotation;
  const visibleTabs = isEtfRotation ? ETF_TAB_DEFS : TAB_DEFS;

  const etfRatioPresets = [
    { label: "60/40", mode: "static" as const, cw: 0.6, sw: 0.4 },
    { label: "70/30", mode: "static" as const, cw: 0.7, sw: 0.3 },
    { label: "75/25", mode: "static" as const, cw: 0.75, sw: 0.25 },
    { label: "80/20", mode: "static" as const, cw: 0.8, sw: 0.2 },
    { label: "50/50", mode: "static" as const, cw: 0.5, sw: 0.5 },
    { label: "100/0", mode: "static" as const, cw: 1.0, sw: 0.0 },
    { label: "动态inv_vol", mode: "inv_vol" as const, cw: 0.5, sw: 0.5 },
  ];

  return (
    <section className="rounded-lg border border-slate-200 bg-white p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-base font-bold text-slate-900">策略研究实验室</h1>
          <p className="text-xs text-slate-500">{strategyCaps.researchSubtitle}</p>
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
        {visibleTabs.map((t) => (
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

      {/* Row 2: Model, Mode/Preset, Fill Mode & Submit */}
      <div className="mt-3 grid grid-cols-1 items-end gap-3 text-xs sm:grid-cols-2 lg:grid-cols-4">
        <div className="flex flex-col gap-1">
          <span className="text-[11px] font-medium text-slate-500">
            {strategyCaps.researchModelFieldLabel}
          </span>
          <Select
            value={params.scoringMode}
            onValueChange={(scoringMode) => onParamsChange({ scoringMode })}
          >
            <SelectTrigger aria-label={strategyCaps.researchModelFieldLabel}>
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

        {isEtfRotation ? (
          activeTab === "sensitivity" ? (
            <div className="flex flex-col gap-1 sm:col-span-2">
              <span className="text-[11px] font-medium text-slate-500">消融 / 扫描实验套件</span>
              <Select
                value={params.etfSweepPreset}
                onValueChange={(etfSweepPreset) => onParamsChange({ etfSweepPreset })}
              >
                <SelectTrigger aria-label="消融实验套件">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {ETF_SWEEP_PRESETS.map((p) => (
                    <SelectItem key={p.id} value={p.id}>
                      {p.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          ) : (
            <>
              <div className="flex flex-col gap-1">
                <span className="text-[11px] font-medium text-slate-500">撮合口径</span>
                <Select
                  value={params.fillMode === "next_vwap" ? "next_open" : params.fillMode}
                  onValueChange={(v) =>
                    onParamsChange({ fillMode: v as "next_open" | "same_close_approx" })
                  }
                >
                  <SelectTrigger aria-label="撮合模式">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="next_open">次日开盘 (next_open · 零前视)</SelectItem>
                    <SelectItem value="same_close_approx">14:50 尾盘近似 (same_close)</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              <div className="flex flex-col gap-1">
                <span className="text-[11px] font-medium text-slate-500">实验参数模式</span>
                <div className="inline-flex h-8.5 rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs">
                  <button
                    type="button"
                    onClick={() => onParamsChange({ etfUseCustomOverrides: false })}
                    className={`flex-1 rounded-md px-2 font-medium transition-colors ${
                      !params.etfUseCustomOverrides
                        ? "bg-white text-slate-900"
                        : "text-slate-600 hover:text-slate-900"
                    }`}
                  >
                    跟随{params.source === "draft" ? "草稿" : "生产"}
                  </button>
                  <button
                    type="button"
                    onClick={() => onParamsChange({ etfUseCustomOverrides: true })}
                    className={`flex-1 rounded-md px-2 font-medium transition-colors ${
                      params.etfUseCustomOverrides
                        ? "bg-slate-900 text-white"
                        : "text-slate-600 hover:text-slate-900"
                    }`}
                  >
                    临时调参
                  </button>
                </div>
              </div>
            </>
          )
        ) : (
          <>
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
                value={params.fillMode === "same_close_approx" ? "next_open" : params.fillMode}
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
          </>
        )}

        <button
          type="button"
          disabled={isSubmitting || Boolean(dateError)}
          onClick={onSubmit}
          className="h-8.5 w-full rounded-lg bg-slate-900 px-3.5 text-xs font-semibold text-white transition-colors hover:bg-slate-800 disabled:opacity-50"
        >
          {isSubmitting ? "正在提交..." : "提交异步研究任务"}
        </button>
      </div>

      {/* ETF Quick Parameter Override Bar */}
      {isEtfRotation && activeTab !== "sensitivity" && (
        <div className="mt-3 rounded-lg border border-slate-200/80 bg-slate-50/70 p-3 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="font-medium text-slate-700">Core/Sat 快捷实验配比：</span>
              {etfRatioPresets.map((p) => {
                const active =
                  params.etfUseCustomOverrides &&
                  params.etfAllocationMode === p.mode &&
                  (p.mode === "inv_vol" ||
                    (Math.abs(params.etfCoreWeight - p.cw) < 1e-4 &&
                      Math.abs(params.etfSatelliteWeight - p.sw) < 1e-4));
                return (
                  <button
                    key={p.label}
                    type="button"
                    onClick={() =>
                      onParamsChange({
                        etfUseCustomOverrides: true,
                        etfAllocationMode: p.mode,
                        etfCoreWeight: p.cw,
                        etfSatelliteWeight: p.sw,
                      })
                    }
                    className={`rounded-md border px-2 py-0.5 text-[11px] font-medium transition ${
                      active
                        ? "border-slate-900 bg-slate-900 text-white"
                        : "border-slate-200 bg-white text-slate-700 hover:border-slate-300"
                    }`}
                  >
                    {p.label}
                  </button>
                );
              })}
            </div>
            {params.etfUseCustomOverrides && (
              <button
                type="button"
                onClick={() => onParamsChange({ etfUseCustomOverrides: false })}
                className="text-[11px] font-medium text-slate-500 hover:text-slate-900"
              >
                清除临时调参
              </button>
            )}
          </div>

          {params.etfUseCustomOverrides && (
            <div className="mt-2.5 grid grid-cols-2 gap-2.5 border-t border-slate-200/70 pt-2.5 sm:grid-cols-3 lg:grid-cols-6">
              <label className="flex flex-col gap-1">
                <span className="text-[11px] text-slate-500">Core 权重</span>
                <input
                  type="number"
                  step={0.05}
                  min={0}
                  max={1}
                  disabled={params.etfAllocationMode === "inv_vol"}
                  value={params.etfCoreWeight}
                  onChange={(e) => {
                    const cw = Math.max(0, Math.min(1, Number(e.target.value) || 0));
                    onParamsChange({
                      etfCoreWeight: cw,
                      etfSatelliteWeight: Number((1 - cw).toFixed(2)),
                    });
                  }}
                  className="rounded-md border border-slate-200 bg-white px-2 py-1 font-mono text-xs disabled:opacity-50"
                />
              </label>
              <label className="flex flex-col gap-1">
                <span className="text-[11px] text-slate-500">Satellite 权重</span>
                <input
                  type="number"
                  step={0.05}
                  min={0}
                  max={1}
                  disabled={params.etfAllocationMode === "inv_vol"}
                  value={params.etfSatelliteWeight}
                  onChange={(e) => {
                    const sw = Math.max(0, Math.min(1, Number(e.target.value) || 0));
                    onParamsChange({
                      etfSatelliteWeight: sw,
                      etfCoreWeight: Number((1 - sw).toFixed(2)),
                    });
                  }}
                  className="rounded-md border border-slate-200 bg-white px-2 py-1 font-mono text-xs disabled:opacity-50"
                />
              </label>
              <label className="flex flex-col gap-1">
                <span className="text-[11px] text-slate-500">Core 单标上限</span>
                <input
                  type="number"
                  step={0.05}
                  min={0.3}
                  max={1}
                  value={params.etfCoreMaxAssetWeight}
                  onChange={(e) =>
                    onParamsChange({
                      etfCoreMaxAssetWeight: Math.max(
                        0.3,
                        Math.min(1, Number(e.target.value) || 0.55)
                      ),
                    })
                  }
                  className="rounded-md border border-slate-200 bg-white px-2 py-1 font-mono text-xs"
                />
              </label>
              <label className="flex flex-col gap-1">
                <span className="text-[11px] text-slate-500">Sat Top-K</span>
                <input
                  type="number"
                  step={1}
                  min={1}
                  max={5}
                  value={params.etfSatelliteTopK}
                  onChange={(e) =>
                    onParamsChange({
                      etfSatelliteTopK: Math.max(
                        1,
                        Math.min(5, Math.round(Number(e.target.value) || 2))
                      ),
                    })
                  }
                  className="rounded-md border border-slate-200 bg-white px-2 py-1 font-mono text-xs"
                />
              </label>
              <label className="flex flex-col gap-1">
                <span className="text-[11px] text-slate-500">Sat 调仓频率</span>
                <select
                  value={params.etfSatelliteRebalanceFreq}
                  onChange={(e) =>
                    onParamsChange({
                      etfSatelliteRebalanceFreq: e.target.value as
                        "weekly" | "biweekly" | "monthly" | "daily_trigger",
                    })
                  }
                  className="rounded-md border border-slate-200 bg-white px-2 py-1 text-xs"
                >
                  <option value="weekly">周频</option>
                  <option value="biweekly">双周频</option>
                  <option value="monthly">月频</option>
                  <option value="daily_trigger">日频触发</option>
                </select>
              </label>
              <label className="flex flex-col gap-1">
                <span className="text-[11px] text-slate-500">单边滑点 (bps)</span>
                <input
                  type="number"
                  step={1}
                  min={0}
                  max={50}
                  value={params.etfSlippageBps}
                  onChange={(e) =>
                    onParamsChange({
                      etfSlippageBps: Math.max(0, Math.min(50, Number(e.target.value) || 0)),
                    })
                  }
                  className="rounded-md border border-slate-200 bg-white px-2 py-1 font-mono text-xs"
                />
              </label>
            </div>
          )}
        </div>
      )}

      {/* Row 3: Context-specific options */}
      <div className="mt-3 flex flex-wrap items-center gap-4 border-t border-slate-100 pt-2.5 text-xs text-slate-600">
        {isEtfRotation ? (
          <label className="inline-flex cursor-pointer items-center gap-1.5">
            <input
              type="checkbox"
              checked={params.etfUseSplice}
              onChange={(e) => onParamsChange({ etfUseSplice: e.target.checked })}
              className="accent-slate-900"
            />
            启用口径 B（上市前底层指数向后拼接压测）
          </label>
        ) : (
          <label className="inline-flex cursor-pointer items-center gap-1.5">
            <input
              type="checkbox"
              checked={params.usePit}
              onChange={(e) => onParamsChange({ usePit: e.target.checked })}
              className="accent-slate-900"
            />
            启用 PIT 历史股票池快照
          </label>
        )}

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
