import React, { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import {
  type AccountType,
  type CorporateAction,
  applyAdminManualCA,
  applyAdminPendingCA,
} from "@/api/client";
import { todayCnIso } from "@/lib/format";

interface CorporateActionTabProps {
  account: AccountType;
  accountSuffix: string;
  isEtfRotation?: boolean;
  pendingCa: CorporateAction[];
  onSuccess: (message: string) => void;
  onError: (err: unknown, fallback: string) => void;
}

export const CorporateActionTab: React.FC<CorporateActionTabProps> = ({
  account,
  accountSuffix,
  isEtfRotation = false,
  pendingCa,
  onSuccess,
  onError,
}) => {
  const perUnit = isEtfRotation ? "每份" : "每股";
  const [caCode, setCaCode] = useState("");
  const [caDiv, setCaDiv] = useState("0");
  const [caBonus, setCaBonus] = useState("0");
  const [caDate, setCaDate] = useState(() => todayCnIso());

  const applyPendingCaMut = useMutation({
    mutationFn: (req: { code: string; ex_date: string }) => applyAdminPendingCA(account, req),
    onSuccess: () => onSuccess("已应用待确认除权除息并更新持仓成本与现金。"),
    onError: (err) => onError(err, "应用失败"),
  });

  const manualCaMut = useMutation({
    mutationFn: () =>
      applyAdminManualCA(account, {
        code: caCode.trim(),
        cash_dividend_per_share: parseFloat(caDiv) || 0,
        bonus_shares_ratio: parseFloat(caBonus) || 0,
        trade_date: caDate,
        note: "",
      }),
    onSuccess: () => {
      setCaCode("");
      onSuccess("已应用手工除权除息校准。");
    },
    onError: (err) => onError(err, "校准失败"),
  });

  return (
    <div className="space-y-4 text-xs">
      {pendingCa.length > 0 && (
        <div>
          <div className="mb-2 font-semibold text-amber-800">待确认除权除息事件：</div>
          <div className="space-y-1.5">
            {pendingCa.map((ca) => (
              <div
                key={`${ca.code}-${ca.ex_date}`}
                className="flex items-center justify-between rounded-lg border border-amber-200 bg-amber-50 px-3 py-2"
              >
                <span>
                  <strong className="font-mono">{ca.code}</strong> ({ca.ex_date}) · {perUnit}分红 ¥
                  {ca.cash_dividend_per_share} / 送转 {ca.bonus_shares_ratio}
                </span>
                <button
                  type="button"
                  onClick={() => applyPendingCaMut.mutate({ code: ca.code, ex_date: ca.ex_date })}
                  className="rounded bg-amber-700 px-2.5 py-1 font-semibold text-white transition hover:bg-amber-800"
                >
                  一键同步账本
                </button>
              </div>
            ))}
          </div>
        </div>
      )}

      <div className="flex flex-wrap items-end gap-3">
        <label className="flex flex-col gap-1">
          <span className="text-slate-600">代码</span>
          <input
            type="text"
            value={caCode}
            onChange={(e) => setCaCode(e.target.value)}
            className="w-28 rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
          />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-slate-600">{perUnit}派息 (元)</span>
          <input
            type="number"
            step="0.001"
            value={caDiv}
            onChange={(e) => setCaDiv(e.target.value)}
            className="w-28 rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
          />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-slate-600">{perUnit}送转比例</span>
          <input
            type="number"
            step="0.01"
            value={caBonus}
            onChange={(e) => setCaBonus(e.target.value)}
            className="w-28 rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
          />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-slate-600">除权日期</span>
          <input
            type="date"
            value={caDate}
            onChange={(e) => setCaDate(e.target.value)}
            className="rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
          />
        </label>
        <button
          type="button"
          disabled={manualCaMut.isPending || !caCode.trim()}
          onClick={() => manualCaMut.mutate()}
          className="rounded-md bg-slate-900 px-3.5 py-1.5 font-semibold text-white transition hover:bg-slate-800 disabled:opacity-40"
        >
          手工除权校准{accountSuffix}
        </button>
      </div>
    </div>
  );
};
