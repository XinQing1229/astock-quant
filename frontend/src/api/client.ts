import type { components } from "./types";

export type {
  FrontDecisionDTO,
  FrontSymbolDetailDTO,
  FrontSymbolSearchItemDTO,
} from "./front";
export type { ConfigDraft } from "./admin";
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
export type SignalResult = components["schemas"]["SignalResult"];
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

export { ApiError, createBatchUuid, requestJson } from "./http";
export * from "./front";
export * from "./admin";
export * from "./sse";
