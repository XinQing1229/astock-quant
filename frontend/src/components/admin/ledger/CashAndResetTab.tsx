import React, { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
import { type AccountType, adjustAdminAccountCash, recordAdminAccountCashflow } from "@/api/client";
import { todayCnIso } from "@/lib/format";

interface CashAndResetTabProps {
  account: AccountType;
  accountSuffix: string;
  resetPending: boolean;
  onSuccess: (message: string) => void;
  onError: (err: unknown, fallback: string) => void;
  onRequestReset: (initialCapital: string) => void;
}

export const CashAndResetTab: React.FC<CashAndResetTabProps> = ({
  account,
  accountSuffix,
  resetPending,
  onSuccess,
  onError,
  onRequestReset,
}) => {
  const isLive = account === "live";
  const [cfDate, setCfDate] = useState(() => todayCnIso());
  const [cfAmount, setCfAmount] = useState("");
  const [cfNote, setCfNote] = useState("");
  const [adjCash, setAdjCash] = useState("");
  const [resetCap, setResetCap] = useState("");

  const cashflowMut = useMutation({
    mutationFn: () =>
      recordAdminAccountCashflow(account, {
        flow_date: cfDate,
        amount: parseFloat(cfAmount),
        note: cfNote.trim(),
      }),
    onSuccess: () => {
      setCfAmount("");
      setCfNote("");
      onSuccess("已记录出入金流水并更新账户份额净值。");
    },
    onError: (err) => onError(err, "记录失败"),
  });

  const adjustCashMut = useMutation({
    mutationFn: () =>
      adjustAdminAccountCash(account, {
        new_cash: parseFloat(adjCash),
      }),
    onSuccess: () => {
      setAdjCash("");
      onSuccess("已校准账户可用现金。");
    },
    onError: (err) => onError(err, "校准失败"),
  });

  return (
    <div className="space-y-4 text-xs">
      <div className="flex flex-wrap items-end gap-3">
        <label className="flex flex-col gap-1">
          <span className="text-slate-600">出入金日期</span>
          <input
            type="date"
            value={cfDate}
            onChange={(e) => setCfDate(e.target.value)}
            className="rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
          />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-slate-600">金额（正入金 / 负出金）</span>
          <input
            type="number"
            value={cfAmount}
            onChange={(e) => setCfAmount(e.target.value)}
            className="w-36 rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
          />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-slate-600">备注</span>
          <input
            type="text"
            value={cfNote}
            onChange={(e) => setCfNote(e.target.value)}
            className="w-40 rounded-md border border-slate-200 px-2.5 py-1.5 focus:border-slate-900 focus:outline-none"
          />
        </label>
        <button
          type="button"
          disabled={cashflowMut.isPending || !cfAmount}
          onClick={() => cashflowMut.mutate()}
          className="rounded-md bg-slate-900 px-3.5 py-1.5 font-semibold text-white transition hover:bg-slate-800 disabled:opacity-40"
        >
          记录出入金{accountSuffix}
        </button>
      </div>

      <div className="flex flex-wrap items-end gap-3 border-t border-slate-100 pt-3">
        <label className="flex flex-col gap-1">
          <span className="text-slate-600">直接校准可用现金 (元)</span>
          <input
            type="number"
            value={adjCash}
            onChange={(e) => setAdjCash(e.target.value)}
            className="w-40 rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
          />
        </label>
        <button
          type="button"
          disabled={adjustCashMut.isPending || !adjCash}
          onClick={() => adjustCashMut.mutate()}
          className="rounded-md border border-slate-200 bg-white px-3.5 py-1.5 font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-40"
        >
          校准现金{accountSuffix}
        </button>
      </div>

      {/* Isolated Danger Zone */}
      <div className="rounded-lg border border-dashed border-red-300 bg-red-50/50 p-3.5">
        <div className="mb-2 flex items-center gap-1.5 font-semibold text-red-800">
          <AlertTriangle className="h-3.5 w-3.5 text-red-600" />
          <span>高危操作区：清空并重置 {isLive ? "实盘 (live)" : "模拟盘 (paper)"} 账本</span>
        </div>
        <p className="mb-3 text-[11px] text-red-700/90">
          将清空当前账本的全部持仓与流水记录，重置前会自动生成滚动备份。
        </p>
        <div className="flex flex-wrap items-end gap-3">
          <label className="flex flex-col gap-1">
            <span className="text-red-900">重置初始资金 (可选)</span>
            <input
              type="number"
              placeholder="默认不变"
              value={resetCap}
              onChange={(e) => setResetCap(e.target.value)}
              className="w-36 rounded-md border border-red-200 bg-white px-2.5 py-1.5 font-mono focus:border-red-600 focus:outline-none"
            />
          </label>
          <button
            type="button"
            disabled={resetPending}
            onClick={() => onRequestReset(resetCap)}
            className="rounded-md bg-red-600 px-3.5 py-1.5 font-semibold text-white transition hover:bg-red-700 disabled:opacity-40"
          >
            重置 {account} 账户
          </button>
        </div>
      </div>
    </div>
  );
};
