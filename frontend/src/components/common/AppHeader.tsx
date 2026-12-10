import React from "react";
import { WorkspaceSwitcher } from "./WorkspaceSwitcher";

interface AppHeaderProps {
  testId?: string;
  tone?: "default" | "live";
  workspace: "front" | "admin";
  frontTo?: string;
  badge: React.ReactNode;
  versionSlot?: React.ReactNode;
  centerSlot?: React.ReactNode;
  rightSlot?: React.ReactNode;
  subNav?: React.ReactNode;
}

export const AppHeader: React.FC<AppHeaderProps> = ({
  testId,
  tone = "default",
  workspace,
  frontTo = "/front",
  badge,
  versionSlot,
  centerSlot,
  rightSlot,
  subNav,
}) => {
  const bgClass =
    tone === "live"
      ? "bg-gradient-to-r from-red-700 via-orange-600 to-red-700 text-white"
      : "bg-slate-800 text-slate-100";

  return (
    <header
      data-testid={testId}
      className={`sticky top-0 z-30 shadow-sm ${bgClass}`}
    >
      <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3 px-4 py-3">
        <div className="flex flex-wrap items-center gap-3">
          {badge}
          <span className="text-base font-semibold tracking-tight text-white">
            AStock Quant
          </span>
          {versionSlot}
        </div>

        {centerSlot}

        <div className="flex items-center gap-3">
          {rightSlot}
          <WorkspaceSwitcher
            current={workspace}
            variant="dark"
            frontTo={frontTo}
          />
        </div>
      </div>

      {subNav && (
        <nav className="border-t border-white/10 bg-slate-900/50">
          <div className="mx-auto flex max-w-7xl gap-1 overflow-x-auto px-4 py-1.5">
            {subNav}
          </div>
        </nav>
      )}
    </header>
  );
};
