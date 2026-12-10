import React, { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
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
  const isLive = account === "live";

  return (
    <div className="space-y-5">
      <FeedbackBanner feedback={feedback} onDismiss={clearFeedback} />
      <ConfirmDialog
        open={pendingResetCap !== null}
        title={`高危操作确认：重置 ${isLive ? "实盘 (LIVE)" : "模拟盘 (PAPER)"} 账户`}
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

      {/* Live Account High-Contrast Isolation Banner */}
      {isLive && (
        <div
          role="alert"
          className="flex items-center gap-2.5 rounded-lg border border-red-200 border-l-4 border-l-red-600 bg-red-50/90 px-4 py-2.5 text-xs text-red-900"
        >
          <AlertTriangle className="h-4 w-4 shrink-0 text-red-600" />
          <span>
            <strong>当前正在管理 LIVE 实盘账本：</strong>
            所有手动录单、持仓导入、现金校准与账户重置操作将直接生效于实盘决策与止损基线，请仔细核对后再提交。
          </span>
        </div>
      )}

      {/* Account Switcher & Summary */}
      <section
        className={`rounded-lg border bg-white p-5 ${
          isLive ? "border-red-200" : "border-slate-200"
        }`}
      >
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-base font-bold text-slate-900">双账本运维中心</h2>
            <div className="inline-flex rounded-md border border-slate-200 bg-slate-100 p-0.5 text-xs">
              <button
                type="button"
                onClick={() => setAccount("paper")}
                className={`rounded px-3 py-1 font-semibold transition ${
                  !isLive
                    ? "bg-slate-900 text-white"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                模拟盘 (paper)
              </button>
              <button
                type="button"
                onClick={() => setAccount("live")}
                className={`rounded px-3 py-1 font-semibold transition ${
                  isLive
                    ? "bg-red-600 text-white"
                    : "text-slate-600 hover:text-red-700"
                }`}
              >
                实盘 (live)
              </button>
            </div>
          </div>
          <span
            className={`rounded px-2 py-0.5 text-[11px] font-semibold ${
              isLive
                ? "bg-red-100 text-red-700 ring-1 ring-inset ring-red-200"
                : "bg-slate-100 text-slate-600"
            }`}
          >
            {isLive ? "LIVE 实盘模式" : "PAPER 模拟盘模式"}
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
                {summary.total_pnl >= 0 ? "+" : ""}
                ¥{summary.total_pnl.toFixed(2)} ({(summary.total_pnl_pct * 100).toFixed(2)}%)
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
