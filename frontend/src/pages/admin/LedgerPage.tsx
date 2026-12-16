import React, { useCallback, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  DEFAULT_PAPER_ACCOUNT_ID,
  PAPER_ACCOUNT_TYPE,
  type AccountMeta,
  type AccountType,
  fetchAdminAccountCashflows,
  fetchAdminAccountPendingCA,
  fetchAdminAccounts,
  fetchAdminAccountSummary,
  fetchAdminAccountTrades,
  resetAdminAccount,
} from "@/api/client";
import { invalidateAccountQueries, queryKeys } from "@/api/queryKeys";
import { normalizeAccountParam } from "@/lib/format";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { FeedbackBanner } from "@/components/common/FeedbackBanner";
import { LedgerHistoryTables, LedgerPositionsTable } from "@/components/admin/LedgerTables";
import { LedgerActionForms } from "@/components/admin/ledger/LedgerActionForms";
import { PaperAccountsManager } from "@/components/admin/ledger/PaperAccountsManager";
import { useFeedback } from "@/hooks/useFeedback";

const EMPTY_HARD_STOPS: Record<string, number | null | undefined> = {};

const DEFAULT_ACCOUNTS: AccountMeta[] = [
  {
    account: DEFAULT_PAPER_ACCOUNT_ID,
    label: "默认模拟盘",
    account_type: PAPER_ACCOUNT_TYPE,
    auto_fill_mode: "manual",
    status: "active",
    initial_capital: 100000,
    cash: 100000,
    total_shares: 100000,
  },
];

export const LedgerPage: React.FC = () => {
  const qc = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const account: AccountType = normalizeAccountParam(searchParams.get("account"));
  const setAccount = useCallback(
    (next: AccountType) => {
      setSearchParams({ account: next }, { replace: true });
    },
    [setSearchParams]
  );
  const { feedback, showSuccess, showError, clearFeedback } = useFeedback();
  const [pendingResetCap, setPendingResetCap] = useState<string | null>(null);

  const accountsQuery = useQuery({
    queryKey: queryKeys.admin.accounts,
    queryFn: ({ signal }) => fetchAdminAccounts(true, undefined, signal),
    staleTime: 15_000,
    retry: false,
  });

  const accounts = useMemo(
    () =>
      Array.isArray(accountsQuery.data) && accountsQuery.data.length > 0
        ? accountsQuery.data
        : DEFAULT_ACCOUNTS,
    [accountsQuery.data]
  );

  const currentMeta = useMemo(
    () => accounts.find((a) => a.account === account),
    [accounts, account]
  );

  const summaryQuery = useQuery({
    queryKey: queryKeys.admin.accountSummary(account),
    queryFn: ({ signal }) => fetchAdminAccountSummary(account, signal),
    placeholderData: keepPreviousData,
  });

  const tradesQuery = useQuery({
    queryKey: queryKeys.admin.accountTrades(account),
    queryFn: ({ signal }) => fetchAdminAccountTrades(account, 50, signal),
    placeholderData: keepPreviousData,
  });

  const cashflowsQuery = useQuery({
    queryKey: queryKeys.admin.accountCashflows(account),
    queryFn: ({ signal }) => fetchAdminAccountCashflows(account, 50, signal),
    placeholderData: keepPreviousData,
  });

  const pendingCaQuery = useQuery({
    queryKey: queryKeys.admin.accountPendingCa(account),
    queryFn: ({ signal }) => fetchAdminAccountPendingCA(account, signal),
    placeholderData: keepPreviousData,
  });

  const refreshAccount = useCallback(() => {
    void invalidateAccountQueries(qc, account);
  }, [qc, account]);

  const handleActionSuccess = useCallback(
    (msg: string) => {
      showSuccess(msg);
      refreshAccount();
    },
    [showSuccess, refreshAccount]
  );

  const handleActionError = useCallback(
    (err: unknown, fallback: string) => {
      showError(err, fallback);
    },
    [showError]
  );

  const handleRequestReset = useCallback((cap: string) => {
    setPendingResetCap(cap);
  }, []);

  const resetMut = useMutation({
    mutationFn: (cap: string) => resetAdminAccount(account, cap ? parseFloat(cap) : undefined),
    onSuccess: () => {
      showSuccess(`已重置 ${account} 账户（已自动创建重置前滚动备份）。`);
      refreshAccount();
    },
    onError: (err) => showError(err, "重置失败"),
  });

  const summary = summaryQuery.data?.summary;
  const hardStops = summaryQuery.data?.hard_stops ?? EMPTY_HARD_STOPS;
  const positions = useMemo(() => summary?.positions ?? [], [summary?.positions]);
  const pendingCa = useMemo(() => pendingCaQuery.data ?? [], [pendingCaQuery.data]);
  const trades = useMemo(() => tradesQuery.data ?? [], [tradesQuery.data]);
  const cashflows = useMemo(() => cashflowsQuery.data ?? [], [cashflowsQuery.data]);

  return (
    <div className="space-y-5">
      <FeedbackBanner feedback={feedback} onDismiss={clearFeedback} />
      <ConfirmDialog
        open={pendingResetCap !== null}
        title={`高危操作确认：重置 ${currentMeta?.label || account} (PAPER) 账户`}
        description={`重置将清空该账本当前持仓与流水${pendingResetCap ? `，并将初始资金设为 ¥${pendingResetCap}` : ""}（系统会自动创建重置前滚动备份）。`}
        confirmLabel="确认重置账户"
        tone="danger"
        pending={resetMut.isPending}
        onCancel={() => setPendingResetCap(null)}
        onConfirm={() => {
          const cap = pendingResetCap ?? "";
          setPendingResetCap(null);
          resetMut.mutate(cap);
        }}
      />

      {/* Multi-Paper Accounts & Auto-Fill Manager */}
      <PaperAccountsManager
        accounts={accounts}
        activeAccount={account}
        onSelectAccount={setAccount}
        onSuccess={showSuccess}
        onError={handleActionError}
      />

      {/* Account Switcher & Summary */}
      <section
        className={`rounded-lg border border-slate-200 bg-white p-5 transition-opacity ${
          summaryQuery.isPlaceholderData ? "opacity-70" : "opacity-100"
        }`}
      >
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-base font-bold text-slate-900">模拟盘账本运维中心</h2>
            <div className="inline-flex flex-wrap rounded-md border border-slate-200 bg-slate-100 p-0.5 text-xs">
              {accounts.map((item) => {
                const selected = item.account === account;
                return (
                  <button
                    key={item.account}
                    type="button"
                    onClick={() => setAccount(item.account)}
                    className={`cursor-pointer rounded px-3 py-1 font-semibold transition ${
                      selected
                        ? "bg-slate-900 text-white"
                        : "text-slate-600 hover:text-slate-900"
                    }`}
                  >
                    {item.account === "paper"
                      ? "模拟盘 (paper)"
                      : `${item.label} (${item.account})`}
                  </button>
                );
              })}
            </div>
          </div>
          <span className="rounded bg-slate-100 px-2 py-0.5 text-[11px] font-semibold text-slate-600">
            PAPER · {currentMeta?.label || account}
            {currentMeta?.resolved_version_tag &&
            !(currentMeta?.label || "").includes(currentMeta.resolved_version_tag)
              ? ` · ${currentMeta.resolved_version_tag}`
              : ""}
          </span>
        </div>

        {summary ? (
          <div className="grid grid-cols-2 divide-y divide-slate-200 overflow-hidden rounded-lg border border-slate-200 sm:grid-cols-5 sm:divide-x sm:divide-y-0">
            <div className="bg-slate-50/50 px-3.5 py-2.5">
              <div className="text-[11px] text-slate-500">总权益</div>
              <div className="mt-1 font-mono text-sm font-bold text-slate-900">
                ¥{summary.total_equity.toLocaleString("zh-CN", { minimumFractionDigits: 2 })}
              </div>
            </div>
            <div className="bg-slate-50/50 px-3.5 py-2.5">
              <div className="text-[11px] text-slate-500">可用现金</div>
              <div className="mt-1 font-mono text-sm font-bold text-slate-900">
                ¥{summary.cash.toLocaleString("zh-CN", { minimumFractionDigits: 2 })}
              </div>
            </div>
            <div className="bg-slate-50/50 px-3.5 py-2.5">
              <div className="text-[11px] text-slate-500">持仓市值 / 仓位</div>
              <div className="mt-1 font-mono text-sm font-bold text-slate-900">
                ¥{summary.market_value.toLocaleString("zh-CN", { minimumFractionDigits: 0 })} (
                {(summary.position_ratio * 100).toFixed(1)}%)
              </div>
            </div>
            <div className="bg-slate-50/50 px-3.5 py-2.5">
              <div className="text-[11px] text-slate-500">累计盈亏</div>
              <div
                className={`mt-1 font-mono text-sm font-bold ${
                  summary.total_pnl >= 0 ? "text-red-600" : "text-green-600"
                }`}
              >
                {summary.total_pnl >= 0 ? "+" : ""}¥{summary.total_pnl.toFixed(2)} (
                {(summary.total_pnl_pct * 100).toFixed(2)}%)
              </div>
            </div>
            <div className="bg-slate-50/50 px-3.5 py-2.5">
              <div className="text-[11px] text-slate-500">单位净值</div>
              <div className="mt-1 font-mono text-sm font-bold text-slate-900">
                {summary.unit_nav.toFixed(4)}
              </div>
            </div>
          </div>
        ) : (
          <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-5">
            {Array.from({ length: 5 }).map((_, i) => (
              <div key={i} className="h-[58px] animate-pulse rounded-lg bg-slate-100" />
            ))}
          </div>
        )}
      </section>

      <LedgerPositionsTable
        positions={positions}
        hardStops={hardStops}
        hideHardStop={currentMeta?.resolved_strategy_key === "etf_rotation"}
      />

      <LedgerActionForms
        account={account}
        fees={summaryQuery.data?.fees}
        pendingCa={pendingCa}
        resetPending={resetMut.isPending}
        onSuccess={handleActionSuccess}
        onError={handleActionError}
        onRequestReset={handleRequestReset}
      />

      <LedgerHistoryTables trades={trades} cashflows={cashflows} />
    </div>
  );
};
