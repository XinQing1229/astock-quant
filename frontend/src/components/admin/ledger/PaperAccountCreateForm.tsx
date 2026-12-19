import React, { useMemo, useState } from "react";
import type { AutoFillMode, ReleaseMeta, StrategyLineSummary } from "@/api/client";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";

import {
  AUTO_FILL_OPTIONS,
  PROFILE_OPTIONS,
  SENTINEL_DEFAULT,
  SENTINEL_GLOBAL,
  SENTINEL_LATEST,
  type CreatePaperAccountPayload,
} from "./paperAccountConstants";
import { getStrategyCapabilities } from "@/constants/strategyCapabilities";

interface PaperAccountCreateFormProps {
  strategies: StrategyLineSummary[];
  releasesByStrategy: Map<string, ReleaseMeta[]>;
  pending: boolean;
  onCancel: () => void;
  onSubmit: (payload: CreatePaperAccountPayload) => Promise<unknown>;
}

export const PaperAccountCreateForm: React.FC<PaperAccountCreateFormProps> = ({
  strategies,
  releasesByStrategy,
  pending,
  onCancel,
  onSubmit,
}) => {
  const [newAccountId, setNewAccountId] = useState("");
  const [newLabel, setNewLabel] = useState("");
  const [newCapital, setNewCapital] = useState("100000");
  const [newStrategyKey, setNewStrategyKey] = useState("");
  const [newReleaseId, setNewReleaseId] = useState("");
  const [newProfileName, setNewProfileName] = useState("");
  const [newAutoFillMode, setNewAutoFillMode] = useState<AutoFillMode>("preclose_ref");

  const activeGlobalStrategyKey = useMemo(
    () => strategies.find((s) => s.is_active_strategy)?.strategy_key ?? "",
    [strategies]
  );
  const effectiveStrategyKey = newStrategyKey || activeGlobalStrategyKey;
  const { showRiskProfileField } = getStrategyCapabilities(effectiveStrategyKey);
  const availableReleases = useMemo(
    () => (effectiveStrategyKey ? (releasesByStrategy.get(effectiveStrategyKey) ?? []) : []),
    [effectiveStrategyKey, releasesByStrategy]
  );

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newAccountId.trim()) return;
    const parsedReleaseId = newReleaseId ? Number(newReleaseId) : null;
    try {
      await onSubmit({
        account: newAccountId.trim().toLowerCase(),
        label: newLabel.trim() || newAccountId.trim(),
        initial_capital: parseFloat(newCapital) || 100000,
        strategy_key: newStrategyKey || (parsedReleaseId ? effectiveStrategyKey || null : null),
        release_id: parsedReleaseId,
        profile_name: showRiskProfileField ? newProfileName || null : null,
        auto_fill_mode: newAutoFillMode,
      });
      setNewAccountId("");
      setNewLabel("");
      setNewCapital("100000");
      setNewStrategyKey("");
      setNewReleaseId("");
      setNewProfileName("");
    } catch {
      // Error feedback is handled by parent mutation onError
    }
  };

  return (
    <form
      onSubmit={handleSubmit}
      data-testid="create-paper-account-form"
      className="rounded-lg border border-slate-200 bg-slate-50/70 p-4 space-y-3"
    >
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
        <label className="block space-y-1 text-xs">
          <span className="font-medium text-slate-700">账户标识 (ID) *</span>
          <input
            type="text"
            required
            value={newAccountId}
            onChange={(e) => setNewAccountId(e.target.value)}
            placeholder="例如 paper_etf_v2"
            data-testid="new-paper-account-id"
            className="w-full rounded-md border border-slate-200 bg-white px-2.5 py-1.5 font-mono text-xs text-slate-900 focus:border-slate-900 focus:outline-none"
          />
        </label>
        <label className="block space-y-1 text-xs">
          <span className="font-medium text-slate-700">显示名称</span>
          <input
            type="text"
            value={newLabel}
            onChange={(e) => setNewLabel(e.target.value)}
            placeholder="例如 ETF 轮动模拟盘（版本号自动展示，无需手写）"
            data-testid="new-paper-account-label"
            className="w-full rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-slate-900 focus:outline-none"
          />
        </label>
        <label className="block space-y-1 text-xs">
          <span className="font-medium text-slate-700">初始资金 (¥)</span>
          <input
            type="number"
            min={1000}
            step={10000}
            value={newCapital}
            onChange={(e) => setNewCapital(e.target.value)}
            className="w-full rounded-md border border-slate-200 bg-white px-2.5 py-1.5 font-mono text-xs text-slate-900 focus:border-slate-900 focus:outline-none"
          />
        </label>
      </div>

      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <div className="space-y-1 text-xs">
          <span className="block font-medium text-slate-700">绑定策略线</span>
          <Select
            value={newStrategyKey || SENTINEL_GLOBAL}
            onValueChange={(v) => {
              setNewStrategyKey(v === SENTINEL_GLOBAL ? "" : v);
              setNewReleaseId("");
            }}
          >
            <SelectTrigger data-testid="new-paper-strategy-select">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={SENTINEL_GLOBAL}>跟随全局活跃策略</SelectItem>
              {strategies.map((s) => {
                const versionSuffix =
                  s.active_version_tag && !s.label.includes(s.active_version_tag)
                    ? ` · ${s.active_version_tag}`
                    : "";
                return (
                  <SelectItem key={s.strategy_key} value={s.strategy_key}>
                    {s.label} ({s.strategy_key}
                    {versionSuffix})
                  </SelectItem>
                );
              })}
            </SelectContent>
          </Select>
        </div>

        <div className="space-y-1 text-xs">
          <span className="block font-medium text-slate-700">版本锁定</span>
          <Select
            value={newReleaseId || SENTINEL_LATEST}
            onValueChange={(v) => setNewReleaseId(v === SENTINEL_LATEST ? "" : v)}
          >
            <SelectTrigger data-testid="new-paper-release-select">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={SENTINEL_LATEST}>跟随策略线最新</SelectItem>
              {availableReleases.map((rel) => (
                <SelectItem key={rel.release_id} value={String(rel.release_id)}>
                  锁定 {rel.version_tag} (#{rel.release_id}){rel.is_active ? " · 当前活跃" : ""}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>

        {showRiskProfileField && (
          <div className="space-y-1 text-xs">
            <span className="block font-medium text-slate-700">风险档位</span>
            <Select
              value={newProfileName || SENTINEL_DEFAULT}
              onValueChange={(v) => setNewProfileName(v === SENTINEL_DEFAULT ? "" : v)}
            >
              <SelectTrigger>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {PROFILE_OPTIONS.map((p) => (
                  <SelectItem key={p.value || SENTINEL_DEFAULT} value={p.value || SENTINEL_DEFAULT}>
                    {p.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
        )}

        <div className="space-y-1 text-xs">
          <span className="block font-medium text-slate-700">自动入账模式</span>
          <Select
            value={newAutoFillMode}
            onValueChange={(v) => setNewAutoFillMode(v as AutoFillMode)}
          >
            <SelectTrigger data-testid="new-paper-autofill-select">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {AUTO_FILL_OPTIONS.map((opt) => (
                <SelectItem key={opt.value} value={opt.value}>
                  {opt.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
      </div>

      <div className="flex justify-end gap-2 pt-1">
        <button
          type="button"
          onClick={onCancel}
          className="cursor-pointer rounded-md border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-50"
        >
          取消
        </button>
        <button
          type="submit"
          disabled={pending || !newAccountId.trim()}
          data-testid="submit-create-paper-btn"
          className="cursor-pointer rounded-md bg-slate-900 px-3.5 py-1.5 text-xs font-medium text-white hover:bg-slate-800 disabled:opacity-50"
        >
          {pending ? "创建中..." : "确认创建模拟盘"}
        </button>
      </div>
    </form>
  );
};
