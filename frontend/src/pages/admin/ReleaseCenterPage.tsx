import React, { useEffect, useState } from "react";
import { useLocation } from "react-router-dom";
import { SchemaForm } from "@/components/admin/SchemaForm";
import { ReleaseDiffAndPublishCard } from "@/components/admin/release/ReleaseDiffAndPublishCard";
import { ReleaseHistoryCards } from "@/components/admin/release/ReleaseHistoryCards";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { FeedbackBanner } from "@/components/common/FeedbackBanner";
import { useFeedback } from "@/hooks/useFeedback";
import { useReleaseDraftWorkspace } from "@/hooks/useReleaseDraftWorkspace";
import { isEtfRotationStrategy } from "@/constants/strategyCapabilities";

type ConfigTab = "strategy" | "profiles" | "universe";

export const ReleaseCenterPage: React.FC = () => {
  const location = useLocation();
  const [activeTab, setActiveTab] = useState<ConfigTab>("strategy");
  const { feedback, showSuccess, showError, clearFeedback } = useFeedback();
  const [confirmAction, setConfirmAction] = useState<
    | { kind: "reset_draft" }
    | { kind: "rollback"; releaseId: number; versionTag: string; note: string }
    | { kind: "activate_strategy"; strategyKey: string; label: string; versionTag: string }
    | { kind: "switch_strategy"; strategyKey: string; label: string }
    | null
  >(null);

  const ws = useReleaseDraftWorkspace({ showSuccess, showError });
  const { mutate: publishRelease } = ws.publishMut;

  const handlePublish = (note: string) => {
    publishRelease(note);
  };

  const handleRequestRollback = (releaseId: number, versionTag: string, note: string) => {
    setConfirmAction({ kind: "rollback", releaseId, versionTag, note });
  };

  const isEtfRotation = isEtfRotationStrategy(ws.selectedStrategyKey);
  const effectiveTab: ConfigTab = isEtfRotation ? "strategy" : activeTab;

  const strategyGroups =
    isEtfRotation && ws.schema?.ui_schema.etf_rotation?.groups?.length
      ? ws.schema.ui_schema.etf_rotation.groups
      : (ws.schema?.ui_schema.strategy?.groups ?? [])
          .map((g) => ({
            ...g,
            fields: g.fields.filter((f) => f !== "scoring_mode"),
          }))
          .filter((g) => g.fields.length > 0);

  const riskProfileGroups = ws.schema?.ui_schema.risk_profile?.groups ?? [];
  const universeGroups = ws.schema?.ui_schema.universe?.groups ?? [];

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
            : confirmAction?.kind === "activate_strategy"
              ? `确认切换生产策略至 ${confirmAction.strategyKey}`
              : confirmAction?.kind === "switch_strategy"
                ? `放弃未保存修改并切换至 ${confirmAction.strategyKey}`
                : "确认重置当前策略草稿"
        }
        description={
          confirmAction?.kind === "rollback"
            ? `确认将策略 ${ws.selectedStrategyKey} 的生效版本回滚至 ${confirmAction.versionTag} (#${confirmAction.releaseId}) 吗？\n\n若该策略为当前生产策略，脱池持仓将自动进入保护态。`
            : confirmAction?.kind === "activate_strategy"
              ? `确认将线上生产策略切换为「${confirmAction.label}」（${confirmAction.versionTag}）吗？\n\n切换后前台决策、交易信号与调仓建议将基于该策略的独立参数与标的池运行。`
              : confirmAction?.kind === "switch_strategy"
                ? `策略 ${ws.selectedStrategyKey} 当前表单存在未保存的参数修改。\n\n切换到「${confirmAction.label}」将丢弃这些未保存修改，是否继续？`
                : `确认将策略 ${ws.selectedStrategyKey} 的草稿重置为其最新生效版本吗？该策略下所有未发布的草稿修改都将被覆盖（不影响其他策略）。`
        }
        confirmLabel={
          confirmAction?.kind === "rollback"
            ? "确认回滚"
            : confirmAction?.kind === "activate_strategy"
              ? "确认设为生产策略"
              : confirmAction?.kind === "switch_strategy"
                ? "放弃修改并切换"
                : "确认重置"
        }
        tone={confirmAction?.kind === "activate_strategy" ? "default" : "danger"}
        pending={
          ws.resetDraftMut.isPending || ws.rollbackMut.isPending || ws.activateStrategyMut.isPending
        }
        onCancel={() => setConfirmAction(null)}
        onConfirm={() => {
          if (!confirmAction) return;
          const action = confirmAction;
          setConfirmAction(null);
          if (action.kind === "reset_draft") {
            ws.resetDraftMut.mutate();
          } else if (action.kind === "rollback") {
            ws.rollbackMut.mutate({ releaseId: action.releaseId, note: action.note });
          } else if (action.kind === "switch_strategy") {
            ws.selectStrategyKey(action.strategyKey, { force: true });
          } else {
            ws.activateStrategyMut.mutate(action.strategyKey);
          }
        }}
      />

      {/* Strategy Line Switcher — 4+4+4 12-Grid */}
      <section className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#e5e7eb] pb-4">
          <h1 className="text-lg font-semibold tracking-tight text-[#111317]">发布治理中心</h1>
          {ws.selectedStrategyLine && !ws.selectedStrategyLine.is_active_strategy && (
            <button
              type="button"
              disabled={ws.activateStrategyMut.isPending}
              onClick={() =>
                setConfirmAction({
                  kind: "activate_strategy",
                  strategyKey: ws.selectedStrategyLine!.strategy_key,
                  label: ws.selectedStrategyLine!.label,
                  versionTag: ws.selectedStrategyLine!.active_version_tag,
                })
              }
              className="h-8 rounded-md bg-[#111317] px-3 text-xs font-medium text-white transition hover:bg-[#262a33] disabled:opacity-50"
            >
              将 {ws.selectedStrategyLine.strategy_key} (
              {ws.selectedStrategyLine.active_version_tag}) 设为线上生产策略
            </button>
          )}
        </div>

        <div className="grid grid-cols-1 gap-4 md:grid-cols-12">
          {ws.strategies.map((s) => {
            const selected = s.strategy_key === ws.selectedStrategyKey;
            return (
              <button
                key={s.strategy_key}
                type="button"
                onClick={() => {
                  if (s.strategy_key === ws.selectedStrategyKey) return;
                  if (!ws.selectStrategyKey(s.strategy_key)) {
                    setConfirmAction({
                      kind: "switch_strategy",
                      strategyKey: s.strategy_key,
                      label: s.label,
                    });
                  }
                }}
                className={`flex flex-col justify-between rounded-lg border px-4 py-3.5 text-left transition md:col-span-4 ${
                  selected
                    ? "border-[#111317] bg-[#f7f7f8] text-[#111317]"
                    : "border-[#e5e7eb] bg-white text-[#111317] hover:border-[#d1d5db] hover:bg-[#f7f7f8]/60"
                }`}
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="truncate text-[13px] font-semibold">{s.label}</div>
                    <div className="mt-0.5 font-mono text-[11px] text-[#646a73]">
                      {s.strategy_key}
                    </div>
                  </div>
                  {s.is_active_strategy && (
                    <span className="inline-flex shrink-0 items-center gap-1.5 text-[11px] font-medium text-[#4b525c]">
                      <span className="h-1.5 w-1.5 rounded-full bg-green-600" />
                      当前生产
                    </span>
                  )}
                </div>
                <div className="mt-2.5 flex flex-wrap items-center gap-2 font-mono text-[11px] text-[#4b525c]">
                  <span>生效 {s.active_version_tag}</span>
                  <span className="text-[#d1d5db]">·</span>
                  <span>草稿 r{s.draft_revision}</span>
                  <span className="text-[#d1d5db]">·</span>
                  <span>标的 {s.universe_count}</span>
                  {s.draft_changes_count > 0 && (
                    <span className="rounded-full border border-amber-200 bg-amber-50 px-1.5 py-0.2 font-semibold text-amber-800">
                      待发布 {s.draft_changes_count}
                    </span>
                  )}
                </div>
              </button>
            );
          })}
        </div>
      </section>

      {/* Draft Parameter Editor */}
      <section className="rounded-lg border border-[#e5e7eb] bg-white p-5">
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-sm font-semibold tracking-tight text-[#111317]">草稿参数编辑器</h2>
            {ws.selectedStrategyKey && (
              <span className="font-mono text-xs text-[#646a73]">
                {ws.selectedStrategyKey} · r{ws.draft?.revision ?? "-"}
              </span>
            )}
            {ws.dirty && (
              <span className="inline-flex items-center gap-1.5 rounded border border-amber-200 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-800">
                <span className="h-1.5 w-1.5 rounded-full bg-amber-500" />
                有未保存修改
              </span>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={ws.reloadDraft}
              className="h-8 rounded-md border border-[#e5e7eb] bg-white px-3 text-xs font-medium text-[#111317] transition hover:border-[#d1d5db] hover:bg-[#f7f7f8]"
            >
              重新加载草稿
            </button>
            <button
              type="button"
              disabled={ws.resetDraftMut.isPending}
              onClick={() => setConfirmAction({ kind: "reset_draft" })}
              className="h-8 rounded-md border border-[#e5e7eb] bg-white px-3 text-xs font-medium text-[#111317] transition hover:border-[#d1d5db] hover:bg-[#f7f7f8] disabled:opacity-50"
            >
              重置为本策略生效版
            </button>
            <button
              type="button"
              disabled={ws.saveDraftMut.isPending || !ws.dirty}
              onClick={() => ws.saveDraftMut.mutate()}
              className="h-8 rounded-md bg-[#111317] px-3.5 text-xs font-medium text-white transition hover:bg-[#262a33] disabled:opacity-40"
            >
              {ws.saveDraftMut.isPending ? "保存中..." : "保存草稿"}
            </button>
          </div>
        </div>

        <div className="mb-4 flex flex-wrap items-center justify-between gap-2 border-b border-[#e5e7eb] pb-2.5">
          <div className="inline-flex rounded-md border border-[#eff0f3] bg-[#f7f7f8] p-0.5">
            {(isEtfRotation
              ? ([["strategy", "ETF 双引擎参数", ws.strategyDiff.changed.size]] as const)
              : ([
                  ["strategy", "策略与因子", ws.strategyDiff.changed.size],
                  ["profiles", "风控档位", ws.profileDiff.changed.size],
                  ["universe", "标的池过滤规则", ws.universeDiff.changed.size],
                ] as const)
            ).map(([key, label, changedCount]) => (
              <button
                key={key}
                type="button"
                onClick={() => setActiveTab(key)}
                className={`inline-flex items-center gap-1.5 rounded px-3 py-1 text-xs transition ${
                  effectiveTab === key
                    ? "bg-white font-semibold text-[#111317] shadow-[0_1px_2px_rgba(17,19,23,0.06)]"
                    : "font-medium text-[#4b525c] hover:text-[#111317]"
                }`}
              >
                <span>{label}</span>
                {changedCount > 0 && (
                  <span className="rounded-full border border-amber-200 bg-amber-50 px-1.5 py-0.2 font-mono text-[10px] font-semibold text-amber-800">
                    {changedCount}
                  </span>
                )}
              </button>
            ))}
          </div>
        </div>

        {isEtfRotation &&
          ws.schema &&
          effectiveTab === "strategy" &&
          (() => {
            const cw = Number(ws.strategyLocal.etf_core_weight ?? 0.75);
            const sw = Number(ws.strategyLocal.etf_satellite_weight ?? 0.25);
            const allocMode = String(ws.strategyLocal.etf_allocation_mode ?? "static");
            const sumPct = Math.round((cw + sw) * 1000) / 10;
            const presets = [
              { label: "75/25 (当前默认)", mode: "static", cw: 0.75, sw: 0.25 },
              { label: "70/30 (稳健)", mode: "static", cw: 0.7, sw: 0.3 },
              { label: "80/20 (高夏普)", mode: "static", cw: 0.8, sw: 0.2 },
              { label: "60/40 (v1.5经典)", mode: "static", cw: 0.6, sw: 0.4 },
              { label: "50/50", mode: "static", cw: 0.5, sw: 0.5 },
              { label: "动态 inv_vol", mode: "inv_vol", cw: 0.5, sw: 0.5 },
            ];
            return (
              <div className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-slate-50/70 px-3.5 py-2.5 text-xs">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="font-medium text-slate-700">快捷配比预设：</span>
                  {presets.map((p) => {
                    const active =
                      allocMode === p.mode &&
                      (p.mode === "inv_vol" ||
                        (Math.abs(cw - p.cw) < 1e-4 && Math.abs(sw - p.sw) < 1e-4));
                    return (
                      <button
                        key={p.label}
                        type="button"
                        onClick={() =>
                          ws.updateStrategy({
                            ...ws.strategyLocal,
                            etf_allocation_mode: p.mode,
                            etf_core_weight: p.cw,
                            etf_satellite_weight: p.sw,
                          })
                        }
                        className={`rounded-md border px-2 py-0.5 text-[11px] font-medium transition ${
                          active
                            ? "border-slate-900 bg-slate-900 text-white"
                            : "border-slate-200 bg-white text-slate-700 hover:border-slate-300"
                        }`}
                      >
                        {p.label}
                      </button>
                    );
                  })}
                </div>
                <div className="font-mono text-[11px]">
                  {allocMode === "inv_vol" ? (
                    <span className="rounded bg-blue-50 px-2 py-0.5 text-blue-700">
                      动态模式：按 {String(ws.strategyLocal.etf_dynamic_vol_window ?? 60)}{" "}
                      日波动率倒数自动定权
                    </span>
                  ) : (
                    <span
                      className={`rounded px-2 py-0.5 ${
                        Math.abs(sumPct - 100) < 0.1
                          ? "bg-emerald-50 text-emerald-700"
                          : "bg-amber-50 text-amber-800"
                      }`}
                    >
                      Core {(cw * 100).toFixed(0)}% + Satellite {(sw * 100).toFixed(0)}% ={" "}
                      {sumPct.toFixed(0)}%
                      {Math.abs(sumPct - 100) >= 0.1 ? "（执行时将自动归一化）" : ""}
                    </span>
                  )}
                </div>
              </div>
            );
          })()}

        {!ws.schema && ws.schemaLoading && (
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {Array.from({ length: 6 }).map((_, i) => (
              <div key={i} className="h-14 animate-pulse rounded-lg bg-slate-100" />
            ))}
          </div>
        )}

        {ws.schema && effectiveTab === "strategy" && (
          <SchemaForm
            jsonSchema={ws.schema.sections.strategy?.json_schema}
            groups={strategyGroups}
            value={ws.strategyLocal}
            changedFields={ws.strategyDiff.changed}
            baselineValues={ws.strategyDiff.base}
            onChange={ws.updateStrategy}
          />
        )}

        {ws.schema && effectiveTab === "profiles" && (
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
                groups={riskProfileGroups}
                value={ws.profilesLocal[ws.selectedProfile]}
                changedFields={ws.profileDiff.changed}
                baselineValues={ws.profileDiff.base}
                onChange={ws.updateSelectedProfile}
              />
            )}
          </div>
        )}

        {ws.schema && effectiveTab === "universe" && (
          <SchemaForm
            jsonSchema={ws.schema.sections.universe?.json_schema}
            groups={universeGroups}
            value={ws.universeLocal}
            changedFields={ws.universeDiff.changed}
            baselineValues={ws.universeDiff.base}
            onChange={ws.updateUniverse}
          />
        )}
      </section>

      <ReleaseDiffAndPublishCard
        strategyKey={ws.selectedStrategyKey}
        isActiveStrategy={Boolean(ws.selectedStrategyLine?.is_active_strategy)}
        diff={ws.diff}
        dirty={ws.dirty}
        resetToken={ws.publishResetToken}
        publishPending={ws.publishMut.isPending}
        onPublish={handlePublish}
      />

      <ReleaseHistoryCards
        releases={ws.releases}
        auditEntries={ws.auditEntries}
        resetToken={ws.rollbackResetToken}
        rollbackPending={ws.rollbackMut.isPending}
        onRequestRollback={handleRequestRollback}
      />

      {/* Sticky Save Bar when local form edits are unsaved */}
      {ws.dirty && (
        <div className="fixed bottom-4 left-1/2 z-40 flex w-[calc(100%-2rem)] max-w-2xl -translate-x-1/2 items-center justify-between gap-3 rounded-lg border border-amber-300 bg-slate-900 px-4 py-2.5 text-xs text-white shadow-xl">
          <div className="flex items-center gap-2">
            <span className="h-2 w-2 rounded-full bg-amber-400" />
            <span>策略 {ws.selectedStrategyKey} 表单存在未保存的参数修改</span>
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
