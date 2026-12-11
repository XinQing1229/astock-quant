import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const badgeVariants = cva(
  "inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-semibold",
  {
    variants: {
      variant: {
        default: "bg-slate-100 text-slate-700 ring-1 ring-inset ring-slate-200",
        muted: "bg-slate-100 text-slate-500",
        buy: "bg-red-50 text-red-700 ring-1 ring-inset ring-red-200/80",
        sell: "bg-green-50 text-green-700 ring-1 ring-inset ring-green-200/80",
        warning: "bg-amber-50 text-amber-800 ring-1 ring-inset ring-amber-200",
        danger: "bg-red-100 text-red-700 ring-1 ring-inset ring-red-200",
      },
    },
    defaultVariants: {
      variant: "default",
    },
  }
);

export interface BadgeProps
  extends React.HTMLAttributes<HTMLSpanElement>, VariantProps<typeof badgeVariants> {}

export const Badge: React.FC<BadgeProps> = ({ className, variant, ...props }) => (
  <span className={cn(badgeVariants({ variant }), className)} {...props} />
);

export { badgeVariants };
