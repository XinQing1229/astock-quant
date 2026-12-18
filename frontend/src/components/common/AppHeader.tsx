import React from "react";
import { WorkspaceSwitcher } from "./WorkspaceSwitcher";

interface AppHeaderProps {
  testId?: string;
  workspace: "front" | "admin";
  frontTo?: string;
  badge?: React.ReactNode;
  versionSlot?: React.ReactNode;
  centerSlot?: React.ReactNode;
  rightSlot?: React.ReactNode;
  subNav?: React.ReactNode;
}

export const AppHeader: React.FC<AppHeaderProps> = ({
  testId,
  workspace,
  frontTo = "/front",
  badge,
  versionSlot,
  centerSlot,
  rightSlot,
  subNav,
}) => {
  return (
    <header
      data-testid={testId}
      className="sticky top-0 z-40 border-b border-[#e5e7eb] bg-white/95 text-[#111317] backdrop-blur-xs"
    >
      <div className="mx-auto flex min-h-[52px] max-w-7xl flex-wrap items-center justify-between gap-4 px-6 py-2">
        <div className="flex flex-wrap items-center gap-4">
          <div className="inline-flex items-center gap-2">
            <span
              aria-hidden="true"
              className="inline-flex h-5 w-5 items-center justify-center rounded bg-[#111317] font-mono text-[11px] font-semibold text-white"
            >
              A
            </span>
            <span className="text-sm font-semibold tracking-tight text-[#111317]">
              AStock Quant
            </span>
          </div>

          <span className="hidden h-4 w-px bg-[#e5e7eb] sm:inline-block" aria-hidden="true" />

          {centerSlot}
          {badge}
          {versionSlot}
        </div>

        <div className="flex flex-wrap items-center gap-3">
          {rightSlot}
          <WorkspaceSwitcher current={workspace} variant="light" frontTo={frontTo} />
        </div>
      </div>

      {subNav && (
        <nav className="border-t border-[#eff0f3] bg-[#f7f7f8]">
          <div className="mx-auto flex max-w-7xl items-center gap-1 overflow-x-auto px-6 py-1.5">
            {subNav}
          </div>
        </nav>
      )}
    </header>
  );
};
