import type { components } from "./types";
import { requestJson } from "./http";
import type {
  AccountType,
  ActionableOrderView,
  DecisionMode,
  HoldingView,
  TopCandidateView,
} from "./client";

type RawFrontDecisionDTO = components["schemas"]["FrontDecisionDTO"];
export type FrontDecisionDTO = Omit<
  RawFrontDecisionDTO,
  "actionable_orders" | "holdings" | "top_candidates"
> & {
  actionable_orders?: ActionableOrderView[];
  holdings?: HoldingView[];
  top_candidates?: TopCandidateView[];
};

export interface FrontSymbolSearchItemDTO {
  code: string;
  name: string;
  asset_type: "STOCK" | "ETF" | "INDEX" | string;
  industry: string;
  in_watchlist: boolean;
  is_held: boolean;
  score?: number | null;
  action?: "BUY" | "HOLD" | "SELL" | "WAIT" | string | null;
  price?: number | null;
  change_pct?: number | null;
  suggested_limit_price?: number | null;
  rank?: number | null;
}

export type FrontSymbolDetailDTO = components["schemas"]["FrontSymbolDetailDTO"] & {
  as_of_date?: string;
  industry?: string;
  in_watchlist?: boolean;
  rank?: number | null;
  universe_size?: number;
  suggested_limit_price?: number | null;
  buy_limit_price?: number | null;
  sell_limit_price?: number | null;
  limit_price_note?: string;
  bid1_price?: number | null;
  ask1_price?: number | null;
  spread_bps?: number | null;
  position_shares?: number;
  available_shares?: number;
  avg_cost?: number | null;
  unrealized_pnl_pct?: number | null;
  order_side?: "BUY" | "SELL" | null;
  suggested_shares?: number;
  target_weight?: number | null;
};

type ConfirmTradesRequest = components["schemas"]["ConfirmTradesRequest"];
type ConfirmTradesResponse = components["schemas"]["ConfirmTradesResponse"];
type SkipOrderRequest = components["schemas"]["SkipOrderRequest"];
type OrderConfirmationRecord = components["schemas"]["OrderConfirmationRecord"];
type RefreshDecisionRequest = components["schemas"]["RefreshDecisionRequest"];
type RefreshDecisionResponse = components["schemas"]["RefreshDecisionResponse"];
type AsyncJobRecord = components["schemas"]["AsyncJobRecord"];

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
  return requestJson<FrontSymbolSearchItemDTO[]>(
    `/api/front/symbols/search?${qs.toString()}`,
    { signal }
  );
}

const SYMBOL_DETAIL_CACHE_TTL_MS = 60_000;
const SYMBOL_DETAIL_CACHE_MAX = 60;
const symbolDetailCache = new Map<
  string,
  { data: FrontSymbolDetailDTO; expiresAt: number }
>();

export function clearFrontSymbolDetailCache(): void {
  symbolDetailCache.clear();
}

export async function fetchFrontSymbolDetail(
  code: string,
  account: AccountType,
  mode: DecisionMode,
  signal?: AbortSignal,
  liveQuote = false
): Promise<FrontSymbolDetailDTO> {
  const normKey = `${account}:${mode}:${code.trim().toUpperCase()}`;
  const now = Date.now();
  if (!liveQuote) {
    const cached = symbolDetailCache.get(normKey);
    if (cached && cached.expiresAt > now) {
      return cached.data;
    }
  }
  const qs = new URLSearchParams({ account, mode });
  if (liveQuote) {
    qs.set("live_quote", "true");
  }
  const data = await requestJson<FrontSymbolDetailDTO>(
    `/api/front/decision/symbol/${encodeURIComponent(code)}?${qs.toString()}`,
    { signal }
  );
  if (symbolDetailCache.size >= SYMBOL_DETAIL_CACHE_MAX) {
    symbolDetailCache.clear();
  }
  const expiry = Date.now() + SYMBOL_DETAIL_CACHE_TTL_MS;
  symbolDetailCache.set(normKey, { data, expiresAt: expiry });
  if (data.code) {
    symbolDetailCache.set(`${account}:${mode}:${data.code.toUpperCase()}`, {
      data,
      expiresAt: expiry,
    });
  }
  return data;
}

export function triggerPrecloseRefresh(
  account: AccountType
): Promise<RefreshDecisionResponse> {
  clearFrontSymbolDetailCache();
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

export function fetchActivePrecloseRefresh(
  account: AccountType,
  mode: DecisionMode = "preclose",
  signal?: AbortSignal
): Promise<AsyncJobRecord | null> {
  const qs = new URLSearchParams({ account, mode });
  return requestJson<AsyncJobRecord | null>(
    `/api/front/decision/refresh/active?${qs.toString()}`,
    { signal }
  );
}

export function fetchFrontJob(
  jobId: string,
  signal?: AbortSignal
): Promise<AsyncJobRecord> {
  return requestJson<AsyncJobRecord>(
    `/api/front/jobs/${encodeURIComponent(jobId)}`,
    { signal }
  );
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
