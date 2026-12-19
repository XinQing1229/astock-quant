import type { components } from "../types";
import { requestJson } from "../http";
import type {
  AccountMeta,
  AccountType,
  CreatePaperAccountRequest,
  PaperAccountComparisonRow,
  UpdateAccountConfigRequest,
} from "../client";

type CorporateAction = components["schemas"]["CorporateAction"];
type AdminAccountSummaryResponse = components["schemas"]["AdminAccountSummaryResponse"];
type AccountSummary = components["schemas"]["AccountSummary"];
type Position = components["schemas"]["Position"];
type TradeRecord = components["schemas"]["TradeRecord"];
type CashFlowRecord = components["schemas"]["CashFlowRecord"];
type FeeConfig = components["schemas"]["FeeConfig"];
type ImportPositionRequest = components["schemas"]["ImportPositionRequest"];
type AdjustCashRequest = components["schemas"]["AdjustCashRequest"];
type RecordCashFlowRequest = components["schemas"]["RecordCashFlowRequest"];
type RecordTradeRequest = components["schemas"]["RecordTradeRequest"];
type ApplyPendingCARequest = components["schemas"]["ApplyPendingCARequest"];
type ManualCARequest = components["schemas"]["ManualCARequest"];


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

export function createAdminPaperAccount(body: CreatePaperAccountRequest): Promise<AccountMeta> {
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
