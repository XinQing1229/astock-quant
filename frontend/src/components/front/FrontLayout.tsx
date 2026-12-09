import React from "react";
import { Link, useLocation } from "react-router-dom";
import { AlertTriangle, ShieldAlert, Clock, RefreshCw } from "lucide-react";
import type { AccountType, CorporateAction } from "../../api/client";
import { formatAgeSeconds } from "../../theme/chartTokens";

interface FrontLayoutProps {
  account: AccountType;
  onAccountChange: (next: AccountType) => void;
  versionTag?: string;
  generatedAt?: string;
  ageSeconds?: number;
  hasNewerRelease?: boolean;
  isIntradayPreview?: boolean;
  pendingCorporateActions?: CorporateAction[];
  onRefreshForNewRelease?: () => void;
  children: React.ReactNode;
}

export const FrontLayout: React.FC<FrontLayoutProps> = ({
  account,
  onAccountChange,
  versionTag,
  generatedAt,
  ageSeconds = 0,
  hasNewerRelease = false,
  isIntradayPreview = false,
  pendingCorporateActions = [],
  onRefreshForNewRelease,
  children,
}) => {
  const location = useLocation();
  const isLive = account === "live";
  const isReview = location.pathname.startsWith("/front/review");

  return (
    <div
      data-testid="front-shell"
      data-account={account}
      className={`min-h-screen relative ${
        isLive ? "bg-orange-50/40" : "bg-slate-50"
      }`}
    >
      {/* Subtle LIVE watermark to prevent mis-clicking paper vs live */}
      {isLive && (
        <div
          aria-hidden="true"
          className="pointer-events-none fixed inset-0 z-0 flex items-center justify-center overflow-hidden select-none opacity-[0.04]"
        >
          <span className="text-[120px] font-black tracking-widest text-red-700 -rotate-12">
            LIVE 实盘
          </span>
        </div>
      )}

      {/* Top isolation header: strictly zero admin menus or config switches */}
      <header
        data-testid="front-header"
        className={`sticky top-0 z-30 shadow-sm ${
          isLive
            ? "bg-gradient-to-r from-red-700 via-orange-600 to-red-700 text-white"
            : "bg-slate-800 text-slate-100"
        }`}
      >
        <div className="max-w-6xl mx-auto px-4 py-3 flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <span
              data-testid="account-badge"
              className={`px-2.5 py-1 rounded-md text-xs font-bold tracking-wider uppercase ${
                isLive
                  ? "bg-white text-red-700 ring-2 ring-yellow-300"
                  : "bg-slate-700 text-sky-200 border border-slate-600"
              }`}
            >
              {isLive ? "LIVE 实盘" : "PAPER 模拟盘"}
            </span>
            <span className="font-semibold text-base tracking-tight">
              AStock Quant
            </span>
            {versionTag && (
              <span
                data-testid="release-version-badge"
                className="px-2 py-0.5 rounded text-xs font-mono bg-black/20"
              >
                生产 {versionTag}
              </span>
            )}
          </div>

          {/* Two daily front-desk tabs only */}
          <nav className="flex items-center gap-1 bg-black/15 p-1 rounded-lg">
            <Link
              to={`/front?account=${account}`}
              className={`px-3 py-1.5 rounded-md text-sm font-medium transition ${
                !isReview
                  ? "bg-white text-slate-900 shadow-sm"
                  : "text-white/85 hover:text-white"
              }`}
            >
              14:30 持仓建议
            </Link>
            <Link
              to={`/front/review?account=${account}`}
              className={`px-3 py-1.5 rounded-md text-sm font-medium transition ${
                isReview
                  ? "bg-white text-slate-900 shadow-sm"
                  : "text-white/85 hover:text-white"
              }`}
            >
              盘后复盘
            </Link>
          </nav>

          {/* Paper / Live switcher + timestamp */}
          <div className="flex items-center gap-3">
            {generatedAt && (
              <div className="hidden sm:flex items-center gap-1.5 text-xs text-white/85">
                <Clock className="w-3.5 h-3.5" />
                <span>{generatedAt.slice(0, 19).replace("T", " ")}</span>
                <span className="opacity-75">({formatAgeSeconds(ageSeconds)})</span>
              </div>
            )}
            <div className="inline-flex rounded-lg bg-black/20 p-0.5 text-xs font-medium">
              <button
                type="button"
                data-testid="switch-paper"
                onClick={() => onAccountChange("paper")}
                className={`px-2.5 py-1 rounded-md transition cursor-pointer ${
                  !isLive
                    ? "bg-sky-500 text-white shadow-sm"
                    : "text-white/80 hover:text-white"
                }`}
              >
                模拟盘
              </button>
              <button
                type="button"
                data-testid="switch-live"
                onClick={() => onAccountChange("live")}
                className={`px-2.5 py-1 rounded-md transition cursor-pointer ${
                  isLive
                    ? "bg-yellow-300 text-red-900 font-bold shadow-sm"
                    : "text-white/80 hover:text-white"
                }`}
              >
                实盘
              </button>
            </div>
          </div>
        </div>
      </header>

      <main className="relative z-10 max-w-6xl mx-auto px-4 py-5 space-y-4">
        {/* Blocking CA alert banner */}
        {pendingCorporateActions.length > 0 && (
          <div
            data-testid="pending-ca-banner"
            role="alert"
            className="rounded-xl border-2 border-red-500 bg-red-50 p-4 flex flex-wrap items-center justify-between gap-3 shadow-sm"
          >
            <div className="flex items-start gap-3">
              <ShieldAlert className="w-5 h-5 text-red-600 shrink-0 mt-0.5" />
              <div className="text-sm text-red-900">
                <div className="font-bold">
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
              to="/admin/ledger"
              className="px-3 py-1.5 rounded-lg bg-red-600 text-white text-xs font-semibold hover:bg-red-700 transition"
            >
              前往后台同步除权 →
            </Link>
          </div>
        )}

        {/* Newer published release notice */}
        {hasNewerRelease && (
          <div
            data-testid="newer-release-banner"
            className="rounded-xl border border-amber-300 bg-amber-50 px-4 py-3 flex flex-wrap items-center justify-between gap-2 text-sm text-amber-900"
          >
            <div className="flex items-center gap-2">
              <AlertTriangle className="w-4 h-4 text-amber-600" />
              <span>
                后台已发布更新的生产版本（当前展示快照来自 {versionTag || "旧版本"}），建议重算最新决策。
              </span>
            </div>
            {onRefreshForNewRelease && (
              <button
                type="button"
                onClick={onRefreshForNewRelease}
                className="inline-flex items-center gap-1.5 px-3 py-1 rounded-md bg-amber-600 text-white text-xs font-medium hover:bg-amber-700 cursor-pointer"
              >
                <RefreshCw className="w-3.5 h-3.5" />
                按新版本重算
              </button>
            )}
          </div>
        )}

        {/* Intraday preview lock notice */}
        {isIntradayPreview && (
          <div
            data-testid="intraday-preview-banner"
            className="rounded-xl border border-amber-400 bg-amber-50/90 px-4 py-3 text-sm text-amber-900 flex items-center gap-2"
          >
            <AlertTriangle className="w-4 h-4 text-amber-600 shrink-0" />
            <span>
              当前为 14:30 前盘中预览态（已按 A 股 U 型曲线折算量能），确认成交按钮已锁定；请于 14:30–14:55 刷新确认最终指令。
            </span>
          </div>
        )}

        {children}
      </main>
    </div>
  );
};
