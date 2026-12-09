import type { components } from "./types";

export type FrontDecisionDTO = components["schemas"]["FrontDecisionDTO"];
export type FrontSymbolDetailDTO = components["schemas"]["FrontSymbolDetailDTO"];
export type ConfirmOrderEntry = components["schemas"]["ConfirmOrderEntry"];
export type ConfirmTradesRequest = components["schemas"]["ConfirmTradesRequest"];
export type ConfirmTradesResponse = components["schemas"]["ConfirmTradesResponse"];
export type SkipOrderRequest = components["schemas"]["SkipOrderRequest"];
export type OrderConfirmationRecord = components["schemas"]["OrderConfirmationRecord"];
export type RefreshDecisionRequest = components["schemas"]["RefreshDecisionRequest"];
export type RefreshDecisionResponse = components["schemas"]["RefreshDecisionResponse"];
export type AsyncJobRecord = components["schemas"]["AsyncJobRecord"];
export type AdminHealthResponse = components["schemas"]["AdminHealthResponse"];
export type ReleaseMeta = components["schemas"]["ReleaseMeta"];
export type CorporateAction = components["schemas"]["CorporateAction"];
export type ConditionalOrderSpec = components["schemas"]["ConditionalOrderSpec"];

// P2 Admin DTOs
export type ConfigDraft = components["schemas"]["ConfigDraft"];
export type ConfigRelease = components["schemas"]["ConfigRelease"];
export type DraftDiffItem = components["schemas"]["DraftDiffItem"];
export type DraftDiffResponse = components["schemas"]["DraftDiffResponse"];
export type DraftUpdateRequest = components["schemas"]["DraftUpdateRequest"];
export type PublishReleaseRequest = components["schemas"]["PublishReleaseRequest"];
export type RollbackReleaseRequest = components["schemas"]["RollbackReleaseRequest"];
export type ReleaseAuditEntry = components["schemas"]["ReleaseAuditEntry"];
export type DraftUniverseAddRequest = components["schemas"]["DraftUniverseAddRequest"];
export type DraftUniverseRemoveRequest = components["schemas"]["DraftUniverseRemoveRequest"];
export type DraftUniverseToggleRegimeRequest =
  components["schemas"]["DraftUniverseToggleRegimeRequest"];
export type DraftUniverseDecoupleEtfsRequest =
  components["schemas"]["DraftUniverseDecoupleEtfsRequest"];
export type DraftUniverseDecoupleResponse =
  components["schemas"]["DraftUniverseDecoupleResponse"];
export type DataHealthResponse = components["schemas"]["DataHealthResponse"];
export type DataQualityReport = components["schemas"]["DataQualityReport"];
export type BackupFileEntry = components["schemas"]["BackupFileEntry"];
export type DataRestoreResponse = components["schemas"]["DataRestoreResponse"];
export type AdminJobSubmitRequest = components["schemas"]["AdminJobSubmitRequest"];
export type AdminJobSubmitResponse = components["schemas"]["AdminJobSubmitResponse"];
export type AdminAccountSummaryResponse = components["schemas"]["AdminAccountSummaryResponse"];
export type AccountSummary = components["schemas"]["AccountSummary"];
export type Position = components["schemas"]["Position"];
export type TradeRecord = components["schemas"]["TradeRecord"];
export type CashFlowRecord = components["schemas"]["CashFlowRecord"];
export type NavPointDTO = components["schemas"]["NavPointDTO"];
export type FeeConfig = components["schemas"]["FeeConfig"];
export type ImportPositionRequest = components["schemas"]["ImportPositionRequest"];
export type AdjustCashRequest = components["schemas"]["AdjustCashRequest"];
export type RecordCashFlowRequest = components["schemas"]["RecordCashFlowRequest"];
export type RecordTradeRequest = components["schemas"]["RecordTradeRequest"];
export type ApplyPendingCARequest = components["schemas"]["ApplyPendingCARequest"];
export type ManualCARequest = components["schemas"]["ManualCARequest"];

// P3 Research & Diagnostics DTOs
export type DiagnosticBarDTO = components["schemas"]["DiagnosticBarDTO"];
export type DiagnosticsResponse = components["schemas"]["DiagnosticsResponse"];
export type AlphaModelItemDTO = components["schemas"]["AlphaModelItemDTO"];
export type AlphaModelsResponse = components["schemas"]["AlphaModelsResponse"];
export type ExperimentRecord = components["schemas"]["ExperimentRecord"];
export type ExperimentDatasetGroupDTO = components["schemas"]["ExperimentDatasetGroupDTO"];
export type ExperimentListResponse = components["schemas"]["ExperimentListResponse"];
export type DeleteExperimentResponse = components["schemas"]["DeleteExperimentResponse"];

export type AccountType = "paper" | "live";
export type DecisionMode = "preclose" | "review";

export interface ConfigSchemaBundle {
  schema_version: string;
  sections: Record<
    string,
    {
      title: string;
      json_schema: {
        properties?: Record<string, Record<string, unknown>>;
        required?: string[];
        title?: string;
      };
    }
  >;
  ui_schema: Record<
    string,
    {
      groups: Array<{
        id: string;
        title: string;
        fields: string[];
      }>;
    }
  >;
}

export interface ActionableOrderView {
  code: string;
  name: string;
  asset_type?: string;
  action: string;
  side: "BUY" | "SELL";
  score: number;
  current_shares: number;
  available_shares: number;
  target_shares: number;
  delta_shares: number;
  ref_price: number;
  suggested_limit_price?: number | null;
  spread_bps?: number | null;
  est_fee?: number;
  hard_stop_price?: number | null;
  trailing_stop_price?: number | null;
  reasons?: string[];
  warnings?: string[];
  suggested_shares: number;
  confirmed_shares: number;
  remaining_shares: number;
  status: "pending" | "partial" | "filled" | "skipped" | "superseded" | string;
  protected_holding?: boolean;
}

export interface HoldingView {
  code: string;
  name: string;
  asset_type: string;
  total_shares: number;
  available_shares: number;
  avg_cost: number;
  last_price: number;
  market_value: number;
  unrealized_pnl: number;
  unrealized_pnl_pct: number;
  entry_date: string;
  protected_holding?: boolean;
  signal_action?: string;
  signal_score?: number;
  hard_stop_price?: number | null;
  trailing_stop_price?: number | null;
}

export interface TopCandidateView {
  code: string;
  name: string;
  asset_type: string;
  action: string;
  score: number;
  price: number;
  change_pct: number;
  reasons: string[];
}

export class ApiError extends Error {
  status: number;
  detail: string;
  constructor(status: number, detail: string) {
    super(detail);
    this.status = status;
    this.detail = detail;
  }
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers ?? {}),
    },
  });
  const text = await resp.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = { detail: text };
    }
  }
  if (!resp.ok) {
    const detail =
      typeof parsed === "object" && parsed !== null && "detail" in parsed
        ? String((parsed as { detail: unknown }).detail)
        : `HTTP ${resp.status}`;
    throw new ApiError(resp.status, detail);
  }
  return parsed as T;
}

export function createBatchUuid(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `batch-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`;
}

// ---------- Front API ----------

export function fetchFrontDecision(
  account: AccountType,
  mode: DecisionMode
): Promise<FrontDecisionDTO> {
  const qs = new URLSearchParams({ account, mode });
  return requestJson<FrontDecisionDTO>(`/api/front/decision?${qs.toString()}`);
}

export function fetchFrontSymbolDetail(
  code: string,
  account: AccountType,
  mode: DecisionMode
): Promise<FrontSymbolDetailDTO> {
  const qs = new URLSearchParams({ account, mode });
  return requestJson<FrontSymbolDetailDTO>(
    `/api/front/decision/symbol/${encodeURIComponent(code)}?${qs.toString()}`
  );
}

export function triggerPrecloseRefresh(
  account: AccountType
): Promise<RefreshDecisionResponse> {
  const body: RefreshDecisionRequest = {
    account,
    mode: "preclose",
    auto_sync_stale: true,
    force_data_gate: false,
  };
  return requestJson<RefreshDecisionResponse>("/api/front/decision/refresh", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function fetchFrontJob(jobId: string): Promise<AsyncJobRecord> {
  return requestJson<AsyncJobRecord>(`/api/front/jobs/${encodeURIComponent(jobId)}`);
}

export function confirmFrontTrades(
  body: ConfirmTradesRequest
): Promise<ConfirmTradesResponse> {
  return requestJson<ConfirmTradesResponse>("/api/front/trades/confirm", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function skipFrontOrder(
  body: SkipOrderRequest
): Promise<OrderConfirmationRecord> {
  return requestJson<OrderConfirmationRecord>("/api/front/orders/skip", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

// ---------- Admin Health & Release Governance ----------

export function fetchAdminHealth(): Promise<AdminHealthResponse> {
  return requestJson<AdminHealthResponse>("/api/admin/health");
}

export function fetchAdminConfigSchema(): Promise<ConfigSchemaBundle> {
  return requestJson<ConfigSchemaBundle>("/api/admin/config/schema");
}

export function fetchAdminDraft(): Promise<ConfigDraft> {
  return requestJson<ConfigDraft>("/api/admin/draft");
}

export function updateAdminDraft(body: DraftUpdateRequest): Promise<ConfigDraft> {
  return requestJson<ConfigDraft>("/api/admin/draft", {
    method: "PUT",
    body: JSON.stringify(body),
  });
}

export function resetAdminDraft(): Promise<ConfigDraft> {
  return requestJson<ConfigDraft>("/api/admin/draft/reset", {
    method: "POST",
  });
}

export function fetchAdminDraftDiff(): Promise<DraftDiffResponse> {
  return requestJson<DraftDiffResponse>("/api/admin/draft/diff");
}

export function fetchAdminReleases(): Promise<ReleaseMeta[]> {
  return requestJson<ReleaseMeta[]>("/api/admin/releases");
}

export function fetchAdminReleaseAudit(): Promise<ReleaseAuditEntry[]> {
  return requestJson<ReleaseAuditEntry[]>("/api/admin/releases/audit");
}

export function publishAdminRelease(body: PublishReleaseRequest): Promise<ConfigRelease> {
  return requestJson<ConfigRelease>("/api/admin/releases/publish", {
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

export function addDraftUniverseSymbol(body: DraftUniverseAddRequest): Promise<ConfigDraft> {
  return requestJson<ConfigDraft>("/api/admin/draft/universe/add", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function removeDraftUniverseSymbol(
  body: DraftUniverseRemoveRequest
): Promise<ConfigDraft> {
  return requestJson<ConfigDraft>("/api/admin/draft/universe/remove", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function toggleDraftUniverseRegime(
  body: DraftUniverseToggleRegimeRequest
): Promise<ConfigDraft> {
  return requestJson<ConfigDraft>("/api/admin/draft/universe/toggle-regime", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function decoupleDraftUniverseEtfs(
  body: DraftUniverseDecoupleEtfsRequest
): Promise<DraftUniverseDecoupleResponse> {
  return requestJson<DraftUniverseDecoupleResponse>("/api/admin/draft/universe/decouple-etfs", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

// ---------- Admin Data Ops & Jobs ----------

export function fetchAdminDataHealth(): Promise<DataHealthResponse> {
  return requestJson<DataHealthResponse>("/api/admin/data/health");
}

export function fetchAdminDataAudit(
  mode: "database" | "preclose" = "database"
): Promise<DataQualityReport> {
  return requestJson<DataQualityReport>(`/api/admin/data/audit?mode=${mode}`);
}

export function fetchAdminBackups(): Promise<BackupFileEntry[]> {
  return requestJson<BackupFileEntry[]>("/api/admin/data/backups");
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

export function fetchAdminJobs(limit = 50): Promise<AsyncJobRecord[]> {
  return requestJson<AsyncJobRecord[]>(`/api/admin/jobs?limit=${limit}`);
}

export function submitAdminJob(body: AdminJobSubmitRequest): Promise<AdminJobSubmitResponse> {
  return requestJson<AdminJobSubmitResponse>("/api/admin/jobs", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function cancelAdminJob(
  jobId: string
): Promise<{ job_id: string; cancelled: boolean }> {
  return requestJson(`/api/admin/jobs/${encodeURIComponent(jobId)}/cancel`, {
    method: "POST",
  });
}

// ---------- Admin Dual-Ledger ----------

export function fetchAdminAccountSummary(
  account: AccountType
): Promise<AdminAccountSummaryResponse> {
  return requestJson<AdminAccountSummaryResponse>(`/api/admin/accounts/${account}/summary`);
}

export function fetchAdminAccountTrades(
  account: AccountType,
  limit = 200
): Promise<TradeRecord[]> {
  return requestJson<TradeRecord[]>(`/api/admin/accounts/${account}/trades?limit=${limit}`);
}

export function fetchAdminAccountNav(account: AccountType): Promise<NavPointDTO[]> {
  return requestJson<NavPointDTO[]>(`/api/admin/accounts/${account}/nav`);
}

export function fetchAdminAccountCashflows(
  account: AccountType,
  limit = 200
): Promise<CashFlowRecord[]> {
  return requestJson<CashFlowRecord[]>(
    `/api/admin/accounts/${account}/cashflows?limit=${limit}`
  );
}

export function fetchAdminAccountPendingCA(account: AccountType): Promise<CorporateAction[]> {
  return requestJson<CorporateAction[]>(`/api/admin/accounts/${account}/pending-ca`);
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

export function updateAdminAccountFees(
  account: AccountType,
  body: FeeConfig
): Promise<FeeConfig> {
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

export function fetchAdminAlphaModels(): Promise<AlphaModelsResponse> {
  return requestJson<AlphaModelsResponse>("/api/admin/alpha-models");
}

export function fetchAdminDiagnostics(
  code: string,
  opts: {
    range?: "120d" | "250d" | "all";
    source?: "release" | "draft";
    account?: AccountType;
  } = {}
): Promise<DiagnosticsResponse> {
  const qs = new URLSearchParams();
  if (opts.range) qs.set("range", opts.range);
  if (opts.source) qs.set("source", opts.source);
  if (opts.account) qs.set("account", opts.account);
  return requestJson<DiagnosticsResponse>(
    `/api/admin/diagnostics/${encodeURIComponent(code)}?${qs.toString()}`
  );
}

export function fetchAdminExperiments(
  opts: {
    limit?: number;
    splitType?: string;
    currentDatasetOnly?: boolean;
  } = {}
): Promise<ExperimentListResponse> {
  const qs = new URLSearchParams();
  if (opts.limit) qs.set("limit", String(opts.limit));
  if (opts.splitType) qs.set("split_type", opts.splitType);
  if (opts.currentDatasetOnly) qs.set("current_dataset_only", "true");
  return requestJson<ExperimentListResponse>(`/api/admin/experiments?${qs.toString()}`);
}

export function deleteAdminExperiment(expId: number): Promise<DeleteExperimentResponse> {
  return requestJson<DeleteExperimentResponse>(`/api/admin/experiments/${expId}`, {
    method: "DELETE",
  });
}

export function fetchAdminJob(jobId: string): Promise<AsyncJobRecord> {
  return requestJson<AsyncJobRecord>(`/api/admin/jobs/${encodeURIComponent(jobId)}`);
}

const TERMINAL_STATUSES = new Set(["succeeded", "failed", "cancelled"]);
const BACKOFF_DELAYS_MS = [1000, 2000, 4000];

function subscribeSseJobEvents(
  eventsBaseUrl: string,
  pollFetcher: (id: string) => Promise<AsyncJobRecord>,
  pollIntervalMs: number,
  errorIntervalMs: number,
  jobId: string,
  onUpdate: (job: AsyncJobRecord) => void,
  onError?: (err: Error) => void
): () => void {
  let closed = false;
  let retryAttempt = 0;
  let lastEventId = "";
  let es: EventSource | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;

  const cleanup = () => {
    closed = true;
    if (es) {
      es.close();
      es = null;
    }
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
  };

  const pollFallback = async () => {
    if (closed) return;
    try {
      const job = await pollFetcher(jobId);
      if (closed) return;
      onUpdate(job);
      if (TERMINAL_STATUSES.has(job.status)) {
        cleanup();
        return;
      }
      timer = setTimeout(pollFallback, pollIntervalMs);
    } catch (err) {
      if (!closed) {
        onError?.(err instanceof Error ? err : new Error(String(err)));
        timer = setTimeout(pollFallback, errorIntervalMs);
      }
    }
  };

  const connectSse = () => {
    if (closed) return;
    if (typeof EventSource === "undefined") {
      void pollFallback();
      return;
    }
    const qs = lastEventId
      ? `?last_event_id=${encodeURIComponent(lastEventId)}`
      : "";
    es = new EventSource(`${eventsBaseUrl}${qs}`);
    es.addEventListener("progress", (ev) => {
      if (closed) return;
      try {
        const msgEv = ev as MessageEvent;
        if (msgEv.lastEventId) {
          lastEventId = msgEv.lastEventId;
        }
        const job = JSON.parse(msgEv.data) as AsyncJobRecord;
        retryAttempt = 0;
        onUpdate(job);
        if (TERMINAL_STATUSES.has(job.status)) {
          cleanup();
        }
      } catch {
        // Ignore malformed event
      }
    });
    es.onerror = () => {
      if (closed) return;
      if (es) {
        es.close();
        es = null;
      }
      if (retryAttempt < BACKOFF_DELAYS_MS.length) {
        const delay = BACKOFF_DELAYS_MS[retryAttempt];
        retryAttempt += 1;
        timer = setTimeout(connectSse, delay);
      } else {
        void pollFallback();
      }
    };
  };

  connectSse();
  return cleanup;
}

export function subscribeAdminJobEvents(
  jobId: string,
  onUpdate: (job: AsyncJobRecord) => void,
  onError?: (err: Error) => void
): () => void {
  return subscribeSseJobEvents(
    `/api/admin/jobs/${encodeURIComponent(jobId)}/events`,
    fetchAdminJob,
    1200,
    2500,
    jobId,
    onUpdate,
    onError
  );
}

// ---------- SSE Subscription ----------

export function subscribeJobEvents(
  jobId: string,
  onUpdate: (job: AsyncJobRecord) => void,
  onError?: (err: Error) => void
): () => void {
  return subscribeSseJobEvents(
    `/api/front/jobs/${encodeURIComponent(jobId)}/events`,
    fetchFrontJob,
    1500,
    3000,
    jobId,
    onUpdate,
    onError
  );
}
