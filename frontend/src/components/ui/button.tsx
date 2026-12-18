import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const buttonVariants = cva(
  "inline-flex items-center justify-center gap-1.5 rounded-md font-medium transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#111317]/20 disabled:pointer-events-none disabled:opacity-45 cursor-pointer",
  {
    variants: {
      variant: {
        primary: "bg-[#111317] text-white hover:bg-[#262a33]",
        secondary: "bg-[#f7f7f8] text-[#111317] hover:bg-[#eceef1]",
        outline:
          "border border-[#e5e7eb] bg-white text-[#111317] hover:bg-[#f7f7f8] hover:border-[#d1d5db]",
        ghost: "text-[#4b525c] hover:bg-[#f7f7f8] hover:text-[#111317]",
        danger: "bg-red-600 text-white hover:bg-red-700",
        buy: "bg-red-600 text-white hover:bg-red-700",
        sell: "bg-green-600 text-white hover:bg-green-700",
        amber: "bg-amber-600 text-white hover:bg-amber-700",
      },
      size: {
        xs: "h-6.5 px-2.5 text-[11px]",
        sm: "h-8 px-3 text-xs",
        md: "h-8.5 px-3.5 text-xs font-medium",
      },
    },
    defaultVariants: {
      variant: "primary",
      size: "sm",
    },
  }
);

export interface ButtonProps
  extends React.ButtonHTMLAttributes<HTMLButtonElement>, VariantProps<typeof buttonVariants> {}

export const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant, size, type = "button", ...props }, ref) => (
    <button
      ref={ref}
      type={type}
      className={cn(buttonVariants({ variant, size }), className)}
      {...props}
    />
  )
);
Button.displayName = "Button";

export { buttonVariants };
