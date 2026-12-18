import type { components } from "./types";
import { requestJson } from "./http";
import type {
  AccountMeta,
  AccountType,
  ActionableOrderView,
  AutoFillMode,
  CatchupSummary,
  DecisionMode,
  EtfPoolOverviewView,
  HoldingView,
  TopCandidateView,
} from "./client";

type RawFrontDecisionDTO = components["schemas"]["FrontDecisionDTO"];
export type FrontDecisionDTO = Omit<
  RawFrontDecisionDTO,
  "actionable_orders" | "holdings" | "top_candidates"
> & {
  account_type?: "paper";
  account_label?: string;
  auto_fill_mode?: AutoFillMode;
  start_date?: string;
  actionable_orders?: ActionableOrderView[];
  holdings?: HoldingView[];
  top_candidates?: TopCandidateView[];
  etf_pool_overview?: EtfPoolOverviewView | null;
  catchup_summary?: CatchupSummary | null;
  needs_refresh?: boolean;
  refresh_reason?: string | null;
};

export type FrontSymbolSearchItemDTO = components["schemas"]["FrontSymbolSearchItemDTO"];

export type FrontSymbolDetailDTO = components["schemas"]["FrontSymbolDetailDTO"];

type ConfirmTradesRequest = components["schemas"]["ConfirmTradesRequest"];
type ConfirmTradesResponse = components["schemas"]["ConfirmTradesResponse"];
type SkipOrderRequest = components["schemas"]["SkipOrderRequest"];
type OrderConfirmationRecord = components["schemas"]["OrderConfirmationRecord"];
type RefreshDecisionResponse = components["schemas"]["RefreshDecisionResponse"];
type AsyncJobRecord = components["schemas"]["AsyncJobRecord"];

export function fetchFrontAccounts(
  includeArchived = false,
  signal?: AbortSignal
): Promise<AccountMeta[]> {
  const qs = includeArchived ? "?include_archived=true" : "";
  return requestJson<AccountMeta[]>(`/api/front/accounts${qs}`, { signal });
}

export function fetchFrontDecision(
  account: AccountType,
  mode: DecisionMode,
  signal?: AbortSignal
): Promise<FrontDecisionDTO> {
  const qs = new URLSearchParams({ account, mode });
  return requestJson<FrontDecisionDTO>(`/api/front/decision?${qs.toString()}`, {
    signal,
  });
}

export function searchFrontSymbols(
  q: string,
  account: AccountType,
  mode: DecisionMode = "preclose",
  limit = 20,
  signal?: AbortSignal
): Promise<FrontSymbolSearchItemDTO[]> {
  const qs = new URLSearchParams({
    q,
    account,
    mode,
    limit: String(limit),
  });
  return requestJson<FrontSymbolSearchItemDTO[]>(`/api/front/symbols/search?${qs.toString()}`, {
    signal,
  });
}

export async function fetchFrontSymbolDetail(
  code: string,
  account: AccountType,
  mode: DecisionMode,
  signal?: AbortSignal,
  liveQuote = false
): Promise<FrontSymbolDetailDTO> {
  const qs = new URLSearchParams({ account, mode });
  if (liveQuote) {
    qs.set("live_quote", "true");
  }
  return requestJson<FrontSymbolDetailDTO>(
    `/api/front/decision/symbol/${encodeURIComponent(code)}?${qs.toString()}`,
    { signal }
  );
}

export function triggerPrecloseRefresh(
  account: AccountType,
  options?: { forceRebalance?: boolean }
): Promise<RefreshDecisionResponse> {
  const body = {
    account,
    mode: "preclose",
    auto_sync_stale: true,
    force_data_gate: false,
    force_rebalance: Boolean(options?.forceRebalance),
  };
  return requestJson<RefreshDecisionResponse>("/api/front/decision/refresh", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function fetchActivePrecloseRefresh(
  account: AccountType,
  mode: DecisionMode = "preclose",
  signal?: AbortSignal
): Promise<AsyncJobRecord | null> {
  const qs = new URLSearchParams({ account, mode });
  return requestJson<AsyncJobRecord | null>(`/api/front/decision/refresh/active?${qs.toString()}`, {
    signal,
  });
}

export function fetchFrontJob(jobId: string, signal?: AbortSignal): Promise<AsyncJobRecord> {
  return requestJson<AsyncJobRecord>(`/api/front/jobs/${encodeURIComponent(jobId)}`, { signal });
}

export function confirmFrontTrades(body: ConfirmTradesRequest): Promise<ConfirmTradesResponse> {
  return requestJson<ConfirmTradesResponse>("/api/front/trades/confirm", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function skipFrontOrder(body: SkipOrderRequest): Promise<OrderConfirmationRecord> {
  return requestJson<OrderConfirmationRecord>("/api/front/orders/skip", {
    method: "POST",
    body: JSON.stringify(body),
  });
}
