import type { components } from "../types";
import { requestJson } from "../http";
import type { AccountType } from "../client";

type DiagnosticsResponse = components["schemas"]["DiagnosticsResponse"];
type AlphaModelsResponse = components["schemas"]["AlphaModelsResponse"];
type ExperimentListResponse = components["schemas"]["ExperimentListResponse"];
type DeleteExperimentResponse = components["schemas"]["DeleteExperimentResponse"];

export interface AdminResearchDataRange {
  earliest_date: string | null;
  latest_date: string | null;
}

// ---------- Admin Research & Diagnostics (P3) ----------

export function fetchAdminAlphaModels(signal?: AbortSignal): Promise<AlphaModelsResponse> {
  return requestJson<AlphaModelsResponse>("/api/admin/alpha-models", { signal });
}

export function fetchAdminResearchDataRange(signal?: AbortSignal): Promise<AdminResearchDataRange> {
  return requestJson<AdminResearchDataRange>("/api/admin/data-range", { signal });
}

export function fetchAdminDiagnostics(
  code: string,
  opts: {
    range?: "120d" | "250d" | "all";
    source?: "release" | "draft";
    account?: AccountType;
    signal?: AbortSignal;
  } = {}
): Promise<DiagnosticsResponse> {
  const qs = new URLSearchParams();
  if (opts.range) qs.set("range", opts.range);
  if (opts.source) qs.set("source", opts.source);
  if (opts.account) qs.set("account", opts.account);
  return requestJson<DiagnosticsResponse>(
    `/api/admin/diagnostics/${encodeURIComponent(code)}?${qs.toString()}`,
    { signal: opts.signal }
  );
}

export function fetchAdminExperiments(
  opts: {
    limit?: number;
    splitType?: string;
    currentDatasetOnly?: boolean;
    signal?: AbortSignal;
  } = {}
): Promise<ExperimentListResponse> {
  const qs = new URLSearchParams();
  if (opts.limit) qs.set("limit", String(opts.limit));
  if (opts.splitType) qs.set("split_type", opts.splitType);
  if (opts.currentDatasetOnly) qs.set("current_dataset_only", "true");
  return requestJson<ExperimentListResponse>(`/api/admin/experiments?${qs.toString()}`, {
    signal: opts.signal,
  });
}

export function deleteAdminExperiment(expId: number): Promise<DeleteExperimentResponse> {
  return requestJson<DeleteExperimentResponse>(`/api/admin/experiments/${expId}`, {
    method: "DELETE",
  });
}
