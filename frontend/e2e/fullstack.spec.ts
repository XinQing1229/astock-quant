import { expect, test, type Page } from "@playwright/test";

function trackServerErrors(page: Page): string[] {
  const serverErrors: string[] = [];
  page.on("response", (resp) => {
    if (resp.status() >= 500) {
      serverErrors.push(`${resp.status()} ${resp.url()}`);
    }
  });
  return serverErrors;
}

/**
 * Real Full-Stack E2E Tests (ZERO page.route API mocks).
 * Runs directly against a live FastAPI server backed by an isolated temporary SQLite DB.
 */
test.describe("Real Full-Stack E2E Workflows (No API Mocks)", () => {
  test("front-desk paper trade confirmation persists to real SQLite and updates ledger", async ({
    page,
    request,
  }) => {
    const serverErrors = trackServerErrors(page);

    await page.goto("/front?account=paper");

    // Seeded real order row rendered from FastAPI /api/front/decision
    const row = page.getByTestId("order-row-SH601318");
    await expect(row).toBeVisible({ timeout: 15_000 });

    // Confirm paper order via order confirmation modal
    await row.getByRole("button", { name: /确认/ }).click();
    await expect(page.getByTestId("order-confirm-modal")).toBeVisible();

    const submitBtn = page.getByTestId("submit-confirm-btn");
    await expect(submitBtn).toBeEnabled();

    const confirmRespPromise = page.waitForResponse(
      (r) => r.url().includes("/api/front/trades/confirm") && r.request().method() === "POST",
    );
    await submitBtn.click();
    const confirmResp = await confirmRespPromise;
    expect(confirmResp.status()).toBe(200);
    await expect(page.getByTestId("order-confirm-modal")).toHaveCount(0);

    // Reload page -> verify confirmation persisted in real SQLite
    await page.reload();
    await expect(page.getByTestId("order-row-SH601318")).toBeVisible();

    // Verify real SQLite ledger state via live backend API
    const ledgerResp = await request.get("/api/admin/accounts/paper/summary");
    expect(ledgerResp.status()).toBe(200);
    const ledgerBody = await ledgerResp.json();
    const summary = ledgerBody.summary ?? ledgerBody;
    expect(summary.cash).toBeLessThan(200000);
    const pos = (summary.positions as Array<{ code: string; total_shares: number }>).find(
      (p) => p.code === "SH601318",
    );
    expect(pos).toBeDefined();
    expect(pos?.total_shares).toBe(300);
    expect(serverErrors).toEqual([]);
  });

  test("admin release center publishes real draft and rolls back O(1) in SQLite", async ({
    page,
    request,
  }) => {
    const serverErrors = trackServerErrors(page);

    await page.goto("/admin/releases");

    // Step 1: Publish pending draft -> real v3 release (v1 bootstrap + v2 seed + v3 publish)
    const publishBtn = page.getByRole("button", { name: "发布到生产" });
    await expect(publishBtn).toBeVisible({ timeout: 15_000 });
    await expect(publishBtn).toBeDisabled();
    await page.getByLabel("发布变更说明").fill("Full-Stack E2E 发布验证");
    await expect(publishBtn).toBeEnabled();

    const pubRespPromise = page.waitForResponse(
      (r) => r.url().includes("/api/admin/releases/publish") && r.request().method() === "POST",
    );
    await publishBtn.click();
    const pubResp = await pubRespPromise;
    expect(pubResp.status()).toBe(200);
    const published = await pubResp.json();
    expect(published.version_tag).toBeTruthy();

    await expect(page.getByText(/已正式发布/)).toBeVisible();

    // Verify active release pointer updated in real backend health
    const healthAfterPub = await (await request.get("/api/admin/health")).json();
    expect(healthAfterPub.active_release.release_id).toBe(published.release_id);

    // Step 2: Roll back to previous release via UI confirmation dialog
    await page.getByPlaceholder("可选：回滚原因备注").fill("Full-Stack E2E 回滚验证");
    await page.getByRole("button", { name: "回滚到此版" }).first().click();
    await expect(page.getByTestId("confirm-dialog")).toBeVisible();

    const rbRespPromise = page.waitForResponse(
      (r) => r.url().includes("/rollback") && r.request().method() === "POST",
    );
    await page.getByTestId("confirm-dialog-submit").click();
    const rbResp = await rbRespPromise;
    expect(rbResp.status()).toBe(200);
    await expect(page.getByText(/已 O\(1\) 回滚/)).toBeVisible();

    const healthAfterRb = await (await request.get("/api/admin/health")).json();
    expect(healthAfterRb.active_release.release_id).not.toBe(published.release_id);
    expect(serverErrors).toEqual([]);
  });

  test("all primary front and admin pages render against live backend with zero 5xx or uncaught errors", async ({
    page,
  }) => {
    const pageErrors: string[] = [];
    const serverErrors = trackServerErrors(page);
    page.on("pageerror", (err) => pageErrors.push(err.message));

    const routes = [
      "/front?account=paper",
      "/admin/releases",
      "/admin/ledger",
      "/admin/ops",
      "/admin/diagnostics",
      "/admin/research",
    ];
    for (const route of routes) {
      await page.goto(route, { waitUntil: "networkidle" });
      await expect(page.locator("#root")).not.toBeEmpty();
    }

    expect(pageErrors).toEqual([]);
    expect(serverErrors).toEqual([]);
  });
});
