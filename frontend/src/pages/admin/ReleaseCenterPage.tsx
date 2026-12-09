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
} from "../../api/client";
import { SchemaForm } from "../../components/admin/SchemaForm";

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
  const [feedback, setFeedback] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

  const schemaQuery = useQuery({
    queryKey: ["admin-config-schema"],
    queryFn: fetchAdminConfigSchema,
  });

  const draftQuery = useQuery({
    queryKey: ["admin-draft"],
    queryFn: fetchAdminDraft,
  });

  const diffQuery = useQuery({
    queryKey: ["admin-draft-diff"],
    queryFn: fetchAdminDraftDiff,
  });

  const releasesQuery = useQuery({
    queryKey: ["admin-releases"],
    queryFn: fetchAdminReleases,
  });

  const auditQuery = useQuery({
    queryKey: ["admin-release-audit"],
    queryFn: fetchAdminReleaseAudit,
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
      setFeedback({ kind: "ok", text: `草稿已保存（当前修订号 r${saved.revision}）。` });
      setDirty(false);
      invalidateAll();
    },
    onError: (err) => {
      const msg =
        err instanceof ApiError && err.status === 409
          ? `保存冲突 (409)：${err.detail}，请点击「重新加载草稿」同步最新版本。`
          : err instanceof Error
            ? err.message
            : "保存失败";
      setFeedback({ kind: "err", text: msg });
    },
  });

  const resetDraftMut = useMutation({
    mutationFn: resetAdminDraft,
    onSuccess: () => {
      setFeedback({ kind: "ok", text: "草稿已重置为当前生产版本。" });
      setDirty(false);
      invalidateAll();
    },
    onError: (err) => {
      setFeedback({ kind: "err", text: err instanceof Error ? err.message : "重置失败" });
    },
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
      setFeedback({
        kind: "ok",
        text: `已正式发布新生产版本 ${rel.version_tag}（#${rel.release_id}），前台决策将在下次刷新时生效。`,
      });
      invalidateAll();
    },
    onError: (err) => {
      setFeedback({ kind: "err", text: err instanceof Error ? err.message : "发布失败" });
    },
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
      setFeedback({
        kind: "ok",
        text: `已 O(1) 回滚生产指针至 ${rel.version_tag}（#${rel.release_id}）。任何脱池持仓将自动进入风控保护态。`,
      });
      invalidateAll();
    },
    onError: (err) => {
      setFeedback({ kind: "err", text: err instanceof Error ? err.message : "回滚失败" });
    },
  });

  const schema = schemaQuery.data;
  const diff = diffQuery.data;
  const draft = draftQuery.data;
  const profileKeys = Object.keys(profilesLocal);

  return (
    <div className="space-y-6">
      {feedback && (
        <div
          role="status"
          className={`flex items-center justify-between rounded-xl border px-4 py-3 text-sm ${
            feedback.kind === "ok"
              ? "border-emerald-200 bg-emerald-50 text-emerald-800"
              : "border-red-200 bg-red-50 text-red-700"
          }`}
        >
          <span>{feedback.text}</span>
          <button
            type="button"
            onClick={() => setFeedback(null)}
            className="text-xs underline opacity-75 hover:opacity-100"
          >
            关闭
          </button>
        </div>
      )}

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
              onClick={() => resetDraftMut.mutate()}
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
                  setProfilesLocal({
                    ...profilesLocal,
                    [selectedProfile]: next,
                  });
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

      {/* Diff & Publish Gate */}
      <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-base font-bold text-slate-900">
              草稿 vs 当前生产 ({diff?.active_version_tag ?? "-"}) 结构化差异
            </h2>
            <p className="text-xs text-slate-500">
              共检测到 <strong className="text-slate-900">{diff?.total_changes ?? 0}</strong> 项差异
              {diff &&
                ((diff.universe_added ?? []).length > 0 ||
                  (diff.universe_removed ?? []).length > 0) && (
                  <span>
                    {" "}
                    · 标的池新增 {(diff.universe_added ?? []).length} 只 / 移除{" "}
                    {(diff.universe_removed ?? []).length} 只
                  </span>
                )}
            </p>
          </div>
        </div>

        {diff && (diff.protected_holdings_warning ?? []).length > 0 && (
          <div className="mb-3 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-900">
            <strong>脱池持仓保护提醒：</strong>当前持仓标的{" "}
            <span className="font-mono">
              {(diff.protected_holdings_warning ?? []).join(", ")}
            </span>{" "}
            不在新草稿股票池中。发布后它们将自动进入「保护态」（仅监控硬止损/移动止盈与退出，禁止开仓或加仓）。
          </div>
        )}

        {diff && (diff.items ?? []).length > 0 ? (
          <div className="mb-4 max-h-64 overflow-auto rounded-lg border border-slate-200">
            <table className="w-full text-left text-xs">
              <thead className="bg-slate-50 text-slate-600">
                <tr>
                  <th className="px-3 py-2">分组</th>
                  <th className="px-3 py-2">字段路径</th>
                  <th className="px-3 py-2">变更类型</th>
                  <th className="px-3 py-2">旧值（生产）</th>
                  <th className="px-3 py-2">新值（草稿）</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {(diff.items ?? []).map((item, idx) => (
                  <tr key={`${item.section}-${item.path}-${idx}`}>
                    <td className="px-3 py-1.5 font-mono text-slate-500">{item.section}</td>
                    <td className="px-3 py-1.5 font-mono font-medium text-slate-900">
                      {item.path}
                    </td>
                    <td className="px-3 py-1.5">
                      <span
                        className={`rounded px-1.5 py-0.5 text-[11px] font-semibold ${
                          item.change_type === "added"
                            ? "bg-red-50 text-red-700"
                            : item.change_type === "removed"
                              ? "bg-emerald-50 text-emerald-700"
                              : "bg-amber-50 text-amber-700"
                        }`}
                      >
                        {item.change_type}
                      </span>
                    </td>
                    <td className="px-3 py-1.5 font-mono text-slate-500">
                      {JSON.stringify(item.old_value)}
                    </td>
                    <td className="px-3 py-1.5 font-mono font-semibold text-slate-900">
                      {JSON.stringify(item.new_value)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="mb-4 text-xs text-slate-500">当前草稿与生产版本完全一致，无未发布变更。</p>
        )}

        <div className="flex flex-wrap items-center gap-3">
          <input
            type="text"
            aria-label="发布变更说明"
            placeholder="必填：填写本次发布变更说明（例如：收紧硬止损至 6%，剔除非防御 ETF）"
            value={publishNote}
            onChange={(e) => setPublishNote(e.target.value)}
            className="min-w-[280px] flex-1 rounded-lg border border-slate-300 px-3 py-2 text-xs"
          />
          <button
            type="button"
            disabled={
              publishMut.isPending ||
              dirty ||
              !publishNote.trim() ||
              (diff?.total_changes ?? 0) === 0
            }
            onClick={() => publishMut.mutate()}
            className="rounded-lg bg-red-600 px-4 py-2 text-xs font-semibold text-white hover:bg-red-700 disabled:opacity-40"
          >
            {publishMut.isPending ? "发布中..." : "发布到生产"}
          </button>
        </div>
        {dirty && (
          <p className="mt-1.5 text-[11px] text-amber-700">
            检测到表单有未保存修改，请先点击「保存草稿」后再执行发布。
          </p>
        )}
      </section>

      {/* Release History & One-Click O(1) Rollback */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          <div className="mb-3 flex items-center justify-between">
            <h2 className="text-base font-bold text-slate-900">历史版本与一键回滚</h2>
            <input
              type="text"
              placeholder="可选：回滚原因备注"
              value={rollbackNote}
              onChange={(e) => setRollbackNote(e.target.value)}
              className="w-44 rounded-lg border border-slate-300 px-2.5 py-1 text-xs"
            />
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 text-slate-500">
                <tr>
                  <th className="py-2 pr-3">版本</th>
                  <th className="py-2 pr-3">标的数</th>
                  <th className="py-2 pr-3">发布说明</th>
                  <th className="py-2 pr-3">发布时间</th>
                  <th className="py-2 text-right">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {(releasesQuery.data ?? []).map((rel) => (
                  <tr key={rel.release_id}>
                    <td className="py-2 pr-3 font-mono font-semibold">
                      {rel.version_tag}{" "}
                      {rel.is_active && (
                        <span className="ml-1 rounded bg-emerald-100 px-1.5 py-0.5 text-[10px] text-emerald-800">
                          ACTIVE
                        </span>
                      )}
                    </td>
                    <td className="py-2 pr-3 font-mono">{rel.universe_count}</td>
                    <td className="py-2 pr-3 text-slate-700">{rel.note || "-"}</td>
                    <td className="py-2 pr-3 font-mono text-slate-500">
                      {rel.created_at ? rel.created_at.slice(0, 19).replace("T", " ") : "-"}
                    </td>
                    <td className="py-2 text-right">
                      {!rel.is_active && (
                        <button
                          type="button"
                          disabled={rollbackMut.isPending}
                          onClick={() => rollbackMut.mutate(rel.release_id)}
                          className="rounded border border-slate-300 px-2 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100"
                        >
                          回滚到此版
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>

        <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          <h2 className="mb-3 text-base font-bold text-slate-900">发布与回滚审计日志</h2>
          <div className="max-h-72 overflow-y-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 text-slate-500">
                <tr>
                  <th className="py-2 pr-2">动作</th>
                  <th className="py-2 pr-2">版本流转</th>
                  <th className="py-2 pr-2">说明</th>
                  <th className="py-2">时间</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {(auditQuery.data ?? []).map((entry, i) => (
                  <tr key={entry.audit_id ?? i}>
                    <td className="py-2 pr-2">
                      <span
                        className={`rounded px-1.5 py-0.5 text-[11px] font-semibold ${
                          entry.action === "rollback"
                            ? "bg-amber-100 text-amber-800"
                            : "bg-emerald-100 text-emerald-800"
                        }`}
                      >
                        {entry.action}
                      </span>
                    </td>
                    <td className="py-2 pr-2 font-mono text-slate-700">
                      {entry.from_release_id ? `v${entry.from_release_id}` : "init"} → v
                      {entry.to_release_id}
                    </td>
                    <td className="py-2 pr-2 text-slate-700">{entry.note || "-"}</td>
                    <td className="py-2 font-mono text-slate-500">
                      {entry.created_at ? entry.created_at.slice(0, 19).replace("T", " ") : "-"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      </div>
    </div>
  );
};
