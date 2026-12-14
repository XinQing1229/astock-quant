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

const ResearchResultPanels = lazy(() =>
  import("@/components/admin/research/ResearchResultPanels").then((m) => ({
    default: m.ResearchResultPanels,
  }))
);

const DEFAULT_PARAMS: ResearchParamsState = {
  source: "draft",
  startDate: "2023-01-01",
  endDate: "",
  useLatestEnd: true,
  scoringMode: "alpha_static_pit",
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
  const prof = PROFILE_SHORT[params.profileName] ?? params.profileName;
  const fill = params.fillMode;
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

  const defaultExpTag = useMemo(() => buildDefaultExpTag(activeTab, params), [activeTab, params]);

  const effectiveExpTag = expTagCustomized ? params.expTag : defaultExpTag;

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

  const handleSubmit = () => {
    const tabDef = TAB_DEFS.find((t) => t.id === activeTab)!;
    const resolvedExpTag = effectiveExpTag.trim() || defaultExpTag;
    const payload: Record<string, unknown> = {
      source: params.source,
      start_date: params.startDate || null,
      end_date: params.endDate || null,
      scoring_mode: params.scoringMode,
      profile_name: params.profileName,
      fill_mode: params.fillMode,
      use_pit_snapshots: params.usePit,
    };
    if (activeTab === "backtest") {
      payload.save_experiment = params.saveExperiment;
      payload.exp_tag = resolvedExpTag;
    } else if (activeTab === "factor_lab") {
      payload.include_zoo = params.includeZoo;
    } else if (activeTab === "walk_forward") {
      payload.train_days = params.wfTrainDays;
      payload.test_days = params.wfTestDays;
      payload.step_days = params.wfStepDays;
      payload.window_mode = params.wfMode;
      payload.save_experiment = params.saveExperiment;
      payload.exp_tag = resolvedExpTag;
    }
    submitJob({
      jobType: tabDef.jobType,
      fallbackKind: activeTab,
      payload,
    });
  };

  const alphaModels = alphaModelsQuery.data?.models ?? [
    { name: "alpha_static_pit", label: "PIT基本面静态 (alpha_static_pit)", factor_lab_supported: true },
  ];

  const hasActiveResult = Boolean(resultsByKind[activeTab]);

  return (
    <div className="space-y-5">
      <FeedbackBanner feedback={feedback} onDismiss={clearFeedback} />

      <ResearchParameterPanel
        activeTab={activeTab}
        onTabChange={setActiveTab}
        params={{ ...params, expTag: effectiveExpTag }}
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
          <ResearchResultPanels activeTab={activeTab} resultsByTab={resultsByKind} />
        </Suspense>
      )}

      <ExperimentTrackerSection />
    </div>
  );
};
