import React, { useEffect, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, ShieldAlert, RefreshCw } from "lucide-react";
import {
  DEFAULT_PAPER_ACCOUNT_ID,
  fetchFrontAccounts,
  isPaperAccountType,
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
  next_open_catchup: "一键追平自动成交",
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
      className="hidden sm:flex items-center gap-1.5 font-mono text-[11px] text-[#646a73]"
      title={`行情截至：${asOfDate || "-"} | 报告生成于：${generatedAt.slice(0, 19).replace("T", " ")}`}
    >
      {asOfDate && <span>{asOfDate}</span>}
      <span className="text-[#d1d5db]">·</span>
      <span>{formatAgeSeconds(ageSeconds + elapsedSec)}</span>
    </div>
  );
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
    queryFn: () => fetchFrontAccounts(false),
    staleTime: 30_000,
    retry: false,
  });

  const allAccounts: AccountMeta[] = Array.isArray(accountsQuery.data) ? accountsQuery.data : [];
  const paperAccounts = allAccounts.filter((a) => isPaperAccountType(a.account_type));
  const currentMeta = allAccounts.find((a) => a.account === account);
  const effectiveLabel = accountLabel || currentMeta?.label || "PAPER 模拟盘";
  const effectiveAutoFill: AutoFillMode = autoFillMode ?? currentMeta?.auto_fill_mode ?? "manual";
  const autoFillTag = AUTO_FILL_SHORT_LABELS[effectiveAutoFill];
  const defaultPaperId = paperAccounts[0]?.account ?? DEFAULT_PAPER_ACCOUNT_ID;

  return (
    <div
      data-testid="front-shell"
      data-account={account}
      className="relative min-h-screen bg-white text-[#111317]"
    >
      <AppHeader
        testId="front-header"
        workspace="front"
        frontTo={`/front?account=${encodeURIComponent(account)}`}
        badge={
          <span data-testid="account-badge" className="sr-only">
            {account === DEFAULT_PAPER_ACCOUNT_ID ? "PAPER 模拟盘" : `PAPER · ${effectiveLabel}`}
          </span>
        }
        versionSlot={
          <>
            {autoFillTag && (
              <span data-testid="autofill-badge" className="sr-only">
                {autoFillTag}
              </span>
            )}
            {versionTag && (
              <span
                data-testid="release-version-badge"
                className="hidden lg:inline-block font-mono text-[11px] text-[#646a73]"
              >
                {currentMeta?.resolved_strategy_key ? `${currentMeta.resolved_strategy_key} ` : ""}
                {versionTag}
              </span>
            )}
          </>
        }
        centerSlot={
          <nav className="flex items-center gap-1" aria-label="前台导航">
            <Link
              to={`/front?account=${encodeURIComponent(account)}`}
              className={`relative rounded-md px-2.5 py-1.5 text-[13px] transition ${
                isPreclose
                  ? "font-semibold text-[#111317] after:absolute after:inset-x-2.5 after:-bottom-[11px] after:h-[2px] after:bg-[#111317]"
                  : "font-medium text-[#4b525c] hover:bg-[#f7f7f8] hover:text-[#111317]"
              }`}
            >
              持仓与调仓
            </Link>
            <Link
              to={`/front/lookup?account=${encodeURIComponent(account)}`}
              data-testid="nav-front-lookup"
              onMouseEnter={preloadLookupPage}
              onFocus={preloadLookupPage}
              className={`relative rounded-md px-2.5 py-1.5 text-[13px] transition ${
                isLookup
                  ? "font-semibold text-[#111317] after:absolute after:inset-x-2.5 after:-bottom-[11px] after:h-[2px] after:bg-[#111317]"
                  : "font-medium text-[#4b525c] hover:bg-[#f7f7f8] hover:text-[#111317]"
              }`}
            >
              ETF 诊断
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
            <div className="inline-flex items-center">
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
                    className="h-7.5 w-auto min-w-[156px] max-w-[230px] gap-1.5 rounded-md border border-[#e5e7eb] bg-white px-2.5 text-xs font-medium text-[#111317] shadow-none hover:border-[#d1d5db] hover:bg-[#f7f7f8]"
                  >
                    <SelectValue placeholder="切换模拟盘" />
                  </SelectTrigger>
                  <SelectContent align="end" className="min-w-[240px]">
                    {paperAccounts.map((pa) => (
                      <SelectItem key={pa.account} value={pa.account}>
                        <span className="truncate">{pa.label}</span>
                        {(pa.resolved_strategy_key || pa.resolved_version_tag) && (
                          <span className="font-mono text-[10px] text-[#646a73]">
                            (
                            {[pa.resolved_strategy_key, pa.resolved_version_tag]
                              .filter(Boolean)
                              .join(" · ")}
                            )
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
                  className="h-7.5 rounded-md border border-[#e5e7eb] bg-white px-2.5 text-xs font-medium text-[#111317] transition hover:bg-[#f7f7f8]"
                >
                  {effectiveLabel}
                </button>
              )}
            </div>
          </>
        }
      />

      <main className="relative z-10 mx-auto max-w-7xl px-6 py-6 space-y-7">
        {/* Blocking CA alert banner */}
        {pendingCorporateActions.length > 0 && (
          <div
            data-testid="pending-ca-banner"
            role="alert"
            className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-red-200 bg-red-50/70 px-4 py-2.5"
          >
            <div className="flex items-start gap-2.5">
              <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-red-600" />
              <div className="text-xs text-red-900">
                <span className="font-semibold">
                  待处理除权除息阻断提醒（{pendingCorporateActions.length} 项）：
                </span>
                <span className="text-red-800">
                  {pendingCorporateActions
                    .slice(0, 4)
                    .map(
                      (ca) =>
                        `${ca.code}(${ca.ex_date} 分红¥${ca.cash_dividend_per_share.toFixed(3)} / 送转${ca.bonus_shares_ratio.toFixed(2)})`
                    )
                    .join("；")}
                </span>
              </div>
            </div>
            <Link
              to={`/admin/ledger?account=${account}`}
              className="rounded-md border border-red-200 bg-white px-2.5 py-1 text-xs font-medium text-red-700 transition hover:bg-red-50"
            >
              前往后台同步除权 →
            </Link>
          </div>
        )}

        {/* Newer published release notice */}
        {hasNewerRelease && (
          <div
            data-testid="newer-release-banner"
            className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-200 bg-amber-50/70 px-4 py-2.5 text-xs text-amber-900"
          >
            <div className="flex items-center gap-2">
              <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-600" />
              <span>
                后台已发布更新的生产版本（当前展示快照来自 {versionTag || "旧版本"}
                ），建议重算最新决策。
              </span>
            </div>
            {onRefreshForNewRelease && (
              <button
                type="button"
                onClick={onRefreshForNewRelease}
                className="inline-flex cursor-pointer items-center gap-1.5 rounded-md border border-amber-300 bg-white px-2.5 py-1 text-xs font-medium text-amber-900 transition hover:bg-amber-50"
              >
                <RefreshCw className="h-3 w-3" />
                按新版本重算
              </button>
            )}
          </div>
        )}

        {/* Intraday preview lock notice */}
        {isIntradayPreview && (
          <div
            data-testid="intraday-preview-banner"
            className="flex items-center gap-2 rounded-md border border-amber-200 bg-amber-50/70 px-4 py-2.5 text-xs text-amber-900"
          >
            <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-600" />
            <span>
              当前为盘中实时预览态（日线尚未收盘结算），确认成交按钮已锁定；请于收盘后刷新确认最终指令。
            </span>
          </div>
        )}

        {topNotice}

        {children}
      </main>
    </div>
  );
};
