import React, { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { type AccountType, recordAdminAccountTrade } from "@/api/client";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { todayCnIso } from "@/lib/format";

interface TradeEntryTabProps {
  account: AccountType;
  accountSuffix: string;
  isEtfRotation?: boolean;
  onSuccess: (message: string) => void;
  onError: (err: unknown, fallback: string) => void;
}

export const TradeEntryTab: React.FC<TradeEntryTabProps> = ({
  account,
  accountSuffix,
  isEtfRotation = false,
  onSuccess,
  onError,
}) => {
  const unitLabel = isEtfRotation ? "份" : "股";
  const qtyLabel = isEtfRotation ? "份数" : "股数";
  const [trDate, setTrDate] = useState(() => todayCnIso());
  const [trCode, setTrCode] = useState("");
  const [trSide, setTrSide] = useState<"BUY" | "SELL">("BUY");
  const [trShares, setTrShares] = useState("100");
  const [trPrice, setTrPrice] = useState("");
  const [trNote, setTrNote] = useState("");

  const parsedShares = parseInt(trShares, 10);
  const parsedPrice = parseFloat(trPrice);
  const tradeValidationError =
    trShares && (!Number.isFinite(parsedShares) || parsedShares <= 0)
      ? `${qtyLabel}必须为正整数`
      : trSide === "BUY" &&
          Number.isFinite(parsedShares) &&
          parsedShares > 0 &&
          parsedShares % 100 !== 0
        ? `买入${qtyLabel}须为 100 ${unitLabel}整数倍`
        : trPrice && (!Number.isFinite(parsedPrice) || parsedPrice <= 0)
          ? "成交价必须大于 0"
          : "";
  const estimatedNotional =
    Number.isFinite(parsedShares) &&
    parsedShares > 0 &&
    Number.isFinite(parsedPrice) &&
    parsedPrice > 0
      ? parsedShares * parsedPrice
      : 0;

  const tradeMut = useMutation({
    mutationFn: () =>
      recordAdminAccountTrade(account, {
        trade_date: trDate,
        code: trCode.trim(),
        side: trSide,
        shares: parsedShares,
        price: parsedPrice,
        name: "",
        entry_atr: 0,
        note: trNote.trim(),
        override_t1: false,
      }),
    onSuccess: (rec) => {
      setTrCode("");
      setTrPrice("");
      setTrNote("");
      onSuccess(
        `已记账：${rec.side} ${rec.code} ${rec.shares}${unitLabel} @ ¥${rec.price.toFixed(2)}`
      );
    },
    onError: (err) => onError(err, "记账失败"),
  });

  return (
    <div className="space-y-2.5 text-xs">
      <div className="flex flex-wrap items-end gap-3">
        <label className="flex flex-col gap-1">
          <span className="text-slate-600">日期</span>
          <input
            type="date"
            value={trDate}
            onChange={(e) => setTrDate(e.target.value)}
            className="rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
          />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-slate-600">代码</span>
          <input
            type="text"
            placeholder={isEtfRotation ? "510300" : "600519"}
            value={trCode}
            onChange={(e) => setTrCode(e.target.value)}
            className="w-28 rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
          />
        </label>
        <div className="flex flex-col gap-1">
          <span className="text-slate-600">方向</span>
          <Select value={trSide} onValueChange={(v) => setTrSide(v as "BUY" | "SELL")}>
            <SelectTrigger aria-label="交易方向" className="w-32">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="BUY">买入 (BUY)</SelectItem>
              <SelectItem value="SELL">卖出 (SELL)</SelectItem>
            </SelectContent>
          </Select>
        </div>
        <label className="flex flex-col gap-1">
          <span className="text-slate-600">{qtyLabel}</span>
          <input
            type="number"
            step={100}
            min={1}
            value={trShares}
            onChange={(e) => setTrShares(e.target.value)}
            className="w-24 rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
          />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-slate-600">成交价</span>
          <input
            type="number"
            step="0.001"
            min={0}
            value={trPrice}
            onChange={(e) => setTrPrice(e.target.value)}
            className="w-28 rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
          />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-slate-600">备注</span>
          <input
            type="text"
            value={trNote}
            onChange={(e) => setTrNote(e.target.value)}
            className="w-36 rounded-md border border-slate-200 px-2.5 py-1.5 focus:border-slate-900 focus:outline-none"
          />
        </label>
        <button
          type="button"
          disabled={
            tradeMut.isPending || !trCode.trim() || !trPrice || Boolean(tradeValidationError)
          }
          onClick={() => tradeMut.mutate()}
          className={`rounded-md px-4 py-1.5 font-semibold text-white transition disabled:opacity-40 ${
            trSide === "BUY" ? "bg-red-600 hover:bg-red-700" : "bg-green-600 hover:bg-green-700"
          }`}
        >
          提交记账{accountSuffix}
        </button>
      </div>
      <div className="flex flex-wrap items-center gap-4 text-[11px]">
        {estimatedNotional > 0 && (
          <span className="text-slate-500">
            预估成交金额：
            <strong className="font-mono text-slate-900">
              ¥
              {estimatedNotional.toLocaleString("zh-CN", {
                minimumFractionDigits: 2,
                maximumFractionDigits: 2,
              })}
            </strong>
          </span>
        )}
        {tradeValidationError && (
          <span role="alert" className="font-medium text-red-600">
            {tradeValidationError}
          </span>
        )}
      </div>
    </div>
  );
};
