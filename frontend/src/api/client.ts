import type { components } from "./types";

export type { FrontDecisionDTO, FrontSymbolDetailDTO, FrontSymbolSearchItemDTO } from "./front";
export type { AdminHealthResponse, ConfigDraft, ReleaseMeta, StrategyLineSummary } from "./admin";
export type ConfirmOrderEntry = components["schemas"]["ConfirmOrderEntry"];
export type ConfirmTradesRequest = components["schemas"]["ConfirmTradesRequest"];
export type ConfirmTradesResponse = components["schemas"]["ConfirmTradesResponse"];
export type SkipOrderRequest = components["schemas"]["SkipOrderRequest"];
export type OrderConfirmationRecord = components["schemas"]["OrderConfirmationRecord"];
export type RefreshDecisionRequest = components["schemas"]["RefreshDecisionRequest"];
export type RefreshDecisionResponse = components["schemas"]["RefreshDecisionResponse"];
export type AsyncJobRecord = components["schemas"]["AsyncJobRecord"];
export type CorporateAction = components["schemas"]["CorporateAction"];
export type ConditionalOrderSpec = components["schemas"]["ConditionalOrderSpec"];

// P2 Admin DTOs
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
export type DraftUniverseDecoupleResponse = components["schemas"]["DraftUniverseDecoupleResponse"];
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
export type SignalResult = components["schemas"]["SignalResult"];
export type AlphaModelItemDTO = components["schemas"]["AlphaModelItemDTO"];
export type AlphaModelsResponse = components["schemas"]["AlphaModelsResponse"];
export type ExperimentRecord = components["schemas"]["ExperimentRecord"];
export type ExperimentDatasetGroupDTO = components["schemas"]["ExperimentDatasetGroupDTO"];
export type ExperimentListResponse = components["schemas"]["ExperimentListResponse"];
export type DeleteExperimentResponse = components["schemas"]["DeleteExperimentResponse"];

export const PAPER_ACCOUNT_TYPE = "paper" as const;
export const DEFAULT_PAPER_ACCOUNT_ID = "paper" as const;

export type AccountType = string;
export type AutoFillMode = "manual" | "preclose_ref" | "review_close" | "next_open_catchup";
export type DecisionMode = "preclose" | "review";

export function isPaperAccountType(accountType?: string | null): boolean {
  return accountType === PAPER_ACCOUNT_TYPE;
}

export interface AccountMeta {
  account: string;
  label: string;
  account_type: typeof PAPER_ACCOUNT_TYPE;
  strategy_key?: string | null;
  release_id?: number | null;
  profile_name?: string | null;
  auto_fill_mode: AutoFillMode;
  status: "active" | "archived";
  initial_capital: number;
  cash: number;
  total_shares: number;
  resolved_strategy_key?: string;
  resolved_release_id?: number | null;
  resolved_version_tag?: string;
  updated_at?: string;
}

export interface PaperAccountComparisonRow {
  account: string;
  label: string;
  account_type: typeof PAPER_ACCOUNT_TYPE;
  status: "active" | "archived";
  auto_fill_mode: AutoFillMode;
  strategy_key?: string | null;
  resolved_strategy_key: string;
  release_id?: number | null;
  resolved_release_id?: number | null;
  resolved_version_tag: string;
  profile_name?: string | null;
  initial_capital: number;
  total_equity: number;
  cash: number;
  market_value: number;
  position_ratio: number;
  unit_nav: number;
  cum_return: number;
  max_drawdown: number;
  soak_days: number;
  trade_count: number;
  holding_count: number;
  latest_nav_date?: string;
}

export interface CreatePaperAccountRequest {
  account: string;
  label?: string;
  initial_capital?: number;
  strategy_key?: string | null;
  release_id?: number | null;
  profile_name?: string | null;
  auto_fill_mode?: AutoFillMode;
}

export interface UpdateAccountConfigRequest {
  label?: string | null;
  strategy_key?: string | null;
  release_id?: number | null;
  profile_name?: string | null;
  auto_fill_mode?: AutoFillMode | null;
  status?: "active" | "archived" | null;
  clear_strategy_key?: boolean;
  clear_release_id?: boolean;
  clear_profile_name?: boolean;
}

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

export interface DraftSymbolItem {
  code: string;
  name?: string;
  asset_type?: string;
  limit_pct?: number;
  use_market_regime?: boolean;
  enabled?: boolean;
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
  current_weight?: number;
  target_weight?: number;
  engine_type?: "core" | "satellite" | "fallback" | null;
  engine_label?: string | null;
  etf_premium_rate?: number | null;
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
  daily_pnl?: number | null;
  daily_pnl_pct?: number | null;
  prev_close?: number | null;
  entry_date: string;
  protected_holding?: boolean;
  signal_action?: string;
  signal_score?: number;
  hard_stop_price?: number | null;
  trailing_stop_price?: number | null;
  engine_type?: "core" | "satellite" | "fallback" | null;
  engine_label?: string | null;
  current_weight?: number;
  target_weight?: number;
  etf_premium_rate?: number | null;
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
  etf_engine_type?: "core" | "satellite" | "fallback" | null;
  etf_engine_label?: string | null;
  sat_zscore?: number | null;
  core_weight_pct?: number | null;
  etf_premium_rate?: number | null;
  can_buy?: boolean;
  block_reasons?: string[];
}

export type EtfPoolStatus = "buy" | "sell" | "hold" | "watch" | "warn" | "muted";

export interface EtfPoolOverviewItem {
  code: string;
  name: string;
  engine_type: "core" | "satellite";
  status: EtfPoolStatus;
  status_label: string;
  target_weight_pct?: number | null;
  sat_zscore?: number | null;
  premium_rate?: number | null;
  price: number;
  change_pct: number;
  reason: string;
}

export interface EtfPoolOverviewView {
  total_count: number;
  core: EtfPoolOverviewItem[];
  satellite: EtfPoolOverviewItem[];
}

export interface CatchupExecutedTrade {
  trade_date: string;
  signal_date?: string;
  code: string;
  name: string;
  side: "BUY" | "SELL" | string;
  shares: number;
  price: number;
  raw_open?: number;
  fee: number;
  amount: number;
  trigger_reason?: string;
}

export interface CatchupSummary {
  ran_at?: string;
  from_date?: string | null;
  to_date?: string;
  last_settled_date?: string;
  days_replayed: number;
  trades_executed: number;
  buy_count: number;
  sell_count: number;
  executed_trades?: CatchupExecutedTrade[];
  pending_next_open?: Record<string, unknown> | null;
  incomplete_codes?: string[];
}

export { ApiError, createBatchUuid, requestJson } from "./http";
export * from "./front";
export * from "./admin";
export * from "./sse";
