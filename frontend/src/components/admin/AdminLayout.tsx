import React from "react";
import { NavLink } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { fetchAdminDraftDiff, fetchAdminHealth } from "../../api/client";
import { AppHeader } from "../common/AppHeader";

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
    queryFn: ({ signal }) => fetchAdminHealth(signal),
    refetchInterval: 15_000,
  });

  const diffQuery = useQuery({
    queryKey: ["admin-draft-diff"],
    queryFn: ({ signal }) => fetchAdminDraftDiff(signal),
    refetchInterval: 15_000,
  });

  const activeRelease = healthQuery.data?.active_release;
  const maint = healthQuery.data?.maintenance;
  const totalChanges = diffQuery.data?.total_changes ?? 0;

  return (
    <div className="min-h-screen bg-slate-50 text-slate-900">
      <AppHeader
        testId="admin-header"
        workspace="admin"
        badge={
          <span
            data-testid="admin-badge"
            className="rounded-md border border-slate-600 bg-slate-700 px-2.5 py-1 text-xs font-bold uppercase tracking-wider text-amber-200"
          >
            ADMIN 后台
          </span>
        }
        versionSlot={
          <>
            <span
              data-testid="active-release-badge"
              className="rounded bg-black/20 px-2 py-0.5 font-mono text-xs text-emerald-200"
            >
              生产版本：{activeRelease ? activeRelease.version_tag : "未初始化"}
            </span>
            {maint?.in_maintenance && (
              <span className="rounded-md bg-red-600 px-2 py-0.5 text-xs font-semibold text-white">
                维护模式中
              </span>
            )}
          </>
        }
        rightSlot={
          <span
            data-testid="draft-changes-badge"
            className={`rounded-md px-2.5 py-1 text-xs font-medium ${
              totalChanges > 0
                ? "bg-amber-400/20 text-amber-200 ring-1 ring-inset ring-amber-400/40"
                : "bg-black/20 text-slate-300"
            }`}
          >
            草稿未发布变更：{totalChanges} 项
          </span>
        }
        subNav={NAV_ITEMS.map((item) => (
          <NavLink
            key={item.to}
            to={item.to}
            className={({ isActive }) =>
              `whitespace-nowrap rounded-md px-3 py-1.5 text-xs font-medium transition ${
                isActive
                  ? "bg-white text-slate-900 shadow-sm"
                  : "text-white/80 hover:bg-white/10 hover:text-white"
              }`
            }
          >
            {item.label}
          </NavLink>
        ))}
      />

      <main className="mx-auto max-w-7xl px-4 py-5">{children}</main>
    </div>
  );
};
