import type { components } from "./types";
import { requestJson } from "./http";
import type {
  AccountMeta,
  AccountType,
  ConfigSchemaBundle,
  CreatePaperAccountRequest,
  DraftSymbolItem,
  PaperAccountComparisonRow,
  UpdateAccountConfigRequest,
} from "./client";

type AsyncJobRecord = components["schemas"]["AsyncJobRecord"];
type RawAdminHealthResponse = components["schemas"]["AdminHealthResponse"];
type RawReleaseMeta = components["schemas"]["ReleaseMeta"];
type CorporateAction = components["schemas"]["CorporateAction"];
type RawConfigDraft = components["schemas"]["ConfigDraft"];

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
type DraftDiffResponse = components["schemas"]["DraftDiffResponse"];
type DraftUpdateRequest = components["schemas"]["DraftUpdateRequest"];
type PublishReleaseRequest = components["schemas"]["PublishReleaseRequest"];
type RollbackReleaseRequest = components["schemas"]["RollbackReleaseRequest"];
type ReleaseAuditEntry = components["schemas"]["ReleaseAuditEntry"] & {
  strategy_key?: string;
};
type DraftUniverseAddRequest = components["schemas"]["DraftUniverseAddRequest"];
type DraftUniverseRemoveRequest = components["schemas"]["DraftUniverseRemoveRequest"];
type DraftUniverseToggleRegimeRequest = components["schemas"]["DraftUniverseToggleRegimeRequest"];
type DraftUniverseDecoupleEtfsRequest = components["schemas"]["DraftUniverseDecoupleEtfsRequest"];
type DraftUniverseDecoupleResponse = components["schemas"]["DraftUniverseDecoupleResponse"];
type DataHealthResponse = components["schemas"]["DataHealthResponse"];
type DataQualityReport = components["schemas"]["DataQualityReport"];
type BackupFileEntry = components["schemas"]["BackupFileEntry"];
type DataRestoreResponse = components["schemas"]["DataRestoreResponse"];
type AdminJobSubmitRequest = components["schemas"]["AdminJobSubmitRequest"];
type AdminJobSubmitResponse = components["schemas"]["AdminJobSubmitResponse"];
type AdminAccountSummaryResponse = components["schemas"]["AdminAccountSummaryResponse"];
type AccountSummary = components["schemas"]["AccountSummary"];
type Position = components["schemas"]["Position"];
type TradeRecord = components["schemas"]["TradeRecord"];
type CashFlowRecord = components["schemas"]["CashFlowRecord"];
type NavPointDTO = components["schemas"]["NavPointDTO"];
type FeeConfig = components["schemas"]["FeeConfig"];
type ImportPositionRequest = components["schemas"]["ImportPositionRequest"];
type AdjustCashRequest = components["schemas"]["AdjustCashRequest"];
type RecordCashFlowRequest = components["schemas"]["RecordCashFlowRequest"];
type RecordTradeRequest = components["schemas"]["RecordTradeRequest"];
type ApplyPendingCARequest = components["schemas"]["ApplyPendingCARequest"];
type ManualCARequest = components["schemas"]["ManualCARequest"];
type DiagnosticsResponse = components["schemas"]["DiagnosticsResponse"];
type AlphaModelsResponse = components["schemas"]["AlphaModelsResponse"];
type ExperimentListResponse = components["schemas"]["ExperimentListResponse"];
type DeleteExperimentResponse = components["schemas"]["DeleteExperimentResponse"];

export interface AdminResearchDataRange {
  earliest_date: string | null;
  latest_date: string | null;
}

function withStrategyQuery(path: string, strategyKey?: string): string {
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

export function activateAdminStrategy(
  strategyKey: string,
  note = ""
): Promise<ConfigRelease> {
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

export function fetchAdminDraft(
  signal?: AbortSignal,
  strategyKey?: string
): Promise<ConfigDraft> {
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

// ---------- Admin Draft Universe ----------

export function addDraftUniverseSymbol(
  body: DraftUniverseAddRequest,
  strategyKey?: string
): Promise<ConfigDraft> {
  return requestJson<ConfigDraft>(
    withStrategyQuery("/api/admin/draft/universe/add", strategyKey),
    {
      method: "POST",
      body: JSON.stringify(body),
    }
  );
}

export function removeDraftUniverseSymbol(
  body: DraftUniverseRemoveRequest,
  strategyKey?: string
): Promise<ConfigDraft> {
  return requestJson<ConfigDraft>(
    withStrategyQuery("/api/admin/draft/universe/remove", strategyKey),
    {
      method: "POST",
      body: JSON.stringify(body),
    }
  );
}

export function toggleDraftUniverseRegime(
  body: DraftUniverseToggleRegimeRequest,
  strategyKey?: string
): Promise<ConfigDraft> {
  return requestJson<ConfigDraft>(
    withStrategyQuery("/api/admin/draft/universe/toggle-regime", strategyKey),
    {
      method: "POST",
      body: JSON.stringify(body),
    }
  );
}

export function decoupleDraftUniverseEtfs(
  body: DraftUniverseDecoupleEtfsRequest,
  strategyKey?: string
): Promise<DraftUniverseDecoupleResponse> {
  return requestJson<DraftUniverseDecoupleResponse>(
    withStrategyQuery("/api/admin/draft/universe/decouple-etfs", strategyKey),
    {
      method: "POST",
      body: JSON.stringify(body),
    }
  );
}

// ---------- Admin Data Ops & Jobs ----------

export function fetchAdminDataHealth(signal?: AbortSignal): Promise<DataHealthResponse> {
  return requestJson<DataHealthResponse>("/api/admin/data/health", { signal });
}

export function fetchAdminDataAudit(
  mode: "database" | "preclose" = "database",
  signal?: AbortSignal
): Promise<DataQualityReport> {
  return requestJson<DataQualityReport>(`/api/admin/data/audit?mode=${mode}`, {
    signal,
  });
}

export function fetchAdminBackups(signal?: AbortSignal): Promise<BackupFileEntry[]> {
  return requestJson<BackupFileEntry[]>("/api/admin/data/backups", { signal });
}

export function createAdminBackup(): Promise<BackupFileEntry> {
  return requestJson<BackupFileEntry>("/api/admin/data/backup", {
    method: "POST",
  });
}

export function restoreAdminDatabase(backupPath: string): Promise<DataRestoreResponse> {
  return requestJson<DataRestoreResponse>("/api/admin/data/restore", {
    method: "POST",
    body: JSON.stringify({ backup_path: backupPath }),
  });
}

export function fetchAdminJobs(limit = 50, signal?: AbortSignal): Promise<AsyncJobRecord[]> {
  return requestJson<AsyncJobRecord[]>(`/api/admin/jobs?limit=${limit}`, {
    signal,
  });
}

export function submitAdminJob(body: AdminJobSubmitRequest): Promise<AdminJobSubmitResponse> {
  return requestJson<AdminJobSubmitResponse>("/api/admin/jobs", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function cancelAdminJob(jobId: string): Promise<{ job_id: string; cancelled: boolean }> {
  return requestJson(`/api/admin/jobs/${encodeURIComponent(jobId)}/cancel`, {
    method: "POST",
  });
}

// ---------- Admin Dual-Ledger & Multi-Paper Accounts ----------

export function fetchAdminAccounts(
  includeArchived = true,
  accountType?: string,
  signal?: AbortSignal
): Promise<AccountMeta[]> {
  const qs = new URLSearchParams();
  qs.set("include_archived", includeArchived ? "true" : "false");
  if (accountType) qs.set("account_type", accountType);
  return requestJson<AccountMeta[]>(`/api/admin/accounts?${qs.toString()}`, { signal });
}

export function createAdminPaperAccount(
  body: CreatePaperAccountRequest
): Promise<AccountMeta> {
  return requestJson<AccountMeta>("/api/admin/accounts", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function updateAdminAccountConfig(
  account: AccountType,
  body: UpdateAccountConfigRequest
): Promise<AccountMeta> {
  return requestJson<AccountMeta>(`/api/admin/accounts/${encodeURIComponent(account)}`, {
    method: "PATCH",
    body: JSON.stringify(body),
  });
}

export function deleteAdminPaperAccount(
  account: AccountType
): Promise<{ account: string; deleted: boolean }> {
  return requestJson<{ account: string; deleted: boolean }>(
    `/api/admin/accounts/${encodeURIComponent(account)}`,
    { method: "DELETE" }
  );
}

export function fetchAdminAccountsCompare(
  includeArchived = false,
  signal?: AbortSignal
): Promise<PaperAccountComparisonRow[]> {
  const qs = new URLSearchParams({
    include_archived: includeArchived ? "true" : "false",
  });
  return requestJson<PaperAccountComparisonRow[]>(`/api/admin/accounts/compare?${qs.toString()}`, {
    signal,
  });
}

export function fetchAdminAccountSummary(
  account: AccountType,
  signal?: AbortSignal
): Promise<AdminAccountSummaryResponse> {
  return requestJson<AdminAccountSummaryResponse>(`/api/admin/accounts/${account}/summary`, {
    signal,
  });
}

export function fetchAdminAccountTrades(
  account: AccountType,
  limit = 200,
  signal?: AbortSignal
): Promise<TradeRecord[]> {
  return requestJson<TradeRecord[]>(`/api/admin/accounts/${account}/trades?limit=${limit}`, {
    signal,
  });
}

export function fetchAdminAccountNav(
  account: AccountType,
  signal?: AbortSignal
): Promise<NavPointDTO[]> {
  return requestJson<NavPointDTO[]>(`/api/admin/accounts/${account}/nav`, {
    signal,
  });
}

export function fetchAdminAccountCashflows(
  account: AccountType,
  limit = 200,
  signal?: AbortSignal
): Promise<CashFlowRecord[]> {
  return requestJson<CashFlowRecord[]>(`/api/admin/accounts/${account}/cashflows?limit=${limit}`, {
    signal,
  });
}

export function fetchAdminAccountPendingCA(
  account: AccountType,
  signal?: AbortSignal
): Promise<CorporateAction[]> {
  return requestJson<CorporateAction[]>(`/api/admin/accounts/${account}/pending-ca`, { signal });
}

export function importAdminAccountPosition(
  account: AccountType,
  body: ImportPositionRequest
): Promise<Position> {
  return requestJson<Position>(`/api/admin/accounts/${account}/import-pos`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function adjustAdminAccountCash(
  account: AccountType,
  body: AdjustCashRequest
): Promise<AccountSummary> {
  return requestJson<AccountSummary>(`/api/admin/accounts/${account}/adjust-cash`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function recordAdminAccountCashflow(
  account: AccountType,
  body: RecordCashFlowRequest
): Promise<CashFlowRecord> {
  return requestJson<CashFlowRecord>(`/api/admin/accounts/${account}/cashflow`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function recordAdminAccountTrade(
  account: AccountType,
  body: RecordTradeRequest
): Promise<TradeRecord> {
  return requestJson<TradeRecord>(`/api/admin/accounts/${account}/trade`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function applyAdminPendingCA(
  account: AccountType,
  body: ApplyPendingCARequest
): Promise<Position | null> {
  return requestJson<Position | null>(`/api/admin/accounts/${account}/apply-ca`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function applyAdminManualCA(
  account: AccountType,
  body: ManualCARequest
): Promise<Position | null> {
  return requestJson<Position | null>(`/api/admin/accounts/${account}/corporate-action`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function updateAdminAccountFees(account: AccountType, body: FeeConfig): Promise<FeeConfig> {
  return requestJson<FeeConfig>(`/api/admin/accounts/${account}/fees`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function resetAdminAccount(
  account: AccountType,
  initialCapital?: number
): Promise<AccountSummary> {
  return requestJson<AccountSummary>(`/api/admin/accounts/${account}/reset`, {
    method: "POST",
    body: JSON.stringify({ initial_capital: initialCapital ?? null }),
  });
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

export function fetchAdminJob(jobId: string, signal?: AbortSignal): Promise<AsyncJobRecord> {
  return requestJson<AsyncJobRecord>(`/api/admin/jobs/${encodeURIComponent(jobId)}`, { signal });
}
