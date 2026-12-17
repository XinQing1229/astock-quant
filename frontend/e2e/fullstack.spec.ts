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
      (r) => r.url().includes("/api/front/trades/confirm") && r.request().method() === "POST"
    );
    await submitBtn.click();
    const confirmResp = await confirmRespPromise;
    expect(confirmResp.status()).toBe(200);
    await expect(page.getByTestId("order-confirm-modal")).toHaveCount(0);

    // Reload page -> verify confirmation persisted in real SQLite & holding amount column renders
    await page.reload();
    await expect(page.getByTestId("order-row-SH601318")).toBeVisible();
    await expect(page.getByRole("columnheader", { name: "持有金额" })).toBeVisible();

    // Verify real SQLite ledger state via live backend API
    const ledgerResp = await request.get("/api/admin/accounts/paper/summary");
    expect(ledgerResp.status()).toBe(200);
    const ledgerBody = await ledgerResp.json();
    const summary = ledgerBody.summary ?? ledgerBody;
    expect(summary.cash).toBeLessThan(200000);
    const pos = (summary.positions as Array<{ code: string; total_shares: number }>).find(
      (p) => p.code === "SH601318"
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
      (r) => r.url().includes("/api/admin/releases/publish") && r.request().method() === "POST"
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
      (r) => r.url().includes("/rollback") && r.request().method() === "POST"
    );
    await page.getByTestId("confirm-dialog-submit").click();
    const rbResp = await rbRespPromise;
    expect(rbResp.status()).toBe(200);
    await expect(page.getByText(/已 O\(1\) 回滚/)).toBeVisible();

    const healthAfterRb = await (await request.get("/api/admin/health")).json();
    expect(healthAfterRb.active_release.release_id).not.toBe(published.release_id);
    expect(serverErrors).toEqual([]);
  });

  test("multi-paper-account isolation and browser back/forward navigation reset front-desk overlays", async ({
    page,
    request,
  }) => {
    const pageErrors: string[] = [];
    const serverErrors = trackServerErrors(page);
    page.on("pageerror", (err) => pageErrors.push(err.message));

    // Create an isolated secondary paper account via real backend API
    const createResp = await request.post("/api/admin/accounts", {
      data: {
        account: "paper_e2e_iso",
        label: "隔离验证模拟盘",
        initial_capital: 100000,
        auto_fill_mode: "manual",
      },
    });
    expect(createResp.status()).toBe(200);

    // Open primary paper account and open symbol detail drawer
    await page.goto("/front?account=paper");
    await expect(page.getByTestId("order-row-SH601318")).toBeVisible({ timeout: 15_000 });
    await page
      .getByTestId("order-row-SH601318")
      .getByRole("button", { name: /中国平安/ })
      .click();
    await expect(page.getByTestId("symbol-detail-drawer")).toBeVisible();

    // Navigate to isolated account -> drawer must close automatically and ledger must be isolated
    await page.goto("/front?account=paper_e2e_iso");
    await expect(page.getByTestId("symbol-detail-drawer")).toHaveCount(0);
    await expect(page.locator("#root")).not.toBeEmpty();

    // Browser back navigation -> returns to paper cleanly without resurrecting stale drawer
    await page.goBack();
    await expect(page).toHaveURL(/account=paper/);
    await expect(page.getByTestId("symbol-detail-drawer")).toHaveCount(0);

    // Verify isolated account still has untouched initial capital in real SQLite
    const isoSummaryResp = await request.get("/api/admin/accounts/paper_e2e_iso/summary");
    expect(isoSummaryResp.status()).toBe(200);
    const isoBody = await isoSummaryResp.json();
    const isoSummary = isoBody.summary ?? isoBody;
    expect(isoSummary.cash).toBe(100000);
    expect(isoSummary.positions).toEqual([]);

    expect(pageErrors).toEqual([]);
    expect(serverErrors).toEqual([]);
  });

  test("backend distinguishes RELEASE_CONFLICT 409 header from regular 409 validation errors", async ({
    request,
  }) => {
    const decisionResp = await request.get("/api/front/decision?account=paper&mode=preclose");
    expect(decisionResp.status()).toBe(200);
    const decision = await decisionResp.json();
    const tradeDate = String(decision.as_of_date);
    const releaseId = Number(decision.release_id);

    // 1. Regular business validation 409 (non-100 lot) must NOT carry RELEASE_CONFLICT header
    const badLotResp = await request.post("/api/front/trades/confirm", {
      data: {
        account: "paper",
        trade_date: tradeDate,
        expected_active_release_id: releaseId,
        submission_batch_uuid: `e2e-bad-lot-${Date.now()}`,
        entries: [{ code: "SH601318", side: "BUY", shares: 150, price: 48.0 }],
      },
    });
    expect(badLotResp.status()).toBe(409);
    expect(badLotResp.headers()["x-error-code"]).toBeUndefined();

    // 2. Stale release id 409 MUST carry X-Error-Code: RELEASE_CONFLICT
    const conflictResp = await request.post("/api/front/trades/confirm", {
      data: {
        account: "paper",
        trade_date: tradeDate,
        expected_active_release_id: releaseId + 999,
        submission_batch_uuid: `e2e-release-conflict-${Date.now()}`,
        entries: [{ code: "SH601318", side: "BUY", shares: 100, price: 48.0 }],
      },
    });
    expect(conflictResp.status()).toBe(409);
    expect(conflictResp.headers()["x-error-code"]).toBe("RELEASE_CONFLICT");
  });

  test("real ops.db JobWorker executes submitted async job and streams terminal status over SSE", async ({
    page,
    request,
  }) => {
    const serverErrors = trackServerErrors(page);

    // Submit a real offline async data_backup job to ops.db
    const submitResp = await request.post("/api/admin/jobs", {
      data: { job_type: "data_backup", payload: {} },
    });
    expect(submitResp.status()).toBe(200);
    const submitted = await submitResp.json();
    const jobId = String(submitted.job.job_id);
    expect(jobId).toBeTruthy();

    // Poll until background JobWorker completes the job
    let finalStatus = String(submitted.job.status);
    for (let i = 0; i < 40; i += 1) {
      const jobResp = await request.get(`/api/admin/jobs/${encodeURIComponent(jobId)}`);
      expect(jobResp.status()).toBe(200);
      const job = await jobResp.json();
      finalStatus = String(job.status);
      if (finalStatus === "succeeded" || finalStatus === "failed") {
        break;
      }
      await new Promise((r) => setTimeout(r, 250));
    }
    expect(finalStatus).toBe("succeeded");

    // Verify SSE endpoint streams the terminal progress event cleanly
    const sseResp = await request.get(`/api/admin/jobs/${encodeURIComponent(jobId)}/events`);
    expect(sseResp.status()).toBe(200);
    const sseText = await sseResp.text();
    expect(sseText).toContain("event: progress");
    expect(sseText).toMatch(/"status"\s*:\s*"succeeded"/);

    // Verify OpsJobsPage renders the completed job cleanly
    await page.goto("/admin/ops", { waitUntil: "networkidle" });
    await expect(page.locator("#root")).not.toBeEmpty();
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
