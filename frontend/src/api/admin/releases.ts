import type { components } from "../types";
import { requestJson } from "../http";
import type { ConfigSchemaBundle, DraftSymbolItem } from "../client";

type RawAdminHealthResponse = components["schemas"]["AdminHealthResponse"];
type RawReleaseMeta = components["schemas"]["ReleaseMeta"];
type RawConfigDraft = components["schemas"]["ConfigDraft"];
type DraftDiffResponse = components["schemas"]["DraftDiffResponse"];
type DraftUpdateRequest = components["schemas"]["DraftUpdateRequest"];
type PublishReleaseRequest = components["schemas"]["PublishReleaseRequest"];
type RollbackReleaseRequest = components["schemas"]["RollbackReleaseRequest"];

export interface StrategyLineSummary {
  strategy_key: string;
  label: string;
  is_active_strategy: boolean;
  active_release_id: number;
  active_version_tag: string;
  active_content_hash: string;
  draft_id: string;
  draft_revision: number;
  draft_changes_count: number;
  release_count: number;
  universe_count: number;
  updated_at: string;
}

export type AdminHealthResponse = RawAdminHealthResponse & {
  active_strategy_key?: string | null;
  strategy_lines?: StrategyLineSummary[];
};

export type ReleaseMeta = RawReleaseMeta & {
  strategy_key?: string;
  is_global_active?: boolean;
};

export type ConfigDraft = Omit<RawConfigDraft, "resolved_universe_json"> & {
  strategy_key?: string;
  resolved_universe_json?: DraftSymbolItem[];
};

type ConfigRelease = components["schemas"]["ConfigRelease"] & {
  strategy_key?: string;
};

type ReleaseAuditEntry = components["schemas"]["ReleaseAuditEntry"] & {
  strategy_key?: string;
};

export function withStrategyQuery(path: string, strategyKey?: string): string {
  if (!strategyKey) return path;
  const sep = path.includes("?") ? "&" : "?";
  return `${path}${sep}strategy_key=${encodeURIComponent(strategyKey)}`;
}

// ---------- Admin Health & Release Governance ----------

export function fetchAdminHealth(signal?: AbortSignal): Promise<AdminHealthResponse> {
  return requestJson<AdminHealthResponse>("/api/admin/health", { signal });
}

export function fetchAdminStrategies(signal?: AbortSignal): Promise<StrategyLineSummary[]> {
  return requestJson<StrategyLineSummary[]>("/api/admin/strategies", { signal });
}

export function activateAdminStrategy(strategyKey: string, note = ""): Promise<ConfigRelease> {
  return requestJson<ConfigRelease>(
    `/api/admin/strategies/${encodeURIComponent(strategyKey)}/activate`,
    {
      method: "POST",
      body: JSON.stringify({ note }),
    }
  );
}

export function fetchAdminConfigSchema(signal?: AbortSignal): Promise<ConfigSchemaBundle> {
  return requestJson<ConfigSchemaBundle>("/api/admin/config/schema", { signal });
}

export function fetchAdminDraft(signal?: AbortSignal, strategyKey?: string): Promise<ConfigDraft> {
  return requestJson<ConfigDraft>(withStrategyQuery("/api/admin/draft", strategyKey), { signal });
}

export function updateAdminDraft(
  body: DraftUpdateRequest,
  strategyKey?: string
): Promise<ConfigDraft> {
  return requestJson<ConfigDraft>(withStrategyQuery("/api/admin/draft", strategyKey), {
    method: "PUT",
    body: JSON.stringify(body),
  });
}

export function resetAdminDraft(strategyKey?: string): Promise<ConfigDraft> {
  return requestJson<ConfigDraft>(withStrategyQuery("/api/admin/draft/reset", strategyKey), {
    method: "POST",
  });
}

export function fetchAdminDraftDiff(
  signal?: AbortSignal,
  strategyKey?: string
): Promise<DraftDiffResponse> {
  return requestJson<DraftDiffResponse>(withStrategyQuery("/api/admin/draft/diff", strategyKey), {
    signal,
  });
}

export function fetchAdminReleases(
  signal?: AbortSignal,
  strategyKey?: string
): Promise<ReleaseMeta[]> {
  return requestJson<ReleaseMeta[]>(withStrategyQuery("/api/admin/releases", strategyKey), {
    signal,
  });
}

export function fetchAllAdminReleases(signal?: AbortSignal, limit = 200): Promise<ReleaseMeta[]> {
  return requestJson<ReleaseMeta[]>(`/api/admin/releases?all_strategies=true&limit=${limit}`, {
    signal,
  });
}

export function fetchAdminReleaseAudit(
  signal?: AbortSignal,
  strategyKey?: string
): Promise<ReleaseAuditEntry[]> {
  return requestJson<ReleaseAuditEntry[]>(
    withStrategyQuery("/api/admin/releases/audit", strategyKey),
    { signal }
  );
}

export function publishAdminRelease(
  body: PublishReleaseRequest,
  strategyKey?: string
): Promise<ConfigRelease> {
  return requestJson<ConfigRelease>(withStrategyQuery("/api/admin/releases/publish", strategyKey), {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function rollbackAdminRelease(
  releaseId: number,
  body: RollbackReleaseRequest
): Promise<ConfigRelease> {
  return requestJson<ConfigRelease>(`/api/admin/releases/${releaseId}/rollback`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}
