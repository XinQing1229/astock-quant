import React, { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  type AccountType,
  fetchAdminAccountCashflows,
  fetchAdminAccountPendingCA,
  fetchAdminAccountSummary,
  fetchAdminAccountTrades,
  resetAdminAccount,
} from "@/api/client";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { FeedbackBanner } from "@/components/common/FeedbackBanner";
import { LedgerHistoryTables, LedgerPositionsTable } from "@/components/admin/LedgerTables";
import { LedgerActionForms } from "@/components/admin/ledger/LedgerActionForms";
import { useFeedback } from "@/hooks/useFeedback";

export const LedgerPage: React.FC = () => {
  const qc = useQueryClient();
  const [account, setAccount] = useState<AccountType>("paper");
  const { feedback, showSuccess, showError, clearFeedback } = useFeedback();
  const [pendingResetCap, setPendingResetCap] = useState<string | null>(null);

  const summaryQuery = useQuery({
    queryKey: ["admin-account-summary", account],
    queryFn: () => fetchAdminAccountSummary(account),
  });

  const tradesQuery = useQuery({
    queryKey: ["admin-account-trades", account],
    queryFn: () => fetchAdminAccountTrades(account, 100),
  });

  const cashflowsQuery = useQuery({
    queryKey: ["admin-account-cashflows", account],
    queryFn: () => fetchAdminAccountCashflows(account, 100),
  });

  const pendingCaQuery = useQuery({
    queryKey: ["admin-account-pending-ca", account],
    queryFn: () => fetchAdminAccountPendingCA(account),
  });

  const refreshAccount = () => {
    void qc.invalidateQueries({ queryKey: ["admin-account-summary", account] });
    void qc.invalidateQueries({ queryKey: ["admin-account-trades", account] });
    void qc.invalidateQueries({ queryKey: ["admin-account-cashflows", account] });
    void qc.invalidateQueries({ queryKey: ["admin-account-pending-ca", account] });
  };

  const resetMut = useMutation({
    mutationFn: (cap: string) =>
      resetAdminAccount(account, cap ? parseFloat(cap) : undefined),
    onSuccess: () => {
      showSuccess(`已重置 ${account} 账户（已自动创建重置前滚动备份）。`);
      refreshAccount();
    },
    onError: (err) => showError(err, "重置失败"),
  });

  const summary = summaryQuery.data?.summary;
  const hardStops = summaryQuery.data?.hard_stops ?? {};

  return (
    <div className="space-y-6">
      <FeedbackBanner feedback={feedback} onDismiss={clearFeedback} />
      <ConfirmDialog
        open={pendingResetCap !== null}
        title={`高危操作确认：重置 ${account === "live" ? "实盘 (LIVE)" : "模拟盘 (PAPER)"} 账户`}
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

      {/* Account Switcher & Summary */}
      <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <h2 className="text-base font-bold text-slate-900">双账本运维中心</h2>
            {(["paper", "live"] as const).map((a) => (
              <button
                key={a}
                type="button"
                onClick={() => setAccount(a)}
                className={`rounded-lg px-3 py-1 text-xs font-semibold ${
                  account === a
                    ? "bg-slate-900 text-white"
                    : "border border-slate-300 bg-white text-slate-700"
                }`}
              >
                {a === "paper" ? "模拟盘 (paper)" : "实盘 (live)"}
              </button>
            ))}
          </div>
        </div>

        {summary && (
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
            <div className="rounded-lg bg-slate-50 p-3">
              <div className="text-[11px] text-slate-500">总权益</div>
              <div className="mt-1 font-mono text-sm font-bold">
                ¥{summary.total_equity.toLocaleString("zh-CN", { minimumFractionDigits: 2 })}
              </div>
            </div>
            <div className="rounded-lg bg-slate-50 p-3">
              <div className="text-[11px] text-slate-500">可用现金</div>
              <div className="mt-1 font-mono text-sm font-bold">
                ¥{summary.cash.toLocaleString("zh-CN", { minimumFractionDigits: 2 })}
              </div>
            </div>
            <div className="rounded-lg bg-slate-50 p-3">
              <div className="text-[11px] text-slate-500">持仓市值 / 仓位</div>
              <div className="mt-1 font-mono text-sm font-bold">
                ¥{summary.market_value.toLocaleString("zh-CN", { minimumFractionDigits: 0 })} (
                {(summary.position_ratio * 100).toFixed(1)}%)
              </div>
            </div>
            <div className="rounded-lg bg-slate-50 p-3">
              <div className="text-[11px] text-slate-500">累计盈亏</div>
              <div
                className={`mt-1 font-mono text-sm font-bold ${
                  summary.total_pnl >= 0 ? "text-red-600" : "text-emerald-600"
                }`}
              >
                {summary.total_pnl >= 0 ? "+" : ""}
                ¥{summary.total_pnl.toFixed(2)} ({(summary.total_pnl_pct * 100).toFixed(2)}%)
              </div>
            </div>
            <div className="rounded-lg bg-slate-50 p-3">
              <div className="text-[11px] text-slate-500">单位净值</div>
              <div className="mt-1 font-mono text-sm font-bold">{summary.unit_nav.toFixed(4)}</div>
            </div>
          </div>
        )}
      </section>

      <LedgerPositionsTable positions={summary?.positions ?? []} hardStops={hardStops} />

      <LedgerActionForms
        account={account}
        fees={summaryQuery.data?.fees}
        pendingCa={pendingCaQuery.data ?? []}
        resetPending={resetMut.isPending}
        onSuccess={(msg) => {
          showSuccess(msg);
          refreshAccount();
        }}
        onError={(err, fallback) => showError(err, fallback)}
        onRequestReset={(cap) => setPendingResetCap(cap)}
      />

      <LedgerHistoryTables
        trades={tradesQuery.data ?? []}
        cashflows={cashflowsQuery.data ?? []}
      />
    </div>
  );
};
