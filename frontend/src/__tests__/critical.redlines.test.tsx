import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { AppRouter } from "@/router";
import { OrderConfirmModal } from "@/components/front/OrderConfirmModal";
import type { ActionableOrderView } from "@/api/client";

function jsonResp(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderApp(initialPath: string) {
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

const SAMPLE_BUY_ORDER: ActionableOrderView = {
  code: "SH601318",
  name: "中国平安",
  asset_type: "STOCK",
  action: "BUY",
  side: "BUY",
  score: 88.4,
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
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("Critical Red-Line: Trade Confirmation", () => {
  it("enforces live-account lock, 100-share lot validation, and submits exact idempotent payload", async () => {
    let submittedBody: Record<string, unknown> | null = null;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/front/trades/confirm")) {
        submittedBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        return jsonResp({ trades: [], confirmations: [], idempotent_reused_count: 0 });
      }
      return jsonResp({});
    });

    const onSuccess = vi.fn();
    const onClose = vi.fn();

    render(
      <OrderConfirmModal
        open
        account="live"
        tradeDate="2026-12-10"
        releaseId={5}
        versionTag="v5"
        isIntradayPreview={false}
        order={SAMPLE_BUY_ORDER}
        onClose={onClose}
        onSuccess={onSuccess}
      />
    );

    const submitBtn = screen.getByTestId("submit-confirm-btn");
    // Live confirmation checkbox is required before submission
    expect(submitBtn).toBeDisabled();
    expect(screen.getByTestId("confirm-validation-error")).toHaveTextContent(
      "请先勾选确认本次记账归属 LIVE 实盘账本"
    );

    // Non-100 lot size must be blocked for A-share buy orders
    fireEvent.change(screen.getByTestId("confirm-shares-input"), {
      target: { value: "150" },
    });
    expect(screen.getByTestId("confirm-validation-error")).toHaveTextContent(
      "买入股数必须为 100 股整数倍"
    );
    expect(submitBtn).toBeDisabled();

    // Restore valid lot size, tweak execution price, and unlock live confirmation
    fireEvent.change(screen.getByTestId("confirm-shares-input"), {
      target: { value: "200" },
    });
    fireEvent.change(screen.getByTestId("confirm-price-input"), {
      target: { value: "48.12" },
    });
    fireEvent.click(screen.getByTestId("live-lock-checkbox"));

    expect(submitBtn).not.toBeDisabled();
    fireEvent.click(submitBtn);

    await waitFor(() => {
      expect(submittedBody).not.toBeNull();
    });

    expect(submittedBody).toMatchObject({
      account: "live",
      trade_date: "2026-12-10",
      expected_active_release_id: 5,
    });
    expect(typeof submittedBody!.submission_batch_uuid).toBe("string");
    expect(submittedBody!.entries).toEqual([
      expect.objectContaining({
        code: "SH601318",
        side: "BUY",
        shares: 200,
        price: 48.12,
      }),
    ]);
    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("blocks confirmation on intraday preview and surfaces release-conflict refresh action on 409", async () => {
    const onRefreshForNewRelease = vi.fn();
    const onClose = vi.fn();

    const { rerender } = render(
      <OrderConfirmModal
        open
        account="paper"
        tradeDate="2026-12-10"
        releaseId={5}
        versionTag="v5"
        isIntradayPreview
        order={SAMPLE_BUY_ORDER}
        onClose={onClose}
        onSuccess={vi.fn()}
        onRefreshForNewRelease={onRefreshForNewRelease}
      />
    );

    expect(screen.getByTestId("confirm-validation-error")).toHaveTextContent(
      "14:30 前盘中预览态已锁定"
    );
    expect(screen.getByTestId("submit-confirm-btn")).toBeDisabled();

    // Now test backend 409 version conflict during non-preview confirmation
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      jsonResp({ detail: "活跃发布版本已变更，请刷新最新决策后再确认" }, 409)
    );

    rerender(
      <OrderConfirmModal
        open
        account="paper"
        tradeDate="2026-12-10"
        releaseId={5}
        versionTag="v5"
        isIntradayPreview={false}
        order={SAMPLE_BUY_ORDER}
        onClose={onClose}
        onSuccess={vi.fn()}
        onRefreshForNewRelease={onRefreshForNewRelease}
      />
    );

    fireEvent.click(screen.getByTestId("submit-confirm-btn"));

    expect(
      await screen.findByText(/活跃发布版本已变更，请刷新最新决策后再确认/)
    ).toBeInTheDocument();
    const refreshBtn = screen.getByTestId("modal-refresh-release-btn");
    fireEvent.click(refreshBtn);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onRefreshForNewRelease).toHaveBeenCalledTimes(1);
  });
});

describe("Critical Red-Line: Release Governance & Rollback", () => {
  function mockReleaseCenterApi(opts?: { saveConflict?: boolean }) {
    const calls = {
      rollbackPayload: null as Record<string, unknown> | null,
      rollbackCount: 0,
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/admin/health")) {
        return jsonResp({
          status: "ok",
          db_path: "data/quant.db",
          ops_db_path: "data/ops.db",
          quick_check_ok: true,
          schema_version: 8,
          active_release: { release_id: 2, version_tag: "v2" },
          maintenance: { in_maintenance: false, reason: "", updated_at: "" },
          queued_jobs: 0,
          running_jobs: 0,
        });
      }
      if (url.includes("/api/admin/config/schema")) {
        return jsonResp({
          schema_version: "v8",
          sections: {
            strategy: {
              title: "策略",
              json_schema: {
                properties: {
                  max_positions: { type: "integer", title: "最大持仓数" },
                },
              },
            },
          },
          ui_schema: {
            strategy: {
              groups: [{ id: "core", title: "核心参数", fields: ["max_positions"] }],
            },
          },
        });
      }
      if (url.includes("/api/admin/strategies")) {
        return jsonResp([
          {
            strategy_key: "alpha_static_pit",
            label: "PIT基本面静态 (alpha_static_pit)",
            is_active_strategy: true,
            active_release_id: 2,
            active_version_tag: "v2",
            active_content_hash: "abc123",
            draft_id: "alpha_static_pit",
            draft_revision: 4,
            draft_changes_count: 1,
            release_count: 2,
            universe_count: 1,
            updated_at: "2026-12-10T10:00:00+08:00",
          },
        ]);
      }
      if (url.includes("/api/admin/draft/diff")) {
        return jsonResp({
          draft_id: "default",
          draft_revision: 4,
          base_release_id: 2,
          active_release_id: 2,
          active_version_tag: "v2",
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
      if (url.includes("/api/admin/draft") && !url.includes("/diff") && init?.method === "PUT") {
        if (opts?.saveConflict) {
          return jsonResp({ detail: "revision mismatch: expected 4, got 5" }, 409);
        }
        return jsonResp({
          draft_id: "default",
          base_release_id: 2,
          revision: 5,
          strategy_json: { max_positions: 12 },
          profiles_json: {},
          universe_spec_json: {},
          resolved_universe_json: [],
          updated_at: "2026-12-10T10:05:00+08:00",
        });
      }
      if (url.includes("/api/admin/draft")) {
        return jsonResp({
          draft_id: "default",
          base_release_id: 2,
          revision: 4,
          strategy_json: { max_positions: 10 },
          profiles_json: {},
          universe_spec_json: {},
          resolved_universe_json: [],
          updated_at: "2026-12-10T10:00:00+08:00",
        });
      }
      if (url.includes("/api/admin/releases/1/rollback") && init?.method === "POST") {
        calls.rollbackCount += 1;
        calls.rollbackPayload = JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>;
        return jsonResp({ release_id: 1, version_tag: "v1" });
      }
      if (url.includes("/api/admin/releases/audit")) {
        return jsonResp([]);
      }
      if (url.includes("/api/admin/releases")) {
        return jsonResp([
          {
            release_id: 2,
            version_tag: "v2",
            content_hash: "hash-v2",
            note: "当前生产版本",
            created_at: "2026-12-10T09:00:00+08:00",
            is_active: true,
            universe_count: 50,
          },
          {
            release_id: 1,
            version_tag: "v1",
            content_hash: "hash-v1",
            note: "稳定基线版本",
            created_at: "2026-12-01T09:00:00+08:00",
            is_active: false,
            universe_count: 48,
          },
        ]);
      }
      return jsonResp({});
    });

    return calls;
  }

  it("blocks publishing while draft has unsaved edits and reports 409 save conflicts without losing dirty state", async () => {
    mockReleaseCenterApi({ saveConflict: true });

    renderApp("/admin/releases");

    const maxPosInput = await screen.findByRole("spinbutton");
    fireEvent.change(screen.getByLabelText("发布变更说明"), {
      target: { value: "尝试发布" },
    });

    const publishBtn = screen.getByRole("button", { name: /发布到生产/ });
    expect(publishBtn).not.toBeDisabled();

    // Modifying a draft parameter marks form dirty and must lock Publish
    fireEvent.change(maxPosInput, { target: { value: "12" } });
    expect(publishBtn).toBeDisabled();
    expect(
      screen.getByText(/检测到表单有未保存修改，请先点击「保存草稿」后再执行发布/)
    ).toBeInTheDocument();

    // Clicking save triggers 409 conflict banner and keeps dirty bar visible
    fireEvent.click(screen.getByRole("button", { name: /^保存草稿$/ }));
    expect(await screen.findByText(/保存冲突 \(409\)/)).toBeInTheDocument();
    expect(screen.getByText(/表单存在未保存的参数修改/)).toBeInTheDocument();
  });

  it("requires confirmation dialog before rolling back and sends expected_active_release_id with note", async () => {
    const calls = mockReleaseCenterApi();

    renderApp("/admin/releases");

    const rollbackBtn = await screen.findByRole("button", { name: "回滚到此版" });
    fireEvent.change(screen.getByPlaceholderText("可选：回滚原因备注"), {
      target: { value: "实盘异常紧急回退" },
    });

    // Open confirm dialog then cancel -> must NOT fire rollback request
    fireEvent.click(rollbackBtn);
    const dialog = await screen.findByTestId("confirm-dialog");
    expect(dialog).toHaveTextContent("确认回滚至 v1");
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(calls.rollbackCount).toBe(0);

    // Re-open and confirm rollback -> sends exact payload and shows success feedback
    fireEvent.click(rollbackBtn);
    await screen.findByTestId("confirm-dialog");
    fireEvent.click(screen.getByTestId("confirm-dialog-submit"));

    await waitFor(() => {
      expect(calls.rollbackCount).toBe(1);
    });
    expect(calls.rollbackPayload).toEqual({
      note: "实盘异常紧急回退",
      expected_active_release_id: 2,
    });
    expect(await screen.findByText(/已 O\(1\) 回滚策略.*至 v1/)).toBeInTheDocument();
  });
});
