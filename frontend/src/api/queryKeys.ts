import type { QueryClient } from "@tanstack/react-query";
import type { AccountType, DecisionMode } from "./client";

/**
 * Centralized React Query keys & cross-workspace invalidation helpers.
 * Keeps front-desk and admin caches consistent whenever trades, ledger state,
 * or production releases change.
 */
export const queryKeys = {
  front: {
    allDecisions: ["front-decision"] as const,
    decisionByAccount: (account: AccountType) => ["front-decision", account] as const,
    decision: (account: AccountType, mode: DecisionMode) =>
      ["front-decision", account, mode] as const,
    allSymbolDetails: ["front-symbol-detail"] as const,
    symbolDetail: (
      code: string,
      account: AccountType,
      mode: DecisionMode,
      quoteMode: "live" | "snapshot" = "snapshot"
    ) => ["front-symbol-detail", code, account, mode, quoteMode] as const,
    allSymbolSearches: ["front-symbol-search"] as const,
    symbolSearch: (query: string, account: AccountType, mode: DecisionMode) =>
      ["front-symbol-search", query, account, mode] as const,
  },
  admin: {
    health: ["admin-health"] as const,
    strategies: ["admin-strategies"] as const,
    configSchema: ["admin-config-schema"] as const,
    draft: ["admin-draft"] as const,
    draftByStrategy: (strategyKey?: string) =>
      strategyKey ? (["admin-draft", strategyKey] as const) : (["admin-draft"] as const),
    draftDiff: ["admin-draft-diff"] as const,
    draftDiffByStrategy: (strategyKey?: string) =>
      strategyKey ? (["admin-draft-diff", strategyKey] as const) : (["admin-draft-diff"] as const),
    releases: ["admin-releases"] as const,
    releasesByStrategy: (strategyKey?: string) =>
      strategyKey ? (["admin-releases", strategyKey] as const) : (["admin-releases"] as const),
    releaseAudit: ["admin-release-audit"] as const,
    releaseAuditByStrategy: (strategyKey?: string) =>
      strategyKey
        ? (["admin-release-audit", strategyKey] as const)
        : (["admin-release-audit"] as const),
    dataHealth: ["admin-data-health"] as const,
    allDataAudits: ["admin-data-audit"] as const,
    dataAudit: (mode: "database" | "preclose") => ["admin-data-audit", mode] as const,
    backups: ["admin-backups"] as const,
    jobs: ["admin-jobs"] as const,
    alphaModels: ["admin-alpha-models"] as const,
    researchDataRange: ["admin-research-data-range"] as const,
    allExperiments: ["admin-experiments"] as const,
    experiments: (currentDatasetOnly: boolean) =>
      ["admin-experiments", currentDatasetOnly] as const,
    allDiagnostics: ["admin-diagnostics"] as const,
    diagnostics: (
      code: string,
      range: "120d" | "250d" | "all",
      source: "release" | "draft",
      account: AccountType
    ) => ["admin-diagnostics", code, range, source, account] as const,
    accountSummary: (account: AccountType) => ["admin-account-summary", account] as const,
    accountTrades: (account: AccountType) => ["admin-account-trades", account] as const,
    accountCashflows: (account: AccountType) => ["admin-account-cashflows", account] as const,
    accountPendingCa: (account: AccountType) => ["admin-account-pending-ca", account] as const,
  },
} as const;

/**
 * Invalidate all front-desk and admin queries affected by a ledger / trade mutation
 * on a given account (paper or live).
 */
export function invalidateAccountQueries(qc: QueryClient, account: AccountType): Promise<void[]> {
  return Promise.all([
    qc.invalidateQueries({ queryKey: queryKeys.front.decisionByAccount(account) }),
    qc.invalidateQueries({ queryKey: queryKeys.front.allSymbolDetails }),
    qc.invalidateQueries({ queryKey: queryKeys.front.allSymbolSearches }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.accountSummary(account) }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.accountTrades(account) }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.accountCashflows(account) }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.accountPendingCa(account) }),
  ]);
}

/**
 * Invalidate release, draft, and front-desk decision queries after publishing
 * or rolling back a production release.
 */
export function invalidateReleaseQueries(qc: QueryClient): Promise<void[]> {
  return Promise.all([
    qc.invalidateQueries({ queryKey: queryKeys.admin.strategies }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.draft }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.draftDiff }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.releases }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.releaseAudit }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.health }),
    qc.invalidateQueries({ queryKey: queryKeys.front.allDecisions }),
    qc.invalidateQueries({ queryKey: queryKeys.front.allSymbolDetails }),
  ]);
}

/**
 * Invalidate data ops, backup, and async job queries after an ops mutation.
 */
export function invalidateOpsQueries(qc: QueryClient): Promise<void[]> {
  return Promise.all([
    qc.invalidateQueries({ queryKey: queryKeys.admin.dataHealth }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.allDataAudits }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.backups }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.jobs }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.health }),
  ]);
}

/**
 * Invalidate draft universe and job queries after universe edits or async syncs.
 */
export function invalidateDraftUniverseQueries(qc: QueryClient): Promise<void[]> {
  return Promise.all([
    qc.invalidateQueries({ queryKey: queryKeys.admin.strategies }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.draft }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.draftDiff }),
    qc.invalidateQueries({ queryKey: queryKeys.admin.jobs }),
  ]);
}
