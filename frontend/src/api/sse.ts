import type { components } from "./types";
import { fetchFrontJob } from "./front";
import { fetchAdminJob } from "./admin";

type AsyncJobRecord = components["schemas"]["AsyncJobRecord"];

const TERMINAL_STATUSES = new Set(["succeeded", "failed", "cancelled"]);
const BACKOFF_DELAYS_MS = [1000, 2000, 4000];
const HIDDEN_POLL_INTERVAL_MS = 5000;
const MAX_CONSECUTIVE_POLL_ERRORS = 8;

function subscribeSseJobEvents(
  eventsBaseUrl: string,
  pollFetcher: (id: string) => Promise<AsyncJobRecord>,
  pollIntervalMs: number,
  errorIntervalMs: number,
  jobId: string,
  onUpdate: (job: AsyncJobRecord) => void,
  onError?: (err: Error) => void
): () => void {
  let closed = false;
  let retryAttempt = 0;
  let consecutivePollErrors = 0;
  let lastEventId = "";
  let es: EventSource | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;

  const isDocumentHidden = () =>
    typeof document !== "undefined" && document.visibilityState === "hidden";

  const cleanup = () => {
    closed = true;
    if (es) {
      es.close();
      es = null;
    }
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
    if (typeof document !== "undefined") {
      document.removeEventListener("visibilitychange", onVisibilityChange);
    }
  };

  const schedulePoll = (baseDelayMs: number) => {
    if (closed) return;
    if (timer) clearTimeout(timer);
    const delay = isDocumentHidden() ? Math.max(baseDelayMs, HIDDEN_POLL_INTERVAL_MS) : baseDelayMs;
    timer = setTimeout(() => {
      void pollFallback();
    }, delay);
  };

  const pollFallback = async () => {
    if (closed) return;
    try {
      const job = await pollFetcher(jobId);
      if (closed) return;
      consecutivePollErrors = 0;
      onUpdate(job);
      if (TERMINAL_STATUSES.has(job.status)) {
        cleanup();
        return;
      }
      schedulePoll(pollIntervalMs);
    } catch (err) {
      if (closed) return;
      consecutivePollErrors += 1;
      const errorObj = err instanceof Error ? err : new Error(String(err));
      if (consecutivePollErrors >= MAX_CONSECUTIVE_POLL_ERRORS) {
        onError?.(new Error(`连续轮询失败，已暂停进度监听：${errorObj.message}`));
        cleanup();
        return;
      }
      if (consecutivePollErrors === 1) {
        onError?.(errorObj);
      }
      const backedOff = Math.min(errorIntervalMs * consecutivePollErrors, 15_000);
      schedulePoll(backedOff);
    }
  };

  const onVisibilityChange = () => {
    if (closed || isDocumentHidden()) return;
    // When returning to foreground during polling fallback, refresh immediately
    if (!es && timer) {
      clearTimeout(timer);
      timer = null;
      void pollFallback();
    }
  };

  if (typeof document !== "undefined") {
    document.addEventListener("visibilitychange", onVisibilityChange);
  }

  const connectSse = () => {
    if (closed) return;
    if (typeof EventSource === "undefined") {
      void pollFallback();
      return;
    }
    const qs = lastEventId ? `?last_event_id=${encodeURIComponent(lastEventId)}` : "";
    es = new EventSource(`${eventsBaseUrl}${qs}`);
    es.addEventListener("progress", (ev) => {
      if (closed) return;
      try {
        const msgEv = ev as MessageEvent;
        if (msgEv.lastEventId) {
          lastEventId = msgEv.lastEventId;
        }
        const job = JSON.parse(msgEv.data) as AsyncJobRecord;
        retryAttempt = 0;
        onUpdate(job);
        if (TERMINAL_STATUSES.has(job.status)) {
          cleanup();
        }
      } catch {
        // Ignore malformed event
      }
    });
    es.onerror = () => {
      if (closed) return;
      if (es) {
        es.close();
        es = null;
      }
      if (retryAttempt < BACKOFF_DELAYS_MS.length) {
        const delay = BACKOFF_DELAYS_MS[retryAttempt];
        retryAttempt += 1;
        timer = setTimeout(connectSse, delay);
      } else {
        void pollFallback();
      }
    };
  };

  connectSse();
  return cleanup;
}

export function subscribeAdminJobEvents(
  jobId: string,
  onUpdate: (job: AsyncJobRecord) => void,
  onError?: (err: Error) => void
): () => void {
  return subscribeSseJobEvents(
    `/api/admin/jobs/${encodeURIComponent(jobId)}/events`,
    fetchAdminJob,
    1200,
    2500,
    jobId,
    onUpdate,
    onError
  );
}

export function subscribeJobEvents(
  jobId: string,
  onUpdate: (job: AsyncJobRecord) => void,
  onError?: (err: Error) => void
): () => void {
  return subscribeSseJobEvents(
    `/api/front/jobs/${encodeURIComponent(jobId)}/events`,
    fetchFrontJob,
    1500,
    3000,
    jobId,
    onUpdate,
    onError
  );
}
