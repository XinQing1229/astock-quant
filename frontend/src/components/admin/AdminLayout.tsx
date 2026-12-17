import React from "react";
import { Link, NavLink } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { fetchAdminDraftDiff, fetchAdminHealth } from "@/api/client";
import { queryKeys } from "@/api/queryKeys";
import { AppHeader } from "@/components/common/AppHeader";

const buildNavItems = (isEtfActive: boolean) => [
  {
    to: "/admin/releases",
    label: "发布治理中心",
    preload: () => void import("@/pages/admin/ReleaseCenterPage"),
  },
  {
    to: "/admin/universe",
    label: isEtfActive ? "ETF 标的池" : "草稿股票池",
    preload: () => void import("@/pages/admin/UniversePage"),
  },
  {
    to: "/admin/ops",
    label: "数据运维与任务",
    preload: () => void import("@/pages/admin/OpsJobsPage"),
  },
  {
    to: "/admin/ledger",
    label: "模拟盘账本",
    preload: () => void import("@/pages/admin/LedgerPage"),
  },
  {
    to: "/admin/diagnostics",
    label: isEtfActive ? "ETF 诊断" : "个股诊断",
    preload: () => void import("@/pages/admin/DiagnosticsPage"),
  },
  {
    to: "/admin/studio",
    label: "研究实验室",
    preload: () => void import("@/pages/admin/ResearchLabPage"),
  },
];

export const AdminLayout: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const healthQuery = useQuery({
    queryKey: queryKeys.admin.health,
    queryFn: ({ signal }) => fetchAdminHealth(signal),
    refetchInterval: 30_000,
  });

  const healthStrategyLines = healthQuery.data?.strategy_lines;
  const hasHealthStrategyLines =
    Array.isArray(healthStrategyLines) && healthStrategyLines.length > 0;

  // Stop polling draft diff separately once /api/admin/health embeds strategy_lines
  const diffQuery = useQuery({
    queryKey: queryKeys.admin.draftDiff,
    queryFn: ({ signal }) => fetchAdminDraftDiff(signal),
    enabled: !hasHealthStrategyLines,
    refetchInterval: hasHealthStrategyLines ? false : 60_000,
  });

  const activeRelease = healthQuery.data?.active_release;
  const activeStrategyKey = healthQuery.data?.active_strategy_key;
  const maint = healthQuery.data?.maintenance;
  const totalChanges = hasHealthStrategyLines
    ? (healthStrategyLines.find((s) => s.is_active_strategy)?.draft_changes_count ?? 0)
    : (diffQuery.data?.total_changes ?? 0);
  const activeJobsCount =
    (healthQuery.data?.running_jobs ?? 0) + (healthQuery.data?.queued_jobs ?? 0);

  return (
    <div className="min-h-screen bg-[#F7F8FA] text-slate-900">
      <AppHeader
        testId="admin-header"
        workspace="admin"
        badge={
          <span
            data-testid="admin-badge"
            className="rounded border border-slate-600 bg-slate-700 px-2 py-0.5 text-[11px] font-bold uppercase tracking-wider text-amber-200"
          >
            ADMIN 后台
          </span>
        }
        versionSlot={
          <>
            <span
              data-testid="active-release-badge"
              className="rounded bg-black/20 px-2 py-0.5 font-mono text-[11px] text-emerald-200"
            >
              生产策略：
              {activeRelease
                ? `${activeStrategyKey ? `${activeStrategyKey} · ` : ""}${activeRelease.version_tag}`
                : "未初始化"}
            </span>
            {maint?.in_maintenance && (
              <span className="rounded bg-red-600 px-2 py-0.5 text-[11px] font-semibold text-white">
                维护模式中
              </span>
            )}
          </>
        }
        rightSlot={
          <Link
            to="/admin/releases#release-diff"
            data-testid="draft-changes-badge"
            title={totalChanges > 0 ? "点击前往发布治理中心查看差异并发布" : "当前无未发布变更"}
            className={`inline-flex items-center gap-1.5 rounded px-2.5 py-1 text-xs font-medium transition ${
              totalChanges > 0
                ? "bg-amber-400/20 text-amber-200 ring-1 ring-inset ring-amber-400/40 hover:bg-amber-400/30"
                : "bg-black/20 text-slate-300 hover:bg-black/30 hover:text-white"
            }`}
          >
            {totalChanges > 0 && (
              <span className="h-1.5 w-1.5 rounded-full bg-amber-300" aria-hidden="true" />
            )}
            <span>草稿未发布变更：{totalChanges} 项</span>
          </Link>
        }
        subNav={buildNavItems(!activeStrategyKey || activeStrategyKey === "etf_rotation").map(
          (item) => (
            <NavLink
              key={item.to}
              to={item.to}
              onMouseEnter={item.preload}
              onFocus={item.preload}
              className={({ isActive }) =>
                `inline-flex items-center gap-1.5 whitespace-nowrap rounded-md px-3 py-1.5 text-xs font-medium transition ${
                  isActive
                    ? "bg-white text-slate-900"
                    : "text-white/80 hover:bg-white/10 hover:text-white"
                }`
              }
            >
              <span>{item.label}</span>
              {item.to === "/admin/ops" && activeJobsCount > 0 && (
                <span
                  className="inline-flex items-center gap-1 rounded-full bg-amber-400 px-1.5 py-0.2 font-mono text-[10px] font-bold text-slate-900"
                  title={`当前有 ${activeJobsCount} 个排队/运行中任务`}
                >
                  <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-red-600" />
                  {activeJobsCount}
                </span>
              )}
            </NavLink>
          )
        )}
      />

      <main className="mx-auto max-w-7xl px-4 py-5">{children}</main>
    </div>
  );
};
