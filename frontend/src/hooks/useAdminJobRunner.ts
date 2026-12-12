import { useEffect, useRef, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import {
  cancelAdminJob,
  submitAdminJob,
  subscribeAdminJobEvents,
  type AsyncJobRecord,
} from "@/api/client";

export interface SubmitResearchJobInput {
  jobType: string;
  fallbackKind: string;
  payload: Record<string, unknown>;
}

export interface UseAdminJobRunnerOptions {
  onSucceeded?: (kind: string, resultRef: Record<string, unknown>) => void;
  onFailed?: (job: AsyncJobRecord) => void;
  onCancelled?: (job: AsyncJobRecord) => void;
  onError?: (err: Error) => void;
}

export function useAdminJobRunner(options?: UseAdminJobRunnerOptions) {
  const [activeJob, setActiveJob] = useState<AsyncJobRecord | null>(null);
  const [resultsByKind, setResultsByKind] = useState<Record<string, Record<string, unknown>>>({});
  const unsubRef = useRef<(() => void) | null>(null);
  const mountedRef = useRef(true);
  const onSucceededRef = useRef(options?.onSucceeded);
  const onFailedRef = useRef(options?.onFailed);
  const onCancelledRef = useRef(options?.onCancelled);
  const onErrorRef = useRef(options?.onError);

  useEffect(() => {
    onSucceededRef.current = options?.onSucceeded;
    onFailedRef.current = options?.onFailed;
    onCancelledRef.current = options?.onCancelled;
    onErrorRef.current = options?.onError;
  }, [options?.onSucceeded, options?.onFailed, options?.onCancelled, options?.onError]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      unsubRef.current?.();
      unsubRef.current = null;
    };
  }, []);

  const handleTerminalState = (job: AsyncJobRecord, fallbackKind: string) => {
    if (job.status === "succeeded" && job.result_ref) {
      const ref = job.result_ref as Record<string, unknown>;
      const kind = String(ref.kind ?? fallbackKind);
      setResultsByKind((prev) => ({ ...prev, [kind]: ref }));
      onSucceededRef.current?.(kind, ref);
    } else if (job.status === "failed") {
      onFailedRef.current?.(job);
    } else if (job.status === "cancelled") {
      onCancelledRef.current?.(job);
    }
  };

  const submitMutation = useMutation({
    mutationFn: async (input: SubmitResearchJobInput) => {
      const resp = await submitAdminJob({
        job_type: input.jobType,
        payload: input.payload,
        cooldown_sec: 0,
      });
      return { resp, fallbackKind: input.fallbackKind };
    },
    onSuccess: ({ resp, fallbackKind }) => {
      if (!mountedRef.current) return;
      const job = resp.job;
      setActiveJob(job);
      unsubRef.current?.();
      unsubRef.current = null;
      if (job.status === "succeeded" || job.status === "failed" || job.status === "cancelled") {
        handleTerminalState(job, fallbackKind);
        return;
      }
      unsubRef.current = subscribeAdminJobEvents(
        job.job_id,
        (updated) => {
          if (!mountedRef.current) return;
          setActiveJob(updated);
          handleTerminalState(updated, fallbackKind);
        },
        (err) => {
          if (!mountedRef.current) return;
          onErrorRef.current?.(err);
        }
      );
    },
  });

  const cancelMutation = useMutation({
    mutationFn: (jobId: string) => cancelAdminJob(jobId),
    onSuccess: () => {
      unsubRef.current?.();
      unsubRef.current = null;
      if (!mountedRef.current) return;
      setActiveJob((prev) => (prev ? { ...prev, status: "cancelled" } : prev));
    },
  });

  return {
    activeJob,
    resultsByKind,
    isSubmitting: submitMutation.isPending,
    isCancelling: cancelMutation.isPending,
    submitJob: submitMutation.mutate,
    cancelActiveJob: () => {
      if (activeJob && (activeJob.status === "queued" || activeJob.status === "running")) {
        cancelMutation.mutate(activeJob.job_id);
      }
    },
  };
}
