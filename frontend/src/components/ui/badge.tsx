import React from "react";
import { cn } from "@/lib/utils";

export type BadgeTone = "neutral" | "emerald" | "rose" | "amber" | "indigo" | "sky";

const TONE_CLASSES: Record<BadgeTone, string> = {
  neutral: "bg-slate-200 text-slate-700",
  emerald: "bg-emerald-100 text-emerald-800",
  rose: "bg-red-100 text-red-700",
  amber: "bg-amber-100 text-amber-800",
  indigo: "bg-indigo-100 text-indigo-800",
  sky: "bg-sky-100 text-sky-800",
};

export interface BadgeProps extends React.HTMLAttributes<HTMLSpanElement> {
  tone?: BadgeTone;
}

export const Badge: React.FC<BadgeProps> = ({
  tone = "neutral",
  className,
  children,
  ...rest
}) => (
  <span
    className={cn(
      "inline-flex items-center rounded px-1.5 py-0.5 text-[11px] font-semibold",
      TONE_CLASSES[tone],
      className
    )}
    {...rest}
  >
    {children}
  </span>
);
