export const ETF_ROTATION_STRATEGY_KEY = "etf_rotation" as const;

export type StrategyLine = typeof ETF_ROTATION_STRATEGY_KEY | "stock";

export interface StrategyUiCapabilities {
  line: StrategyLine;
  isEtfRotation: boolean;
  showFactorLabTab: boolean;
  showStockFees: boolean;
  showRiskProfileField: boolean;
  poolInLabel: string;
  poolOutLabel: string;
  refreshQuoteLabel: string;
  drawerLoadingText: string;
  riskColumnHeader: string;
  winRateLabel: string;
  researchModelFieldLabel: string;
  researchSubtitle: string;
}

const ETF_ROTATION_CAPABILITIES: StrategyUiCapabilities = {
  line: ETF_ROTATION_STRATEGY_KEY,
  isEtfRotation: true,
  showFactorLabTab: false,
  showStockFees: false,
  showRiskProfileField: false,
  poolInLabel: "观察池内 ETF",
  poolOutLabel: "观察池外标的",
  refreshQuoteLabel: "刷新实时行情与限价",
  drawerLoadingText: "正在加载 ETF 指标与因子详情...",
  riskColumnHeader: "引擎与目标权重 / 溢价率",
  winRateLabel: "年度胜率",
  researchModelFieldLabel: "策略模型",
  researchSubtitle:
    "已接入 ETF 双引擎独立回测内核（免印花税 · 万2.5不免5 · 8项门禁），支持草稿/生产验证与一键配比扫描。",
};

const STOCK_CAPABILITIES: StrategyUiCapabilities = {
  line: "stock",
  isEtfRotation: false,
  showFactorLabTab: true,
  showStockFees: true,
  showRiskProfileField: true,
  poolInLabel: "生产股池内",
  poolOutLabel: "股池外标的",
  refreshQuoteLabel: "刷新实时盘口限价",
  drawerLoadingText: "正在加载标的止损位与因子详情...",
  riskColumnHeader: "硬止损 / 移动止盈",
  winRateLabel: "胜率",
  researchModelFieldLabel: "Alpha 模型",
  researchSubtitle:
    "所有重计算均通过独立异步 Worker 执行，支持在生产版本与未发布草稿间无副作用切换验证。",
};

export function isEtfRotationStrategy(strategyKeyOrMode?: string | null): boolean {
  return strategyKeyOrMode === ETF_ROTATION_STRATEGY_KEY;
}

export function getStrategyCapabilities(
  strategyKeyOrMode?: string | boolean | null
): StrategyUiCapabilities {
  const isEtf =
    typeof strategyKeyOrMode === "boolean"
      ? strategyKeyOrMode
      : isEtfRotationStrategy(strategyKeyOrMode);
  return isEtf ? ETF_ROTATION_CAPABILITIES : STOCK_CAPABILITIES;
}
