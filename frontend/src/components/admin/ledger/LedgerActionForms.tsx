import React, { useState } from "react";
import type { AccountType, CorporateAction, FeeConfig } from "@/api/client";
import { CashAndResetTab } from "./CashAndResetTab";
import { CorporateActionTab } from "./CorporateActionTab";
import { FeesConfigTab } from "./FeesConfigTab";
import { ImportPositionTab } from "./ImportPositionTab";
import { TradeEntryTab } from "./TradeEntryTab";

type ActionTab = "trade" | "import" | "cash" | "ca" | "fees";

export interface LedgerActionFormsProps {
  account: AccountType;
  isEtfRotation?: boolean;
  fees?: FeeConfig;
  pendingCa: CorporateAction[];
  resetPending: boolean;
  onSuccess: (message: string) => void;
  onError: (err: unknown, fallback: string) => void;
  onRequestReset: (initialCapital: string) => void;
}

export const LedgerActionForms: React.FC<LedgerActionFormsProps> = React.memo(
  ({
    account,
    isEtfRotation = false,
    fees,
    pendingCa,
    resetPending,
    onSuccess,
    onError,
    onRequestReset,
  }) => {
    const [tab, setTab] = useState<ActionTab>("trade");
    const accountSuffix = "";

    return (
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="mb-4 flex flex-wrap gap-1.5 border-b border-slate-200 pb-2.5">
          {(
            [
              ["trade", "手动录单"],
              ["import", "导入/覆盖持仓"],
              ["cash", "出入金 / 现金校准 / 重置"],
              ["ca", "除权除息校准"],
              ["fees", "费率配置"],
            ] as const
          ).map(([k, label]) => (
            <button
              key={k}
              type="button"
              onClick={() => setTab(k)}
              className={`inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition ${
                tab === k
                  ? "bg-slate-900 text-white"
                  : "bg-slate-100 text-slate-700 hover:bg-slate-200"
              }`}
            >
              <span>{label}</span>
              {k === "ca" && pendingCa.length > 0 && (
                <span
                  className={`rounded-full px-1.5 py-0.2 font-mono text-[10px] font-bold ${
                    tab === k ? "bg-amber-400 text-slate-900" : "bg-amber-500 text-white"
                  }`}
                >
                  {pendingCa.length}
                </span>
              )}
            </button>
          ))}
        </div>

        {tab === "trade" && (
          <TradeEntryTab
            account={account}
            accountSuffix={accountSuffix}
            isEtfRotation={isEtfRotation}
            onSuccess={onSuccess}
            onError={onError}
          />
        )}

        {tab === "import" && (
          <ImportPositionTab
            account={account}
            accountSuffix={accountSuffix}
            isEtfRotation={isEtfRotation}
            onSuccess={onSuccess}
            onError={onError}
          />
        )}

        {tab === "cash" && (
          <CashAndResetTab
            account={account}
            accountSuffix={accountSuffix}
            resetPending={resetPending}
            onSuccess={onSuccess}
            onError={onError}
            onRequestReset={onRequestReset}
          />
        )}

        {tab === "ca" && (
          <CorporateActionTab
            account={account}
            accountSuffix={accountSuffix}
            isEtfRotation={isEtfRotation}
            pendingCa={pendingCa}
            onSuccess={onSuccess}
            onError={onError}
          />
        )}

        {tab === "fees" && (
          <FeesConfigTab
            account={account}
            accountSuffix={accountSuffix}
            isEtfRotation={isEtfRotation}
            fees={fees}
            onSuccess={onSuccess}
            onError={onError}
          />
        )}
      </section>
    );
  }
);
