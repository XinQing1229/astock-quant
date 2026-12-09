import React, { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AccountType,
  FeeConfig,
  adjustAdminAccountCash,
  applyAdminManualCA,
  applyAdminPendingCA,
  fetchAdminAccountCashflows,
  fetchAdminAccountPendingCA,
  fetchAdminAccountSummary,
  fetchAdminAccountTrades,
  importAdminAccountPosition,
  recordAdminAccountCashflow,
  recordAdminAccountTrade,
  resetAdminAccount,
  updateAdminAccountFees,
} from "../../api/client";

type ActionTab = "trade" | "import" | "cash" | "ca" | "fees";

function todayIso(): string {
  return new Date().toISOString().slice(0, 10);
}

export const LedgerPage: React.FC = () => {
  const qc = useQueryClient();
  const [account, setAccount] = useState<AccountType>("paper");
  const [tab, setTab] = useState<ActionTab>("trade");
  const [feedback, setFeedback] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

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
  const [feesForm, setFeesForm] = useState<FeeConfig>({
    stock_commission_rate: 0.00025,
    stock_min_commission: 5,
    stock_stamp_duty_rate: 0.0005,
    stock_transfer_fee_rate: 0.00001,
    etf_commission_rate: 0.0001,
    etf_min_commission: 5,
    etf_exempt_min5: false,
  });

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

  useEffect(() => {
    if (summaryQuery.data?.fees) {
      setFeesForm(summaryQuery.data.fees);
    }
  }, [summaryQuery.data?.fees]);

  const refreshAccount = () => {
    void qc.invalidateQueries({ queryKey: ["admin-account-summary", account] });
    void qc.invalidateQueries({ queryKey: ["admin-account-trades", account] });
    void qc.invalidateQueries({ queryKey: ["admin-account-cashflows", account] });
    void qc.invalidateQueries({ queryKey: ["admin-account-pending-ca", account] });
  };

  const tradeMut = useMutation({
    mutationFn: () =>
      recordAdminAccountTrade(account, {
        trade_date: trDate,
        code: trCode.trim(),
        side: trSide,
        shares: parseInt(trShares, 10),
        price: parseFloat(trPrice),
        name: "",
        entry_atr: 0,
        note: trNote.trim(),
        override_t1: false,
      }),
    onSuccess: (rec) => {
      setTrCode("");
      setTrPrice("");
      setTrNote("");
      setFeedback({
        kind: "ok",
        text: `已记账：${rec.side} ${rec.code} ${rec.shares}股 @ ¥${rec.price.toFixed(2)}`,
      });
      refreshAccount();
    },
    onError: (err) => setFeedback({ kind: "err", text: err instanceof Error ? err.message : "记账失败" }),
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
      setFeedback({ kind: "ok", text: `已导入/覆盖持仓 ${pos.code}（${pos.total_shares}股）。` });
      refreshAccount();
    },
    onError: (err) => setFeedback({ kind: "err", text: err instanceof Error ? err.message : "导入失败" }),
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
      setFeedback({ kind: "ok", text: "已记录出入金流水并更新账户份额净值。" });
      refreshAccount();
    },
    onError: (err) => setFeedback({ kind: "err", text: err instanceof Error ? err.message : "记录失败" }),
  });

  const adjustCashMut = useMutation({
    mutationFn: () =>
      adjustAdminAccountCash(account, {
        new_cash: parseFloat(adjCash),
      }),
    onSuccess: () => {
      setAdjCash("");
      setFeedback({ kind: "ok", text: "已校准账户可用现金。" });
      refreshAccount();
    },
    onError: (err) => setFeedback({ kind: "err", text: err instanceof Error ? err.message : "校准失败" }),
  });

  const applyPendingCaMut = useMutation({
    mutationFn: (req: { code: string; ex_date: string }) => applyAdminPendingCA(account, req),
    onSuccess: () => {
      setFeedback({ kind: "ok", text: "已应用待确认除权除息并更新持仓成本与现金。" });
      refreshAccount();
    },
    onError: (err) => setFeedback({ kind: "err", text: err instanceof Error ? err.message : "应用失败" }),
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
      setFeedback({ kind: "ok", text: "已应用手工除权除息校准。" });
      refreshAccount();
    },
    onError: (err) => setFeedback({ kind: "err", text: err instanceof Error ? err.message : "校准失败" }),
  });

  const feesMut = useMutation({
    mutationFn: () => updateAdminAccountFees(account, feesForm),
    onSuccess: () => {
      setFeedback({ kind: "ok", text: "账户费率配置已保存。" });
      refreshAccount();
    },
    onError: (err) => setFeedback({ kind: "err", text: err instanceof Error ? err.message : "保存失败" }),
  });

  const resetMut = useMutation({
    mutationFn: () =>
      resetAdminAccount(account, resetCap ? parseFloat(resetCap) : undefined),
    onSuccess: () => {
      setResetCap("");
      setFeedback({ kind: "ok", text: `已重置 ${account} 账户（已自动创建重置前滚动备份）。` });
      refreshAccount();
    },
    onError: (err) => setFeedback({ kind: "err", text: err instanceof Error ? err.message : "重置失败" }),
  });

  const summary = summaryQuery.data?.summary;
  const hardStops = summaryQuery.data?.hard_stops ?? {};

  return (
    <div className="space-y-6">
      {feedback && (
        <div
          role="status"
          className={`flex items-center justify-between rounded-xl border px-4 py-3 text-sm ${
            feedback.kind === "ok"
              ? "border-emerald-200 bg-emerald-50 text-emerald-800"
              : "border-red-200 bg-red-50 text-red-700"
          }`}
        >
          <span>{feedback.text}</span>
          <button
            type="button"
            onClick={() => setFeedback(null)}
            className="text-xs underline opacity-75"
          >
            关闭
          </button>
        </div>
      )}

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

      {/* Current Positions */}
      <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
        <h3 className="mb-3 text-sm font-bold text-slate-900">
          当前持仓明细（{summary?.positions?.length ?? 0} 只）
        </h3>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 text-slate-500">
              <tr>
                <th className="py-2 pr-3">标的</th>
                <th className="py-2 pr-3">总股 / 可卖</th>
                <th className="py-2 pr-3">成本价</th>
                <th className="py-2 pr-3">现价</th>
                <th className="py-2 pr-3">硬止损价</th>
                <th className="py-2 pr-3">浮盈亏</th>
                <th className="py-2">建仓日</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {(summary?.positions ?? []).map((p) => (
                <tr key={p.code}>
                  <td className="py-2 pr-3 font-medium">
                    <span className="font-mono font-semibold">{p.code}</span> {p.name}
                  </td>
                  <td className="py-2 pr-3 font-mono">
                    {p.total_shares} / {p.available_shares}
                  </td>
                  <td className="py-2 pr-3 font-mono">¥{p.avg_cost.toFixed(3)}</td>
                  <td className="py-2 pr-3 font-mono">¥{p.last_price.toFixed(3)}</td>
                  <td className="py-2 pr-3 font-mono text-amber-700">
                    {hardStops[p.code] != null ? `¥${Number(hardStops[p.code]).toFixed(3)}` : "-"}
                  </td>
                  <td
                    className={`py-2 pr-3 font-mono font-semibold ${
                      p.unrealized_pnl >= 0 ? "text-red-600" : "text-emerald-600"
                    }`}
                  >
                    {p.unrealized_pnl >= 0 ? "+" : ""}
                    {p.unrealized_pnl.toFixed(2)} ({(p.unrealized_pnl_pct * 100).toFixed(2)}%)
                  </td>
                  <td className="py-2 font-mono text-slate-500">{p.entry_date}</td>
                </tr>
              ))}
              {(summary?.positions ?? []).length === 0 && (
                <tr>
                  <td colSpan={7} className="py-5 text-center text-slate-400">
                    当前空仓
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>

      {/* Account Operations Tabs */}
      <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
        <div className="mb-4 flex flex-wrap gap-2 border-b border-slate-100 pb-2">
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
              className={`rounded-lg px-3 py-1.5 text-xs font-medium ${
                tab === k
                  ? "bg-slate-900 text-white"
                  : "bg-slate-100 text-slate-700 hover:bg-slate-200"
              }`}
            >
              {label}
            </button>
          ))}
        </div>

        {tab === "trade" && (
          <div className="flex flex-wrap items-end gap-3 text-xs">
            <label className="flex flex-col gap-1">
              <span>日期</span>
              <input
                type="date"
                value={trDate}
                onChange={(e) => setTrDate(e.target.value)}
                className="rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span>代码</span>
              <input
                type="text"
                placeholder="600519"
                value={trCode}
                onChange={(e) => setTrCode(e.target.value)}
                className="w-28 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span>方向</span>
              <select
                value={trSide}
                onChange={(e) => setTrSide(e.target.value as "BUY" | "SELL")}
                className="rounded-lg border border-slate-300 px-2.5 py-1.5"
              >
                <option value="BUY">买入 (BUY)</option>
                <option value="SELL">卖出 (SELL)</option>
              </select>
            </label>
            <label className="flex flex-col gap-1">
              <span>股数</span>
              <input
                type="number"
                value={trShares}
                onChange={(e) => setTrShares(e.target.value)}
                className="w-24 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span>成交价</span>
              <input
                type="number"
                step="0.001"
                value={trPrice}
                onChange={(e) => setTrPrice(e.target.value)}
                className="w-28 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span>备注</span>
              <input
                type="text"
                value={trNote}
                onChange={(e) => setTrNote(e.target.value)}
                className="w-36 rounded-lg border border-slate-300 px-2.5 py-1.5"
              />
            </label>
            <button
              type="button"
              disabled={tradeMut.isPending || !trCode.trim() || !trPrice}
              onClick={() => tradeMut.mutate()}
              className={`rounded-lg px-4 py-1.5 font-semibold text-white disabled:opacity-40 ${
                trSide === "BUY" ? "bg-red-600 hover:bg-red-700" : "bg-emerald-600 hover:bg-emerald-700"
              }`}
            >
              提交记账
            </button>
          </div>
        )}

        {tab === "import" && (
          <div className="flex flex-wrap items-end gap-3 text-xs">
            <label className="flex flex-col gap-1">
              <span>代码</span>
              <input
                type="text"
                value={impCode}
                onChange={(e) => setImpCode(e.target.value)}
                className="w-28 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span>名称</span>
              <input
                type="text"
                value={impName}
                onChange={(e) => setImpName(e.target.value)}
                className="w-28 rounded-lg border border-slate-300 px-2.5 py-1.5"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span>股数</span>
              <input
                type="number"
                value={impShares}
                onChange={(e) => setImpShares(e.target.value)}
                className="w-24 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span>成本价</span>
              <input
                type="number"
                step="0.001"
                value={impCost}
                onChange={(e) => setImpCost(e.target.value)}
                className="w-28 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span>建仓日期</span>
              <input
                type="date"
                value={impDate}
                onChange={(e) => setImpDate(e.target.value)}
                className="rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
              />
            </label>
            <button
              type="button"
              disabled={importMut.isPending || !impCode.trim() || !impCost}
              onClick={() => importMut.mutate()}
              className="rounded-lg bg-slate-900 px-4 py-1.5 font-semibold text-white hover:bg-slate-800 disabled:opacity-40"
            >
              导入持仓
            </button>
          </div>
        )}

        {tab === "cash" && (
          <div className="space-y-4 text-xs">
            <div className="flex flex-wrap items-end gap-3">
              <label className="flex flex-col gap-1">
                <span>出入金日期</span>
                <input
                  type="date"
                  value={cfDate}
                  onChange={(e) => setCfDate(e.target.value)}
                  className="rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
                />
              </label>
              <label className="flex flex-col gap-1">
                <span>金额（正入金 / 负出金）</span>
                <input
                  type="number"
                  value={cfAmount}
                  onChange={(e) => setCfAmount(e.target.value)}
                  className="w-36 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
                />
              </label>
              <label className="flex flex-col gap-1">
                <span>备注</span>
                <input
                  type="text"
                  value={cfNote}
                  onChange={(e) => setCfNote(e.target.value)}
                  className="w-40 rounded-lg border border-slate-300 px-2.5 py-1.5"
                />
              </label>
              <button
                type="button"
                disabled={cashflowMut.isPending || !cfAmount}
                onClick={() => cashflowMut.mutate()}
                className="rounded-lg bg-slate-900 px-3.5 py-1.5 font-semibold text-white disabled:opacity-40"
              >
                记录出入金
              </button>
            </div>

            <div className="flex flex-wrap items-end gap-3 border-t border-slate-100 pt-3">
              <label className="flex flex-col gap-1">
                <span>直接校准可用现金 (元)</span>
                <input
                  type="number"
                  value={adjCash}
                  onChange={(e) => setAdjCash(e.target.value)}
                  className="w-40 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
                />
              </label>
              <button
                type="button"
                disabled={adjustCashMut.isPending || !adjCash}
                onClick={() => adjustCashMut.mutate()}
                className="rounded-lg border border-slate-300 bg-white px-3.5 py-1.5 font-medium text-slate-700 hover:bg-slate-50"
              >
                校准现金
              </button>

              <label className="ml-6 flex flex-col gap-1">
                <span>重置初始资金 (可选)</span>
                <input
                  type="number"
                  placeholder="默认不变"
                  value={resetCap}
                  onChange={(e) => setResetCap(e.target.value)}
                  className="w-36 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
                />
              </label>
              <button
                type="button"
                disabled={resetMut.isPending}
                onClick={() => resetMut.mutate()}
                className="rounded-lg bg-red-600 px-3.5 py-1.5 font-semibold text-white hover:bg-red-700"
              >
                重置 {account} 账户
              </button>
            </div>
          </div>
        )}

        {tab === "ca" && (
          <div className="space-y-4 text-xs">
            {(pendingCaQuery.data ?? []).length > 0 && (
              <div>
                <div className="mb-2 font-semibold text-amber-800">待确认除权除息事件：</div>
                <div className="space-y-1.5">
                  {(pendingCaQuery.data ?? []).map((ca) => (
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
                        className="rounded bg-amber-700 px-2.5 py-1 font-semibold text-white"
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
                <span>代码</span>
                <input
                  type="text"
                  value={caCode}
                  onChange={(e) => setCaCode(e.target.value)}
                  className="w-28 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
                />
              </label>
              <label className="flex flex-col gap-1">
                <span>每股派息 (元)</span>
                <input
                  type="number"
                  step="0.001"
                  value={caDiv}
                  onChange={(e) => setCaDiv(e.target.value)}
                  className="w-28 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
                />
              </label>
              <label className="flex flex-col gap-1">
                <span>每股送转比例</span>
                <input
                  type="number"
                  step="0.01"
                  value={caBonus}
                  onChange={(e) => setCaBonus(e.target.value)}
                  className="w-28 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
                />
              </label>
              <label className="flex flex-col gap-1">
                <span>除权日期</span>
                <input
                  type="date"
                  value={caDate}
                  onChange={(e) => setCaDate(e.target.value)}
                  className="rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
                />
              </label>
              <button
                type="button"
                disabled={manualCaMut.isPending || !caCode.trim()}
                onClick={() => manualCaMut.mutate()}
                className="rounded-lg bg-slate-900 px-3.5 py-1.5 font-semibold text-white disabled:opacity-40"
              >
                手工除权校准
              </button>
            </div>
          </div>
        )}

        {tab === "fees" && (
          <div className="space-y-3 text-xs">
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
              <label className="flex flex-col gap-1">
                <span>股票佣金率</span>
                <input
                  type="number"
                  step="0.00001"
                  value={feesForm.stock_commission_rate ?? 0}
                  onChange={(e) =>
                    setFeesForm({ ...feesForm, stock_commission_rate: parseFloat(e.target.value) })
                  }
                  className="rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
                />
              </label>
              <label className="flex flex-col gap-1">
                <span>股票最低佣金 (元)</span>
                <input
                  type="number"
                  step="0.5"
                  value={feesForm.stock_min_commission ?? 0}
                  onChange={(e) =>
                    setFeesForm({ ...feesForm, stock_min_commission: parseFloat(e.target.value) })
                  }
                  className="rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
                />
              </label>
              <label className="flex flex-col gap-1">
                <span>印花税率</span>
                <input
                  type="number"
                  step="0.0001"
                  value={feesForm.stock_stamp_duty_rate ?? 0}
                  onChange={(e) =>
                    setFeesForm({ ...feesForm, stock_stamp_duty_rate: parseFloat(e.target.value) })
                  }
                  className="rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
                />
              </label>
              <label className="flex flex-col gap-1">
                <span>ETF 佣金率</span>
                <input
                  type="number"
                  step="0.00001"
                  value={feesForm.etf_commission_rate ?? 0}
                  onChange={(e) =>
                    setFeesForm({ ...feesForm, etf_commission_rate: parseFloat(e.target.value) })
                  }
                  className="rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono"
                />
              </label>
              <label className="flex items-center gap-2 pt-5">
                <input
                  type="checkbox"
                  checked={Boolean(feesForm.etf_exempt_min5)}
                  onChange={(e) => setFeesForm({ ...feesForm, etf_exempt_min5: e.target.checked })}
                />
                <span>ETF 免五</span>
              </label>
            </div>
            <button
              type="button"
              disabled={feesMut.isPending}
              onClick={() => feesMut.mutate()}
              className="rounded-lg bg-slate-900 px-4 py-1.5 font-semibold text-white"
            >
              保存费率配置
            </button>
          </div>
        )}
      </section>

      {/* Trades & Cashflows History */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          <h3 className="mb-3 text-sm font-bold text-slate-900">最近成交流水</h3>
          <div className="max-h-64 overflow-y-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 text-slate-500">
                <tr>
                  <th className="py-1.5 pr-2">日期</th>
                  <th className="py-1.5 pr-2">标的</th>
                  <th className="py-1.5 pr-2">方向</th>
                  <th className="py-1.5 pr-2">股数</th>
                  <th className="py-1.5">成交价</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {(tradesQuery.data ?? []).slice(0, 50).map((t, i) => (
                  <tr key={t.id ?? i}>
                    <td className="py-1.5 pr-2 font-mono text-slate-500">{t.trade_date}</td>
                    <td className="py-1.5 pr-2 font-mono">{t.code}</td>
                    <td
                      className={`py-1.5 pr-2 font-semibold ${
                        t.side === "BUY" ? "text-red-600" : "text-emerald-600"
                      }`}
                    >
                      {t.side}
                    </td>
                    <td className="py-1.5 pr-2 font-mono">{t.shares}</td>
                    <td className="py-1.5 font-mono">¥{t.price.toFixed(3)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>

        <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          <h3 className="mb-3 text-sm font-bold text-slate-900">出入金记录</h3>
          <div className="max-h-64 overflow-y-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 text-slate-500">
                <tr>
                  <th className="py-1.5 pr-2">日期</th>
                  <th className="py-1.5 pr-2">金额</th>
                  <th className="py-1.5 pr-2">单位净值</th>
                  <th className="py-1.5">备注</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {(cashflowsQuery.data ?? []).slice(0, 50).map((cf, i) => (
                  <tr key={cf.id ?? i}>
                    <td className="py-1.5 pr-2 font-mono text-slate-500">{cf.flow_date}</td>
                    <td
                      className={`py-1.5 pr-2 font-mono font-semibold ${
                        cf.amount >= 0 ? "text-red-600" : "text-emerald-600"
                      }`}
                    >
                      {cf.amount >= 0 ? "+" : ""}
                      ¥{cf.amount.toFixed(2)}
                    </td>
                    <td className="py-1.5 pr-2 font-mono">{(cf.unit_nav ?? 1).toFixed(4)}</td>
                    <td className="py-1.5 text-slate-600">{cf.note || "-"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      </div>
    </div>
  );
};
