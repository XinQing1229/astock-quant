import { expect, test } from "@playwright/test";

test.use({ baseURL: "http://localhost:4173" });

test.describe("Critical Red-Line E2E Workflows", () => {
  test("front-desk paper batch confirm, holding amount display, and skip order send idempotent payloads", async ({
    page,
  }) => {
    let confirmPayload: Record<string, unknown> | null = null;
    let skipPayload: Record<string, unknown> | null = null;
    let confirmed = false;
    let skipped = false;

    await page.route("**/api/front/decision/refresh/active*", async (route) => {
      await route.fulfill({ json: null });
    });

    await page.route("**/api/admin/accounts*", async (route) => {
      await route.fulfill({
        json: [
          {
            account: "paper",
            label: "默认模拟盘",
            account_type: "paper",
            auto_fill_mode: "manual",
            status: "active",
            initial_capital: 300000,
            cash: 150000,
            total_shares: 1000,
            resolved_strategy_key: "alpha_static_pit",
            resolved_release_id: 3,
            resolved_version_tag: "v3",
          },
        ],
      });
    });

    await page.route("**/api/front/decision?*", async (route) => {
      await route.fulfill({
        json: {
          account: "paper",
          account_label: "默认模拟盘",
          strategy_key: "alpha_static_pit",
          auto_fill_mode: "manual",
          mode: "preclose",
          as_of_date: "2026-12-10",
          generated_at: "2026-12-10T14:35:00+08:00",
          age_seconds: 15,
          release_id: 3,
          version_tag: "v3",
          profile_name: "aggressive",
          is_intraday_preview: false,
          has_newer_release: false,
          market_regime: { regime: "BULL", max_total_exposure: 0.9 },
          account_summary: {
            total_equity: 300000,
            cash: 150000,
            market_value: 150000,
            position_ratio: 0.5,
            total_pnl: 4500,
            total_pnl_pct: 0.015,
          },
          actionable_orders: [
            {
              code: "SH601318",
              name: "中国平安",
              asset_type: "STOCK",
              action: "BUY",
              side: "BUY",
              score: 89.2,
              current_shares: 0,
              available_shares: 0,
              target_shares: 300,
              delta_shares: 300,
              ref_price: 48.0,
              suggested_limit_price: 48.05,
              suggested_shares: 300,
              confirmed_shares: confirmed ? 300 : 0,
              remaining_shares: confirmed ? 0 : 300,
              status: confirmed ? "filled" : "pending",
            },
            {
              code: "SH600519",
              name: "贵州茅台",
              asset_type: "STOCK",
              action: "SELL",
              side: "SELL",
              score: 41.0,
              current_shares: 100,
              available_shares: 100,
              target_shares: 0,
              delta_shares: -100,
              ref_price: 1500.0,
              suggested_limit_price: 1498.5,
              suggested_shares: 100,
              confirmed_shares: 0,
              remaining_shares: skipped ? 0 : 100,
              status: skipped ? "skipped" : "pending",
            },
          ],
          holdings: [
            {
              code: "SH600519",
              name: "贵州茅台",
              asset_type: "STOCK",
              total_shares: 100,
              available_shares: 100,
              avg_cost: 1455.0,
              last_price: 1500.0,
              market_value: 150000,
              unrealized_pnl: 4500,
              unrealized_pnl_pct: 0.0309,
              daily_pnl: 600,
              daily_pnl_pct: 0.004,
              entry_date: "2026-11-01",
            },
          ],
          top_candidates: [],
          pending_corporate_actions: [],
        },
      });
    });

    await page.route("**/api/front/orders/skip", async (route) => {
      skipPayload = route.request().postDataJSON() as Record<string, unknown>;
      skipped = true;
      await route.fulfill({
        json: {
          account: "paper",
          trade_date: "2026-12-10",
          code: "SH600519",
          side: "SELL",
          status: "skipped",
          suggested_shares: 100,
          confirmed_shares: 0,
          remaining_shares: 0,
        },
      });
    });

    await page.route("**/api/front/trades/confirm", async (route) => {
      confirmPayload = route.request().postDataJSON() as Record<string, unknown>;
      confirmed = true;
      await route.fulfill({
        json: {
          account: "paper",
          trade_date: "2026-12-10",
          release_id: 3,
          trades: [],
          confirmations: [],
          idempotent_reused_count: 0,
        },
      });
    });

    await page.goto("/front?account=paper");

    await expect(page.getByTestId("order-row-SH601318")).toBeVisible();
    await expect(page.getByRole("columnheader", { name: "持有金额" })).toBeVisible();
    await expect(page.getByRole("cell", { name: "¥150,000.00", exact: true })).toBeVisible();

    // 1. Skip SELL order with idempotency payload
    await page.getByTestId("quick-skip-btn-SH600519").click();
    await expect(page.getByTestId("order-confirm-modal")).toBeVisible();
    await page.getByTestId("skip-order-btn").click();
    await expect(page.getByTestId("order-confirm-modal")).toHaveCount(0);
    expect(skipPayload).toMatchObject({
      account: "paper",
      trade_date: "2026-12-10",
      expected_active_release_id: 3,
      code: "SH600519",
      side: "SELL",
    });

    // 2. Batch confirm remaining paper order
    const batchBtn = page.getByTestId("batch-confirm-paper-btn");
    await expect(batchBtn).toBeEnabled();
    await batchBtn.click();
    await expect(page.getByTestId("confirm-dialog")).toBeVisible();
    await page.getByTestId("confirm-dialog-submit").click();

    await expect(page.getByTestId("confirm-dialog")).toHaveCount(0);
    expect(confirmPayload).not.toBeNull();
    expect(confirmPayload).toMatchObject({
      account: "paper",
      trade_date: "2026-12-10",
      expected_active_release_id: 3,
    });
  });

  test("admin release governance publishes draft and rolls back to historical release with confirmation", async ({
    page,
  }) => {
    let activeReleaseId = 1;
    let activeVersionTag = "v1";
    let publishPayload: Record<string, unknown> | null = null;
    let rollbackPayload: Record<string, unknown> | null = null;

    await page.route("**/api/admin/health", async (route) => {
      await route.fulfill({
        json: {
          status: "ok",
          db_path: "data/quant.db",
          ops_db_path: "data/ops.db",
          quick_check_ok: true,
          schema_version: 13,
          active_strategy_key: "alpha_static_pit",
          active_release: { release_id: activeReleaseId, version_tag: activeVersionTag },
          maintenance: { in_maintenance: false, reason: "", updated_at: "" },
          queued_jobs: 0,
          running_jobs: 0,
        },
      });
    });

    await page.route("**/api/admin/strategies*", async (route) => {
      await route.fulfill({
        json: [
          {
            strategy_key: "alpha_static_pit",
            label: "A 股 PIT 多头 Alpha",
            is_active_strategy: true,
            active_release_id: activeReleaseId,
            active_version_tag: activeVersionTag,
            draft_revision: 3,
            draft_changes_count: activeReleaseId === 1 ? 1 : 0,
            universe_count: 50,
          },
        ],
      });
    });

    await page.route("**/api/admin/config/schema", async (route) => {
      await route.fulfill({
        json: {
          schema_version: "v13",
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
        },
      });
    });

    await page.route("**/api/admin/draft/diff*", async (route) => {
      await route.fulfill({
        json: {
          draft_id: "default",
          draft_revision: 3,
          base_release_id: 1,
          active_release_id: activeReleaseId,
          active_version_tag: activeVersionTag,
          total_changes: activeReleaseId === 1 ? 1 : 0,
          items:
            activeReleaseId === 1
              ? [
                  {
                    section: "strategy",
                    path: "max_positions",
                    change_type: "modified",
                    old_value: 8,
                    new_value: 10,
                  },
                ]
              : [],
          universe_added: [],
          universe_removed: [],
          protected_holdings_warning: [],
        },
      });
    });

    await page.route("**/api/admin/draft*", async (route) => {
      if (route.request().url().includes("/diff")) {
        await route.fallback();
        return;
      }
      await route.fulfill({
        json: {
          draft_id: "default",
          strategy_key: "alpha_static_pit",
          base_release_id: 1,
          revision: 3,
          strategy_json: { max_positions: 10 },
          profiles_json: {},
          universe_spec_json: {},
          resolved_universe_json: [],
          updated_at: "2026-12-10T10:00:00+08:00",
        },
      });
    });

    await page.route("**/api/admin/releases/publish*", async (route) => {
      publishPayload = route.request().postDataJSON() as Record<string, unknown>;
      activeReleaseId = 2;
      activeVersionTag = "v2";
      await route.fulfill({
        json: { release_id: 2, version_tag: "v2", strategy_key: "alpha_static_pit" },
      });
    });

    await page.route("**/api/admin/releases/1/rollback*", async (route) => {
      rollbackPayload = route.request().postDataJSON() as Record<string, unknown>;
      activeReleaseId = 1;
      activeVersionTag = "v1";
      await route.fulfill({
        json: { release_id: 1, version_tag: "v1", strategy_key: "alpha_static_pit" },
      });
    });

    await page.route("**/api/admin/releases/audit*", async (route) => {
      await route.fulfill({ json: [] });
    });

    await page.route("**/api/admin/releases*", async (route) => {
      const url = route.request().url();
      if (url.includes("/publish") || url.includes("/rollback") || url.includes("/audit")) {
        await route.fallback();
        return;
      }
      const releases = [
        ...(activeReleaseId >= 2
          ? [
              {
                release_id: 2,
                version_tag: "v2",
                content_hash: "hash-v2",
                note: "E2E 发布测试",
                created_at: "2026-12-10T10:10:00+08:00",
                is_active: activeReleaseId === 2,
                universe_count: 50,
              },
            ]
          : []),
        {
          release_id: 1,
          version_tag: "v1",
          content_hash: "hash-v1",
          note: "初始基线",
          created_at: "2026-12-01T09:00:00+08:00",
          is_active: activeReleaseId === 1,
          universe_count: 48,
        },
      ];
      await route.fulfill({ json: releases });
    });

    await page.goto("/admin/releases");

    // Step 1: Publish v2
    const publishBtn = page.getByRole("button", { name: "发布到生产" });
    await expect(publishBtn).toBeDisabled();
    await page.getByLabel("发布变更说明").fill("E2E 发布测试");
    await expect(publishBtn).toBeEnabled();
    await publishBtn.click();

    await expect(page.getByText(/已正式发布/)).toBeVisible();
    expect(publishPayload).toMatchObject({
      note: "E2E 发布测试",
      expected_revision: 3,
      expected_active_release_id: 1,
    });

    // Step 2: Roll back to v1 via confirmation dialog
    await page.getByPlaceholder("可选：回滚原因备注").fill("E2E 紧急回滚");
    await page.getByRole("button", { name: "回滚到此版" }).click();
    await expect(page.getByTestId("confirm-dialog")).toContainText("确认回滚至 v1");
    await page.getByTestId("confirm-dialog-submit").click();

    await expect(page.getByText(/已 O\(1\) 回滚/)).toBeVisible();
    expect(rollbackPayload).toEqual({
      note: "E2E 紧急回滚",
      expected_active_release_id: 2,
    });
  });
});
