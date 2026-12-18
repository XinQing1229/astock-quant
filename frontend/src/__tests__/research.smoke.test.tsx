import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AppRouter } from "@/router";

const mockDraft = {
  draft_id: "default",
  base_release_id: 1,
  revision: 2,
  strategy_json: {},
  profiles_json: {},
  universe_spec_json: {},
  resolved_universe_json: [
    { code: "SH600519", name: "贵州茅台", asset_type: "STOCK", enabled: true },
    { code: "SH510300", name: "沪深300ETF", asset_type: "ETF", enabled: true },
  ],
  updated_at: "2026-04-01T10:00:00+08:00",
};

const mockHealth = {
  status: "ok",
  db_path: "data/quant.db",
  ops_db_path: "data/ops.db",
  quick_check_ok: true,
  schema_version: 8,
  active_release: {
    release_id: 1,
    version_tag: "v20260401-0001",
    content_hash: "abc123",
    note: "init",
    created_at: "2026-04-01T09:00:00+08:00",
    is_active: true,
    universe_count: 2,
  },
  maintenance: { in_maintenance: false, reason: "", updated_at: "" },
  queued_jobs: 0,
  running_jobs: 0,
};

const mockDiff = {
  draft_id: "default",
  draft_revision: 2,
  base_release_id: 1,
  active_release_id: 1,
  active_version_tag: "v20260401-0001",
  total_changes: 0,
  items: [],
  universe_added: [],
  universe_removed: [],
  protected_holdings_warning: [],
};

const mockDiagnostics = {
  code: "SH600519",
  name: "贵州茅台",
  asset_type: "STOCK",
  source: "release",
  version_tag: "v20260401-0001",
  account: "paper",
  range: "120d",
  total_bars: 180,
  bars: [
    {
      trade_date: "2026-03-31",
      open: 1500,
      high: 1520,
      low: 1490,
      close: 1515,
      volume: 120000,
      ma5: 1505,
      ma10: 1498,
      ma20: 1480,
      ma60: 1450,
      boll_upper: 1530,
      boll_mid: 1480,
      boll_lower: 1430,
      macd_dif: 12.1,
      macd_dea: 9.8,
      macd_hist: 4.6,
      rsi14: 61.5,
    },
  ],
  signal: {
    code: "SH600519",
    name: "贵州茅台",
    asset_type: "STOCK",
    trade_date: "2026-03-31",
    mode: "review",
    price: 1515,
    prev_close: 1500,
    change_pct: 0.01,
    action: "BUY",
    score: 82.4,
    breakdown: {
      total_score: 82.4,
      component_scores: {
        trend_quality: 85,
        tail_stability: 78,
        volume_price_alpha: 84,
        pullback_control: 80,
      },
      component_labels: {
        trend_quality: "趋势质量",
        tail_stability: "尾部稳健",
        volume_price_alpha: "量价Alpha",
        pullback_control: "回撤控制",
      },
      raw_signal: 1.2,
      reasons: ["多头均线发散且量价配合良好"],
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
      hard_stop_price: 1410,
      trailing_stop_price: null,
      can_buy_today: true,
      can_sell_today: true,
      block_reasons: [],
      warnings: [],
    },
    atr_raw: 28.5,
    use_market_regime: true,
    benchmark_code: "SH000300",
    scoring_mode: "alpha_static",
    next_buy_trigger_price: 1525,
    next_sell_trigger_price: 1410,
    is_intraday_preview: false,
    volume_scale_factor: 1.0,
  },
  position: null,
};

const mockExperimentRows = [
  {
    id: 7,
    run_at: "2026-04-01T11:00:00+08:00",
    tag: "baseline_v1",
    scoring_mode: "alpha_static",
    profile_name: "aggressive",
    fill_mode: "next_open",
    start_date: "2023-01-01",
    end_date: "2026-03-31",
    split_type: "full",
    params: { dataset_hash: "ds_abc123" },
    metrics: { annual_return: 0.182, sharpe_ratio: 1.45, max_drawdown: -0.11 },
    dsr: 0.912,
    trial_count: 3,
    notes: "",
  },
  {
    id: 8,
    run_at: "2026-04-02T09:30:00+08:00",
    tag: "iter_v2",
    scoring_mode: "alpha_static_pit",
    profile_name: "aggressive",
    fill_mode: "next_open",
    start_date: "2023-01-01",
    end_date: "2026-03-31",
    split_type: "full",
    params: { dataset_hash: "ds_abc123" },
    metrics: { annual_return: 0.095, sharpe_ratio: 0.85, max_drawdown: -0.16 },
    dsr: 0.512,
    trial_count: 4,
    notes: "",
  },
];

const mockExperiments = {
  current_dataset_hash: "ds_abc123",
  total: 2,
  experiments: mockExperimentRows,
  groups: [
    {
      dataset_hash: "ds_abc123",
      is_current_dataset: true,
      count: 2,
      best_dsr: 0.912,
      best_sharpe: 1.45,
      experiments: mockExperimentRows,
    },
  ],
};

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

describe("P3 Diagnostics & Research Lab smoke tests", () => {
  beforeEach(() => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        const okJson = (data: unknown) =>
          new Response(JSON.stringify(data), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });

        if (url.includes("/api/admin/health")) return okJson(mockHealth);
        if (url.includes("/api/admin/draft/diff")) return okJson(mockDiff);
        if (url.includes("/api/admin/draft")) return okJson(mockDraft);
        if (url.includes("/api/admin/accounts/") && url.includes("/summary")) {
          return okJson({
            summary: {
              positions: [
                {
                  code: "SH510300",
                  name: "沪深300ETF",
                  total_shares: 1000,
                  unrealized_pnl_pct: 0.032,
                },
              ],
            },
          });
        }
        if (url.includes("/api/admin/diagnostics/")) return okJson(mockDiagnostics);
        if (url.includes("/api/admin/alpha-models")) {
          return okJson({
            models: [
              {
                name: "alpha_static",
                label: "先验静态 (alpha_static)",
                factor_lab_supported: true,
              },
              {
                name: "alpha_static_pit",
                label: "PIT基本面静态 (alpha_static_pit)",
                factor_lab_supported: true,
              },
            ],
          });
        }
        if (url.includes("/api/admin/experiments")) return okJson(mockExperiments);
        if (url.includes("/api/admin/jobs")) {
          return okJson({
            created: true,
            job: {
              job_id: "job_p3_1",
              job_type: "run_backtest",
              lock_class: "CPU_READONLY",
              status: "succeeded",
              payload: {},
              progress_pct: 100,
              stage: "completed",
              result_ref: {
                kind: "backtest",
                source: "draft",
                version_tag: "draft:default@r2",
                start_date: "2023-01-01",
                end_date: "2026-03-31",
                metrics: {
                  total_return: 0.42,
                  annual_return: 0.16,
                  max_drawdown: -0.09,
                  sharpe_ratio: 1.55,
                  calmar_ratio: 1.78,
                  excess_return: 0.25,
                  win_rate: 0.58,
                  trade_count: 42,
                },
                equity_curve: [
                  { trade_date: "2026-03-30", equity: 200000, benchmark: 3500, drawdown: 0 },
                  { trade_date: "2026-03-31", equity: 210000, benchmark: 3520, drawdown: -0.01 },
                ],
              },
              error_message: "",
              created_at: "2026-04-01T11:00:00+08:00",
            },
          });
        }
        return okJson({});
      })
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders DiagnosticsPage empty state by default and loads diagnostics after picking a symbol", async () => {
    const user = userEvent.setup();
    renderRoute("/admin/diagnostics");
    expect(await screen.findByText("个股 / ETF 交互诊断工作台")).toBeInTheDocument();
    expect(await screen.findByText("请选择要诊断的标的")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "120D" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "250D" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "全部" })).not.toBeInTheDocument();
    expect(screen.queryByText(/正在计算 SH600519/)).not.toBeInTheDocument();

    const quickBtn = await screen.findByRole("button", { name: /SH600519/ });
    await user.click(quickBtn);

    expect(await screen.findByText(/贵州茅台 \(SH600519\)/)).toBeInTheDocument();
    expect(vi.mocked(fetch)).toHaveBeenCalledWith(
      expect.stringContaining("/api/admin/diagnostics/SH600519?range=all"),
      expect.anything()
    );
    expect(await screen.findByTestId("candlestick-chart")).toBeInTheDocument();
    expect(screen.getByTestId("diag-macd-rsi-chart")).toBeInTheDocument();
    expect(screen.getByTestId("diag-factor-chart")).toBeInTheDocument();
    expect(screen.getByText("多头均线发散且量价配合良好")).toBeInTheDocument();
  });

  it("auto-loads DiagnosticsPage when ?code= query param is provided", async () => {
    renderRoute("/admin/diagnostics?code=SH600519");
    expect(await screen.findByText(/贵州茅台 \(SH600519\)/)).toBeInTheDocument();
  });

  it("renders ResearchLabPage with grouped DSR experiments, run_at column, sorting, and submits async backtest job", async () => {
    const user = userEvent.setup();
    renderRoute("/admin/studio");
    expect(await screen.findByText("策略研究实验室")).toBeInTheDocument();
    expect(await screen.findByText("baseline_v1")).toBeInTheDocument();
    expect(screen.getByText("iter_v2")).toBeInTheDocument();
    expect(screen.getByText(/dataset: ds_abc123/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /实验\s*\/\s*时间/ })).toBeInTheDocument();

    // Default sort is run_at desc -> iter_v2 (#8) before baseline_v1 (#7)
    const getRowOrder = () =>
      screen
        .getAllByRole("row")
        .slice(1)
        .map((row) => row.textContent ?? "");
    expect(getRowOrder()[0]).toContain("iter_v2");
    expect(getRowOrder()[1]).toContain("baseline_v1");

    // Click 年化 column header -> baseline_v1 (+18.20%) before iter_v2 (+9.50%)
    await user.click(screen.getByRole("button", { name: /年化/ }));
    expect(getRowOrder()[0]).toContain("baseline_v1");
    expect(getRowOrder()[1]).toContain("iter_v2");

    // Toggle to asc -> iter_v2 before baseline_v1
    await user.click(screen.getByRole("button", { name: "切换排序方向" }));
    expect(getRowOrder()[0]).toContain("iter_v2");
    expect(getRowOrder()[1]).toContain("baseline_v1");

    const submitBtn = screen.getByRole("button", { name: "提交异步研究任务" });
    await user.click(submitBtn);

    await waitFor(() => {
      expect(screen.getByText(/当前任务：run_backtest/)).toBeInTheDocument();
    });
  });
});
