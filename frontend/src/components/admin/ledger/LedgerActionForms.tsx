import React, { useEffect, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
import {
  type AccountType,
  type CorporateAction,
  type FeeConfig,
  adjustAdminAccountCash,
  applyAdminManualCA,
  applyAdminPendingCA,
  importAdminAccountPosition,
  recordAdminAccountCashflow,
  recordAdminAccountTrade,
  updateAdminAccountFees,
} from "@/api/client";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";

type ActionTab = "trade" | "import" | "cash" | "ca" | "fees";

function todayIso(): string {
  return new Date().toISOString().slice(0, 10);
}

const DEFAULT_FEES: FeeConfig = {
  stock_commission_rate: 0.00025,
  stock_min_commission: 5,
  stock_stamp_duty_rate: 0.0005,
  stock_transfer_fee_rate: 0.00001,
  etf_commission_rate: 0.0001,
  etf_min_commission: 5,
  etf_exempt_min5: false,
};

export interface LedgerActionFormsProps {
  account: AccountType;
  fees?: FeeConfig;
  pendingCa: CorporateAction[];
  resetPending: boolean;
  onSuccess: (message: string) => void;
  onError: (err: unknown, fallback: string) => void;
  onRequestReset: (initialCapital: string) => void;
}

export const LedgerActionForms: React.FC<LedgerActionFormsProps> = ({
  account,
  fees,
  pendingCa,
  resetPending,
  onSuccess,
  onError,
  onRequestReset,
}) => {
  const [tab, setTab] = useState<ActionTab>("trade");
  const isLive = account === "live";
  const accountSuffix = isLive ? "（实盘）" : "";

  // Trade form
  const [trDate, setTrDate] = useState(todayIso());
  const [trCode, setTrCode] = useState("");
  const [trSide, setTrSide] = useState<"BUY" | "SELL">("BUY");
  const [trShares, setTrShares] = useState("100");
  const [trPrice, setTrPrice] = useState("");
  const [trNote, setTrNote] = useState("");

  // Import position form
  const [impCode, setImpCode] = useState("");
  const [impName, setImpName] = useState("");
  const [impShares, setImpShares] = useState("100");
  const [impCost, setImpCost] = useState("");
  const [impDate, setImpDate] = useState(todayIso());

  // Cash & cashflow form
  const [cfDate, setCfDate] = useState(todayIso());
  const [cfAmount, setCfAmount] = useState("");
  const [cfNote, setCfNote] = useState("");
  const [adjCash, setAdjCash] = useState("");
  const [resetCap, setResetCap] = useState("");

  // Manual CA form
  const [caCode, setCaCode] = useState("");
  const [caDiv, setCaDiv] = useState("0");
  const [caBonus, setCaBonus] = useState("0");
  const [caDate, setCaDate] = useState(todayIso());

  // Fees form
  const [feesForm, setFeesForm] = useState<FeeConfig>(DEFAULT_FEES);

  useEffect(() => {
    if (fees) setFeesForm(fees);
  }, [fees]);

  const parsedShares = parseInt(trShares, 10);
  const parsedPrice = parseFloat(trPrice);
  const tradeValidationError =
    trShares && (!Number.isFinite(parsedShares) || parsedShares <= 0)
      ? "股数必须为正整数"
      : trSide === "BUY" && Number.isFinite(parsedShares) && parsedShares > 0 && parsedShares % 100 !== 0
        ? "买入股数须为 100 股整数倍"
        : trPrice && (!Number.isFinite(parsedPrice) || parsedPrice <= 0)
          ? "成交价必须大于 0"
          : "";
  const estimatedNotional =
    Number.isFinite(parsedShares) && parsedShares > 0 && Number.isFinite(parsedPrice) && parsedPrice > 0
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
      onSuccess(`已记账：${rec.side} ${rec.code} ${rec.shares}股 @ ¥${rec.price.toFixed(2)}`);
    },
    onError: (err) => onError(err, "记账失败"),
  });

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
      onSuccess(`已导入/覆盖持仓 ${pos.code}（${pos.total_shares}股）。`);
    },
    onError: (err) => onError(err, "导入失败"),
  });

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

  const feesMut = useMutation({
    mutationFn: () => updateAdminAccountFees(account, feesForm),
    onSuccess: () => onSuccess("账户费率配置已保存。"),
    onError: (err) => onError(err, "保存失败"),
  });

  return (
    <section
      className={`rounded-lg border bg-white p-5 ${
        isLive ? "border-red-200" : "border-slate-200"
      }`}
    >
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
                placeholder="600519"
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
              <span className="text-slate-600">股数</span>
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
                  ¥{estimatedNotional.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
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
      )}

      {tab === "import" && (
        <div className="flex flex-wrap items-end gap-3 text-xs">
          <label className="flex flex-col gap-1">
            <span className="text-slate-600">代码</span>
            <input
              type="text"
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
              className="w-28 rounded-md border border-slate-200 px-2.5 py-1.5 focus:border-slate-900 focus:outline-none"
            />
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-slate-600">股数</span>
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
      )}

      {tab === "cash" && (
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
      )}

      {tab === "ca" && (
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
                      <strong className="font-mono">{ca.code}</strong> ({ca.ex_date}) · 每股分红 ¥
                      {ca.cash_dividend_per_share} / 送转 {ca.bonus_shares_ratio}
                    </span>
                    <button
                      type="button"
                      onClick={() =>
                        applyPendingCaMut.mutate({ code: ca.code, ex_date: ca.ex_date })
                      }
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
              <span className="text-slate-600">每股派息 (元)</span>
              <input
                type="number"
                step="0.001"
                value={caDiv}
                onChange={(e) => setCaDiv(e.target.value)}
                className="w-28 rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-slate-600">每股送转比例</span>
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
      )}

      {tab === "fees" && (
        <div className="space-y-3 text-xs">
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
            <label className="flex flex-col gap-1">
              <span className="text-slate-600">股票佣金率</span>
              <input
                type="number"
                step="0.00001"
                value={feesForm.stock_commission_rate ?? 0}
                onChange={(e) =>
                  setFeesForm({ ...feesForm, stock_commission_rate: parseFloat(e.target.value) })
                }
                className="rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-slate-600">股票最低佣金 (元)</span>
              <input
                type="number"
                step="0.5"
                value={feesForm.stock_min_commission ?? 0}
                onChange={(e) =>
                  setFeesForm({ ...feesForm, stock_min_commission: parseFloat(e.target.value) })
                }
                className="rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-slate-600">印花税率</span>
              <input
                type="number"
                step="0.0001"
                value={feesForm.stock_stamp_duty_rate ?? 0}
                onChange={(e) =>
                  setFeesForm({ ...feesForm, stock_stamp_duty_rate: parseFloat(e.target.value) })
                }
                className="rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-slate-600">ETF 佣金率</span>
              <input
                type="number"
                step="0.00001"
                value={feesForm.etf_commission_rate ?? 0}
                onChange={(e) =>
                  setFeesForm({ ...feesForm, etf_commission_rate: parseFloat(e.target.value) })
                }
                className="rounded-md border border-slate-200 px-2.5 py-1.5 font-mono focus:border-slate-900 focus:outline-none"
              />
            </label>
            <label className="flex items-center gap-2 pt-5">
              <input
                type="checkbox"
                checked={Boolean(feesForm.etf_exempt_min5)}
                onChange={(e) => setFeesForm({ ...feesForm, etf_exempt_min5: e.target.checked })}
                className="accent-slate-900"
              />
              <span>ETF 免五</span>
            </label>
          </div>
          <button
            type="button"
            disabled={feesMut.isPending}
            onClick={() => feesMut.mutate()}
            className="rounded-md bg-slate-900 px-4 py-1.5 font-semibold text-white transition hover:bg-slate-800 disabled:opacity-40"
          >
            保存费率配置{accountSuffix}
          </button>
        </div>
      )}
    </section>
  );
};
