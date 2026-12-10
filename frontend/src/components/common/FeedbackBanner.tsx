import React, { useEffect } from "react";
import { AlertCircle, CheckCircle2, X } from "lucide-react";

export interface FeedbackMessage {
  kind: "ok" | "err";
  text: string;
}

interface FeedbackBannerProps {
  feedback: FeedbackMessage | null;
  onDismiss: () => void;
}

export const FeedbackBanner: React.FC<FeedbackBannerProps> = ({
  feedback,
  onDismiss,
}) => {
  useEffect(() => {
    if (!feedback || feedback.kind !== "ok") return;
    const timer = window.setTimeout(() => {
      onDismiss();
    }, 5000);
    return () => window.clearTimeout(timer);
  }, [feedback, onDismiss]);

  if (!feedback) return null;

  const isOk = feedback.kind === "ok";
  return (
    <div
      role="status"
      aria-live={isOk ? "polite" : "assertive"}
      className={`fixed right-4 top-16 z-50 flex max-w-md items-start gap-2.5 rounded-lg border px-4 py-3 text-xs shadow-lg backdrop-blur-xs ${
        isOk
          ? "border-emerald-200 border-l-2 border-l-emerald-600 bg-white/95 text-emerald-900"
          : "border-red-200 border-l-2 border-l-red-600 bg-red-50/95 text-red-900"
      }`}
    >
      {isOk ? (
        <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-emerald-600" />
      ) : (
        <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-red-600" />
      )}
      <span className="flex-1 leading-relaxed">{feedback.text}</span>
      <button
        type="button"
        onClick={onDismiss}
        aria-label="关闭提示"
        className="shrink-0 rounded p-0.5 opacity-60 transition hover:bg-black/5 hover:opacity-100 cursor-pointer"
      >
        <X className="h-3.5 w-3.5" />
      </button>
    </div>
  );
};
