import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { EtfPoolOverviewCard } from "@/components/front/preclose/EtfPoolOverviewCard";
import type { EtfPoolOverviewView } from "@/api/client";

const SAMPLE_OVERVIEW: EtfPoolOverviewView = {
  total_count: 9,
  core: [
    {
      code: "SH510880",
      name: "红利ETF",
      engine_type: "core",
      status: "hold",
      status_label: "持有中",
      target_weight_pct: 37.5,
      premium_rate: 0.0063,
      price: 3.45,
      change_pct: 0.0058,
      reason: "已达到单资产 37.5% 上限",
    },
    {
      code: "SH518880",
      name: "黄金ETF",
      engine_type: "core",
      status: "hold",
      status_label: "持有中",
      target_weight_pct: 18.6,
      premium_rate: -0.0066,
      price: 7.523,
      change_pct: -0.0045,
      reason: "底仓正常配置中",
    },
    {
      code: "SH513500",
      name: "标普500ETF",
      engine_type: "core",
      status: "warn",
      status_label: "溢价拦截",
      target_weight_pct: 0.0,
      premium_rate: 0.0482,
      price: 2.52,
      change_pct: 0.0008,
      reason: "溢价偏高，对应资金留作现金",
    },
  ],
  satellite: [
    {
      code: "SH512100",
      name: "中证1000ETF",
      engine_type: "satellite",
      status: "watch",
      status_label: "候补观察",
      sat_zscore: 1.63,
      price: 2.5,
      change_pct: -0.0122,
      reason: "动量排第一，待周五调仓评估",
    },
    {
      code: "SH588000",
      name: "科创50ETF",
      engine_type: "satellite",
      status: "hold",
      status_label: "持有中",
      sat_zscore: 0.42,
      price: 1.416,
      change_pct: 0.0,
      reason: "当前持仓，趋势未破继续持有",
    },
    {
      code: "SH513100",
      name: "纳指ETF",
      engine_type: "satellite",
      status: "muted",
      status_label: "未入选",
      sat_zscore: -0.78,
      price: 2.145,
      change_pct: 0.0176,
      reason: "趋势尚可，但排名未进前 1",
    },
    {
      code: "SZ159915",
      name: "创业板ETF",
      engine_type: "satellite",
      status: "muted",
      status_label: "破趋势",
      sat_zscore: -0.55,
      price: 2.352,
      change_pct: -0.013,
      reason: "价格低于 30 日均线",
    },
  ],
};

describe("EtfPoolOverviewCard", () => {
  it("renders two minimalist Core and Sat tables without ticker codes or explicit ranks", () => {
    const onSelect = vi.fn();
    render(
      <EtfPoolOverviewCard
        overview={SAMPLE_OVERVIEW}
        selectedSymbol={null}
        onSelectSymbol={onSelect}
      />
    );

    expect(screen.getByText("ETF 池")).toBeInTheDocument();
    expect(screen.getByText("9 只")).toBeInTheDocument();
    expect(screen.getByText("底仓池")).toBeInTheDocument();
    expect(screen.getByText("轮动池")).toBeInTheDocument();

    expect(screen.getByText("红利ETF")).toBeInTheDocument();
    expect(screen.getByText("中证1000ETF")).toBeInTheDocument();
    expect(screen.getByText("溢价拦截")).toBeInTheDocument();
    expect(screen.getByText("候补观察")).toBeInTheDocument();
    expect(screen.getByText("未入选")).toBeInTheDocument();
    expect(screen.getByText("破趋势")).toBeInTheDocument();

    // No ticker codes or explicit #1 ranks
    expect(screen.queryByText(/SH510880|SH512100|SZ159915/)).not.toBeInTheDocument();
    expect(screen.queryByText("#1")).not.toBeInTheDocument();

    fireEvent.click(screen.getByText("中证1000ETF"));
    expect(onSelect).toHaveBeenCalledWith("SH512100");

    const coreRow = screen.getByText("红利ETF").closest("tr");
    expect(coreRow).not.toBeNull();
    fireEvent.keyDown(coreRow!, { key: "Enter" });
    expect(onSelect).toHaveBeenCalledWith("SH510880");
  });
});
