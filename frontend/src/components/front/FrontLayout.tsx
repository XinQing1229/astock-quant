import React, { useEffect, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, ShieldAlert, Clock, RefreshCw } from "lucide-react";
import {
  fetchFrontAccounts,
  type AccountMeta,
  type AccountType,
  type AutoFillMode,
  type CorporateAction,
} from "@/api/client";
import { queryKeys } from "@/api/queryKeys";
import { formatAgeSeconds } from "@/lib/format";
import { AppHeader } from "@/components/common/AppHeader";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";

interface FrontLayoutProps {
  account: AccountType;
  onAccountChange: (next: AccountType) => void;
  accountLabel?: string;
  autoFillMode?: AutoFillMode;
  versionTag?: string;
  asOfDate?: string;
  generatedAt?: string;
  ageSeconds?: number;
  hasNewerRelease?: boolean;
  isIntradayPreview?: boolean;
  pendingCorporateActions?: CorporateAction[];
  onRefreshForNewRelease?: () => void;
  topNotice?: React.ReactNode;
  children: React.ReactNode;
}

const AUTO_FILL_SHORT_LABELS: Record<AutoFillMode, string> = {
  manual: "",
  preclose_ref: "尾盘自动入账",
  review_close: "盘后自动入账",
};

const SnapshotAgeTimer: React.FC<{
  generatedAt: string;
  asOfDate?: string;
  ageSeconds: number;
}> = ({ generatedAt, asOfDate, ageSeconds }) => {
  const snapshotKey = `${generatedAt}:${ageSeconds}`;
  const [tickState, setTickState] = useState<{ key: string; elapsed: number }>({
    key: snapshotKey,
    elapsed: 0,
  });

  useEffect(() => {
    const timer = window.setInterval(() => {
      setTickState((prev) => ({
        key: snapshotKey,
        elapsed: prev.key === snapshotKey ? prev.elapsed + 15 : 15,
      }));
    }, 15_000);
    return () => window.clearInterval(timer);
  }, [snapshotKey]);

  const elapsedSec = tickState.key === snapshotKey ? tickState.elapsed : 0;

  return (
    <div
      className="hidden sm:flex items-center gap-1.5 text-[11px] text-white/75"
      title={`行情截至：${asOfDate || "-"} | 报告生成于：${generatedAt.slice(0, 19).replace("T", " ")}`}
    >
      <Clock className="w-3.5 h-3.5 opacity-70" />
      {asOfDate && <span className="font-mono text-white/90">{asOfDate}</span>}
      <span className="text-white/40">·</span>
      <span>{formatAgeSeconds(ageSeconds + elapsedSec)}</span>
    </div>
  );
};

const preloadReviewPage = () => {
  void import("@/pages/front/ReviewPage");
};

const preloadLookupPage = () => {
  void import("@/pages/front/SymbolLookupPage");
};

export const FrontLayout: React.FC<FrontLayoutProps> = ({
  account,
  onAccountChange,
  accountLabel,
  autoFillMode,
  versionTag,
  asOfDate,
  generatedAt,
  ageSeconds = 0,
  hasNewerRelease = false,
  isIntradayPreview = false,
  pendingCorporateActions = [],
  onRefreshForNewRelease,
  topNotice,
  children,
}) => {
  const location = useLocation();
  const isReview = location.pathname.startsWith("/front/review");
  const isLookup = location.pathname.startsWith("/front/lookup");
  const isPreclose = !isReview && !isLookup;

  const accountsQuery = useQuery({
    queryKey: queryKeys.front.accounts,
    queryFn: ({ signal }) => fetchFrontAccounts(false, signal),
    staleTime: 30_000,
    retry: false,
  });

  const allAccounts: AccountMeta[] = Array.isArray(accountsQuery.data) ? accountsQuery.data : [];
  const paperAccounts = allAccounts.filter((a) => a.account_type === "paper");
  const currentMeta = allAccounts.find((a) => a.account === account);
  const effectiveLabel = accountLabel || currentMeta?.label || "PAPER 模拟盘";
  const effectiveAutoFill: AutoFillMode =
    autoFillMode ?? currentMeta?.auto_fill_mode ?? "manual";
  const autoFillTag = AUTO_FILL_SHORT_LABELS[effectiveAutoFill];
  const defaultPaperId = paperAccounts[0]?.account ?? "paper";

  return (
    <div
      data-testid="front-shell"
      data-account={account}
      className="min-h-screen relative bg-[#F7F8FA]"
    >
      <AppHeader
        testId="front-header"
        workspace="front"
        frontTo={`/front?account=${encodeURIComponent(account)}`}
        badge={
          <div className="flex items-center gap-1.5">
            <span
              data-testid="account-badge"
              className="px-2 py-0.5 rounded text-[11px] font-semibold tracking-wider bg-slate-700/80 text-slate-200 border border-slate-600/80"
            >
              {account === "paper" ? "PAPER 模拟盘" : `PAPER · ${effectiveLabel}`}
            </span>
            {autoFillTag && (
              <span
                data-testid="autofill-badge"
                className="hidden md:inline-block px-1.5 py-0.5 rounded text-[10px] font-medium bg-emerald-500/20 text-emerald-200 border border-emerald-400/40"
              >
                {autoFillTag}
              </span>
            )}
          </div>
        }
        versionSlot={
          versionTag && (
            <span
              data-testid="release-version-badge"
              className="text-[11px] font-mono text-white/60"
            >
              {currentMeta?.resolved_strategy_key ? `${currentMeta.resolved_strategy_key} ` : "生产 "}
              {versionTag}
            </span>
          )
        }
        centerSlot={
          <nav className="flex items-center gap-0.5 rounded-md bg-black/20 p-0.5">
            <Link
              to={`/front?account=${encodeURIComponent(account)}`}
              className={`px-3 py-1 rounded text-xs font-medium transition ${
                isPreclose ? "bg-white text-slate-900" : "text-white/75 hover:text-white"
              }`}
            >
              14:30 持仓建议
            </Link>
            <Link
              to={`/front/review?account=${encodeURIComponent(account)}`}
              onMouseEnter={preloadReviewPage}
              onFocus={preloadReviewPage}
              className={`px-3 py-1 rounded text-xs font-medium transition ${
                isReview ? "bg-white text-slate-900" : "text-white/75 hover:text-white"
              }`}
            >
              盘后复盘
            </Link>
            <Link
              to={`/front/lookup?account=${encodeURIComponent(account)}`}
              data-testid="nav-front-lookup"
              onMouseEnter={preloadLookupPage}
              onFocus={preloadLookupPage}
              className={`px-3 py-1 rounded text-xs font-medium transition ${
                isLookup ? "bg-white text-slate-900" : "text-white/75 hover:text-white"
              }`}
            >
              个股查询
            </Link>
          </nav>
        }
        rightSlot={
          <>
            {generatedAt && (
              <SnapshotAgeTimer
                generatedAt={generatedAt}
                asOfDate={asOfDate}
                ageSeconds={ageSeconds}
              />
            )}
            <div className="inline-flex items-center gap-1 rounded-md bg-black/20 p-0.5 text-[11px] font-medium">
              {paperAccounts.length > 1 ? (
                <Select
                  value={account}
                  onValueChange={(val) => {
                    if (val) onAccountChange(val);
                  }}
                >
                  <SelectTrigger
                    size="sm"
                    aria-label="选择模拟盘账户"
                    data-testid="paper-account-select"
                    className="h-6.5 w-auto min-w-[136px] max-w-[200px] gap-1.5 rounded border-0 px-2.5 text-[11px] shadow-none cursor-pointer bg-white text-slate-900 font-semibold hover:bg-slate-100"
                  >
                    <SelectValue placeholder="切换模拟盘" />
                  </SelectTrigger>
                  <SelectContent align="end" className="min-w-[240px]">
                    {paperAccounts.map((pa) => (
                      <SelectItem key={pa.account} value={pa.account}>
                        <span className="truncate">{pa.label}</span>
                        {pa.resolved_strategy_key && (
                          <span className="font-mono text-[10px] text-slate-400">
                            ({pa.resolved_strategy_key})
                          </span>
                        )}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              ) : (
                <button
                  type="button"
                  data-testid="switch-paper"
                  onClick={() => onAccountChange(defaultPaperId)}
                  className="px-2.5 py-1 rounded transition cursor-pointer bg-slate-100 text-slate-900 font-semibold"
                >
                  模拟盘
                </button>
              )}
            </div>
          </>
        }
      />

      <main className="relative z-10 max-w-7xl mx-auto px-4 py-5 space-y-5">
        {/* Blocking CA alert banner */}
        {pendingCorporateActions.length > 0 && (
          <div
            data-testid="pending-ca-banner"
            role="alert"
            className="rounded-md border border-red-200 border-l-2 border-l-red-600 bg-red-50/80 px-4 py-3 flex flex-wrap items-center justify-between gap-3"
          >
            <div className="flex items-start gap-2.5">
              <ShieldAlert className="w-4 h-4 text-red-600 shrink-0 mt-0.5" />
              <div className="text-xs text-red-900">
                <div className="font-semibold">
                  待处理除权除息阻断提醒（{pendingCorporateActions.length} 项）
                </div>
                <p className="mt-0.5 text-red-800">
                  以下持仓存在未同步至账本的除权除息事件，继续基于未除权成本判断止损存在误判风险：
                  {pendingCorporateActions
                    .slice(0, 4)
                    .map(
                      (ca) =>
                        ` ${ca.code}(${ca.ex_date} 分红¥${ca.cash_dividend_per_share.toFixed(3)} / 送转${ca.bonus_shares_ratio.toFixed(2)})`
                    )
                    .join("；")}
                </p>
              </div>
            </div>
            <Link
              to={`/admin/ledger?account=${account}`}
              className="px-2.5 py-1 rounded bg-red-600 text-white text-xs font-medium hover:bg-red-700 transition"
            >
              前往后台同步除权 →
            </Link>
          </div>
        )}

        {/* Newer published release notice */}
        {hasNewerRelease && (
          <div
            data-testid="newer-release-banner"
            className="rounded-md border border-amber-200/90 border-l-2 border-l-amber-500 bg-amber-50/70 px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs text-amber-900"
          >
            <div className="flex items-center gap-2">
              <AlertTriangle className="w-3.5 h-3.5 text-amber-600 shrink-0" />
              <span>
                后台已发布更新的生产版本（当前展示快照来自 {versionTag || "旧版本"}
                ），建议重算最新决策。
              </span>
            </div>
            {onRefreshForNewRelease && (
              <button
                type="button"
                onClick={onRefreshForNewRelease}
                className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded bg-amber-600 text-white text-xs font-medium hover:bg-amber-700 cursor-pointer"
              >
                <RefreshCw className="w-3 h-3" />
                按新版本重算
              </button>
            )}
          </div>
        )}

        {/* Intraday preview lock notice */}
        {isIntradayPreview && (
          <div
            data-testid="intraday-preview-banner"
            className="rounded-md border border-amber-200/90 border-l-2 border-l-amber-500 bg-amber-50/70 px-3.5 py-2.5 text-xs text-amber-900 flex items-center gap-2"
          >
            <AlertTriangle className="w-3.5 h-3.5 text-amber-600 shrink-0" />
            <span>
              当前为 14:30 前盘中预览态（已按 A 股 U 型曲线折算量能），确认成交按钮已锁定；请于
              14:30–14:55 刷新确认最终指令。
            </span>
          </div>
        )}

        {topNotice}

        {children}
      </main>
    </div>
  );
};
