import * as React from "react";
import { createPortal } from "react-dom";
import { useModalBehavior } from "@/hooks/useModalBehavior";
import { cn } from "@/lib/utils";

export interface DialogProps {
  open: boolean;
  onClose: () => void;
  closeDisabled?: boolean;
  testId?: string;
  ariaLabel?: string;
  ariaLabelledBy?: string;
  contentClassName?: string;
  children: React.ReactNode;
}

export const Dialog: React.FC<DialogProps> = ({
  open,
  onClose,
  closeDisabled = false,
  testId,
  ariaLabel,
  ariaLabelledBy,
  contentClassName,
  children,
}) => {
  const dialogRef = React.useRef<HTMLDivElement | null>(null);
  useModalBehavior(open, onClose, closeDisabled, dialogRef);

  if (!open) return null;

  const content = (
    <div data-testid={testId} className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div
        className="fixed inset-0 bg-[#111317]/30 transition-opacity"
        onClick={() => {
          if (!closeDisabled) onClose();
        }}
        aria-hidden="true"
      />
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-label={ariaLabel}
        aria-labelledby={ariaLabelledBy}
        tabIndex={-1}
        className={cn(
          "relative z-10 w-full max-w-md overflow-hidden rounded-lg border border-[#e5e7eb] bg-white shadow-[0_18px_44px_-14px_rgba(17,19,23,0.16)] focus:outline-none",
          contentClassName
        )}
      >
        {children}
      </div>
    </div>
  );

  return typeof document !== "undefined" ? createPortal(content, document.body) : content;
};
