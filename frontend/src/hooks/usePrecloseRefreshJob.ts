import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  fetchActivePrecloseRefresh,
  subscribeJobEvents,
  triggerPrecloseRefresh,
  type AccountType,
  type AsyncJobRecord,
} from "@/api/client";

export function usePrecloseRefreshJob(account: AccountType) {
  const queryClient = useQueryClient();
  const [activeJob, setActiveJob] = useState<AsyncJobRecord | null>(null);
  const [refreshError, setRefreshError] = useState<string>("");
  const unsubRef = useRef<(() => void) | null>(null);

  const attachJobStream = useCallback(
    (job: AsyncJobRecord, targetAccount: AccountType) => {
      unsubRef.current?.();
      unsubRef.current = null;
      setActiveJob(job);
      if (job.status === "succeeded") {
        void queryClient.invalidateQueries({
          queryKey: ["front-decision", targetAccount, "preclose"],
        });
        return;
      }
      if (job.status === "failed" || job.status === "cancelled") {
        setRefreshError(
          job.error_message || "14:30 盘口刷新失败，已保留上一份有效快照。"
        );
        return;
      }
      unsubRef.current = subscribeJobEvents(
        job.job_id,
        (nextJob) => {
          setActiveJob(nextJob);
          if (nextJob.status === "succeeded") {
            void queryClient.invalidateQueries({
              queryKey: ["front-decision", targetAccount, "preclose"],
            });
          } else if (
            nextJob.status === "failed" ||
            nextJob.status === "cancelled"
          ) {
            setRefreshError(
              nextJob.error_message || "14:30 盘口刷新失败，已保留上一份有效快照。"
            );
          }
        },
        (err) => {
          setRefreshError(`进度连接异常：${err.message}`);
        }
      );
    },
    [queryClient]
  );

  useEffect(() => {
    let cancelled = false;
    unsubRef.current?.();
    unsubRef.current = null;
    setActiveJob(null);
    setRefreshError("");

    void fetchActivePrecloseRefresh(account, "preclose")
      .then((runningJob) => {
        if (cancelled || !runningJob) return;
        attachJobStream(runningJob, account);
      })
      .catch(() => {
        // Ignore transient recovery errors; user can still trigger refresh manually
      });

    return () => {
      cancelled = true;
      unsubRef.current?.();
      unsubRef.current = null;
    };
  }, [account, attachJobStream]);

  const triggerRefresh = useCallback(async () => {
    setRefreshError("");
    unsubRef.current?.();
    unsubRef.current = null;
    try {
      const res = await triggerPrecloseRefresh(account);
      attachJobStream(
        {
          job_id: res.job_id,
          job_type: "preclose_refresh",
          lock_class: "DATA_WRITE",
          status: res.status,
          progress_pct: res.status === "succeeded" ? 100 : 5,
          stage: res.reused ? "running" : "queued",
          error_message: "",
          created_at: new Date().toISOString(),
        },
        account
      );
    } catch (err) {
      setRefreshError(
        err instanceof Error ? err.message : "提交 14:30 刷新任务失败"
      );
    }
  }, [account, attachJobStream]);

  const isRefreshing =
    activeJob !== null &&
    (activeJob.status === "queued" || activeJob.status === "running");

  return {
    activeJob,
    isRefreshing,
    refreshError,
    triggerRefresh,
  };
}
