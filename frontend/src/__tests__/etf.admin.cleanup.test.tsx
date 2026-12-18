import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AppRouter } from "@/router";
import { buildPriceLines } from "@/components/admin/diagnostics/diagnosticsChartOptions";

function renderRoute(path: string) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <AppRouter />
      </MemoryRouter>
    </QueryClientProvider>
  );
}

function jsonResp(data: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(data), {
      status,
      headers: { "Content-Type": "application/json" },
    })
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("ETF rotation admin UI cleanup regressions", () => {
  it("suppresses stock stop-loss and trigger price lines in ETF mode", () => {
    const signalWithStockLines = {
      code: "SH510300",
      name: "沪深300ETF",
      asset_type: "ETF" as const,
      trade_date: "2026-04-01",
      mode: "review",
      price: 4.12,
      prev_close: 4.1,
      change_pct: 0.0049,
      action: "HOLD" as const,
      score: 76.5,
      breakdown: {
        total_score: 76.5,
        component_scores: { momentum_slope_r2: 72 },
        component_labels: { momentum_slope_r2: "20日斜率×R²" },
        raw_signal: 0.6,
        reasons: ["Satellite 动量观察"],
        metrics: {},
        family_weights: {},
      },
      risk: {
        hard_stop_triggered: false,
        trailing_stop_triggered: false,
        time_stop_triggered: false,
        trailing_activated: false,
        pending_ex_adjusted: false,
        pretrade_blocked: false,
        hard_stop_price: 3.85,
        trailing_stop_price: 3.95,
        can_buy_today: true,
        can_sell_today: true,
        block_reasons: [],
        warnings: [],
      },
      atr_raw: 0.05,
      use_market_regime: false,
      benchmark_code: "SH000300",
      scoring_mode: "etf_rotation",
      next_buy_trigger_price: 4.15,
      next_sell_trigger_price: 3.9,
      is_intraday_preview: false,
      volume_scale_factor: 1.0,
    };

    expect(buildPriceLines(signalWithStockLines, false)).toHaveLength(4);
    expect(buildPriceLines(signalWithStockLines, true)).toEqual([]);
  });

  it("renders ETF-specific diagnostics labels and hides stock quick-entry wording", async () => {
    const user = userEvent.setup();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/admin/health")) {
        return jsonResp({
          status: "ok",
          active_strategy_key: "etf_rotation",
          active_release: { release_id: 1, version_tag: "v1" },
          maintenance: { in_maintenance: false, reason: "", updated_at: "" },
          queued_jobs: 0,
          running_jobs: 0,
        });
      }
      if (url.includes("/api/admin/draft")) {
        return jsonResp({
          draft_id: "etf_rotation",
          strategy_key: "etf_rotation",
          base_release_id: 1,
          revision: 1,
          strategy_json: {},
          profiles_json: {},
          universe_spec_json: {},
          resolved_universe_json: [
            { code: "SH510300", name: "沪深300ETF", asset_type: "ETF", enabled: true },
          ],
          updated_at: "2026-04-01T10:00:00+08:00",
        });
      }
      if (url.includes("/api/admin/accounts?") || url.endsWith("/api/admin/accounts")) {
        return jsonResp([
          {
            account: "paper",
            label: "ETF 模拟盘",
            account_type: "paper",
            resolved_strategy_key: "etf_rotation",
          },
        ]);
      }
      if (url.includes("/api/admin/accounts/paper/summary")) {
        return jsonResp({
          summary: {
            positions: [
              {
                code: "SH510300",
                name: "沪深300ETF",
                total_shares: 1000,
                available_shares: 1000,
                avg_cost: 4.0,
                last_price: 4.12,
                unrealized_pnl: 120,
                unrealized_pnl_pct: 0.03,
              },
            ],
          },
        });
      }
      if (url.includes("/api/admin/diagnostics/SH510300")) {
        return jsonResp({
          code: "SH510300",
          name: "沪深300ETF",
          asset_type: "ETF",
          source: "release",
          version_tag: "v1",
          account: "paper",
          range: "all",
          total_bars: 120,
          bars: [
            {
              trade_date: "2026-04-01",
              open: 4.1,
              high: 4.14,
              low: 4.08,
              close: 4.12,
              volume: 1000000,
              ma5: 4.1,
              ma10: 4.08,
              ma20: 4.05,
              ma60: 3.98,
              macd_dif: 0.02,
              macd_dea: 0.01,
              macd_hist: 0.02,
              rsi14: 58.2,
            },
          ],
          signal: {
            code: "SH510300",
            name: "沪深300ETF",
            asset_type: "ETF",
            trade_date: "2026-04-01",
            mode: "review",
            price: 4.12,
            prev_close: 4.1,
            change_pct: 0.0049,
            action: "HOLD",
            score: 82.0,
            breakdown: {
              total_score: 82.0,
              component_scores: { core_inv_var: 86.0 },
              component_labels: { core_inv_var: "Core方差倒数定权" },
              raw_signal: 0.35,
              reasons: ["Core底仓: 60日年化波动 14.0%"],
              metrics: {},
              family_weights: {},
            },
            risk: {
              hard_stop_triggered: false,
              trailing_stop_triggered: false,
              time_stop_triggered: false,
              trailing_activated: false,
              pending_ex_adjusted: false,
              pretrade_blocked: false,
              can_buy_today: true,
              can_sell_today: true,
              block_reasons: [],
              warnings: [],
            },
            atr_raw: 0.05,
            use_market_regime: false,
            benchmark_code: "SH000300",
            scoring_mode: "etf_rotation",
            is_intraday_preview: false,
            volume_scale_factor: 1.0,
          },
          position: {
            account: "paper",
            code: "SH510300",
            name: "沪深300ETF",
            asset_type: "ETF",
            total_shares: 1000,
            available_shares: 1000,
            avg_cost: 4.0,
            entry_date: "2026-03-01",
            last_price: 4.12,
            market_value: 4120,
            unrealized_pnl: 120,
            unrealized_pnl_pct: 0.03,
          },
        });
      }
      return jsonResp({});
    });

    renderRoute("/admin/diagnostics");
    expect(await screen.findByText("ETF 交互诊断工作台")).toBeInTheDocument();

    const holdingBtn = await screen.findByRole("button", { name: /SH510300/ });
    await user.click(holdingBtn);

    expect(await screen.findByText("ETF 信号拆解")).toBeInTheDocument();
    expect(screen.queryByText("多维因子拆解")).not.toBeInTheDocument();
    expect(screen.getByText("持仓：1000 份")).toBeInTheDocument();
    expect(screen.getByText("可卖：1000 份")).toBeInTheDocument();
  });

  it("renders ETF-first ledger forms, collapses stock fees, and hides risk profile in create form", async () => {
    const user = userEvent.setup();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/admin/health")) {
        return jsonResp({
          status: "ok",
          active_strategy_key: "etf_rotation",
          active_release: { release_id: 1, version_tag: "v1" },
          maintenance: { in_maintenance: false, reason: "", updated_at: "" },
          queued_jobs: 0,
          running_jobs: 0,
        });
      }
      if (url.includes("/api/admin/strategies")) {
        return jsonResp([
          {
            strategy_key: "etf_rotation",
            label: "ETF轮动大类配置",
            is_active_strategy: true,
            active_release_id: 1,
            active_version_tag: "v1",
            active_content_hash: "etf123",
            draft_id: "etf_rotation",
            draft_revision: 1,
            draft_changes_count: 0,
            release_count: 1,
            universe_count: 10,
            updated_at: "2026-04-01T10:00:00+08:00",
          },
        ]);
      }
      if (url.includes("/api/admin/accounts/compare")) return jsonResp([]);
      if (url.includes("/api/admin/releases")) return jsonResp([]);
      if (url.includes("/api/admin/accounts?") || url.endsWith("/api/admin/accounts")) {
        return jsonResp([
          {
            account: "paper",
            label: "ETF 模拟盘",
            account_type: "paper",
            auto_fill_mode: "next_open_catchup",
            status: "active",
            strategy_key: "etf_rotation",
            resolved_strategy_key: "etf_rotation",
            initial_capital: 200000,
            cash: 100000,
            total_shares: 200000,
          },
        ]);
      }
      if (url.includes("/api/admin/accounts/paper/summary")) {
        return jsonResp({
          summary: {
            account: "paper",
            label: "ETF 模拟盘",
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
          fees: {
            stock_commission_rate: 0.00025,
            stock_min_commission: 5,
            stock_stamp_duty_rate: 0.0005,
            stock_transfer_fee_rate: 0.00001,
            etf_commission_rate: 0.00025,
            etf_min_commission: 5,
            etf_exempt_min5: false,
          },
          hard_stops: {},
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

    renderRoute("/admin/ledger");
    expect(await screen.findByText("模拟盘账本运维中心")).toBeInTheDocument();
    expect(screen.getByText("总份 / 可卖")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("510300")).toBeInTheDocument();
    expect(screen.getAllByText("份数").length).toBeGreaterThanOrEqual(2);

    // Open new paper account form: placeholder is paper_etf_v2, risk profile selector is hidden
    await user.click(screen.getByRole("button", { name: /新建模拟盘/ }));
    expect(screen.getByPlaceholderText("例如 paper_etf_v2")).toBeInTheDocument();
    expect(screen.queryByText("风险档位")).not.toBeInTheDocument();

    // Check CorporateActionTab wording
    await user.click(screen.getByRole("button", { name: "除权除息校准" }));
    expect(screen.getByText("每份派息 (元)")).toBeInTheDocument();
    expect(screen.getByText("每份送转比例")).toBeInTheDocument();

    // Check FeesConfigTab: ETF fees first + etf_min_commission present + stock fees collapsed
    await user.click(screen.getByRole("button", { name: "费率配置" }));
    expect(screen.getByText("ETF 佣金率")).toBeInTheDocument();
    expect(screen.getByText("ETF 最低佣金 (元)")).toBeInTheDocument();
    expect(screen.getByText("ETF 免五")).toBeInTheDocument();
    const stockSummary = screen.getByText("股票历史费率（ETF 轮动免印花税，仅用于个股账户）");
    const stockDetails = stockSummary.closest("details") as HTMLDetailsElement;
    expect(stockDetails).not.toHaveAttribute("open");

    // Expanding stock fees and editing an input must keep <details> open
    await user.click(stockSummary);
    expect(stockDetails).toHaveAttribute("open");
    const stockCommInput = screen.getByLabelText("股票佣金率");
    fireEvent.change(stockCommInput, { target: { value: "0.0003" } });
    expect(stockDetails).toHaveAttribute("open");
  });

  it("hides isolated strategy switcher on UniversePage and omits stock payload fields on ResearchLabPage", async () => {
    let submittedJobBody: Record<string, unknown> | null = null;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/admin/health")) {
        return jsonResp({
          status: "ok",
          active_strategy_key: "etf_rotation",
          active_release: { release_id: 1, version_tag: "v1" },
          maintenance: { in_maintenance: false, reason: "", updated_at: "" },
          queued_jobs: 0,
          running_jobs: 0,
        });
      }
      if (url.includes("/api/admin/strategies")) {
        return jsonResp([
          {
            strategy_key: "etf_rotation",
            label: "ETF轮动大类配置",
            is_active_strategy: true,
            active_release_id: 1,
            active_version_tag: "v1",
            active_content_hash: "etf123",
            draft_id: "etf_rotation",
            draft_revision: 1,
            draft_changes_count: 0,
            release_count: 1,
            universe_count: 10,
            updated_at: "2026-04-01T10:00:00+08:00",
          },
        ]);
      }
      if (url.includes("/api/admin/draft")) {
        return jsonResp({
          draft_id: "etf_rotation",
          strategy_key: "etf_rotation",
          base_release_id: 1,
          revision: 1,
          strategy_json: {},
          profiles_json: {},
          universe_spec_json: {},
          resolved_universe_json: [
            { code: "SH510300", name: "沪深300ETF", asset_type: "ETF", enabled: true },
          ],
          updated_at: "2026-04-01T10:00:00+08:00",
        });
      }
      if (url.includes("/api/admin/alpha-models")) {
        return jsonResp({
          models: [
            {
              name: "etf_rotation",
              label: "ETF轮动大类配置 (etf_rotation)",
              factor_lab_supported: false,
            },
          ],
        });
      }
      if (url.includes("/api/admin/research/data-range")) {
        return jsonResp({ earliest_date: "2016-01-01", latest_date: "2026-04-01" });
      }
      if (url.includes("/api/admin/experiments")) {
        return jsonResp({ current_dataset_hash: "ds_1", total: 0, experiments: [], groups: [] });
      }
      if (url.includes("/api/admin/jobs") && init?.method === "POST") {
        submittedJobBody = JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>;
        return jsonResp({
          created: true,
          job: {
            job_id: "job_etf_1",
            job_type: "run_backtest",
            lock_class: "CPU_READONLY",
            status: "succeeded",
            payload: {},
            progress_pct: 100,
            stage: "completed",
            result_ref: { kind: "backtest", start_date: "2016-01-01", end_date: "2026-04-01", metrics: {} },
            error_message: "",
            created_at: "2026-04-01T10:00:00+08:00",
          },
        });
      }
      return jsonResp({});
    });

    const { unmount } = renderRoute("/admin/universe");
    expect(await screen.findByText("ETF 双引擎标的池")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /etf_rotation \(生产\)/ })).not.toBeInTheDocument();
    unmount();

    renderRoute("/admin/studio");
    expect(await screen.findByText("策略研究实验室")).toBeInTheDocument();
    expect(screen.getByLabelText("策略模型")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "提交异步研究任务" }));
    await waitFor(() => {
      expect(submittedJobBody).not.toBeNull();
    });
    const payload = (submittedJobBody as unknown as { payload: Record<string, unknown> }).payload;
    expect(payload.scoring_mode).toBe("etf_rotation");
    expect(payload).not.toHaveProperty("profile_name");
    expect(payload).not.toHaveProperty("use_pit_snapshots");
  });
});
