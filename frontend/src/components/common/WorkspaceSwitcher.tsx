import React from "react";
import { Link } from "react-router-dom";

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
  variant = "light",
  frontTo = "/front",
  adminTo = "/admin/releases",
}) => {
  const isDark = variant === "dark";
  const containerClass = isDark
    ? "inline-flex items-center gap-0.5 rounded-md bg-black/20 p-0.5 text-xs font-medium"
    : "inline-flex items-center gap-0.5 rounded-md border border-[#eff0f3] bg-[#f7f7f8] p-0.5 text-xs font-medium";

  const activeClass = isDark
    ? "bg-white text-[#111317] font-semibold shadow-xs"
    : "bg-white text-[#111317] font-semibold shadow-[0_1px_2px_rgba(17,19,23,0.06)]";

  const inactiveClass = isDark
    ? "text-white/80 hover:text-white"
    : "text-[#4b525c] hover:text-[#111317]";

  return (
    <div data-testid="workspace-switcher" aria-label="前后台切换" className={containerClass}>
      <Link
        to={frontTo}
        data-testid="workspace-switch-front"
        aria-current={current === "front" ? "page" : undefined}
        className={`inline-flex items-center rounded px-2.5 py-1 transition ${
          current === "front" ? activeClass : inactiveClass
        }`}
      >
        前台
      </Link>
      <Link
        to={adminTo}
        data-testid="workspace-switch-admin"
        aria-current={current === "admin" ? "page" : undefined}
        onMouseEnter={current === "front" ? preloadAdminEntry : undefined}
        onFocus={current === "front" ? preloadAdminEntry : undefined}
        className={`inline-flex items-center rounded px-2.5 py-1 transition ${
          current === "admin" ? activeClass : inactiveClass
        }`}
      >
        后台
      </Link>
    </div>
  );
};
