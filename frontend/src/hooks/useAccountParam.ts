import { useCallback } from "react";
import { useSearchParams } from "react-router-dom";
import type { AccountType } from "@/api/client";
import { normalizeAccountParam } from "@/lib/format";

export function useAccountParam() {
  const [searchParams, setSearchParams] = useSearchParams();
  const account: AccountType = normalizeAccountParam(searchParams.get("account"));

  const setAccount = useCallback(
    (nextAccount: AccountType) => {
      const normalized = normalizeAccountParam(nextAccount);
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          if (normalized === "paper") {
            next.delete("account");
          } else {
            next.set("account", normalized);
          }
          return next;
        },
        { replace: true }
      );
    },
    [setSearchParams]
  );

  return {
    account,
    setAccount,
    searchParams,
    setSearchParams,
  };
}
