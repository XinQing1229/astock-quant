import React from "react";
import { Link } from "react-router-dom";
import { LayoutDashboard, Settings2 } from "lucide-react";

interface WorkspaceSwitcherProps {
  current: "front" | "admin";
  variant?: "dark" | "light";
  frontTo?: string;
  adminTo?: string;
}

const preloadAdminEntry = () => {
  void import("@/components/admin/AdminLayout");
  void import("@/pages/admin/ReleaseCenterPage");
};

export const WorkspaceSwitcher: React.FC<WorkspaceSwitcherProps> = ({
  current,
  variant = "dark",
  frontTo = "/front",
  adminTo = "/admin/releases",
}) => {
  const isDark = variant === "dark";
  const containerClass = isDark
    ? "inline-flex items-center rounded-lg bg-black/20 p-0.5 text-xs font-medium"
    : "inline-flex items-center rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs font-medium";

  const activeClass = isDark
    ? "bg-white text-slate-900 shadow-sm"
    : "bg-slate-900 text-white shadow-sm";

  const inactiveClass = isDark
    ? "text-white/80 hover:text-white"
    : "text-slate-600 hover:text-slate-900";

  return (
    <div data-testid="workspace-switcher" aria-label="前后台切换" className={containerClass}>
      <Link
        to={frontTo}
        data-testid="workspace-switch-front"
        aria-current={current === "front" ? "page" : undefined}
        className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 transition ${
          current === "front" ? activeClass : inactiveClass
        }`}
      >
        <LayoutDashboard className="w-3.5 h-3.5" />
        <span>前台</span>
      </Link>
      <Link
        to={adminTo}
        data-testid="workspace-switch-admin"
        aria-current={current === "admin" ? "page" : undefined}
        onMouseEnter={current === "front" ? preloadAdminEntry : undefined}
        onFocus={current === "front" ? preloadAdminEntry : undefined}
        className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 transition ${
          current === "admin" ? activeClass : inactiveClass
        }`}
      >
        <Settings2 className="w-3.5 h-3.5" />
        <span>后台</span>
      </Link>
    </div>
  );
};
