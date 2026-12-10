import React, { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { fetchAdminAlphaModels, fetchAdminResearchDataRange } from "@/api/client";
import { useAdminJobRunner } from "@/hooks/useAdminJobRunner";
import { ExperimentTrackerSection } from "@/components/admin/research/ExperimentTrackerSection";
import {
  ResearchParameterPanel,
  type ResearchParamsState,
} from "@/components/admin/research/ResearchParameterPanel";
import { ResearchResultPanels } from "@/components/admin/research/ResearchResultPanels";
import { TAB_DEFS, type LabTab } from "@/components/admin/research/researchFormatters";

const DEFAULT_PARAMS: ResearchParamsState = {
  source: "draft",
  startDate: "2023-01-01",
  endDate: "",
  useLatestEnd: true,
  scoringMode: "alpha_static",
  profileName: "aggressive",
  fillMode: "close",
  usePit: true,
  includeZoo: false,
  saveExperiment: false,
  expTag: "",
  wfTrainDays: 252,
  wfTestDays: 126,
  wfStepDays: 126,
  wfMode: "expanding",
};

export const ResearchLabPage: React.FC = () => {
  const queryClient = useQueryClient();
  const [activeTab, setActiveTab] = useState<LabTab>("backtest");
  const [params, setParams] = useState<ResearchParamsState>(DEFAULT_PARAMS);

  const alphaModelsQuery = useQuery({
    queryKey: ["admin-alpha-models"],
    queryFn: ({ signal }) => fetchAdminAlphaModels(signal),
  });

  const dataRangeQuery = useQuery({
    queryKey: ["admin-research-data-range"],
    queryFn: ({ signal }) => fetchAdminResearchDataRange(signal),
  });

  const { activeJob, resultsByKind, isSubmitting, submitJob } = useAdminJobRunner({
    onSucceeded: (_kind, resultRef) => {
      if (resultRef.saved_experiment) {
        void queryClient.invalidateQueries({ queryKey: ["admin-experiments"] });
      }
    },
  });

  const handleParamsChange = (patch: Partial<ResearchParamsState>) => {
    setParams((prev) => ({ ...prev, ...patch }));
  };

  const handleSubmit = () => {
    const tabDef = TAB_DEFS.find((t) => t.id === activeTab)!;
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
      payload.exp_tag = params.expTag;
    } else if (activeTab === "factor_lab") {
      payload.include_zoo = params.includeZoo;
    } else if (activeTab === "walk_forward") {
      payload.train_days = params.wfTrainDays;
      payload.test_days = params.wfTestDays;
      payload.step_days = params.wfStepDays;
      payload.window_mode = params.wfMode;
      payload.save_experiment = params.saveExperiment;
      payload.exp_tag = params.expTag;
    }
    submitJob({
      jobType: tabDef.jobType,
      fallbackKind: activeTab,
      payload,
    });
  };

  const alphaModels = alphaModelsQuery.data?.models ?? [
    { name: "alpha_static", label: "先验静态 (alpha_static)", factor_lab_supported: true },
  ];

  return (
    <div className="space-y-4">
      <ResearchParameterPanel
        activeTab={activeTab}
        onTabChange={setActiveTab}
        params={params}
        onParamsChange={handleParamsChange}
        availableDateRange={dataRangeQuery.data}
        dateRangeLoading={dataRangeQuery.isLoading}
        dateRangeError={dataRangeQuery.isError}
        alphaModels={alphaModels}
        isSubmitting={isSubmitting}
        onSubmit={handleSubmit}
        activeJob={activeJob}
      />

      <ResearchResultPanels activeTab={activeTab} resultsByTab={resultsByKind} />

      <ExperimentTrackerSection />
    </div>
  );
};
