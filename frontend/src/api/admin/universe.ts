import type { components } from "../types";
import { requestJson } from "../http";
import type { ConfigDraft } from "./releases";
import { withStrategyQuery } from "./releases";

type DraftUniverseAddRequest = components["schemas"]["DraftUniverseAddRequest"];
type DraftUniverseRemoveRequest = components["schemas"]["DraftUniverseRemoveRequest"];
type DraftUniverseToggleRegimeRequest = components["schemas"]["DraftUniverseToggleRegimeRequest"];
type DraftUniverseDecoupleEtfsRequest = components["schemas"]["DraftUniverseDecoupleEtfsRequest"];
type DraftUniverseDecoupleResponse = components["schemas"]["DraftUniverseDecoupleResponse"];

// ---------- Admin Draft Universe ----------

export function addDraftUniverseSymbol(
  body: DraftUniverseAddRequest,
  strategyKey?: string
): Promise<ConfigDraft> {
  return requestJson<ConfigDraft>(withStrategyQuery("/api/admin/draft/universe/add", strategyKey), {
    method: "POST",
    body: JSON.stringify(body),
  });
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
