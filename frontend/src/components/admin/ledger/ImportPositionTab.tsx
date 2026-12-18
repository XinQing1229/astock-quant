import React, { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { type AccountType, importAdminAccountPosition } from "@/api/client";
import { todayCnIso } from "@/lib/format";

interface ImportPositionTabProps {
  account: AccountType;
  accountSuffix: string;
  isEtfRotation?: boolean;
  onSuccess: (message: string) => void;
  onError: (err: unknown, fallback: string) => void;
}

export const ImportPositionTab: React.FC<ImportPositionTabProps> = ({
  account,
  accountSuffix,
  isEtfRotation = false,
  onSuccess,
  onError,
}) => {
  const unitLabel = isEtfRotation ? "份" : "股";
  const qtyLabel = isEtfRotation ? "份数" : "股数";
  const [impCode, setImpCode] = useState("");
  const [impName, setImpName] = useState("");
  const [impShares, setImpShares] = useState("100");
  const [impCost, setImpCost] = useState("");
  const [impDate, setImpDate] = useState(() => todayCnIso());

  const importMut = useMutation({
    mutationFn: () =>
      importAdminAccountPosition(account, {
        code: impCode.trim(),
        name: impName.trim(),
        shares: parseInt(impShares, 10),
        avg_cost: parseFloat(impCost),
        entry_date: impDate,
        entry_atr: 0,
      }),
    onSuccess: (pos) => {
      setImpCode("");
      setImpName("");
      setImpCost("");
      onSuccess(`已导入/覆盖持仓 ${pos.code}（${pos.total_shares}${unitLabel}）。`);
    },
    onError: (err) => onError(err, "导入失败"),
  });

  return (
    <div className="flex flex-wrap items-end gap-3 text-xs">
      <label className="flex flex-col gap-1">
        <span className="text-slate-600">代码</span>
        <input
          type="text"
          placeholder={isEtfRotation ? "510300" : "600519"}
          value={impCode}
          onChange={(e) => setImpCode(e.target.value)}
          className="w-28 rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
        />
      </label>
      <label className="flex flex-col gap-1">
        <span className="text-slate-600">名称</span>
        <input
          type="text"
          value={impName}
          onChange={(e) => setImpName(e.target.value)}
          className="w-28 rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
        />
      </label>
      <label className="flex flex-col gap-1">
        <span className="text-slate-600">{qtyLabel}</span>
        <input
          type="number"
          value={impShares}
          onChange={(e) => setImpShares(e.target.value)}
          className="w-24 rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
        />
      </label>
      <label className="flex flex-col gap-1">
        <span className="text-slate-600">成本价</span>
        <input
          type="number"
          step="0.001"
          value={impCost}
          onChange={(e) => setImpCost(e.target.value)}
          className="w-28 rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
        />
      </label>
      <label className="flex flex-col gap-1">
        <span className="text-slate-600">建仓日期</span>
        <input
          type="date"
          value={impDate}
          onChange={(e) => setImpDate(e.target.value)}
          className="rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
        />
      </label>
      <button
        type="button"
        disabled={importMut.isPending || !impCode.trim() || !impCost}
        onClick={() => importMut.mutate()}
        className="rounded-md bg-slate-900 px-4 py-1.5 font-semibold text-white transition hover:bg-slate-800 disabled:opacity-40"
      >
        导入持仓{accountSuffix}
      </button>
    </div>
  );
};
