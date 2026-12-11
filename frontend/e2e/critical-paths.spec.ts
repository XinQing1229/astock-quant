import { expect, test } from "@playwright/test";

test.use({ baseURL: "http://localhost:4173" });

test.describe("Critical Red-Line E2E Workflows", () => {
  test("front-desk live trade confirmation requires live lock and sends idempotent payload", async ({
    page,
  }) => {
    let confirmPayload: Record<string, unknown> | null = null;
    let confirmed = false;

    await page.route("**/api/front/decision/refresh/active*", async (route) => {
      await route.fulfill({ json: null });
    });

    await page.route("**/api/front/decision?*", async (route) => {
      await route.fulfill({
        json: {
          account: "live",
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
          ],
          holdings: [],
          top_candidates: [],
          pending_corporate_actions: [],
        },
      });
    });

    await page.route("**/api/front/trades/confirm", async (route) => {
      confirmPayload = route.request().postDataJSON() as Record<string, unknown>;
      confirmed = true;
      await route.fulfill({
        json: {
          account: "live",
          trade_date: "2026-12-10",
          release_id: 3,
          trades: [],
          confirmations: [],
          idempotent_reused_count: 0,
        },
      });
    });

    await page.goto("/front?account=live");

    await expect(page.getByTestId("order-row-SH601318")).toBeVisible();
    await expect(page.getByTestId("batch-confirm-paper-btn")).toHaveCount(0);

    await page.getByTestId("order-row-SH601318").getByRole("button", { name: /确认/ }).click();
    await expect(page.getByTestId("order-confirm-modal")).toBeVisible();

    const submitBtn = page.getByTestId("submit-confirm-btn");
    await expect(submitBtn).toBeDisabled();

    await page.getByTestId("live-lock-checkbox").check();
    await expect(submitBtn).toBeEnabled();
    await submitBtn.click();

    await expect(page.getByTestId("order-confirm-modal")).toHaveCount(0);
    expect(confirmPayload).not.toBeNull();
    expect(confirmPayload).toMatchObject({
      account: "live",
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
          schema_version: 8,
          active_release: { release_id: activeReleaseId, version_tag: activeVersionTag },
          maintenance: { in_maintenance: false, reason: "", updated_at: "" },
          queued_jobs: 0,
          running_jobs: 0,
        },
      });
    });

    await page.route("**/api/admin/config/schema", async (route) => {
      await route.fulfill({
        json: {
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
        },
      });
    });

    await page.route("**/api/admin/draft/diff", async (route) => {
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

    await page.route("**/api/admin/draft", async (route) => {
      await route.fulfill({
        json: {
          draft_id: "default",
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

    await page.route("**/api/admin/releases/publish", async (route) => {
      publishPayload = route.request().postDataJSON() as Record<string, unknown>;
      activeReleaseId = 2;
      activeVersionTag = "v2";
      await route.fulfill({
        json: { release_id: 2, version_tag: "v2" },
      });
    });

    await page.route("**/api/admin/releases/1/rollback", async (route) => {
      rollbackPayload = route.request().postDataJSON() as Record<string, unknown>;
      activeReleaseId = 1;
      activeVersionTag = "v1";
      await route.fulfill({
        json: { release_id: 1, version_tag: "v1" },
      });
    });

    await page.route("**/api/admin/releases/audit", async (route) => {
      await route.fulfill({ json: [] });
    });

    await page.route("**/api/admin/releases", async (route) => {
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

    await expect(page.getByText(/已正式发布新生产版本 v2/)).toBeVisible();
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

    await expect(page.getByText(/已 O\(1\) 回滚生产指针至 v1/)).toBeVisible();
    expect(rollbackPayload).toEqual({
      note: "E2E 紧急回滚",
      expected_active_release_id: 2,
    });
  });
});
