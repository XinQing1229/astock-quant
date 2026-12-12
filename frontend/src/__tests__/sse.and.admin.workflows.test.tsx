import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { AppRouter } from "@/router";
import { subscribeJobEvents } from "@/api/sse";

function jsonResp(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderRoute(initialPath: string) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[initialPath]}>
        <AppRouter />
      </MemoryRouter>
    </QueryClientProvider>
  );
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("SSE Fallback & Admin Write Workflows", () => {
  it("falls back from SSE errors to polling and stops automatically on terminal status", async () => {
    vi.useFakeTimers();

    class FakeEventSource {
      onerror: (() => void) | null = null;
      addEventListener = vi.fn();
      close = vi.fn();
      constructor() {
        FakeEventSource.instances.push(this);
      }
      static instances: FakeEventSource[] = [];
    }

    const origEventSource = globalThis.EventSource;
    (globalThis as unknown as { EventSource: unknown }).EventSource = FakeEventSource;

    let pollCount = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async () => {
      pollCount += 1;
      return jsonResp({
        job_id: "job-1",
        job_type: "preclose_refresh",
        lock_class: "DATA_WRITE",
        status: pollCount >= 2 ? "succeeded" : "running",
        progress_pct: pollCount >= 2 ? 100 : 50,
        stage: pollCount >= 2 ? "completed" : "running",
        error_message: "",
        created_at: "2026-12-10T14:30:00+08:00",
      });
    });

    const updates: string[] = [];
    const unsub = subscribeJobEvents("job-1", (job) => {
      updates.push(job.status);
    });

    try {
      // Trigger 3 SSE retries + final fallback to polling
      for (const delay of [1000, 2000, 4000]) {
        const latest = FakeEventSource.instances[FakeEventSource.instances.length - 1];
        latest.onerror?.();
        await vi.advanceTimersByTimeAsync(delay);
      }
      const finalEs = FakeEventSource.instances[FakeEventSource.instances.length - 1];
      finalEs.onerror?.();
      await vi.advanceTimersByTimeAsync(0);

      expect(updates).toEqual(["running"]);
      await vi.advanceTimersByTimeAsync(1500);
      expect(updates).toEqual(["running", "succeeded"]);

      // No further polling after terminal status
      await vi.advanceTimersByTimeAsync(5000);
      expect(pollCount).toBe(2);
    } finally {
      unsub();
      (globalThis as unknown as { EventSource: unknown }).EventSource = origEventSource;
    }
  });

  it("stops polling and reports error after max consecutive poll failures", async () => {
    vi.useFakeTimers();

    const origEventSource = globalThis.EventSource;
    (globalThis as unknown as { EventSource: unknown }).EventSource = undefined;

    let pollAttempts = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async () => {
      pollAttempts += 1;
      throw new Error("network down");
    });

    const errors: string[] = [];
    const unsub = subscribeJobEvents("job-err", vi.fn(), (err) => errors.push(err.message));

    try {
      await vi.advanceTimersByTimeAsync(120_000);
      expect(pollAttempts).toBe(8);
      expect(errors[errors.length - 1]).toContain("连续轮询失败，已暂停进度监听");

      // Should not keep polling after stopping
      await vi.advanceTimersByTimeAsync(30_000);
      expect(pollAttempts).toBe(8);
    } finally {
      unsub();
      (globalThis as unknown as { EventSource: unknown }).EventSource = origEventSource;
    }
  });

  it("normalizes legacy ?account=live to paper on LedgerPage and submits manual trade", async () => {
    let postedTrade: Record<string, unknown> | null = null;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/admin/health")) {
        return jsonResp({
          status: "ok",
          db_path: "data/quant.db",
          ops_db_path: "data/ops.db",
          quick_check_ok: true,
          schema_version: 8,
          active_release: { release_id: 1, version_tag: "v1" },
          maintenance: { in_maintenance: false, reason: "", updated_at: "" },
          queued_jobs: 0,
          running_jobs: 0,
        });
      }
      if (url.includes("/api/admin/draft/diff")) {
        return jsonResp({ total_changes: 0, items: [] });
      }
      if (url.includes("/api/admin/accounts/paper/summary")) {
        return jsonResp({
          summary: {
            account: "paper",
            label: "模拟盘",
            initial_capital: 200000,
            cash: 100000,
            market_value: 100000,
            total_equity: 200000,
            total_pnl: 0,
            total_pnl_pct: 0,
            position_ratio: 0.5,
            total_shares: 200000,
            unit_nav: 1.0,
            net_cash_flow: 0,
            positions: [],
          },
          fees: {},
          hard_stops: {},
        });
      }
      if (url.endsWith("/api/admin/accounts/paper/trade") && init?.method === "POST") {
        postedTrade = JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>;
        return jsonResp({
          side: postedTrade.side,
          code: postedTrade.code,
          shares: postedTrade.shares,
          price: postedTrade.price,
        });
      }
      if (
        url.includes("/api/admin/accounts/paper/trades") ||
        url.includes("/api/admin/accounts/paper/cashflows") ||
        url.includes("/api/admin/accounts/paper/pending-ca")
      ) {
        return jsonResp([]);
      }
      return jsonResp({});
    });

    renderRoute("/admin/ledger?account=live");

    expect(await screen.findByText(/模拟盘账本运维中心/)).toBeInTheDocument();

    fireEvent.change(screen.getByPlaceholderText("600519"), {
      target: { value: "SH600519" },
    });
    const numberInputs = screen.getAllByRole("spinbutton");
    // numberInputs[0] = shares, numberInputs[1] = price
    fireEvent.change(numberInputs[0], { target: { value: "200" } });
    fireEvent.change(numberInputs[1], { target: { value: "1520.5" } });

    fireEvent.click(screen.getByRole("button", { name: /^提交记账$/ }));

    await waitFor(() => {
      expect(postedTrade).not.toBeNull();
    });
    expect(postedTrade).toMatchObject({
      code: "SH600519",
      side: "BUY",
      shares: 200,
      price: 1520.5,
      override_t1: false,
    });
    expect(await screen.findByText(/已记账：BUY SH600519 200股/)).toBeInTheDocument();
  });

  it("publishes draft release with optimistic concurrency guards on ReleaseCenterPage", async () => {
    let publishPayload: Record<string, unknown> | null = null;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/admin/health")) {
        return jsonResp({
          status: "ok",
          db_path: "data/quant.db",
          ops_db_path: "data/ops.db",
          quick_check_ok: true,
          schema_version: 8,
          active_release: { release_id: 1, version_tag: "v1" },
          maintenance: { in_maintenance: false, reason: "", updated_at: "" },
          queued_jobs: 0,
          running_jobs: 0,
        });
      }
      if (url.includes("/api/admin/strategies")) {
        return jsonResp([
          {
            strategy_key: "alpha_static_pit",
            label: "PIT基本面静态 (alpha_static_pit)",
            is_active_strategy: true,
            active_release_id: 1,
            active_version_tag: "v1",
            active_content_hash: "abc123",
            draft_id: "alpha_static_pit",
            draft_revision: 3,
            draft_changes_count: 1,
            release_count: 1,
            universe_count: 1,
            updated_at: "2026-12-10T10:00:00+08:00",
          },
        ]);
      }
      if (url.includes("/api/admin/config/schema")) {
        return jsonResp({
          schema_version: "v8",
          sections: { strategy: { title: "策略", json_schema: { properties: {} } } },
          ui_schema: { strategy: { groups: [] } },
        });
      }
      if (url.includes("/api/admin/draft/diff")) {
        return jsonResp({
          draft_id: "default",
          draft_revision: 3,
          base_release_id: 1,
          active_release_id: 1,
          active_version_tag: "v1",
          total_changes: 1,
          items: [
            {
              section: "strategy",
              path: "max_positions",
              change_type: "modified",
              old_value: 8,
              new_value: 10,
            },
          ],
          universe_added: [],
          universe_removed: [],
          protected_holdings_warning: [],
        });
      }
      if (url.includes("/api/admin/draft")) {
        return jsonResp({
          draft_id: "default",
          base_release_id: 1,
          revision: 3,
          strategy_json: { max_positions: 10 },
          profiles_json: {},
          universe_spec_json: {},
          resolved_universe_json: [],
          updated_at: "2026-12-10T10:00:00+08:00",
        });
      }
      if (url.includes("/api/admin/releases/publish") && init?.method === "POST") {
        publishPayload = JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>;
        return jsonResp({ release_id: 2, version_tag: "v2" });
      }
      if (url.includes("/api/admin/releases/audit") || url.includes("/api/admin/releases")) {
        return jsonResp([]);
      }
      return jsonResp({});
    });

    renderRoute("/admin/releases");

    const publishBtn = await screen.findByRole("button", { name: /发布到生产/ });
    expect(publishBtn).toBeDisabled();

    fireEvent.change(screen.getByLabelText("发布变更说明"), {
      target: { value: "调大最大持仓数至 10" },
    });
    await waitFor(() => {
      expect(publishBtn).not.toBeDisabled();
    });
    fireEvent.click(publishBtn);

    await waitFor(() => {
      expect(publishPayload).not.toBeNull();
    });
    expect(publishPayload).toMatchObject({
      note: "调大最大持仓数至 10",
      expected_revision: 3,
      expected_active_release_id: 1,
    });
    expect(await screen.findByText(/已正式发布生产策略.*新版本 v2/)).toBeInTheDocument();
  });
});
