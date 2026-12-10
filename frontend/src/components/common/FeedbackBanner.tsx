import React from "react";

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
  if (!feedback) return null;
  return (
    <div
      role="status"
      className={`flex items-center justify-between gap-3 rounded-xl border px-4 py-3 text-sm ${
        feedback.kind === "ok"
          ? "border-emerald-200 bg-emerald-50 text-emerald-800"
          : "border-red-200 bg-red-50 text-red-700"
      }`}
    >
      <span>{feedback.text}</span>
      <button
        type="button"
        onClick={onDismiss}
        className="shrink-0 text-xs underline opacity-75 hover:opacity-100 cursor-pointer"
      >
        关闭
      </button>
    </div>
  );
};
