import React, { Suspense, lazy, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { fetchAdminAlphaModels, fetchAdminResearchDataRange } from "@/api/client";
import { queryKeys } from "@/api/queryKeys";
import { useAdminJobRunner } from "@/hooks/useAdminJobRunner";
import { useFeedback } from "@/hooks/useFeedback";
import { FeedbackBanner } from "@/components/common/FeedbackBanner";
import { ExperimentTrackerSection } from "@/components/admin/research/ExperimentTrackerSection";
import {
  ResearchParameterPanel,
  type ResearchParamsState,
} from "@/components/admin/research/ResearchParameterPanel";
import { TAB_DEFS, type LabTab } from "@/components/admin/research/researchFormatters";
import {
  ETF_ROTATION_STRATEGY_KEY,
  getStrategyCapabilities,
  isEtfRotationStrategy,
} from "@/constants/strategyCapabilities";

const ResearchResultPanels = lazy(() =>
  import("@/components/admin/research/ResearchResultPanels").then((m) => ({
    default: m.ResearchResultPanels,
  }))
);

const DEFAULT_PARAMS: ResearchParamsState = {
  source: "draft",
  startDate: "2016-01-01",
  endDate: "",
  useLatestEnd: true,
  scoringMode: ETF_ROTATION_STRATEGY_KEY,
  profileName: "aggressive",
  fillMode: "next_open",
  usePit: true,
  includeZoo: false,
  saveExperiment: true,
  expTag: "",
  wfTrainDays: 252,
  wfTestDays: 126,
  wfStepDays: 126,
  wfMode: "expanding",
  etfSweepPreset: "core_sat_ratio",
  etfUseCustomOverrides: false,
  etfAllocationMode: "static",
  etfCoreWeight: 0.75,
  etfSatelliteWeight: 0.25,
  etfCoreMaxAssetWeight: 0.5,
  etfSatelliteTopK: 1,
  etfSatelliteRebalanceFreq: "weekly",
  etfSlippageBps: 4,
  etfUseSplice: false,
};

const PROFILE_SHORT: Record<string, string> = {
  aggressive: "agg",
  balanced: "bal",
  defensive: "def",
};

function buildDefaultExpTag(activeTab: LabTab, params: ResearchParamsState): string {
  const prefix = activeTab === "walk_forward" ? "wf" : "bt";
  const src = params.source === "release" ? "rel" : "draft";
  const model = params.scoringMode || "alpha";
  const fill = params.fillMode;
  if (isEtfRotationStrategy(model)) {
    const parts = [prefix, src, "etf"];
    if (params.etfUseCustomOverrides) {
      if (params.etfAllocationMode === "inv_vol") {
        parts.push("dyn_inv_vol");
      } else {
        const cPct = Math.round(params.etfCoreWeight * 100);
        const sPct = Math.round(params.etfSatelliteWeight * 100);
        parts.push(`${cPct}-${sPct}`);
      }
      if (Math.abs(params.etfCoreMaxAssetWeight - 0.5) > 1e-4) {
        parts.push(`cap${Math.round(params.etfCoreMaxAssetWeight * 100)}`);
      }
      if (params.etfSlippageBps !== 4) {
        parts.push(`${params.etfSlippageBps}bps`);
      }
    }
    if (params.etfUseSplice) {
      parts.push("splice");
    }
    parts.push(fill);
    if (activeTab === "walk_forward") {
      const modeShort = params.wfMode === "rolling" ? "roll" : "exp";
      parts.push(`${modeShort}_${params.wfTrainDays}-${params.wfTestDays}-${params.wfStepDays}`);
    }
    return parts.join("_");
  }
  const prof = PROFILE_SHORT[params.profileName] ?? params.profileName;
  const pit = params.usePit ? "pit" : "nopit";
  const parts = [prefix, src, model, prof, fill, pit];
  if (activeTab === "walk_forward") {
    const modeShort = params.wfMode === "rolling" ? "roll" : "exp";
    parts.push(`${modeShort}_${params.wfTrainDays}-${params.wfTestDays}-${params.wfStepDays}`);
  }
  return parts.join("_");
}

export const ResearchLabPage: React.FC = () => {
  const queryClient = useQueryClient();
  const [activeTab, setActiveTab] = useState<LabTab>("backtest");
  const [params, setParams] = useState<ResearchParamsState>(DEFAULT_PARAMS);
  const [expTagCustomized, setExpTagCustomized] = useState<boolean>(false);
  const { feedback, showSuccess, showError, clearFeedback } = useFeedback();

  const alphaModelsQuery = useQuery({
    queryKey: queryKeys.admin.alphaModels,
    queryFn: ({ signal }) => fetchAdminAlphaModels(signal),
    staleTime: 5 * 60_000,
  });

  const dataRangeQuery = useQuery({
    queryKey: queryKeys.admin.researchDataRange,
    queryFn: ({ signal }) => fetchAdminResearchDataRange(signal),
  });

  const { activeJob, resultsByKind, isSubmitting, isCancelling, submitJob, cancelActiveJob } =
    useAdminJobRunner({
      onSucceeded: (kind, resultRef) => {
        showSuccess(`研究任务已完成（${kind}）。`);
        if (resultRef.saved_experiment) {
          void queryClient.invalidateQueries({ queryKey: queryKeys.admin.allExperiments });
        }
      },
      onFailed: (job) => {
        showError(new Error(job.error_message || "任务执行失败"), "研究任务失败");
      },
      onCancelled: () => {
        showSuccess("已取消当前研究任务。");
      },
      onError: (err) => {
        showError(err, "研究任务进度监听异常");
      },
    });

  const alphaModels = useMemo(
    () =>
      alphaModelsQuery.data?.models ?? [
        {
          name: ETF_ROTATION_STRATEGY_KEY,
          label: "ETF轮动大类配置 (etf_rotation)",
          factor_lab_supported: false,
        },
      ],
    [alphaModelsQuery.data?.models]
  );

  const effectiveScoringMode = useMemo(() => {
    if (alphaModels.length === 0) return params.scoringMode;
    return alphaModels.some((m) => m.name === params.scoringMode)
      ? params.scoringMode
      : alphaModels[0].name;
  }, [alphaModels, params.scoringMode]);

  const effectiveActiveTab: LabTab =
    !getStrategyCapabilities(effectiveScoringMode).showFactorLabTab && activeTab === "factor_lab"
      ? "backtest"
      : activeTab;

  const effectiveParams = useMemo(
    () =>
      effectiveScoringMode === params.scoringMode
        ? params
        : { ...params, scoringMode: effectiveScoringMode },
    [params, effectiveScoringMode]
  );

  const defaultExpTag = useMemo(
    () => buildDefaultExpTag(effectiveActiveTab, effectiveParams),
    [effectiveActiveTab, effectiveParams]
  );

  const effectiveExpTag = expTagCustomized ? effectiveParams.expTag : defaultExpTag;

  const handleParamsChange = (patch: Partial<ResearchParamsState>) => {
    if ("expTag" in patch) {
      setExpTagCustomized(true);
    }
    setParams((prev) => ({ ...prev, ...patch }));
  };

  const handleResetExpTag = () => {
    setExpTagCustomized(false);
    setParams((prev) => ({ ...prev, expTag: "" }));
  };

  const handleApplyEtfOverrides = (overrides: Record<string, unknown>, label?: string) => {
    setParams((prev) => ({
      ...prev,
      etfUseCustomOverrides: true,
      etfAllocationMode:
        overrides.allocation_mode === "inv_vol"
          ? "inv_vol"
          : prev.etfAllocationMode === "inv_vol" && overrides.allocation_mode === undefined
            ? "inv_vol"
            : "static",
      etfCoreWeight:
        typeof overrides.core_weight === "number" ? overrides.core_weight : prev.etfCoreWeight,
      etfSatelliteWeight:
        typeof overrides.satellite_weight === "number"
          ? overrides.satellite_weight
          : prev.etfSatelliteWeight,
      etfCoreMaxAssetWeight:
        typeof overrides.core_max_asset_weight === "number"
          ? overrides.core_max_asset_weight
          : prev.etfCoreMaxAssetWeight,
      etfSatelliteTopK:
        typeof overrides.satellite_top_k === "number"
          ? overrides.satellite_top_k
          : prev.etfSatelliteTopK,
    }));
    setExpTagCustomized(false);
    setActiveTab("backtest");
    if (label) {
      showSuccess(`已将「${label}」参数载入历史回测面板，可直接点击提交运行。`);
    }
  };

  const handleSubmit = () => {
    const tabDef = TAB_DEFS.find((t) => t.id === effectiveActiveTab)!;
    const resolvedExpTag = effectiveExpTag.trim() || defaultExpTag;
    const isEtf = isEtfRotationStrategy(effectiveParams.scoringMode);
    const payload: Record<string, unknown> = {
      source: effectiveParams.source,
      start_date: effectiveParams.startDate || null,
      end_date: effectiveParams.endDate || null,
      scoring_mode: effectiveParams.scoringMode,
      fill_mode: effectiveParams.fillMode,
    };
    if (isEtf) {
      payload.use_splice = effectiveParams.etfUseSplice;
      if (effectiveParams.etfUseCustomOverrides && effectiveActiveTab !== "sensitivity") {
        payload.etf_overrides = {
          allocation_mode: effectiveParams.etfAllocationMode,
          core_weight: effectiveParams.etfCoreWeight,
          satellite_weight: effectiveParams.etfSatelliteWeight,
          core_max_asset_weight: effectiveParams.etfCoreMaxAssetWeight,
          satellite_top_k: effectiveParams.etfSatelliteTopK,
          satellite_rebalance_freq: effectiveParams.etfSatelliteRebalanceFreq,
          slippage_rate: effectiveParams.etfSlippageBps / 10000,
        };
      }
      if (effectiveActiveTab === "sensitivity") {
        payload.sweep_preset = effectiveParams.etfSweepPreset;
      }
    } else {
      payload.profile_name = effectiveParams.profileName;
      payload.use_pit_snapshots = effectiveParams.usePit;
    }
    if (effectiveActiveTab === "backtest") {
      payload.save_experiment = effectiveParams.saveExperiment;
      payload.exp_tag = resolvedExpTag;
    } else if (effectiveActiveTab === "factor_lab") {
      payload.include_zoo = effectiveParams.includeZoo;
    } else if (effectiveActiveTab === "walk_forward") {
      payload.train_days = effectiveParams.wfTrainDays;
      payload.test_days = effectiveParams.wfTestDays;
      payload.step_days = effectiveParams.wfStepDays;
      payload.window_mode = effectiveParams.wfMode;
      payload.save_experiment = effectiveParams.saveExperiment;
      payload.exp_tag = resolvedExpTag;
    }
    submitJob({
      jobType: tabDef.jobType,
      fallbackKind: effectiveActiveTab,
      payload,
    });
  };

  const hasActiveResult = Boolean(resultsByKind[effectiveActiveTab]);

  return (
    <div className="space-y-5">
      <FeedbackBanner feedback={feedback} onDismiss={clearFeedback} />

      <ResearchParameterPanel
        activeTab={effectiveActiveTab}
        onTabChange={setActiveTab}
        params={{ ...effectiveParams, expTag: effectiveExpTag }}
        expTagCustomized={expTagCustomized}
        onResetExpTag={handleResetExpTag}
        onParamsChange={handleParamsChange}
        availableDateRange={dataRangeQuery.data}
        dateRangeLoading={dataRangeQuery.isLoading}
        dateRangeError={dataRangeQuery.isError}
        alphaModels={alphaModels}
        isSubmitting={isSubmitting}
        isCancelling={isCancelling}
        onSubmit={handleSubmit}
        onCancelJob={cancelActiveJob}
        activeJob={activeJob}
      />

      {hasActiveResult && (
        <Suspense
          fallback={
            <div className="rounded-lg border border-slate-200 bg-white p-8 text-center text-xs text-slate-400">
              正在加载研究图表与结果分析面板...
            </div>
          }
        >
          <ResearchResultPanels
            activeTab={effectiveActiveTab}
            resultsByTab={resultsByKind}
            onApplyEtfOverrides={
              isEtfRotationStrategy(effectiveParams.scoringMode) ? handleApplyEtfOverrides : undefined
            }
          />
        </Suspense>
      )}

      <ExperimentTrackerSection />
    </div>
  );
};
