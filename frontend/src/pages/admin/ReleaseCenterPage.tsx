import React, { useEffect, useState } from "react";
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
import { SchemaForm } from "@/components/admin/SchemaForm";
import { ReleaseDiffAndPublishCard } from "@/components/admin/release/ReleaseDiffAndPublishCard";
import { ReleaseHistoryCards } from "@/components/admin/release/ReleaseHistoryCards";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { FeedbackBanner } from "@/components/common/FeedbackBanner";
import { useFeedback } from "@/hooks/useFeedback";

type ConfigTab = "strategy" | "profiles" | "universe";

export const ReleaseCenterPage: React.FC = () => {
  const qc = useQueryClient();
  const [activeTab, setActiveTab] = useState<ConfigTab>("strategy");
  const [selectedProfile, setSelectedProfile] = useState<string>("aggressive");
  const [strategyLocal, setStrategyLocal] = useState<Record<string, unknown>>({});
  const [profilesLocal, setProfilesLocal] = useState<Record<string, Record<string, unknown>>>({});
  const [universeLocal, setUniverseLocal] = useState<Record<string, unknown>>({});
  const [dirty, setDirty] = useState(false);

  const [publishNote, setPublishNote] = useState("");
  const [rollbackNote, setRollbackNote] = useState("");
  const { feedback, showSuccess, showError, clearFeedback } = useFeedback();
  const [confirmAction, setConfirmAction] = useState<
    | { kind: "reset_draft" }
    | { kind: "rollback"; releaseId: number; versionTag: string }
    | null
  >(null);

  const schemaQuery = useQuery({
    queryKey: ["admin-config-schema"],
    queryFn: ({ signal }) => fetchAdminConfigSchema(signal),
  });

  const draftQuery = useQuery({
    queryKey: ["admin-draft"],
    queryFn: ({ signal }) => fetchAdminDraft(signal),
  });

  const diffQuery = useQuery({
    queryKey: ["admin-draft-diff"],
    queryFn: ({ signal }) => fetchAdminDraftDiff(signal),
  });

  const releasesQuery = useQuery({
    queryKey: ["admin-releases"],
    queryFn: ({ signal }) => fetchAdminReleases(signal),
  });

  const auditQuery = useQuery({
    queryKey: ["admin-release-audit"],
    queryFn: ({ signal }) => fetchAdminReleaseAudit(signal),
  });

  useEffect(() => {
    if (draftQuery.data) {
      setStrategyLocal({ ...(draftQuery.data.strategy_json ?? {}) });
      const rawProfiles = (draftQuery.data.profiles_json ?? {}) as Record<
        string,
        Record<string, unknown>
      >;
      setProfilesLocal(rawProfiles);
      const profileKeys = Object.keys(rawProfiles);
      if (profileKeys.length > 0 && !rawProfiles[selectedProfile]) {
        setSelectedProfile(profileKeys[0]);
      }
      setUniverseLocal({ ...(draftQuery.data.universe_spec_json ?? {}) });
      setDirty(false);
    }
  }, [draftQuery.data]);

  useEffect(() => {
    if (!dirty) return;
    const handleBeforeUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", handleBeforeUnload);
    return () => window.removeEventListener("beforeunload", handleBeforeUnload);
  }, [dirty]);

  const invalidateAll = () => {
    void qc.invalidateQueries({ queryKey: ["admin-draft"] });
    void qc.invalidateQueries({ queryKey: ["admin-draft-diff"] });
    void qc.invalidateQueries({ queryKey: ["admin-releases"] });
    void qc.invalidateQueries({ queryKey: ["admin-release-audit"] });
    void qc.invalidateQueries({ queryKey: ["admin-health"] });
  };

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
        showError(
          new Error(`保存冲突 (409)：${err.detail}，请点击「重新加载草稿」同步最新版本。`)
        );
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

  const schema = schemaQuery.data;
  const draft = draftQuery.data;
  const profileKeys = Object.keys(profilesLocal);

  return (
    <div className="space-y-6">
      <FeedbackBanner feedback={feedback} onDismiss={clearFeedback} />
      <ConfirmDialog
        open={Boolean(confirmAction)}
        title={
          confirmAction?.kind === "rollback"
            ? `确认回滚至 ${confirmAction.versionTag}`
            : "确认重置草稿配置"
        }
        description={
          confirmAction?.kind === "rollback"
            ? `确认将生产版本一键回滚至 ${confirmAction.versionTag} (#${confirmAction.releaseId}) 吗？\n\n回滚后脱池持仓将自动进入保护态。`
            : "确认将草稿配置重置为当前生产版本吗？所有未发布的草稿参数与股票池修改都将被覆盖。"
        }
        confirmLabel={confirmAction?.kind === "rollback" ? "确认回滚" : "确认重置"}
        tone="danger"
        pending={resetDraftMut.isPending || rollbackMut.isPending}
        onCancel={() => setConfirmAction(null)}
        onConfirm={() => {
          if (!confirmAction) return;
          const action = confirmAction;
          setConfirmAction(null);
          if (action.kind === "reset_draft") {
            resetDraftMut.mutate();
          } else {
            rollbackMut.mutate(action.releaseId);
          }
        }}
      />

      {/* Draft Parameter Editor */}
      <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-base font-bold text-slate-900">草稿参数编辑器</h2>
            <p className="text-xs text-slate-500">
              所有修改仅保存在草稿（修订号 r{draft?.revision ?? "-"}），不会影响正在运行的生产决策，直到显式点击「发布到生产」。
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => {
                void draftQuery.refetch();
                void diffQuery.refetch();
              }}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              重新加载草稿
            </button>
            <button
              type="button"
              disabled={resetDraftMut.isPending}
              onClick={() => setConfirmAction({ kind: "reset_draft" })}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
            >
              重置为生产版本
            </button>
            <button
              type="button"
              disabled={saveDraftMut.isPending || !dirty}
              onClick={() => saveDraftMut.mutate()}
              className="rounded-lg bg-slate-900 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-40"
            >
              {saveDraftMut.isPending ? "保存中..." : "保存草稿"}
            </button>
          </div>
        </div>

        <div className="mb-4 flex gap-2 border-b border-slate-100 pb-2">
          {(
            [
              ["strategy", "策略与因子"],
              ["profiles", "风控档位"],
              ["universe", "标的池过滤规则"],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              onClick={() => setActiveTab(key)}
              className={`rounded-lg px-3 py-1.5 text-xs font-medium ${
                activeTab === key
                  ? "bg-slate-900 text-white"
                  : "bg-slate-100 text-slate-700 hover:bg-slate-200"
              }`}
            >
              {label}
            </button>
          ))}
        </div>

        {schema && activeTab === "strategy" && (
          <SchemaForm
            jsonSchema={schema.sections.strategy?.json_schema}
            groups={schema.ui_schema.strategy?.groups ?? []}
            value={strategyLocal}
            onChange={(next) => {
              setStrategyLocal(next);
              setDirty(true);
            }}
          />
        )}

        {schema && activeTab === "profiles" && (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-xs font-medium text-slate-600">选择编辑档位：</span>
              {profileKeys.map((pk) => (
                <button
                  key={pk}
                  type="button"
                  onClick={() => setSelectedProfile(pk)}
                  className={`rounded-md border px-2.5 py-1 text-xs font-medium ${
                    selectedProfile === pk
                      ? "border-slate-900 bg-slate-900 text-white"
                      : "border-slate-300 bg-white text-slate-700"
                  }`}
                >
                  {pk}
                </button>
              ))}
            </div>
            {profilesLocal[selectedProfile] && (
              <SchemaForm
                jsonSchema={schema.sections.risk_profile?.json_schema}
                groups={schema.ui_schema.risk_profile?.groups ?? []}
                value={profilesLocal[selectedProfile]}
                onChange={(next) => {
                  setProfilesLocal({ ...profilesLocal, [selectedProfile]: next });
                  setDirty(true);
                }}
              />
            )}
          </div>
        )}

        {schema && activeTab === "universe" && (
          <SchemaForm
            jsonSchema={schema.sections.universe?.json_schema}
            groups={schema.ui_schema.universe?.groups ?? []}
            value={universeLocal}
            onChange={(next) => {
              setUniverseLocal(next);
              setDirty(true);
            }}
          />
        )}
      </section>

      <ReleaseDiffAndPublishCard
        diff={diffQuery.data}
        dirty={dirty}
        publishNote={publishNote}
        onPublishNoteChange={setPublishNote}
        publishPending={publishMut.isPending}
        onPublish={() => publishMut.mutate()}
      />

      <ReleaseHistoryCards
        releases={releasesQuery.data ?? []}
        auditEntries={auditQuery.data ?? []}
        rollbackNote={rollbackNote}
        onRollbackNoteChange={setRollbackNote}
        rollbackPending={rollbackMut.isPending}
        onRequestRollback={(releaseId, versionTag) =>
          setConfirmAction({ kind: "rollback", releaseId, versionTag })
        }
      />
    </div>
  );
};
