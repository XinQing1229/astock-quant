import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { AppRouter } from "@/router";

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

function mockAdminFetch() {
  return vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const url = typeof input === "string" ? input : input.toString();

    const jsonResp = (data: unknown, status = 200) =>
      new Response(JSON.stringify(data), {
        status,
        headers: { "Content-Type": "application/json" },
      });

    if (url.includes("/api/admin/health")) {
      return jsonResp({
        status: "ok",
        db_path: "data/quant.db",
        ops_db_path: "data/ops.db",
        quick_check_ok: true,
        schema_version: 8,
        active_release: {
          release_id: 1,
          version_tag: "v1",
          content_hash: "abc123",
          note: "init",
          created_at: "2026-01-01T10:00:00+08:00",
          is_active: true,
          universe_count: 2,
        },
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
          draft_revision: 2,
          draft_changes_count: 1,
          release_count: 1,
          universe_count: 2,
          updated_at: "2026-12-10T10:00:00+08:00",
        },
      ]);
    }

    if (url.includes("/api/admin/config/schema")) {
      return jsonResp({
        schema_version: "v8",
        sections: {
          strategy: {
            title: "策略与因子配置",
            json_schema: {
              properties: {
                active_profile: { type: "string" },
                max_positions: { type: "integer", minimum: 1 },
              },
            },
          },
          risk_profile: {
            title: "风控档位配置",
            json_schema: {
              properties: {
                label: { type: "string" },
                hard_stop_pct: { type: "number" },
              },
            },
          },
          universe: {
            title: "逻辑标的池过滤规则",
            json_schema: {
              properties: {
                defensive_etfs_only: { type: "boolean" },
              },
            },
          },
        },
        ui_schema: {
          strategy: {
            groups: [
              { id: "model", title: "打分模型与校准", fields: ["active_profile", "max_positions"] },
            ],
          },
          risk_profile: {
            groups: [
              { id: "stops", title: "硬止损与移动止盈", fields: ["label", "hard_stop_pct"] },
            ],
          },
          universe: {
            groups: [{ id: "pool", title: "标的池预设", fields: ["defensive_etfs_only"] }],
          },
        },
      });
    }

    if (url.includes("/api/admin/draft/diff")) {
      return jsonResp({
        draft_id: "default",
        draft_revision: 2,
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
        revision: 2,
        strategy_json: { active_profile: "aggressive", max_positions: 10 },
        profiles_json: { aggressive: { label: "激进", hard_stop_pct: 0.08 } },
        universe_spec_json: { defensive_etfs_only: true },
        resolved_universe_json: [
          {
            code: "SH600519",
            name: "贵州茅台",
            asset_type: "STOCK",
            limit_pct: 0.1,
            use_market_regime: true,
            enabled: true,
          },
        ],
        updated_at: "2026-01-01T10:05:00+08:00",
      });
    }

    if (url.includes("/api/admin/releases/audit")) {
      return jsonResp([
        {
          audit_id: 1,
          action: "publish",
          from_release_id: null,
          to_release_id: 1,
          note: "bootstrap",
          created_at: "2026-01-01T10:00:00+08:00",
        },
      ]);
    }

    if (url.includes("/api/admin/releases")) {
      return jsonResp([
        {
          release_id: 1,
          version_tag: "v1",
          content_hash: "abc123",
          note: "init",
          created_at: "2026-01-01T10:00:00+08:00",
          is_active: true,
          universe_count: 1,
        },
      ]);
    }

    if (url.includes("/api/admin/data/health")) {
      return jsonResp({
        db_path: "data/quant.db",
        quick_check_ok: true,
        quick_check: "ok",
        schema_version: 8,
        db_size_bytes: 102400,
        wal_size_bytes: 4096,
        latest_trading_date: "2026-01-05",
        table_stats: { daily_bars: 1000 },
      });
    }

    if (url.includes("/api/admin/data/audit")) {
      return jsonResp({
        checked_at: "2026-01-05T15:00:00+08:00",
        schema_version: 8,
        total_symbols: 1,
        total_bars: 1000,
        latest_trade_date: "2026-01-05",
        issues: [],
      });
    }

    if (url.includes("/api/admin/data/backups")) {
      return jsonResp([
        {
          filename: "quant_20260105.db",
          path: "/tmp/quant_20260105.db",
          size_bytes: 102400,
          modified_at: "2026-01-05T15:00:00+08:00",
        },
      ]);
    }

    if (url.includes("/api/admin/jobs")) {
      return jsonResp([]);
    }

    if (url.includes("/api/admin/accounts/paper/summary")) {
      return jsonResp({
        summary: {
          account: "paper",
          label: "模拟盘",
          initial_capital: 200000,
          cash: 50000,
          market_value: 155000,
          total_equity: 205000,
          total_pnl: 5000,
          total_pnl_pct: 0.025,
          position_ratio: 0.756,
          total_shares: 200000,
          unit_nav: 1.025,
          net_cash_flow: 0,
          positions: [
            {
              account: "paper",
              code: "SH600519",
              name: "贵州茅台",
              asset_type: "STOCK",
              total_shares: 100,
              available_shares: 100,
              avg_cost: 1500,
              entry_date: "2026-01-02",
              last_price: 1550,
              market_value: 155000,
              unrealized_pnl: 5000,
              unrealized_pnl_pct: 0.0333,
            },
          ],
        },
        fees: {
          stock_commission_rate: 0.00025,
          stock_min_commission: 5,
          stock_stamp_duty_rate: 0.0005,
          stock_transfer_fee_rate: 0.00001,
          etf_commission_rate: 0.0001,
          etf_min_commission: 5,
          etf_exempt_min5: false,
        },
        hard_stops: { SH600519: 1380.0 },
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
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("P2 Admin Governance & Ops Smoke Tests", () => {
  it("renders ReleaseCenterPage with persistent top status bar, SchemaForm, and Diff", async () => {
    mockAdminFetch();
    renderRoute("/admin/releases");

    await waitFor(() => {
      expect(screen.getByTestId("active-release-badge")).toHaveTextContent(/生产策略：.*v1/);
    });
    expect(screen.getByTestId("draft-changes-badge")).toHaveTextContent("草稿未发布变更：1 项");
    expect(await screen.findByText("草稿参数编辑器")).toBeInTheDocument();
    expect(await screen.findByText("max_positions")).toBeInTheDocument();
    expect(screen.getByText("发布到生产")).toBeInTheDocument();
  });

  it("renders UniversePage with draft symbols", async () => {
    mockAdminFetch();
    renderRoute("/admin/universe");

    expect(await screen.findByText("SH600519")).toBeInTheDocument();
    expect(screen.getByText("贵州茅台")).toBeInTheDocument();
    expect(screen.getByText("解耦非防御 ETF")).toBeInTheDocument();
  });

  it("renders OpsJobsPage with SQLite health and backup list", async () => {
    mockAdminFetch();
    renderRoute("/admin/ops");

    expect(await screen.findByText("SQLite 健康状态与运维操作")).toBeInTheDocument();
    expect(await screen.findByText("quant_20260105.db")).toBeInTheDocument();
    expect(screen.getByText("未发现数据质量异常。")).toBeInTheDocument();
  });

  it("renders LedgerPage with holdings and hard stop price", async () => {
    mockAdminFetch();
    renderRoute("/admin/ledger");

    expect(await screen.findByText("模拟盘账本运维中心")).toBeInTheDocument();
    expect(await screen.findByText("SH600519")).toBeInTheDocument();
    expect(await screen.findByText("¥1380.000")).toBeInTheDocument();
  });
});
