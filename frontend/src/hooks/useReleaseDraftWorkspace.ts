import { useCallback, useEffect, useRef, useState } from "react";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ApiError,
  activateAdminStrategy,
  fetchAdminConfigSchema,
  fetchAdminDraft,
  fetchAdminDraftDiff,
  fetchAdminReleaseAudit,
  fetchAdminReleases,
  fetchAdminStrategies,
  publishAdminRelease,
  resetAdminDraft,
  rollbackAdminRelease,
  updateAdminDraft,
  type AdminHealthResponse,
} from "@/api/client";
import { invalidateReleaseQueries, queryKeys } from "@/api/queryKeys";

export function valuesEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (a === null || b === null || typeof a !== "object" || typeof b !== "object") {
    return false;
  }
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!valuesEqual(a[i], b[i])) return false;
    }
    return true;
  }
  const objA = a as Record<string, unknown>;
  const objB = b as Record<string, unknown>;
  const keysA = Object.keys(objA).filter((k) => objA[k] !== undefined);
  const keysB = Object.keys(objB).filter((k) => objB[k] !== undefined);
  if (keysA.length !== keysB.length) return false;
  for (const key of keysA) {
    if (!Object.prototype.hasOwnProperty.call(objB, key)) return false;
    if (!valuesEqual(objA[key], objB[key])) return false;
  }
  return true;
}

interface UseReleaseDraftWorkspaceOptions {
  showSuccess: (msg: string) => void;
  showError: (err: unknown, fallback?: string, prefix?: string) => void;
}

export function useReleaseDraftWorkspace({
  showSuccess,
  showError,
}: UseReleaseDraftWorkspaceOptions) {
  const qc = useQueryClient();
  const cachedActiveStrategyKey =
    qc.getQueryData<AdminHealthResponse>(queryKeys.admin.health)?.active_strategy_key ?? "";
  const [selectedStrategyKey, setSelectedStrategyKey] = useState<string>(cachedActiveStrategyKey);
  const [selectedProfile, setSelectedProfile] = useState<string>("aggressive");
  const [strategyLocal, setStrategyLocal] = useState<Record<string, unknown>>({});
  const [profilesLocal, setProfilesLocal] = useState<Record<string, Record<string, unknown>>>({});
  const [universeLocal, setUniverseLocal] = useState<Record<string, unknown>>({});
  const [dirty, setDirty] = useState(false);
  const [publishResetToken, setPublishResetToken] = useState(0);
  const [rollbackResetToken, setRollbackResetToken] = useState(0);
  const dirtyRef = useRef(false);
  const syncedStrategyRef = useRef<string | undefined>(undefined);

  useEffect(() => {
    dirtyRef.current = dirty;
  }, [dirty]);

  const strategiesQuery = useQuery({
    queryKey: queryKeys.admin.strategies,
    queryFn: ({ signal }) => fetchAdminStrategies(signal),
  });

  const strategies = Array.isArray(strategiesQuery.data) ? strategiesQuery.data : [];
  const activeStrategyKey =
    strategies.find((s) => s.is_active_strategy)?.strategy_key ?? cachedActiveStrategyKey ?? "";

  const effectiveStrategyKey =
    selectedStrategyKey || activeStrategyKey || strategies[0]?.strategy_key || undefined;
  const strategyReady = Boolean(effectiveStrategyKey) || strategiesQuery.isFetched;
  const selectedStrategyLine =
    strategies.find((s) => s.strategy_key === effectiveStrategyKey) ?? null;

  const schemaQuery = useQuery({
    queryKey: queryKeys.admin.configSchema,
    queryFn: ({ signal }) => fetchAdminConfigSchema(signal),
    staleTime: 5 * 60_000,
  });

  const draftQuery = useQuery({
    queryKey: queryKeys.admin.draftByStrategy(effectiveStrategyKey),
    queryFn: ({ signal }) => fetchAdminDraft(signal, effectiveStrategyKey),
    enabled: strategyReady,
  });

  const diffQuery = useQuery({
    queryKey: queryKeys.admin.draftDiffByStrategy(effectiveStrategyKey),
    queryFn: ({ signal }) => fetchAdminDraftDiff(signal, effectiveStrategyKey),
    enabled: strategyReady,
    placeholderData: keepPreviousData,
  });

  const releasesQuery = useQuery({
    queryKey: queryKeys.admin.releasesByStrategy(effectiveStrategyKey),
    queryFn: ({ signal }) => fetchAdminReleases(signal, effectiveStrategyKey),
    enabled: strategyReady,
    placeholderData: keepPreviousData,
  });

  const auditQuery = useQuery({
    queryKey: queryKeys.admin.releaseAuditByStrategy(effectiveStrategyKey),
    queryFn: ({ signal }) => fetchAdminReleaseAudit(signal, effectiveStrategyKey),
    enabled: strategyReady,
    placeholderData: keepPreviousData,
  });

  const syncFromDraft = useCallback(
    (draftData: Awaited<ReturnType<typeof fetchAdminDraft>>, strategyKey?: string) => {
      setStrategyLocal({ ...(draftData.strategy_json ?? {}) });
      const rawProfiles = (draftData.profiles_json ?? {}) as Record<
        string,
        Record<string, unknown>
      >;
      setProfilesLocal(rawProfiles);
      const profileKeys = Object.keys(rawProfiles);
      setSelectedProfile((prev) =>
        profileKeys.length > 0 && !rawProfiles[prev] ? profileKeys[0] : prev
      );
      setUniverseLocal({ ...(draftData.universe_spec_json ?? {}) });
      setDirty(false);
      dirtyRef.current = false;
      syncedStrategyRef.current = strategyKey ?? draftData.strategy_key;
    },
    []
  );

  useEffect(() => {
    if (!draftQuery.data) return;
    const strategyChanged =
      syncedStrategyRef.current !== undefined && syncedStrategyRef.current !== effectiveStrategyKey;
    if (strategyChanged || !dirtyRef.current) {
      syncFromDraft(draftQuery.data, effectiveStrategyKey);
    }
  }, [draftQuery.data, effectiveStrategyKey, syncFromDraft]);

  useEffect(() => {
    if (!dirty) return;
    const handleBeforeUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", handleBeforeUnload);
    return () => window.removeEventListener("beforeunload", handleBeforeUnload);
  }, [dirty]);

  const invalidateScoped = useCallback(
    (affectFront: boolean, strategyKey?: string) => {
      void invalidateReleaseQueries(qc, { strategyKey, affectFront });
    },
    [qc]
  );

  const saveDraftMut = useMutation({
    mutationFn: () => {
      const rev = draftQuery.data?.revision ?? 1;
      return updateAdminDraft(
        {
          expected_revision: rev,
          strategy_json: strategyLocal,
          profiles_json: profilesLocal,
          universe_spec_json: universeLocal,
        },
        effectiveStrategyKey
      );
    },
    onSuccess: (saved) => {
      showSuccess(
        `策略 ${saved.strategy_key ?? effectiveStrategyKey ?? ""} 草稿已保存（当前修订号 r${saved.revision}）。`
      );
      setDirty(false);
      dirtyRef.current = false;
      invalidateScoped(false, saved.strategy_key ?? effectiveStrategyKey);
    },
    onError: (err) => {
      if (err instanceof ApiError && err.status === 409) {
        showError(new Error(`保存冲突 (409)：${err.detail}，请点击「重新加载草稿」同步最新版本。`));
      } else {
        showError(err, "保存失败");
      }
    },
  });

  const resetDraftMut = useMutation({
    mutationFn: () => resetAdminDraft(effectiveStrategyKey),
    onSuccess: () => {
      showSuccess("当前策略草稿已重置为该策略最新生效版本。");
      setDirty(false);
      dirtyRef.current = false;
      invalidateScoped(false, effectiveStrategyKey);
    },
    onError: (err) => showError(err, "重置失败"),
  });

  const publishMut = useMutation({
    mutationFn: (note: string) => {
      const rev = draftQuery.data?.revision ?? 1;
      const activeId = diffQuery.data?.active_release_id ?? null;
      return publishAdminRelease(
        {
          note: note.trim(),
          expected_revision: rev,
          expected_active_release_id: activeId,
          activate_strategy: false,
          enforce_l5: false,
          min_soak_days: 20,
        },
        effectiveStrategyKey
      );
    },
    onSuccess: (rel) => {
      setPublishResetToken((n) => n + 1);
      const strategyKey = rel.strategy_key ?? effectiveStrategyKey;
      const isGlobal = strategyKey === activeStrategyKey;
      showSuccess(
        isGlobal
          ? `已正式发布生产策略 ${rel.strategy_key ?? ""} 新版本 ${rel.version_tag}（#${rel.release_id}），前台决策将在下次刷新时生效。`
          : `已独立发布策略 ${rel.strategy_key ?? ""} 新版本 ${rel.version_tag}（#${rel.release_id}），不影响当前线上生产策略 ${activeStrategyKey}。`
      );
      invalidateScoped(isGlobal, strategyKey);
    },
    onError: (err) => showError(err, "发布失败"),
  });

  const rollbackMut = useMutation({
    mutationFn: ({ releaseId, note }: { releaseId: number; note: string }) => {
      const activeId = diffQuery.data?.active_release_id ?? null;
      return rollbackAdminRelease(releaseId, {
        note: note.trim() || `从后台一键回滚至 #${releaseId}`,
        expected_active_release_id: activeId,
      });
    },
    onSuccess: (rel) => {
      setRollbackResetToken((n) => n + 1);
      const strategyKey = rel.strategy_key ?? effectiveStrategyKey;
      const isGlobal = strategyKey === activeStrategyKey;
      showSuccess(
        `已 O(1) 回滚策略 ${rel.strategy_key ?? ""} 至 ${rel.version_tag}（#${rel.release_id}）。`
      );
      invalidateScoped(isGlobal, strategyKey);
    },
    onError: (err) => showError(err, "回滚失败"),
  });

  const activateStrategyMut = useMutation({
    mutationFn: (strategyKey: string) =>
      activateAdminStrategy(strategyKey, `从发布中心切换生产策略至 ${strategyKey}`),
    onSuccess: (rel) => {
      showSuccess(
        `已将线上生产策略切换为 ${rel.strategy_key ?? ""}（${rel.version_tag}），前台决策将在下次刷新时生效。`
      );
      invalidateScoped(true);
    },
    onError: (err) => showError(err, "切换生产策略失败"),
  });

  // Derive changed fields & baseline values per tab for inline diff highlights
  const sChanged = new Set<string>();
  const sBase: Record<string, unknown> = {};
  const pChanged = new Set<string>();
  const pBase: Record<string, unknown> = {};
  const uChanged = new Set<string>();
  const uBase: Record<string, unknown> = {};

  for (const item of diffQuery.data?.items ?? []) {
    if (item.section === "strategy") {
      sChanged.add(item.path);
      sBase[item.path] = item.old_value;
    } else if (item.section === "profiles") {
      const prefix = `${selectedProfile}.`;
      if (item.path.startsWith(prefix)) {
        const key = item.path.slice(prefix.length);
        pChanged.add(key);
        pBase[key] = item.old_value;
      }
    } else if (item.section === "universe" || item.section === "universe_spec") {
      uChanged.add(item.path);
      uBase[item.path] = item.old_value;
    }
  }

  const origStrategy = (draftQuery.data?.strategy_json ?? {}) as Record<string, unknown>;
  for (const k of Object.keys(strategyLocal)) {
    if (!valuesEqual(strategyLocal[k], origStrategy[k])) {
      sChanged.add(k);
      if (!(k in sBase)) sBase[k] = origStrategy[k];
    }
  }
  const origProfile =
    ((draftQuery.data?.profiles_json ?? {}) as Record<string, Record<string, unknown>>)[
      selectedProfile
    ] ?? {};
  const curProfile = profilesLocal[selectedProfile] ?? {};
  for (const k of Object.keys(curProfile)) {
    if (!valuesEqual(curProfile[k], origProfile[k])) {
      pChanged.add(k);
      if (!(k in pBase)) pBase[k] = origProfile[k];
    }
  }
  const origUniverse = (draftQuery.data?.universe_spec_json ?? {}) as Record<string, unknown>;
  for (const k of Object.keys(universeLocal)) {
    if (!valuesEqual(universeLocal[k], origUniverse[k])) {
      uChanged.add(k);
      if (!(k in uBase)) uBase[k] = origUniverse[k];
    }
  }

  const strategyDiff = { changed: sChanged, base: sBase };
  const profileDiff = { changed: pChanged, base: pBase };
  const universeDiff = { changed: uChanged, base: uBase };

  const selectStrategyKey = (nextKey: string, options?: { force?: boolean }): boolean => {
    if (nextKey === effectiveStrategyKey) return true;
    if (dirtyRef.current && !options?.force) return false;
    setSelectedStrategyKey(nextKey);
    return true;
  };

  const updateStrategy = (next: Record<string, unknown>) => {
    setStrategyLocal(next);
    setDirty(true);
    dirtyRef.current = true;
  };

  const updateSelectedProfile = (next: Record<string, unknown>) => {
    setProfilesLocal((prev) => ({ ...prev, [selectedProfile]: next }));
    setDirty(true);
    dirtyRef.current = true;
  };

  const updateUniverse = (next: Record<string, unknown>) => {
    setUniverseLocal(next);
    setDirty(true);
    dirtyRef.current = true;
  };

  const reloadDraft = () => {
    void draftQuery.refetch().then((res) => {
      if (res.data) {
        syncFromDraft(res.data, effectiveStrategyKey);
      }
    });
    void diffQuery.refetch();
  };

  const discardLocalEdits = () => {
    if (draftQuery.data) syncFromDraft(draftQuery.data, effectiveStrategyKey);
  };

  const releases = releasesQuery.data ?? [];
  const auditEntries = auditQuery.data ?? [];

  return {
    strategies,
    activeStrategyKey,
    selectedStrategyKey: effectiveStrategyKey ?? "",
    selectedStrategyLine,
    selectStrategyKey,
    schema: schemaQuery.data,
    schemaLoading: schemaQuery.isLoading,
    draft: draftQuery.data,
    diff: diffQuery.data,
    releases,
    auditEntries,
    selectedProfile,
    setSelectedProfile,
    profileKeys: Object.keys(profilesLocal),
    strategyLocal,
    profilesLocal,
    universeLocal,
    dirty,
    publishResetToken,
    rollbackResetToken,
    strategyDiff,
    profileDiff,
    universeDiff,
    saveDraftMut,
    resetDraftMut,
    publishMut,
    rollbackMut,
    activateStrategyMut,
    updateStrategy,
    updateSelectedProfile,
    updateUniverse,
    reloadDraft,
    discardLocalEdits,
  };
}
