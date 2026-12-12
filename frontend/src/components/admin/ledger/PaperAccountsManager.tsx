import React, { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Archive, ArchiveRestore, Plus, Trash2 } from "lucide-react";
import {
  createAdminPaperAccount,
  deleteAdminPaperAccount,
  fetchAdminAccountsCompare,
  fetchAdminStrategies,
  updateAdminAccountConfig,
  type AccountMeta,
  type AccountType,
  type AutoFillMode,
  type PaperAccountComparisonRow,
} from "@/api/client";
import { queryKeys } from "@/api/queryKeys";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";

const SENTINEL_GLOBAL = "__global__";
const SENTINEL_DEFAULT = "__default__";

const AUTO_FILL_OPTIONS: Array<{ value: AutoFillMode; label: string }> = [
  { value: "manual", label: "手动确认" },
  { value: "preclose_ref", label: "尾盘参考价自动入账" },
  { value: "review_close", label: "盘后收盘价自动入账" },
];

const PROFILE_OPTIONS = [
  { value: "", label: "跟随策略默认" },
  { value: "conservative", label: "保守型 (conservative)" },
  { value: "balanced", label: "均衡型 (balanced)" },
  { value: "aggressive", label: "进取型 (aggressive)" },
];

interface PaperAccountsManagerProps {
  accounts: AccountMeta[];
  activeAccount: AccountType;
  onSelectAccount: (next: AccountType) => void;
  onSuccess: (msg: string) => void;
  onError: (err: unknown, fallback: string) => void;
}

export const PaperAccountsManager: React.FC<PaperAccountsManagerProps> = ({
  accounts,
  activeAccount,
  onSelectAccount,
  onSuccess,
  onError,
}) => {
  const qc = useQueryClient();
  const [showCreate, setShowCreate] = useState(false);
  const [includeArchived, setIncludeArchived] = useState(false);
  const [pendingDelete, setPendingDelete] = useState<AccountMeta | null>(null);

  // Create form state
  const [newAccountId, setNewAccountId] = useState("");
  const [newLabel, setNewLabel] = useState("");
  const [newCapital, setNewCapital] = useState("100000");
  const [newStrategyKey, setNewStrategyKey] = useState("");
  const [newProfileName, setNewProfileName] = useState("");
  const [newAutoFillMode, setNewAutoFillMode] = useState<AutoFillMode>("preclose_ref");

  const strategiesQuery = useQuery({
    queryKey: queryKeys.admin.strategies,
    queryFn: ({ signal }) => fetchAdminStrategies(signal),
    staleTime: 30_000,
    retry: false,
  });

  const compareQuery = useQuery({
    queryKey: queryKeys.admin.accountsCompare(includeArchived),
    queryFn: ({ signal }) => fetchAdminAccountsCompare(includeArchived, signal),
    staleTime: 15_000,
    retry: false,
  });

  const invalidateAll = async () => {
    await Promise.all([
      qc.invalidateQueries({ queryKey: queryKeys.admin.accounts }),
      qc.invalidateQueries({ queryKey: queryKeys.front.accounts }),
      qc.invalidateQueries({ queryKey: ["admin-accounts-compare"] }),
      qc.invalidateQueries({ queryKey: queryKeys.front.allDecisions }),
    ]);
  };

  const createMut = useMutation({
    mutationFn: () =>
      createAdminPaperAccount({
        account: newAccountId.trim().toLowerCase(),
        label: newLabel.trim() || newAccountId.trim(),
        initial_capital: parseFloat(newCapital) || 100000,
        strategy_key: newStrategyKey || null,
        profile_name: newProfileName || null,
        auto_fill_mode: newAutoFillMode,
      }),
    onSuccess: async (created) => {
      await invalidateAll();
      setShowCreate(false);
      setNewAccountId("");
      setNewLabel("");
      setNewCapital("100000");
      setNewStrategyKey("");
      setNewProfileName("");
      onSuccess(`已新建模拟盘「${created.label}」(${created.account})。`);
      onSelectAccount(created.account);
    },
    onError: (err) => onError(err, "新建模拟盘失败"),
  });

  const updateMut = useMutation({
    mutationFn: ({
      account,
      payload,
    }: {
      account: string;
      payload: Parameters<typeof updateAdminAccountConfig>[1];
    }) => updateAdminAccountConfig(account, payload),
    onSuccess: async (updated) => {
      await invalidateAll();
      onSuccess(`已更新模拟盘「${updated.label}」配置。`);
    },
    onError: (err) => onError(err, "更新模拟盘配置失败"),
  });

  const deleteMut = useMutation({
    mutationFn: (account: string) => deleteAdminPaperAccount(account),
    onSuccess: async (_res, deletedAccount) => {
      await invalidateAll();
      if (activeAccount === deletedAccount) {
        onSelectAccount("paper");
      }
      onSuccess(`已删除模拟盘 ${deletedAccount}。`);
    },
    onError: (err) => onError(err, "删除模拟盘失败"),
  });

  const paperAccounts = useMemo(
    () =>
      accounts.filter(
        (a) => a.account_type === "paper" && (includeArchived || a.status === "active")
      ),
    [accounts, includeArchived]
  );

  const compareByAccount = useMemo(() => {
    const map = new Map<string, PaperAccountComparisonRow>();
    const rows = Array.isArray(compareQuery.data) ? compareQuery.data : [];
    for (const row of rows) {
      map.set(row.account, row);
    }
    return map;
  }, [compareQuery.data]);

  const strategies = Array.isArray(strategiesQuery.data) ? strategiesQuery.data : [];

  const handleCreateSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!newAccountId.trim()) return;
    createMut.mutate();
  };

  return (
    <section
      data-testid="paper-accounts-manager"
      className="rounded-lg border border-slate-200 bg-white p-5 space-y-4"
    >
      <ConfirmDialog
        open={pendingDelete !== null}
        title={`删除模拟盘：${pendingDelete?.label || pendingDelete?.account || ""}`}
        description={`删除将永久移除模拟盘 ${pendingDelete?.account ?? ""} 的所有持仓、交易流水与净值记录，无法恢复。建议优先使用「归档」保留历史记录。`}
        confirmLabel="确认删除"
        tone="danger"
        pending={deleteMut.isPending}
        onCancel={() => setPendingDelete(null)}
        onConfirm={() => {
          const target = pendingDelete?.account;
          setPendingDelete(null);
          if (target) deleteMut.mutate(target);
        }}
      />

      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h3 className="text-sm font-bold text-slate-900">
            多模拟盘策略验证与自动入账管理
            <span className="ml-2 font-mono text-xs font-normal text-slate-500">
              {paperAccounts.length} 个模拟盘
            </span>
          </h3>
          <p className="mt-0.5 text-xs text-slate-500">
            为不同策略线独立建立模拟盘，可按账户开启尾盘参考价或盘后收盘价自动入账，并横向对比净值、回撤与验证天数。
          </p>
        </div>

        <div className="flex items-center gap-2">
          <label className="inline-flex cursor-pointer items-center gap-1.5 text-xs text-slate-600">
            <input
              type="checkbox"
              checked={includeArchived}
              onChange={(e) => setIncludeArchived(e.target.checked)}
              className="accent-slate-900"
            />
            显示已归档
          </label>
          <button
            type="button"
            data-testid="toggle-create-paper-btn"
            onClick={() => setShowCreate((v) => !v)}
            className="inline-flex cursor-pointer items-center gap-1.5 rounded-md bg-slate-900 px-3 py-1.5 text-xs font-medium text-white transition hover:bg-slate-800"
          >
            <Plus className="h-3.5 w-3.5" />
            {showCreate ? "收起表单" : "新建模拟盘"}
          </button>
        </div>
      </div>

      {showCreate && (
        <form
          onSubmit={handleCreateSubmit}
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
                placeholder="例如 paper_ml"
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
                placeholder="例如 ML 因子验证盘"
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

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <div className="space-y-1 text-xs">
              <span className="block font-medium text-slate-700">绑定策略线</span>
              <Select
                value={newStrategyKey || SENTINEL_GLOBAL}
                onValueChange={(v) => setNewStrategyKey(v === SENTINEL_GLOBAL ? "" : v)}
              >
                <SelectTrigger data-testid="new-paper-strategy-select">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={SENTINEL_GLOBAL}>跟随全局活跃策略</SelectItem>
                  {strategies.map((s) => (
                    <SelectItem key={s.strategy_key} value={s.strategy_key}>
                      {s.label} ({s.strategy_key} · {s.active_version_tag})
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>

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
              onClick={() => setShowCreate(false)}
              className="cursor-pointer rounded-md border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-50"
            >
              取消
            </button>
            <button
              type="submit"
              disabled={createMut.isPending || !newAccountId.trim()}
              data-testid="submit-create-paper-btn"
              className="cursor-pointer rounded-md bg-slate-900 px-3.5 py-1.5 text-xs font-medium text-white hover:bg-slate-800 disabled:opacity-50"
            >
              {createMut.isPending ? "创建中..." : "确认创建模拟盘"}
            </button>
          </div>
        </form>
      )}

      <div className="overflow-x-auto rounded-lg border border-slate-200">
        <table className="w-full text-left text-xs">
          <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-medium text-slate-500">
            <tr>
              <th className="px-3 py-2.5">模拟盘</th>
              <th className="px-3 py-2.5">绑定策略线</th>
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
              const isBuiltin = acct.account === "paper";
              return (
                <tr
                  key={acct.account}
                  data-testid={`paper-row-${acct.account}`}
                  className={isSelected ? "bg-slate-50/90" : "hover:bg-slate-50/60"}
                >
                  <td className="px-3 py-2.5">
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        onClick={() => onSelectAccount(acct.account)}
                        className="cursor-pointer font-semibold text-slate-900 hover:underline"
                      >
                        {acct.label}
                      </button>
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
                    <div className="mt-0.5 font-mono text-[11px] text-slate-400">
                      {acct.account}
                      {acct.resolved_version_tag ? ` · ${acct.resolved_version_tag}` : ""}
                    </div>
                  </td>

                  <td className="px-3 py-2.5">
                    <Select
                      value={acct.strategy_key ?? SENTINEL_GLOBAL}
                      disabled={updateMut.isPending}
                      onValueChange={(val) => {
                        updateMut.mutate({
                          account: acct.account,
                          payload:
                            val !== SENTINEL_GLOBAL
                              ? { strategy_key: val, clear_release_id: true }
                              : { clear_strategy_key: true, clear_release_id: true },
                        });
                      }}
                    >
                      <SelectTrigger
                        size="sm"
                        aria-label={`${acct.account} 绑定策略`}
                        className="w-[190px]"
                      >
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value={SENTINEL_GLOBAL}>
                          跟随全局 ({acct.resolved_strategy_key || "默认"})
                        </SelectItem>
                        {strategies.map((s) => (
                          <SelectItem key={s.strategy_key} value={s.strategy_key}>
                            {s.label} ({s.active_version_tag})
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </td>

                  <td className="px-3 py-2.5">
                    <Select
                      value={acct.auto_fill_mode}
                      disabled={updateMut.isPending}
                      onValueChange={(val) => {
                        updateMut.mutate({
                          account: acct.account,
                          payload: { auto_fill_mode: val as AutoFillMode },
                        });
                      }}
                    >
                      <SelectTrigger
                        size="sm"
                        aria-label={`${acct.account} 自动入账模式`}
                        data-testid={`autofill-select-${acct.account}`}
                        className="w-[168px]"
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
                          updateMut.mutate({
                            account: acct.account,
                            payload: { status: isArchived ? "active" : "archived" },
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
                          onClick={() => setPendingDelete(acct)}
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
    </section>
  );
};
