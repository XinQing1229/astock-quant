import React, { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { type AccountType, type FeeConfig, updateAdminAccountFees } from "@/api/client";
import { getStrategyCapabilities } from "@/constants/strategyCapabilities";

const DEFAULT_FEES: FeeConfig = {
  stock_commission_rate: 0.00025,
  stock_min_commission: 5,
  stock_stamp_duty_rate: 0.0005,
  stock_transfer_fee_rate: 0.00001,
  etf_commission_rate: 0.0001,
  etf_min_commission: 5,
  etf_exempt_min5: false,
};

interface FeesConfigTabProps {
  account: AccountType;
  accountSuffix: string;
  isEtfRotation?: boolean;
  fees?: FeeConfig;
  onSuccess: (message: string) => void;
  onError: (err: unknown, fallback: string) => void;
}

export const FeesConfigTab: React.FC<FeesConfigTabProps> = ({
  account,
  accountSuffix,
  isEtfRotation = false,
  fees,
  onSuccess,
  onError,
}) => {
  const [draft, setDraft] = useState<{ sourceFees: FeeConfig | undefined; form: FeeConfig }>({
    sourceFees: fees,
    form: fees ?? DEFAULT_FEES,
  });

  const feesForm = draft.sourceFees === fees ? draft.form : (fees ?? DEFAULT_FEES);
  const updateForm = (next: FeeConfig) => setDraft({ sourceFees: fees, form: next });

  const defaultShowStockFees = getStrategyCapabilities(isEtfRotation).showStockFees;
  const [stockFeesToggle, setStockFeesToggle] = useState<{
    defaultOpen: boolean;
    open: boolean;
  }>({ defaultOpen: defaultShowStockFees, open: defaultShowStockFees });
  const stockFeesOpen =
    stockFeesToggle.defaultOpen === defaultShowStockFees
      ? stockFeesToggle.open
      : defaultShowStockFees;

  const feesMut = useMutation({
    mutationFn: () => updateAdminAccountFees(account, feesForm),
    onSuccess: () => onSuccess("账户费率配置已保存。"),
    onError: (err) => onError(err, "保存失败"),
  });

  return (
    <div className="space-y-3 text-xs">
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
        <label className="flex flex-col gap-1">
          <span className="text-slate-600">ETF 佣金率</span>
          <input
            type="number"
            step="0.00001"
            value={feesForm.etf_commission_rate ?? 0}
            onChange={(e) =>
              updateForm({
                ...feesForm,
                etf_commission_rate: parseFloat(e.target.value),
              })
            }
            className="rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
          />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-slate-600">
            ETF 最低佣金 (元){feesForm.etf_exempt_min5 ? " · 已免五" : ""}
          </span>
          <input
            type="number"
            step="0.5"
            min={0}
            disabled={Boolean(feesForm.etf_exempt_min5)}
            value={feesForm.etf_min_commission ?? 5}
            onChange={(e) =>
              updateForm({
                ...feesForm,
                etf_min_commission: parseFloat(e.target.value),
              })
            }
            className="rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none disabled:bg-slate-50 disabled:text-slate-400"
          />
        </label>
        <label className="flex items-center gap-2 pt-5">
          <input
            type="checkbox"
            checked={Boolean(feesForm.etf_exempt_min5)}
            onChange={(e) => updateForm({ ...feesForm, etf_exempt_min5: e.target.checked })}
            className="accent-slate-900"
          />
          <span>ETF 免五</span>
        </label>
      </div>

      <details
        open={stockFeesOpen}
        onToggle={(e) =>
          setStockFeesToggle({ defaultOpen: defaultShowStockFees, open: e.currentTarget.open })
        }
        className="rounded-md border border-slate-200/80 bg-slate-50/60 px-3 py-2"
      >
        <summary className="cursor-pointer select-none font-medium text-slate-600 hover:text-slate-900">
          股票历史费率（ETF 轮动免印花税，仅用于个股账户）
        </summary>
        <div className="mt-2.5 grid grid-cols-2 gap-3 sm:grid-cols-3">
          <label className="flex flex-col gap-1">
            <span className="text-slate-600">股票佣金率</span>
            <input
              type="number"
              step="0.00001"
              value={feesForm.stock_commission_rate ?? 0}
              onChange={(e) =>
                updateForm({
                  ...feesForm,
                  stock_commission_rate: parseFloat(e.target.value),
                })
              }
              className="rounded-md border border-slate-200 bg-white px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
            />
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-slate-600">股票最低佣金 (元)</span>
            <input
              type="number"
              step="0.5"
              value={feesForm.stock_min_commission ?? 0}
              onChange={(e) =>
                updateForm({
                  ...feesForm,
                  stock_min_commission: parseFloat(e.target.value),
                })
              }
              className="rounded-md border border-slate-200 bg-white px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
            />
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-slate-600">印花税率</span>
            <input
              type="number"
              step="0.0001"
              value={feesForm.stock_stamp_duty_rate ?? 0}
              onChange={(e) =>
                updateForm({
                  ...feesForm,
                  stock_stamp_duty_rate: parseFloat(e.target.value),
                })
              }
              className="rounded-md border border-slate-200 bg-white px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
            />
          </label>
        </div>
      </details>

      <button
        type="button"
        disabled={feesMut.isPending}
        onClick={() => feesMut.mutate()}
        className="rounded-md bg-slate-900 px-4 py-1.5 font-semibold text-white transition hover:bg-slate-800 disabled:opacity-40"
      >
        保存费率配置{accountSuffix}
      </button>
    </div>
  );
};
