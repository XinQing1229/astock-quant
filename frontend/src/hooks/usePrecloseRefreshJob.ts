import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  fetchActivePrecloseRefresh,
  subscribeJobEvents,
  triggerPrecloseRefresh,
  type AccountType,
  type AsyncJobRecord,
} from "@/api/client";
import { queryKeys } from "@/api/queryKeys";

export function usePrecloseRefreshJob(account: AccountType) {
  const queryClient = useQueryClient();
  const [jobState, setJobState] = useState<{
    account: AccountType;
    job: AsyncJobRecord | null;
    error: string;
  }>({ account, job: null, error: "" });
  const [checkedAccount, setCheckedAccount] = useState<AccountType | null>(null);
  const unsubRef = useRef<(() => void) | null>(null);
  const mountedRef = useRef(true);
  const accountRef = useRef<AccountType>(account);
  const requestSeqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      unsubRef.current?.();
      unsubRef.current = null;
    };
  }, []);

  const attachJobStream = useCallback(
    (job: AsyncJobRecord, targetAccount: AccountType) => {
      if (!mountedRef.current || accountRef.current !== targetAccount) return;
      unsubRef.current?.();
      unsubRef.current = null;
      if (job.status === "succeeded") {
        setJobState({ account: targetAccount, job, error: "" });
        void queryClient.invalidateQueries({
          queryKey: queryKeys.front.decision(targetAccount, "preclose"),
        });
        return;
      }
      if (job.status === "failed" || job.status === "cancelled") {
        setJobState({
          account: targetAccount,
          job,
          error: job.error_message || "行情与信号刷新失败，已保留上一份有效快照。",
        });
        return;
      }
      setJobState({ account: targetAccount, job, error: "" });
      unsubRef.current = subscribeJobEvents(
        job.job_id,
        (nextJob) => {
          if (!mountedRef.current || accountRef.current !== targetAccount) return;
          if (nextJob.status === "succeeded") {
            setJobState({ account: targetAccount, job: nextJob, error: "" });
            void queryClient.invalidateQueries({
              queryKey: queryKeys.front.decision(targetAccount, "preclose"),
            });
          } else if (nextJob.status === "failed" || nextJob.status === "cancelled") {
            setJobState({
              account: targetAccount,
              job: nextJob,
              error: nextJob.error_message || "行情与信号刷新失败，已保留上一份有效快照。",
            });
          } else {
            setJobState((prev) => ({
              account: targetAccount,
              job: nextJob,
              error: prev.account === targetAccount ? prev.error : "",
            }));
          }
        },
        (err) => {
          if (!mountedRef.current || accountRef.current !== targetAccount) return;
          setJobState((prev) => ({
            account: targetAccount,
            job: prev.account === targetAccount ? prev.job : null,
            error: `进度连接异常：${err.message}`,
          }));
        }
      );
    },
    [queryClient]
  );

  useEffect(() => {
    let cancelled = false;
    accountRef.current = account;
    requestSeqRef.current += 1;
    unsubRef.current?.();
    unsubRef.current = null;

    void queryClient
      .fetchQuery({
        queryKey: queryKeys.front.activeRefresh(account, "preclose"),
        queryFn: () => fetchActivePrecloseRefresh(account, "preclose"),
        staleTime: 2_000,
      })
      .then((runningJob) => {
        if (cancelled) return;
        if (runningJob) {
          attachJobStream(runningJob, account);
        }
        setCheckedAccount(account);
      })
      .catch(() => {
        if (cancelled) return;
        // Ignore transient recovery errors; user can still trigger refresh manually
        setCheckedAccount(account);
      });

    return () => {
      cancelled = true;
      unsubRef.current?.();
      unsubRef.current = null;
    };
  }, [account, attachJobStream, queryClient]);

  const triggerRefresh = useCallback(
    async (options?: { forceRebalance?: boolean }): Promise<boolean> => {
      const targetAccount = account;
      const seq = (requestSeqRef.current += 1);
      queryClient.removeQueries({
        queryKey: queryKeys.front.activeRefresh(targetAccount, "preclose"),
      });
      setJobState((prev) => ({
        account: targetAccount,
        job: prev.account === targetAccount ? prev.job : null,
        error: "",
      }));
      unsubRef.current?.();
      unsubRef.current = null;
      try {
        const res = await triggerPrecloseRefresh(targetAccount, options);
        if (
          !mountedRef.current ||
          accountRef.current !== targetAccount ||
          requestSeqRef.current !== seq
        ) {
          return false;
        }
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
          targetAccount
        );
        return true;
      } catch (err) {
        if (
          !mountedRef.current ||
          accountRef.current !== targetAccount ||
          requestSeqRef.current !== seq
        ) {
          return false;
        }
        setJobState((prev) => ({
          account: targetAccount,
          job: prev.account === targetAccount ? prev.job : null,
          error: err instanceof Error ? err.message : "提交刷新任务失败",
        }));
        return false;
      }
    },
    [account, attachJobStream, queryClient]
  );

  const activeJob = jobState.account === account ? jobState.job : null;
  const refreshError = jobState.account === account ? jobState.error : "";

  const isRefreshing =
    activeJob !== null && (activeJob.status === "queued" || activeJob.status === "running");
  const activeCheckDone = checkedAccount === account;

  return {
    activeJob,
    activeCheckDone,
    isRefreshing,
    refreshError,
    triggerRefresh,
  };
}
