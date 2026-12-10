import { useCallback, useState } from "react";
import type { FeedbackMessage } from "@/components/common/FeedbackBanner";

export function useFeedback() {
  const [feedback, setFeedback] = useState<FeedbackMessage | null>(null);

  const showSuccess = useCallback((text: string) => {
    setFeedback({ kind: "ok", text });
  }, []);

  const showError = useCallback((err: unknown, fallback = "操作失败", prefix = "") => {
    const raw = err instanceof Error ? err.message : fallback;
    setFeedback({ kind: "err", text: prefix ? `${prefix}${raw}` : raw });
  }, []);

  const clearFeedback = useCallback(() => {
    setFeedback(null);
  }, []);

  return {
    feedback,
    setFeedback,
    showSuccess,
    showError,
    clearFeedback,
  };
}
