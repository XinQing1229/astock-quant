import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { FrontLayout } from "@/components/front/FrontLayout";
import { OrderConfirmModal } from "@/components/front/OrderConfirmModal";
import { ActionableOrdersCard } from "@/components/front/PrecloseSections";
import { todayCnIso } from "@/lib/format";
import { getBatchEligibleOrders } from "@/lib/orders";
import type { ActionableOrderView } from "@/api/client";

const sampleBuyOrder: ActionableOrderView = {
  code: "SH601318",
  name: "中国平安",
  action: "BUY",
  side: "BUY",
  score: 82.5,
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

const sampleSellOrder: ActionableOrderView = {
  code: "SH600519",
  name: "贵州茅台",
  action: "SELL",
  side: "SELL",
  score: 42.0,
  current_shares: 100,
  available_shares: 100,
  target_shares: 0,
  delta_shares: -100,
  ref_price: 1500.0,
  suggested_limit_price: 1498.5,
  suggested_shares: 100,
  confirmed_shares: 0,
  remaining_shares: 100,
  status: "pending",
};

function wrap(ui: React.ReactElement) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return (
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/front"]}>{ui}</MemoryRouter>
    </QueryClientProvider>
  );
}

describe("Front-Desk P1 Smoke Tests", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("renders high-contrast visual isolation between paper and live accounts", () => {
    const onSwitch = vi.fn();
    const { rerender } = render(
      wrap(
        <FrontLayout
          account="paper"
          onAccountChange={onSwitch}
          versionTag="v1"
          pendingCorporateActions={[
            {
              code: "SH600519",
              ex_date: "2026-12-08",
              cash_dividend_per_share: 1.5,
              bonus_shares_ratio: 0,
              source: "provider",
              note: "",
            },
          ]}
        >
          <div>内容区</div>
        </FrontLayout>
      )
    );

    expect(screen.getByTestId("account-badge")).toHaveTextContent("PAPER 模拟盘");
    expect(screen.getByTestId("front-header").className).toContain("bg-slate-800");
    expect(screen.getByTestId("pending-ca-banner")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("switch-live"));
    expect(onSwitch).toHaveBeenCalledWith("live");

    rerender(
      wrap(
        <FrontLayout account="live" onAccountChange={onSwitch} versionTag="v2">
          <div>实盘内容区</div>
        </FrontLayout>
      )
    );
    expect(screen.getByTestId("account-badge")).toHaveTextContent("LIVE 实盘");
    expect(screen.getByTestId("front-header").className).toContain("from-red-700");
    expect(screen.getByTestId("release-version-badge")).toHaveTextContent("v2");
  });

  it("enforces 100-share lot validation, live double-lock, and preview-mode lock in OrderConfirmModal", () => {
    // 1. Intraday preview locks confirm button
    const { rerender } = render(
      <OrderConfirmModal
        open={true}
        account="paper"
        tradeDate="2026-12-09"
        releaseId={1}
        versionTag="v1"
        isIntradayPreview={true}
        order={sampleBuyOrder}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
      />
    );
    expect(screen.getByTestId("submit-confirm-btn")).toBeDisabled();
    expect(screen.getByTestId("confirm-validation-error")).toHaveTextContent("预览态");

    // 2. Non-100 lot BUY is rejected in client validation
    rerender(
      <OrderConfirmModal
        open={true}
        account="paper"
        tradeDate="2026-12-09"
        releaseId={1}
        versionTag="v1"
        isIntradayPreview={false}
        order={sampleBuyOrder}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
      />
    );
    const sharesInput = screen.getByTestId("confirm-shares-input");
    fireEvent.change(sharesInput, { target: { value: "150" } });
    expect(screen.getByTestId("submit-confirm-btn")).toBeDisabled();
    expect(screen.getByTestId("confirm-validation-error")).toHaveTextContent("100 股整数倍");

    // Fix to 200 shares -> enabled on paper
    fireEvent.change(sharesInput, { target: { value: "200" } });
    expect(screen.getByTestId("submit-confirm-btn")).not.toBeDisabled();

    // 3. LIVE account requires explicit double-lock checkbox
    rerender(
      <OrderConfirmModal
        open={true}
        account="live"
        tradeDate="2026-12-09"
        releaseId={1}
        versionTag="v1"
        isIntradayPreview={false}
        order={sampleBuyOrder}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
      />
    );
    expect(screen.getByTestId("submit-confirm-btn")).toBeDisabled();
    fireEvent.click(screen.getByTestId("live-lock-checkbox"));
    expect(screen.getByTestId("submit-confirm-btn")).not.toBeDisabled();
  });

  it("shows one-click batch confirm only on paper account and sorts sells before buys", () => {
    const onBatchConfirm = vi.fn();
    const eligible = getBatchEligibleOrders([
      sampleBuyOrder,
      sampleSellOrder,
      { ...sampleBuyOrder, code: "SH600000", status: "filled", remaining_shares: 0 },
    ]);
    expect(eligible.map((o) => o.side)).toEqual(["SELL", "BUY"]);

    const { rerender } = render(
      <ActionableOrdersCard
        account="paper"
        orders={[sampleBuyOrder, sampleSellOrder]}
        selectedSymbol={null}
        isIntradayPreview={false}
        onBatchConfirm={onBatchConfirm}
        onSelectSymbol={vi.fn()}
        onOpenModal={vi.fn()}
      />
    );
    const batchBtn = screen.getByTestId("batch-confirm-paper-btn");
    expect(batchBtn).toHaveTextContent("一键全部入账 (2 笔)");
    expect(batchBtn).not.toBeDisabled();
    fireEvent.click(batchBtn);
    expect(onBatchConfirm).toHaveBeenCalledTimes(1);

    // Intraday preview locks batch button
    rerender(
      <ActionableOrdersCard
        account="paper"
        orders={[sampleBuyOrder, sampleSellOrder]}
        selectedSymbol={null}
        isIntradayPreview={true}
        onBatchConfirm={onBatchConfirm}
        onSelectSymbol={vi.fn()}
        onOpenModal={vi.fn()}
      />
    );
    expect(screen.getByTestId("batch-confirm-paper-btn")).toBeDisabled();

    // Live account hides batch button completely
    rerender(
      <ActionableOrdersCard
        account="live"
        orders={[sampleBuyOrder, sampleSellOrder]}
        selectedSymbol={null}
        isIntradayPreview={false}
        onBatchConfirm={onBatchConfirm}
        onSelectSymbol={vi.fn()}
        onOpenModal={vi.fn()}
      />
    );
    expect(screen.queryByTestId("batch-confirm-paper-btn")).not.toBeInTheDocument();
  });

  it("formats China calendar date without UTC off-by-one and preserves account in CA banner link", () => {
    // 2026-12-10 00:30 CST === 2026-12-09 16:30 UTC
    const cstEarlyMorning = new Date("2026-12-09T16:30:00.000Z");
    expect(todayCnIso(cstEarlyMorning)).toBe("2026-12-10");

    render(
      wrap(
        <FrontLayout
          account="live"
          onAccountChange={vi.fn()}
          versionTag="v2"
          pendingCorporateActions={[
            {
              code: "SH600519",
              ex_date: "2026-12-10",
              cash_dividend_per_share: 1.0,
              bonus_shares_ratio: 0,
              source: "provider",
              note: "",
            },
          ]}
        >
          <div>live</div>
        </FrontLayout>
      )
    );
    const caLink = screen.getByRole("link", { name: /前往后台同步除权/ });
    expect(caLink).toHaveAttribute("href", "/admin/ledger?account=live");
  });

  it("locks body scroll when modal opens and restores it on close", () => {
    document.body.style.overflow = "auto";
    const { rerender } = render(
      <OrderConfirmModal
        open={true}
        account="paper"
        tradeDate="2026-12-10"
        releaseId={1}
        versionTag="v1"
        isIntradayPreview={false}
        order={sampleBuyOrder}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
      />
    );
    expect(document.body.style.overflow).toBe("hidden");

    rerender(
      <OrderConfirmModal
        open={false}
        account="paper"
        tradeDate="2026-12-10"
        releaseId={1}
        versionTag="v1"
        isIntradayPreview={false}
        order={sampleBuyOrder}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
      />
    );
    expect(document.body.style.overflow).toBe("auto");
  });
});
