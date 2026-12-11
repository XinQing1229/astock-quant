import { useCallback, useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ApiError,
  fetchAdminConfigSchema,
  fetchAdminDraft,
  fetchAdminDraftDiff,
  fetchAdminReleaseAudit,
  fetchAdminReleases,
  publishAdminRelease,
  resetAdminDraft,
  rollbackAdminRelease,
  updateAdminDraft,
} from "@/api/client";
import { invalidateReleaseQueries, queryKeys } from "@/api/queryKeys";

interface UseReleaseDraftWorkspaceOptions {
  showSuccess: (msg: string) => void;
  showError: (err: unknown, fallback?: string, prefix?: string) => void;
}

export function useReleaseDraftWorkspace({
  showSuccess,
  showError,
}: UseReleaseDraftWorkspaceOptions) {
  const qc = useQueryClient();
  const [selectedProfile, setSelectedProfile] = useState<string>("aggressive");
  const [strategyLocal, setStrategyLocal] = useState<Record<string, unknown>>({});
  const [profilesLocal, setProfilesLocal] = useState<Record<string, Record<string, unknown>>>({});
  const [universeLocal, setUniverseLocal] = useState<Record<string, unknown>>({});
  const [dirty, setDirty] = useState(false);
  const [publishNote, setPublishNote] = useState("");
  const [rollbackNote, setRollbackNote] = useState("");

  const schemaQuery = useQuery({
    queryKey: queryKeys.admin.configSchema,
    queryFn: ({ signal }) => fetchAdminConfigSchema(signal),
  });

  const draftQuery = useQuery({
    queryKey: queryKeys.admin.draft,
    queryFn: ({ signal }) => fetchAdminDraft(signal),
  });

  const diffQuery = useQuery({
    queryKey: queryKeys.admin.draftDiff,
    queryFn: ({ signal }) => fetchAdminDraftDiff(signal),
  });

  const releasesQuery = useQuery({
    queryKey: queryKeys.admin.releases,
    queryFn: ({ signal }) => fetchAdminReleases(signal),
  });

  const auditQuery = useQuery({
    queryKey: queryKeys.admin.releaseAudit,
    queryFn: ({ signal }) => fetchAdminReleaseAudit(signal),
  });

  const syncFromDraft = useCallback((draftData: Awaited<ReturnType<typeof fetchAdminDraft>>) => {
    setStrategyLocal({ ...(draftData.strategy_json ?? {}) });
    const rawProfiles = (draftData.profiles_json ?? {}) as Record<string, Record<string, unknown>>;
    setProfilesLocal(rawProfiles);
    const profileKeys = Object.keys(rawProfiles);
    setSelectedProfile((prev) =>
      profileKeys.length > 0 && !rawProfiles[prev] ? profileKeys[0] : prev
    );
    setUniverseLocal({ ...(draftData.universe_spec_json ?? {}) });
    setDirty(false);
  }, []);

  useEffect(() => {
    if (draftQuery.data) {
      syncFromDraft(draftQuery.data);
    }
  }, [draftQuery.data, syncFromDraft]);

  useEffect(() => {
    if (!dirty) return;
    const handleBeforeUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", handleBeforeUnload);
    return () => window.removeEventListener("beforeunload", handleBeforeUnload);
  }, [dirty]);

  const invalidateAll = useCallback(() => {
    void invalidateReleaseQueries(qc);
  }, [qc]);

  const saveDraftMut = useMutation({
    mutationFn: () => {
      const rev = draftQuery.data?.revision ?? 1;
      return updateAdminDraft({
        expected_revision: rev,
        strategy_json: strategyLocal,
        profiles_json: profilesLocal,
        universe_spec_json: universeLocal,
      });
    },
    onSuccess: (saved) => {
      showSuccess(`草稿已保存（当前修订号 r${saved.revision}）。`);
      setDirty(false);
      invalidateAll();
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
    mutationFn: resetAdminDraft,
    onSuccess: () => {
      showSuccess("草稿已重置为当前生产版本。");
      setDirty(false);
      invalidateAll();
    },
    onError: (err) => showError(err, "重置失败"),
  });

  const publishMut = useMutation({
    mutationFn: () => {
      const rev = draftQuery.data?.revision ?? 1;
      const activeId = diffQuery.data?.active_release_id ?? null;
      return publishAdminRelease({
        note: publishNote.trim(),
        expected_revision: rev,
        expected_active_release_id: activeId,
        enforce_l5: false,
        min_soak_days: 20,
      });
    },
    onSuccess: (rel) => {
      setPublishNote("");
      showSuccess(
        `已正式发布新生产版本 ${rel.version_tag}（#${rel.release_id}），前台决策将在下次刷新时生效。`
      );
      invalidateAll();
    },
    onError: (err) => showError(err, "发布失败"),
  });

  const rollbackMut = useMutation({
    mutationFn: (targetId: number) => {
      const activeId = diffQuery.data?.active_release_id ?? null;
      return rollbackAdminRelease(targetId, {
        note: rollbackNote.trim() || `从后台一键回滚至 #${targetId}`,
        expected_active_release_id: activeId,
      });
    },
    onSuccess: (rel) => {
      setRollbackNote("");
      showSuccess(
        `已 O(1) 回滚生产指针至 ${rel.version_tag}（#${rel.release_id}）。任何脱池持仓将自动进入风控保护态。`
      );
      invalidateAll();
    },
    onError: (err) => showError(err, "回滚失败"),
  });

  // Derive changed fields & production baseline values per tab for inline diff highlights
  const { strategyDiff, profileDiff, universeDiff } = useMemo(() => {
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
      if (JSON.stringify(strategyLocal[k]) !== JSON.stringify(origStrategy[k])) {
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
      if (JSON.stringify(curProfile[k]) !== JSON.stringify(origProfile[k])) {
        pChanged.add(k);
        if (!(k in pBase)) pBase[k] = origProfile[k];
      }
    }
    const origUniverse = (draftQuery.data?.universe_spec_json ?? {}) as Record<string, unknown>;
    for (const k of Object.keys(universeLocal)) {
      if (JSON.stringify(universeLocal[k]) !== JSON.stringify(origUniverse[k])) {
        uChanged.add(k);
        if (!(k in uBase)) uBase[k] = origUniverse[k];
      }
    }

    return {
      strategyDiff: { changed: sChanged, base: sBase },
      profileDiff: { changed: pChanged, base: pBase },
      universeDiff: { changed: uChanged, base: uBase },
    };
  }, [
    diffQuery.data?.items,
    draftQuery.data,
    strategyLocal,
    profilesLocal,
    universeLocal,
    selectedProfile,
  ]);

  const updateStrategy = (next: Record<string, unknown>) => {
    setStrategyLocal(next);
    setDirty(true);
  };

  const updateSelectedProfile = (next: Record<string, unknown>) => {
    setProfilesLocal((prev) => ({ ...prev, [selectedProfile]: next }));
    setDirty(true);
  };

  const updateUniverse = (next: Record<string, unknown>) => {
    setUniverseLocal(next);
    setDirty(true);
  };

  const reloadDraft = () => {
    void draftQuery.refetch();
    void diffQuery.refetch();
  };

  const discardLocalEdits = () => {
    if (draftQuery.data) syncFromDraft(draftQuery.data);
  };

  return {
    schema: schemaQuery.data,
    schemaLoading: schemaQuery.isLoading,
    draft: draftQuery.data,
    diff: diffQuery.data,
    releases: releasesQuery.data ?? [],
    auditEntries: auditQuery.data ?? [],
    selectedProfile,
    setSelectedProfile,
    profileKeys: Object.keys(profilesLocal),
    strategyLocal,
    profilesLocal,
    universeLocal,
    dirty,
    publishNote,
    setPublishNote,
    rollbackNote,
    setRollbackNote,
    strategyDiff,
    profileDiff,
    universeDiff,
    saveDraftMut,
    resetDraftMut,
    publishMut,
    rollbackMut,
    updateStrategy,
    updateSelectedProfile,
    updateUniverse,
    reloadDraft,
    discardLocalEdits,
  };
}
