import { useEffect, useRef, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import {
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
}

export function useAdminJobRunner(options?: UseAdminJobRunnerOptions) {
  const [activeJob, setActiveJob] = useState<AsyncJobRecord | null>(null);
  const [resultsByKind, setResultsByKind] = useState<Record<string, Record<string, unknown>>>({});
  const unsubRef = useRef<(() => void) | null>(null);
  const onSucceededRef = useRef(options?.onSucceeded);
  onSucceededRef.current = options?.onSucceeded;

  useEffect(() => {
    return () => {
      unsubRef.current?.();
    };
  }, []);

  const handleSuccessResult = (job: AsyncJobRecord, fallbackKind: string) => {
    if (job.status !== "succeeded" || !job.result_ref) return;
    const ref = job.result_ref as Record<string, unknown>;
    const kind = String(ref.kind ?? fallbackKind);
    setResultsByKind((prev) => ({ ...prev, [kind]: ref }));
    onSucceededRef.current?.(kind, ref);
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
      const job = resp.job;
      setActiveJob(job);
      unsubRef.current?.();
      if (job.status === "succeeded" && job.result_ref) {
        handleSuccessResult(job, fallbackKind);
        return;
      }
      if (job.status === "failed" || job.status === "cancelled") {
        return;
      }
      unsubRef.current = subscribeAdminJobEvents(job.job_id, (updated) => {
        setActiveJob(updated);
        handleSuccessResult(updated, fallbackKind);
      });
    },
  });

  return {
    activeJob,
    resultsByKind,
    isSubmitting: submitMutation.isPending,
    submitJob: submitMutation.mutate,
  };
}
