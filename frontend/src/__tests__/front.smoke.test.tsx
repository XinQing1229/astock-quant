import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { FrontLayout } from "../components/front/FrontLayout";
import { OrderConfirmModal } from "../components/front/OrderConfirmModal";
import type { ActionableOrderView } from "../api/client";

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
});
