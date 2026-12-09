import React from "react";
import { NavLink, Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { fetchAdminDraftDiff, fetchAdminHealth } from "../../api/client";

const NAV_ITEMS = [
  { to: "/admin/releases", label: "发布治理中心" },
  { to: "/admin/universe", label: "草稿股票池" },
  { to: "/admin/ops", label: "数据运维与任务" },
  { to: "/admin/ledger", label: "双账本管理" },
  { to: "/admin/diagnostics", label: "个股诊断" },
  { to: "/admin/studio", label: "研究实验室" },
];

export const AdminLayout: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const healthQuery = useQuery({
    queryKey: ["admin-health"],
    queryFn: fetchAdminHealth,
    refetchInterval: 15_000,
  });

  const diffQuery = useQuery({
    queryKey: ["admin-draft-diff"],
    queryFn: fetchAdminDraftDiff,
    refetchInterval: 15_000,
  });

  const activeRelease = healthQuery.data?.active_release;
  const maint = healthQuery.data?.maintenance;
  const totalChanges = diffQuery.data?.total_changes ?? 0;

  return (
    <div className="min-h-screen bg-slate-50 text-slate-900">
      {/* Persistent Top Governance Bar */}
      <header className="sticky top-0 z-30 border-b border-slate-200 bg-white/95 backdrop-blur">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3 px-4 py-3">
          <div className="flex items-center gap-3">
            <span className="text-base font-bold tracking-tight text-slate-900">
              AStock Quant · 后台治理与运维
            </span>
            <span
              data-testid="active-release-badge"
              className="rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-0.5 text-xs font-semibold text-emerald-700"
            >
              生产版本：{activeRelease ? activeRelease.version_tag : "未初始化"}
            </span>
            <span
              data-testid="draft-changes-badge"
              className={`rounded-full border px-2.5 py-0.5 text-xs font-semibold ${
                totalChanges > 0
                  ? "border-amber-300 bg-amber-50 text-amber-800"
                  : "border-slate-200 bg-slate-100 text-slate-600"
              }`}
            >
              草稿未发布变更：{totalChanges} 项
            </span>
            {maint?.in_maintenance && (
              <span className="rounded-full bg-red-600 px-2.5 py-0.5 text-xs font-semibold text-white">
                维护模式中
              </span>
            )}
          </div>

          <div className="flex items-center gap-2 text-xs">
            <Link
              to="/front"
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-medium text-slate-700 hover:bg-slate-50"
            >
              返回决策前台 (/front)
            </Link>
          </div>
        </div>

        <nav className="mx-auto flex max-w-7xl gap-1 overflow-x-auto border-t border-slate-100 px-4 py-1.5">
          {NAV_ITEMS.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              className={({ isActive }) =>
                `whitespace-nowrap rounded-lg px-3 py-1.5 text-xs font-medium transition-colors ${
                  isActive
                    ? "bg-slate-900 text-white"
                    : "text-slate-600 hover:bg-slate-100 hover:text-slate-900"
                }`
              }
            >
              {item.label}
            </NavLink>
          ))}
        </nav>
      </header>

      <main className="mx-auto max-w-7xl px-4 py-5">{children}</main>
    </div>
  );
};
