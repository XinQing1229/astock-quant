import fs from "node:fs";
import path from "node:path";
import { defineConfig, devices } from "@playwright/test";

const venvPython = path.resolve(process.cwd(), "../.venv/bin/python");
const serverCommand = fs.existsSync(venvPython)
  ? `"${venvPython}" e2e/start_fullstack_server.py`
  : "uv run --offline --no-sync --project .. python e2e/start_fullstack_server.py";

export default defineConfig({
  testDir: "./e2e",
  testMatch: /fullstack\.spec\.ts/,
  fullyParallel: false,
  workers: 1,
  forbidOnly: Boolean(process.env.CI),
  retries: 0,
  reporter: "list",
  use: {
    baseURL: "http://127.0.0.1:18473",
    trace: "on-first-retry",
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
  webServer: {
    command: serverCommand,
    url: "http://127.0.0.1:18473/api/admin/health",
    reuseExistingServer: false,
    timeout: 45_000,
  },
});
