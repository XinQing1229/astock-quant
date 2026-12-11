import React, { useEffect, useState } from "react";
import { useLocation } from "react-router-dom";
import { SchemaForm } from "@/components/admin/SchemaForm";
import { ReleaseDiffAndPublishCard } from "@/components/admin/release/ReleaseDiffAndPublishCard";
import { ReleaseHistoryCards } from "@/components/admin/release/ReleaseHistoryCards";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { FeedbackBanner } from "@/components/common/FeedbackBanner";
import { useFeedback } from "@/hooks/useFeedback";
import { useReleaseDraftWorkspace } from "@/hooks/useReleaseDraftWorkspace";

type ConfigTab = "strategy" | "profiles" | "universe";

export const ReleaseCenterPage: React.FC = () => {
  const location = useLocation();
  const [activeTab, setActiveTab] = useState<ConfigTab>("strategy");
  const { feedback, showSuccess, showError, clearFeedback } = useFeedback();
  const [confirmAction, setConfirmAction] = useState<
    { kind: "reset_draft" } | { kind: "rollback"; releaseId: number; versionTag: string } | null
  >(null);

  const ws = useReleaseDraftWorkspace({ showSuccess, showError });

  useEffect(() => {
    if (location.hash === "#release-diff") {
      const el = document.getElementById("release-diff");
      el?.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }, [location.hash]);

  return (
    <div className="space-y-5 pb-16">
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
        pending={ws.resetDraftMut.isPending || ws.rollbackMut.isPending}
        onCancel={() => setConfirmAction(null)}
        onConfirm={() => {
          if (!confirmAction) return;
          const action = confirmAction;
          setConfirmAction(null);
          if (action.kind === "reset_draft") {
            ws.resetDraftMut.mutate();
          } else {
            ws.rollbackMut.mutate(action.releaseId);
          }
        }}
      />

      {/* Draft Parameter Editor */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-base font-bold text-slate-900">草稿参数编辑器</h2>
              {ws.dirty && (
                <span className="inline-flex items-center gap-1 rounded bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-800 ring-1 ring-inset ring-amber-200">
                  <span className="h-1.5 w-1.5 rounded-full bg-amber-500" />
                  有未保存修改
                </span>
              )}
            </div>
            <p className="mt-0.5 text-xs text-slate-500">
              所有修改仅保存在草稿（修订号 r{ws.draft?.revision ?? "-"}
              ），不会影响正在运行的生产决策，直到显式点击「发布到生产」。
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={ws.reloadDraft}
              className="rounded-md border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-50"
            >
              重新加载草稿
            </button>
            <button
              type="button"
              disabled={ws.resetDraftMut.isPending}
              onClick={() => setConfirmAction({ kind: "reset_draft" })}
              className="rounded-md border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-50"
            >
              重置为生产版本
            </button>
            <button
              type="button"
              disabled={ws.saveDraftMut.isPending || !ws.dirty}
              onClick={() => ws.saveDraftMut.mutate()}
              className="rounded-md bg-slate-900 px-3.5 py-1.5 text-xs font-semibold text-white transition hover:bg-slate-800 disabled:opacity-40"
            >
              {ws.saveDraftMut.isPending ? "保存中..." : "保存草稿"}
            </button>
          </div>
        </div>

        <div className="mb-4 flex gap-1.5 border-b border-slate-200 pb-2.5">
          {(
            [
              ["strategy", "策略与因子", ws.strategyDiff.changed.size],
              ["profiles", "风控档位", ws.profileDiff.changed.size],
              ["universe", "标的池过滤规则", ws.universeDiff.changed.size],
            ] as const
          ).map(([key, label, changedCount]) => (
            <button
              key={key}
              type="button"
              onClick={() => setActiveTab(key)}
              className={`inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition ${
                activeTab === key
                  ? "bg-slate-900 text-white"
                  : "bg-slate-100 text-slate-700 hover:bg-slate-200"
              }`}
            >
              <span>{label}</span>
              {changedCount > 0 && (
                <span
                  className={`rounded-full px-1.5 py-0.2 font-mono text-[10px] font-semibold ${
                    activeTab === key
                      ? "bg-amber-400 text-slate-900"
                      : "bg-amber-100 text-amber-800"
                  }`}
                >
                  {changedCount}
                </span>
              )}
            </button>
          ))}
        </div>

        {!ws.schema && ws.schemaLoading && (
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {Array.from({ length: 6 }).map((_, i) => (
              <div key={i} className="h-14 animate-pulse rounded-lg bg-slate-100" />
            ))}
          </div>
        )}

        {ws.schema && activeTab === "strategy" && (
          <SchemaForm
            jsonSchema={ws.schema.sections.strategy?.json_schema}
            groups={ws.schema.ui_schema.strategy?.groups ?? []}
            value={ws.strategyLocal}
            changedFields={ws.strategyDiff.changed}
            baselineValues={ws.strategyDiff.base}
            onChange={ws.updateStrategy}
          />
        )}

        {ws.schema && activeTab === "profiles" && (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-xs font-medium text-slate-600">选择编辑档位：</span>
              {ws.profileKeys.map((pk) => (
                <button
                  key={pk}
                  type="button"
                  onClick={() => ws.setSelectedProfile(pk)}
                  className={`rounded-md border px-2.5 py-1 text-xs font-medium transition ${
                    ws.selectedProfile === pk
                      ? "border-slate-900 bg-slate-900 text-white"
                      : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"
                  }`}
                >
                  {pk}
                </button>
              ))}
            </div>
            {ws.profilesLocal[ws.selectedProfile] && (
              <SchemaForm
                jsonSchema={ws.schema.sections.risk_profile?.json_schema}
                groups={ws.schema.ui_schema.risk_profile?.groups ?? []}
                value={ws.profilesLocal[ws.selectedProfile]}
                changedFields={ws.profileDiff.changed}
                baselineValues={ws.profileDiff.base}
                onChange={ws.updateSelectedProfile}
              />
            )}
          </div>
        )}

        {ws.schema && activeTab === "universe" && (
          <SchemaForm
            jsonSchema={ws.schema.sections.universe?.json_schema}
            groups={ws.schema.ui_schema.universe?.groups ?? []}
            value={ws.universeLocal}
            changedFields={ws.universeDiff.changed}
            baselineValues={ws.universeDiff.base}
            onChange={ws.updateUniverse}
          />
        )}
      </section>

      <ReleaseDiffAndPublishCard
        diff={ws.diff}
        dirty={ws.dirty}
        publishNote={ws.publishNote}
        onPublishNoteChange={ws.setPublishNote}
        publishPending={ws.publishMut.isPending}
        onPublish={() => ws.publishMut.mutate()}
      />

      <ReleaseHistoryCards
        releases={ws.releases}
        auditEntries={ws.auditEntries}
        rollbackNote={ws.rollbackNote}
        onRollbackNoteChange={ws.setRollbackNote}
        rollbackPending={ws.rollbackMut.isPending}
        onRequestRollback={(releaseId, versionTag) =>
          setConfirmAction({ kind: "rollback", releaseId, versionTag })
        }
      />

      {/* Sticky Save Bar when local form edits are unsaved */}
      {ws.dirty && (
        <div className="fixed bottom-4 left-1/2 z-40 flex w-[calc(100%-2rem)] max-w-2xl -translate-x-1/2 items-center justify-between gap-3 rounded-lg border border-amber-300 bg-slate-900 px-4 py-2.5 text-xs text-white shadow-xl">
          <div className="flex items-center gap-2">
            <span className="h-2 w-2 rounded-full bg-amber-400" />
            <span>当前表单存在未保存的参数修改</span>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={ws.discardLocalEdits}
              className="rounded-md border border-white/20 px-2.5 py-1 text-xs text-white/80 transition hover:bg-white/10 hover:text-white"
            >
              放弃修改
            </button>
            <button
              type="button"
              disabled={ws.saveDraftMut.isPending}
              onClick={() => ws.saveDraftMut.mutate()}
              className="rounded-md bg-amber-400 px-3 py-1 text-xs font-semibold text-slate-900 transition hover:bg-amber-300 disabled:opacity-50"
            >
              {ws.saveDraftMut.isPending ? "保存中..." : "立即保存草稿"}
            </button>
          </div>
        </div>
      )}
    </div>
  );
};
