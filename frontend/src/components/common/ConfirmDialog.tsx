import React, { useId } from "react";
import { AlertTriangle, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog } from "@/components/ui/dialog";

export interface ConfirmDialogProps {
  open: boolean;
  title: string;
  description: string;
  confirmLabel?: string;
  cancelLabel?: string;
  tone?: "danger" | "default";
  pending?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

export const ConfirmDialog: React.FC<ConfirmDialogProps> = ({
  open,
  title,
  description,
  confirmLabel = "确认",
  cancelLabel = "取消",
  tone = "default",
  pending = false,
  onConfirm,
  onCancel,
}) => {
  const isDanger = tone === "danger";
  const titleId = useId();

  return (
    <Dialog
      open={open}
      onClose={onCancel}
      closeDisabled={pending}
      testId="confirm-dialog"
      ariaLabelledBy={titleId}
    >
      <div className="flex items-center justify-between border-b border-[#e5e7eb] bg-white px-5 py-4 text-[#111317]">
        <div className="flex items-center gap-2">
          {isDanger && <AlertTriangle className="h-4 w-4 shrink-0 text-red-600" />}
          <h3 id={titleId} className="text-sm font-semibold tracking-tight">
            {title}
          </h3>
        </div>
        <button
          type="button"
          onClick={onCancel}
          disabled={pending}
          className="cursor-pointer rounded-md p-1 text-[#646a73] transition hover:bg-[#f7f7f8] hover:text-[#111317] disabled:opacity-50"
          aria-label="关闭确认弹窗"
        >
          <X className="h-4 w-4" />
        </button>
      </div>

      <div className="space-y-4 p-5">
        <p className="whitespace-pre-line text-xs leading-relaxed text-[#4b525c]">{description}</p>
        <div className="flex items-center justify-end gap-2 pt-1">
          <Button variant="outline" size="sm" onClick={onCancel} disabled={pending}>
            {cancelLabel}
          </Button>
          <Button
            variant={isDanger ? "danger" : "primary"}
            size="sm"
            onClick={onConfirm}
            disabled={pending}
            data-testid="confirm-dialog-submit"
          >
            {pending ? "执行中..." : confirmLabel}
          </Button>
        </div>
      </div>
    </Dialog>
  );
};
