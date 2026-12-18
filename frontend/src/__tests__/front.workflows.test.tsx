import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { AppRouter } from "@/router";
import { queryKeys } from "@/api/queryKeys";

function jsonResp(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makePrecloseDecision(account: string = "paper") {
  return {
    account,
    mode: "preclose",
    as_of_date: "2026-12-10",
    generated_at: "2026-12-10T14:35:00+08:00",
    age_seconds: 30,
    release_id: 2,
    version_tag: "v2",
    profile_name: "aggressive",
    is_intraday_preview: false,
    has_newer_release: false,
    market_regime: { regime: "BULL", max_total_exposure: 0.9 },
    account_summary: {
      total_equity: 200000,
      cash: 115000,
      position_ratio: 0.425,
      total_pnl: 1200,
      total_pnl_pct: 0.006,
    },
    actionable_orders: [
      {
        code: "SH601318",
        name: "中国平安",
        action: "BUY",
        side: "BUY",
        score: 86.2,
        current_shares: 0,
        available_shares: 0,
        target_shares: 300,
        delta_shares: 300,
        ref_price: 48.0,
        suggested_limit_price: 48.05,
        suggested_shares: 300,
        confirmed_shares: 0,
        remaining_shares: 300,
        status: "pending",
      },
      {
        code: "SH600519",
        name: "贵州茅台",
        action: "SELL",
        side: "SELL",
        score: 41.5,
        current_shares: 100,
        available_shares: 100,
        target_shares: 0,
        delta_shares: -100,
        ref_price: 1500.0,
        suggested_limit_price: 1498.5,
        suggested_shares: 100,
        confirmed_shares: 0,
        remaining_shares: 100,
        status: "pending",
      },
    ],
    holdings: [],
    top_candidates: [],
    pending_corporate_actions: [],
  };
}

function renderApp(initialPath: string, prefill?: (qc: QueryClient) => void) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  prefill?.(qc);
  return {
    qc,
    ...render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={[initialPath]}>
          <AppRouter />
        </MemoryRouter>
      </QueryClientProvider>
    ),
  };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("Front-Desk Core Workflows", () => {
  it("executes paper one-click batch confirm with sells-before-buys payload and refreshes decision", async () => {
    let confirmBody: Record<string, unknown> | null = null;
    let decisionCalls = 0;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/front/decision/refresh/active")) {
        return jsonResp(null);
      }
      if (url.includes("/api/front/decision?")) {
        decisionCalls += 1;
        return jsonResp(makePrecloseDecision("paper"));
      }
      if (url.includes("/api/front/trades/confirm")) {
        confirmBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        return jsonResp({ recorded: [], confirmations: [] });
      }
      return jsonResp({});
    });

    renderApp("/front?account=paper");

    const batchBtn = await screen.findByTestId("batch-confirm-paper-btn");
    expect(batchBtn).toHaveTextContent("一键全部入账 (2 笔)");
    fireEvent.click(batchBtn);

    const dialog = await screen.findByTestId("confirm-dialog");
    expect(dialog).toHaveTextContent("卖出 1 笔");
    expect(dialog).toHaveTextContent("买入 1 笔");

    fireEvent.click(screen.getByTestId("confirm-dialog-submit"));

    await waitFor(() => {
      expect(confirmBody).not.toBeNull();
    });

    expect(confirmBody!.account).toBe("paper");
    expect(confirmBody!.trade_date).toBe("2026-12-10");
    expect(confirmBody!.expected_active_release_id).toBe(2);
    expect(typeof confirmBody!.submission_batch_uuid).toBe("string");
    expect(String(confirmBody!.submission_batch_uuid).length).toBeGreaterThan(8);

    const entries = confirmBody!.entries as Array<Record<string, unknown>>;
    expect(entries).toHaveLength(2);
    expect(entries[0]).toMatchObject({
      code: "SH600519",
      side: "SELL",
      shares: 100,
      price: 1498.5,
    });
    expect(entries[1]).toMatchObject({
      code: "SH601318",
      side: "BUY",
      shares: 300,
      price: 48.05,
    });

    expect(
      await screen.findByText(/模拟盘已一键入账 2 笔建议单（卖 1 笔 \/ 买 1 笔）/)
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(decisionCalls).toBeGreaterThanOrEqual(2);
    });
  });

  it("surfaces backend 409 error banner when batch confirm fails", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/front/decision/refresh/active")) {
        return jsonResp(null);
      }
      if (url.includes("/api/front/decision?")) {
        return jsonResp(makePrecloseDecision("paper"));
      }
      if (url.includes("/api/front/trades/confirm")) {
        return jsonResp({ detail: "可用现金不足，事务已回滚" }, 409);
      }
      return jsonResp({});
    });

    renderApp("/front?account=paper");

    fireEvent.click(await screen.findByTestId("batch-confirm-paper-btn"));
    fireEvent.click(await screen.findByTestId("confirm-dialog-submit"));

    expect(await screen.findByText(/一键入账失败：可用现金不足，事务已回滚/)).toBeInTheDocument();
    expect(screen.queryByTestId("confirm-dialog")).not.toBeInTheDocument();
  });

  it("normalizes legacy ?account=live to paper and submits skip order payload", async () => {
    let skipBody: Record<string, unknown> | null = null;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/front/decision/refresh/active")) {
        return jsonResp(null);
      }
      if (url.includes("/api/front/decision?")) {
        return jsonResp(makePrecloseDecision("paper"));
      }
      if (url.includes("/api/front/orders/skip")) {
        skipBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        return jsonResp({ status: "skipped" });
      }
      return jsonResp({});
    });

    renderApp("/front?account=live");

    await screen.findByTestId("order-row-SH601318");
    expect(screen.getByTestId("batch-confirm-paper-btn")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("quick-skip-btn-SH601318"));
    const modal = await screen.findByTestId("order-confirm-modal");
    expect(modal).toHaveTextContent("跳过买入建议");

    fireEvent.click(screen.getByTestId("skip-order-btn"));

    await waitFor(() => {
      expect(skipBody).not.toBeNull();
    });
    expect(skipBody).toMatchObject({
      account: "paper",
      trade_date: "2026-12-10",
      expected_active_release_id: 2,
      code: "SH601318",
      side: "BUY",
    });
  });

  it("displays stale-date warning banner on ReviewPage when review lags behind preclose date", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/front/decision?")) {
        return jsonResp({
          ...makePrecloseDecision("paper"),
          mode: "review",
          as_of_date: "2026-12-09",
          generated_at: "2026-12-09T15:40:00+08:00",
          daily_pnl_breakdown: {
            total_daily_pnl: 850,
            total_daily_return: 0.0042,
            excess_vs_benchmark: 0.002,
            positions: [],
          },
          review_delta: {
            prev_report_date: "2026-12-08",
            new_top_candidates: [],
            action_transitions: [],
          },
          conditional_orders: [],
        });
      }
      return jsonResp({});
    });

    renderApp("/front/review?account=paper", (qc) => {
      qc.setQueryData(queryKeys.front.decision("paper", "preclose"), {
        as_of_date: "2026-12-10",
      });
    });

    const banner = await screen.findByTestId("review-stale-date-banner");
    expect(banner).toHaveTextContent("2026-12-09");
    expect(banner).toHaveTextContent("2026-12-10");
  });

  it("loads symbol detail from URL ?code= and requests live_quote=true on refresh", async () => {
    const requestedUrls: string[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      requestedUrls.push(url);
      if (url.includes("/api/front/decision?")) {
        return jsonResp(makePrecloseDecision("paper"));
      }
      if (url.includes("/api/front/symbols/search")) {
        return jsonResp([
          {
            code: "SH600519",
            name: "贵州茅台",
            industry: "白酒",
            score: 88.5,
            rank: 1,
            is_held: true,
            suggested_limit_price: 1502.0,
          },
        ]);
      }
      if (url.includes("/api/front/decision/symbol/SH600519")) {
        const isLiveQuote = url.includes("live_quote=true");
        return jsonResp({
          code: "SH600519",
          name: "贵州茅台",
          industry: "白酒",
          in_watchlist: true,
          protected_holding: false,
          price: isLiveQuote ? 1505.5 : 1500.0,
          change_pct: 0.012,
          as_of_date: "2026-12-10",
          action: "HOLD",
          score: 88.5,
          rank: 1,
          universe_size: 30,
          suggested_limit_price: isLiveQuote ? 1506.0 : 1502.0,
          limit_price_note: isLiveQuote ? "实时盘口" : "快照估算",
          buy_limit_price: 1506.0,
          sell_limit_price: 1504.0,
          bid1_price: isLiveQuote ? 1505.0 : null,
          ask1_price: isLiveQuote ? 1505.5 : null,
          spread_bps: isLiveQuote ? 3.3 : null,
          hard_stop_price: 1380.0,
          trailing_stop_price: 1450.0,
          next_buy_trigger_price: 1520.0,
          next_sell_trigger_price: 1440.0,
          component_scores: { trend_quality: 90.0 },
          reasons: ["趋势强"],
          block_reasons: [],
          warnings: [],
        });
      }
      return jsonResp({});
    });

    renderApp("/front/lookup?account=paper&code=SH600519");

    const result = await screen.findByTestId("symbol-lookup-result");
    expect(result).toHaveTextContent("贵州茅台");
    expect(result).toHaveTextContent("¥1500.00");

    fireEvent.click(screen.getByTestId("refresh-live-quote-btn"));

    await waitFor(() => {
      expect(
        requestedUrls.some(
          (u) => u.includes("/api/front/decision/symbol/SH600519") && u.includes("live_quote=true")
        )
      ).toBe(true);
    });
    expect(await screen.findByText("¥1505.50")).toBeInTheDocument();
  });

  it("deduplicates initial front-desk requests under React.StrictMode without canceling fetches", async () => {
    const counts = { accounts: 0, decision: 0, active: 0 };
    let abortedCount = 0;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      init?.signal?.addEventListener("abort", () => {
        abortedCount += 1;
      });
      await new Promise((resolve) => setTimeout(resolve, 15));
      if (url.includes("/api/front/accounts")) {
        counts.accounts += 1;
        return jsonResp([]);
      }
      if (url.includes("/api/front/decision/refresh/active")) {
        counts.active += 1;
        return jsonResp(null);
      }
      if (url.includes("/api/front/decision?")) {
        counts.decision += 1;
        return jsonResp(makePrecloseDecision("paper"));
      }
      return jsonResp({});
    });

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const React = await import("react");
    render(
      <React.StrictMode>
        <QueryClientProvider client={qc}>
          <MemoryRouter initialEntries={["/front?account=paper"]}>
            <AppRouter />
          </MemoryRouter>
        </QueryClientProvider>
      </React.StrictMode>
    );

    await screen.findByTestId("order-row-SH601318");
    expect(counts).toEqual({ accounts: 1, decision: 1, active: 1 });
    expect(abortedCount).toBe(0);
  });

  it("auto-triggers refresh once on load when needs_refresh=true and does not loop on failure", async () => {
    let refreshPostCount = 0;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/front/decision/refresh/active")) {
        return jsonResp(null);
      }
      if (url.includes("/api/front/decision/refresh") && init?.method === "POST") {
        refreshPostCount += 1;
        return jsonResp({ detail: "数据源暂不可用" }, 503);
      }
      if (url.includes("/api/front/decision?")) {
        return jsonResp({
          ...makePrecloseDecision("paper"),
          needs_refresh: true,
          refresh_reason: "intraday_update",
        });
      }
      return jsonResp({});
    });

    renderApp("/front?account=paper");

    await screen.findByTestId("refresh-error-banner");
    expect(refreshPostCount).toBe(1);
  });

  it("does not duplicate auto-refresh when an active refresh job is already running", async () => {
    let refreshPostCount = 0;
    const origES = globalThis.EventSource;
    class StubEventSource {
      onmessage: ((e: MessageEvent) => void) | null = null;
      onerror: ((e: Event) => void) | null = null;
      addEventListener() {}
      close() {}
    }
    vi.stubGlobal("EventSource", StubEventSource);

    try {
      vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.includes("/api/front/decision/refresh/active")) {
          return jsonResp({
            job_id: "job-running-1",
            job_type: "preclose_refresh",
            lock_class: "DATA_WRITE",
            status: "running",
            progress_pct: 40,
            stage: "syncing_market",
            error_message: "",
            created_at: "2026-12-17T14:35:00+08:00",
          });
        }
        if (url.includes("/api/front/decision/refresh") && init?.method === "POST") {
          refreshPostCount += 1;
          return jsonResp({ job_id: "job-dup", status: "queued", reused: false });
        }
        if (url.includes("/api/front/decision?")) {
          return jsonResp({
            ...makePrecloseDecision("paper"),
            needs_refresh: true,
            refresh_reason: "stale_trade_date",
          });
        }
        return jsonResp({});
      });

      renderApp("/front?account=paper");

      await screen.findByTestId("refresh-progress-bar");
      expect(refreshPostCount).toBe(0);
    } finally {
      vi.stubGlobal("EventSource", origES);
    }
  });
});
