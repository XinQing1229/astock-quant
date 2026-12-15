import React, { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus } from "lucide-react";
import {
  DEFAULT_PAPER_ACCOUNT_ID,
  createAdminPaperAccount,
  deleteAdminPaperAccount,
  fetchAdminAccountsCompare,
  fetchAdminStrategies,
  fetchAllAdminReleases,
  isPaperAccountType,
  updateAdminAccountConfig,
  type AccountMeta,
  type AccountType,
  type PaperAccountComparisonRow,
  type ReleaseMeta,
} from "@/api/client";
import { queryKeys } from "@/api/queryKeys";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { PaperAccountCompareTable } from "./PaperAccountCompareTable";
import { PaperAccountCreateForm } from "./PaperAccountCreateForm";
import type { CreatePaperAccountPayload } from "./paperAccountConstants";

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

  const strategiesQuery = useQuery({
    queryKey: queryKeys.admin.strategies,
    queryFn: ({ signal }) => fetchAdminStrategies(signal),
    staleTime: 30_000,
    retry: false,
  });

  const allReleasesQuery = useQuery({
    queryKey: queryKeys.admin.allReleases,
    queryFn: ({ signal }) => fetchAllAdminReleases(signal, 200),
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
    mutationFn: (payload: CreatePaperAccountPayload) => createAdminPaperAccount(payload),
    onSuccess: async (created) => {
      await invalidateAll();
      setShowCreate(false);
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
        onSelectAccount(DEFAULT_PAPER_ACCOUNT_ID);
      }
      onSuccess(`已删除模拟盘 ${deletedAccount}。`);
    },
    onError: (err) => onError(err, "删除模拟盘失败"),
  });

  const paperAccounts = useMemo(
    () =>
      accounts.filter(
        (a) =>
          isPaperAccountType(a.account_type) &&
          (includeArchived || a.status === "active")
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

  const releasesByStrategy = useMemo(() => {
    const map = new Map<string, ReleaseMeta[]>();
    const list = Array.isArray(allReleasesQuery.data) ? allReleasesQuery.data : [];
    for (const rel of list) {
      const sk = rel.strategy_key || "";
      if (!sk) continue;
      const arr = map.get(sk);
      if (arr) {
        arr.push(rel);
      } else {
        map.set(sk, [rel]);
      }
    }
    return map;
  }, [allReleasesQuery.data]);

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
            为不同策略线或指定发布版本（release）独立建立模拟盘，支持锁定历史版本防止后续发版覆盖，并横向对比净值、回撤与验证天数。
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
        <PaperAccountCreateForm
          strategies={strategies}
          releasesByStrategy={releasesByStrategy}
          pending={createMut.isPending}
          onCancel={() => setShowCreate(false)}
          onSubmit={(payload) => createMut.mutateAsync(payload)}
        />
      )}

      <PaperAccountCompareTable
        paperAccounts={paperAccounts}
        compareByAccount={compareByAccount}
        strategies={strategies}
        releasesByStrategy={releasesByStrategy}
        activeAccount={activeAccount}
        updating={updateMut.isPending}
        onSelectAccount={onSelectAccount}
        onUpdateConfig={(account, payload) => updateMut.mutate({ account, payload })}
        onRequestDelete={setPendingDelete}
      />
    </section>
  );
};
