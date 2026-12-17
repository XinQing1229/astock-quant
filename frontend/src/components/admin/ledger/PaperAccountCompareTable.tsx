import React, { useState } from "react";
import { Archive, ArchiveRestore, Check, Lock, Pencil, Trash2, X } from "lucide-react";
import {
  DEFAULT_PAPER_ACCOUNT_ID,
  updateAdminAccountConfig,
  type AccountMeta,
  type AccountType,
  type AutoFillMode,
  type PaperAccountComparisonRow,
  type ReleaseMeta,
  type StrategyLineSummary,
} from "@/api/client";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { AUTO_FILL_OPTIONS, SENTINEL_GLOBAL, SENTINEL_LATEST } from "./paperAccountConstants";

interface PaperAccountCompareTableProps {
  paperAccounts: AccountMeta[];
  compareByAccount: Map<string, PaperAccountComparisonRow>;
  strategies: StrategyLineSummary[];
  releasesByStrategy: Map<string, ReleaseMeta[]>;
  activeAccount: AccountType;
  updating: boolean;
  onSelectAccount: (next: AccountType) => void;
  onUpdateConfig: (
    account: string,
    payload: Parameters<typeof updateAdminAccountConfig>[1]
  ) => void;
  onRequestDelete: (account: AccountMeta) => void;
}

export const PaperAccountCompareTable: React.FC<PaperAccountCompareTableProps> = ({
  paperAccounts,
  compareByAccount,
  strategies,
  releasesByStrategy,
  activeAccount,
  updating,
  onSelectAccount,
  onUpdateConfig,
  onRequestDelete,
}) => {
  const [editingAccount, setEditingAccount] = useState<string | null>(null);
  const [editingLabel, setEditingLabel] = useState("");

  const startRename = (acct: AccountMeta) => {
    setEditingAccount(acct.account);
    setEditingLabel(acct.label);
  };

  const cancelRename = () => {
    setEditingAccount(null);
    setEditingLabel("");
  };

  const commitRename = (acct: AccountMeta) => {
    const trimmed = editingLabel.trim();
    if (trimmed && trimmed !== acct.label) {
      onUpdateConfig(acct.account, { label: trimmed });
    }
    setEditingAccount(null);
    setEditingLabel("");
  };

  return (
    <div className="overflow-x-auto rounded-lg border border-slate-200">
      <table className="w-full text-left text-xs">
        <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-medium text-slate-500">
          <tr>
            <th className="px-3 py-2.5">模拟盘</th>
            <th className="px-3 py-2.5">绑定策略线</th>
            <th className="px-3 py-2.5">版本绑定</th>
            <th className="px-3 py-2.5">自动入账</th>
            <th className="px-3 py-2.5 text-right">单位净值 / 收益</th>
            <th className="px-3 py-2.5 text-right">最大回撤</th>
            <th className="px-3 py-2.5 text-right">验证天数 / 成交</th>
            <th className="px-3 py-2.5 text-right">操作</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100">
          {paperAccounts.map((acct) => {
            const cmp = compareByAccount.get(acct.account);
            const isSelected = activeAccount === acct.account;
            const isArchived = acct.status === "archived";
            const isBuiltin = acct.account === DEFAULT_PAPER_ACCOUNT_ID;
            const effStrategyKey = acct.strategy_key || acct.resolved_strategy_key || "";
            const strategyReleases = effStrategyKey
              ? (releasesByStrategy.get(effStrategyKey) ?? [])
              : [];
            const isReleaseLocked = acct.release_id != null;
            const lockedInList =
              isReleaseLocked && strategyReleases.some((r) => r.release_id === acct.release_id);
            return (
              <tr
                key={acct.account}
                data-testid={`paper-row-${acct.account}`}
                className={isSelected ? "bg-slate-50/90" : "hover:bg-slate-50/60"}
              >
                <td className="px-3 py-2.5">
                  <div className="flex items-center gap-1.5">
                    {editingAccount === acct.account ? (
                      <div className="flex items-center gap-1">
                        <input
                          type="text"
                          value={editingLabel}
                          autoFocus
                          disabled={updating}
                          aria-label={`重命名 ${acct.account}`}
                          onChange={(e) => setEditingLabel(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") {
                              e.preventDefault();
                              commitRename(acct);
                            } else if (e.key === "Escape") {
                              cancelRename();
                            }
                          }}
                          className="w-36 rounded border border-slate-300 bg-white px-1.5 py-0.5 text-xs font-medium text-slate-900 focus:border-slate-900 focus:outline-none"
                        />
                        <button
                          type="button"
                          title="保存名称"
                          disabled={updating}
                          onClick={() => commitRename(acct)}
                          className="cursor-pointer rounded p-0.5 text-emerald-600 hover:bg-emerald-50"
                        >
                          <Check className="h-3.5 w-3.5" />
                        </button>
                        <button
                          type="button"
                          title="取消"
                          onClick={cancelRename}
                          className="cursor-pointer rounded p-0.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
                        >
                          <X className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    ) : (
                      <>
                        <button
                          type="button"
                          onClick={() => onSelectAccount(acct.account)}
                          className="cursor-pointer font-semibold text-slate-900 hover:underline"
                        >
                          {acct.label}
                        </button>
                        <button
                          type="button"
                          title="重命名模拟盘"
                          disabled={updating}
                          onClick={() => startRename(acct)}
                          className="cursor-pointer rounded p-0.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
                        >
                          <Pencil className="h-3 w-3" />
                        </button>
                      </>
                    )}
                    {isSelected && (
                      <span className="rounded bg-slate-900 px-1.5 py-0.5 text-[10px] font-medium text-white">
                        当前
                      </span>
                    )}
                    {isArchived && (
                      <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-medium text-amber-800">
                        已归档
                      </span>
                    )}
                  </div>
                  <div className="mt-0.5 flex items-center gap-1.5 font-mono text-[11px] text-slate-400">
                    <span>{acct.account}</span>
                    {isReleaseLocked ? (
                      <span className="inline-flex items-center gap-0.5 rounded bg-indigo-50 px-1.5 py-0.5 text-[10px] font-medium text-indigo-700">
                        <Lock className="h-2.5 w-2.5" />
                        {acct.resolved_version_tag || `#${acct.release_id}`}
                      </span>
                    ) : acct.resolved_version_tag ? (
                      <span>· {acct.resolved_version_tag}</span>
                    ) : null}
                  </div>
                </td>

                <td className="px-3 py-2.5">
                  <Select
                    value={acct.strategy_key ?? SENTINEL_GLOBAL}
                    disabled={updating}
                    onValueChange={(val) =>
                      onUpdateConfig(
                        acct.account,
                        val !== SENTINEL_GLOBAL
                          ? { strategy_key: val, clear_release_id: true }
                          : { clear_strategy_key: true, clear_release_id: true }
                      )
                    }
                  >
                    <SelectTrigger
                      size="sm"
                      aria-label={`${acct.account} 绑定策略`}
                      className="w-[220px]"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value={SENTINEL_GLOBAL}>
                        跟随全局 ({acct.resolved_strategy_key || "默认"})
                      </SelectItem>
                      {strategies.map((s) => {
                        const versionSuffix =
                          s.active_version_tag && !s.label.includes(s.active_version_tag)
                            ? ` (${s.active_version_tag})`
                            : "";
                        return (
                          <SelectItem key={s.strategy_key} value={s.strategy_key}>
                            {s.label}
                            {versionSuffix}
                          </SelectItem>
                        );
                      })}
                    </SelectContent>
                  </Select>
                </td>

                <td className="px-3 py-2.5">
                  <Select
                    value={isReleaseLocked ? String(acct.release_id) : SENTINEL_LATEST}
                    disabled={updating}
                    onValueChange={(val) => {
                      if (val === SENTINEL_LATEST) {
                        onUpdateConfig(acct.account, { clear_release_id: true });
                      } else {
                        const rid = Number(val);
                        onUpdateConfig(acct.account, {
                          release_id: rid,
                          ...(effStrategyKey ? { strategy_key: effStrategyKey } : {}),
                        });
                      }
                    }}
                  >
                    <SelectTrigger
                      size="sm"
                      aria-label={`${acct.account} 版本绑定`}
                      data-testid={`release-select-${acct.account}`}
                      className="w-[196px]"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value={SENTINEL_LATEST}>
                        跟随最新 ({acct.resolved_version_tag || "active"})
                      </SelectItem>
                      {isReleaseLocked && !lockedInList && (
                        <SelectItem value={String(acct.release_id)}>
                          锁定 {acct.resolved_version_tag || `#${acct.release_id}`} (#
                          {acct.release_id})
                        </SelectItem>
                      )}
                      {strategyReleases.map((rel) => (
                        <SelectItem key={rel.release_id} value={String(rel.release_id)}>
                          锁定 {rel.version_tag} (#{rel.release_id}){rel.is_active ? " · 活跃" : ""}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </td>

                <td className="px-3 py-2.5">
                  <Select
                    value={acct.auto_fill_mode}
                    disabled={updating}
                    onValueChange={(val) =>
                      onUpdateConfig(acct.account, {
                        auto_fill_mode: val as AutoFillMode,
                      })
                    }
                  >
                    <SelectTrigger
                      size="sm"
                      aria-label={`${acct.account} 自动入账模式`}
                      data-testid={`autofill-select-${acct.account}`}
                      className="w-[208px]"
                    >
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
                </td>

                <td className="px-3 py-2.5 text-right font-mono">
                  <div className="font-semibold text-slate-900">
                    {(cmp?.unit_nav ?? 1).toFixed(4)}
                  </div>
                  <div
                    className={`text-[11px] ${
                      (cmp?.cum_return ?? 0) >= 0 ? "text-red-600" : "text-green-600"
                    }`}
                  >
                    {(cmp?.cum_return ?? 0) >= 0 ? "+" : ""}
                    {((cmp?.cum_return ?? 0) * 100).toFixed(2)}%
                  </div>
                </td>

                <td className="px-3 py-2.5 text-right font-mono text-slate-700">
                  {((cmp?.max_drawdown ?? 0) * 100).toFixed(2)}%
                </td>

                <td className="px-3 py-2.5 text-right font-mono text-slate-700">
                  {cmp?.soak_days ?? 0} 天 / {cmp?.trade_count ?? 0} 笔
                </td>

                <td className="px-3 py-2.5 text-right">
                  <div className="inline-flex items-center gap-1.5">
                    {!isSelected && (
                      <button
                        type="button"
                        onClick={() => onSelectAccount(acct.account)}
                        className="cursor-pointer rounded border border-slate-200 bg-white px-2 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-50"
                      >
                        查看
                      </button>
                    )}
                    <button
                      type="button"
                      title={isArchived ? "恢复活跃" : "归档（停止每日调度）"}
                      onClick={() =>
                        onUpdateConfig(acct.account, {
                          status: isArchived ? "active" : "archived",
                        })
                      }
                      className="cursor-pointer rounded border border-slate-200 bg-white p-1 text-slate-500 hover:bg-slate-50 hover:text-slate-900"
                    >
                      {isArchived ? (
                        <ArchiveRestore className="h-3.5 w-3.5" />
                      ) : (
                        <Archive className="h-3.5 w-3.5" />
                      )}
                    </button>
                    {!isBuiltin && (
                      <button
                        type="button"
                        title="删除模拟盘"
                        onClick={() => onRequestDelete(acct)}
                        className="cursor-pointer rounded border border-red-200 bg-white p-1 text-red-600 hover:bg-red-50"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </div>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
};
