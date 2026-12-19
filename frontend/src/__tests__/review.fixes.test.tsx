import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { ActionableOrdersCard, CurrentHoldingsCard } from "@/components/front/PrecloseSections";
import { OrderConfirmModal } from "@/components/front/OrderConfirmModal";
import { valuesEqual } from "@/hooks/useReleaseDraftWorkspace";
import { reloadOnceForChunkError } from "@/lib/lazyRetry";
import type { ActionableOrderView, HoldingView } from "@/api/client";

const sampleOrder: ActionableOrderView = {
  code: "SH601318",
  name: "中国平安",
  action: "BUY",
  side: "BUY",
  score: 84.2,
  current_shares: 0,
  available_shares: 0,
  target_shares: 300,
  delta_shares: 300,
  ref_price: 50.0,
  suggested_limit_price: 50.1,
  suggested_shares: 300,
  confirmed_shares: 0,
  remaining_shares: 300,
  status: "pending",
};

const sampleHoldings: HoldingView[] = [
  {
    code: "SH510880",
    name: "红利ETF",
    asset_type: "etf",
    total_shares: 10000,
    available_shares: 10000,
    avg_cost: 3.1,
    last_price: 3.25,
    market_value: 32500,
    unrealized_pnl: 1500,
    unrealized_pnl_pct: 0.0484,
    daily_pnl: 250,
    daily_pnl_pct: 0.0078,
    entry_date: "2026-10-01",
  },
  {
    code: "SH518880",
    name: "黄金ETF",
    asset_type: "etf",
    total_shares: 2000,
    available_shares: 2000,
    avg_cost: 5.5,
    last_price: 6.0,
    market_value: Number.NaN,
    unrealized_pnl: 1000,
    unrealized_pnl_pct: 0.0909,
    daily_pnl: null,
    daily_pnl_pct: null,
    entry_date: "2026-10-15",
  },
];

describe("Code Review Fixes & Regression Guards", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("locks batch and per-row order actions while account data is switching", () => {
    const onBatchConfirm = vi.fn();
    const onOpenModal = vi.fn();
    render(
      <ActionableOrdersCard
        account="paper_ml"
        orders={[sampleOrder]}
        selectedSymbol={null}
        isIntradayPreview={false}
        isAccountSwitching={true}
        onBatchConfirm={onBatchConfirm}
        onSelectSymbol={vi.fn()}
        onOpenModal={onOpenModal}
      />
    );

    const batchBtn = screen.getByTestId("batch-confirm-paper-btn");
    expect(batchBtn).toBeDisabled();
    expect(batchBtn).toHaveTextContent("切换账本中...");

    const confirmBtn = screen.getByTestId("confirm-order-btn-SH601318");
    expect(confirmBtn).toBeDisabled();
    expect(confirmBtn).toHaveTextContent("切换中...");
    expect(screen.queryByTestId("quick-skip-btn-SH601318")).not.toBeInTheDocument();

    fireEvent.click(batchBtn);
    fireEvent.click(confirmBtn);
    expect(onBatchConfirm).not.toHaveBeenCalled();
    expect(onOpenModal).not.toHaveBeenCalled();
  });

  it("renders holding amount column between cost/price and daily pnl with fallback", () => {
    render(
      <CurrentHoldingsCard
        holdings={sampleHoldings}
        selectedSymbol={null}
        onSelectSymbol={vi.fn()}
      />
    );

    const headers = screen.getAllByRole("columnheader").map((th) => th.textContent?.trim());
    const costIdx = headers.indexOf("成本 / 现价");
    const amountIdx = headers.indexOf("持有金额");
    const dailyPnlIdx = headers.indexOf("今日盈亏");
    expect(costIdx).toBeGreaterThan(-1);
    expect(amountIdx).toBe(costIdx + 1);
    expect(dailyPnlIdx).toBe(amountIdx + 1);

    expect(screen.getByText("¥32,500.00")).toBeInTheDocument();
    expect(screen.getByText("¥12,000.00")).toBeInTheDocument();
  });

  it("rejects fractional shares and invalid prices, and triggers release conflict only on RELEASE_CONFLICT header", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: "现金不足，无法买入" }), {
          status: 409,
          headers: { "Content-Type": "application/json" },
        })
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: "Release revision mismatch" }), {
          status: 409,
          headers: {
            "Content-Type": "application/json",
            "X-Error-Code": "RELEASE_CONFLICT",
          },
        })
      );
    vi.stubGlobal("fetch", fetchMock);

    render(
      <OrderConfirmModal
        open={true}
        account="paper"
        tradeDate="2026-12-16"
        releaseId={15}
        versionTag="v1.6.0-frozen"
        isIntradayPreview={false}
        onRefreshForNewRelease={vi.fn()}
        order={sampleOrder}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
      />
    );

    const sharesInput = screen.getByTestId("confirm-shares-input");
    const priceInput = screen.getByTestId("confirm-price-input");

    // Fractional shares blocked
    fireEvent.change(sharesInput, { target: { value: "100.5" } });
    expect(screen.getByTestId("submit-confirm-btn")).toBeDisabled();
    expect(screen.getByTestId("confirm-validation-error")).toHaveTextContent("正整数");

    // Non-positive price blocked
    fireEvent.change(sharesInput, { target: { value: "200" } });
    fireEvent.change(priceInput, { target: { value: "0" } });
    expect(screen.getByTestId("submit-confirm-btn")).toBeDisabled();
    expect(screen.getByTestId("confirm-validation-error")).toHaveTextContent("成交均价必须大于 0");

    // 1) Plain 409 (insufficient cash) should NOT switch button to refresh-release
    fireEvent.change(priceInput, { target: { value: "50.1" } });
    fireEvent.click(screen.getByTestId("submit-confirm-btn"));
    await waitFor(() => {
      expect(screen.getByText("现金不足，无法买入")).toBeInTheDocument();
    });
    expect(screen.queryByTestId("modal-refresh-release-btn")).not.toBeInTheDocument();
    expect(screen.getByTestId("submit-confirm-btn")).not.toBeDisabled();

    // Editing shares clears error and allows retry
    fireEvent.change(sharesInput, { target: { value: "100" } });
    expect(screen.queryByText("现金不足，无法买入")).not.toBeInTheDocument();

    // 2) 409 with X-Error-Code: RELEASE_CONFLICT switches to refresh-release button
    fireEvent.click(screen.getByTestId("submit-confirm-btn"));
    await waitFor(() => {
      expect(screen.getByTestId("modal-refresh-release-btn")).toBeInTheDocument();
    });
    expect(screen.getByText("Release revision mismatch")).toBeInTheDocument();
  });

  it("disables skip submission during intraday preview mode", () => {
    render(
      <OrderConfirmModal
        open={true}
        mode="skip"
        account="paper"
        tradeDate="2026-12-16"
        releaseId={15}
        versionTag="v1.6.0-frozen"
        isIntradayPreview={true}
        order={sampleOrder}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
      />
    );

    expect(screen.getByTestId("skip-order-btn")).toBeDisabled();
  });

  it("compares nested objects independent of property key order and undefined keys in valuesEqual", () => {
    expect(
      valuesEqual({ a: 1, nested: { x: 10, y: [1, 2] } }, { nested: { y: [1, 2], x: 10 }, a: 1 })
    ).toBe(true);
    expect(valuesEqual({ a: 1, b: undefined }, { a: 1 })).toBe(true);
    expect(valuesEqual({ a: 1, b: 2 }, { a: 1, b: 3 })).toBe(false);
    expect(valuesEqual([1, 2], [1, 2, 3])).toBe(false);
    expect(valuesEqual(Number.NaN, Number.NaN)).toBe(true);
  });

  it("returns false without reloading when sessionStorage throws in reloadOnceForChunkError", () => {
    const spy = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("Blocked", "SecurityError");
    });
    expect(reloadOnceForChunkError()).toBe(false);
    spy.mockRestore();
  });

  it("formats FastAPI 422 array validation details cleanly instead of [object Object]", async () => {
    const { requestJson, ApiError } = await import("@/api/http");
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          detail: [
            { loc: ["body", "shares"], msg: "Input should be greater than 0" },
            { loc: ["body", "price"], msg: "Field required" },
          ],
        }),
        { status: 422, headers: { "Content-Type": "application/json" } }
      )
    );
    try {
      await expect(requestJson("/api/test")).rejects.toThrow(ApiError);
      const fetchSpy2 = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            detail: [{ loc: ["body", "shares"], msg: "Input should be greater than 0" }],
          }),
          { status: 422, headers: { "Content-Type": "application/json" } }
        )
      );
      await expect(requestJson("/api/test")).rejects.toThrow(
        "shares: Input should be greater than 0"
      );
      fetchSpy2.mockRestore();
    } finally {
      fetchSpy.mockRestore();
    }
  });
});
