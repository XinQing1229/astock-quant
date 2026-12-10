/**
 * Shared A-share chart design tokens & formatting utilities for both
 * lightweight-charts, ECharts, and front/admin views.
 * Convention: Red = Up / Buy / Gain (#dc2626), Green = Down / Sell / Loss (#16a34a).
 */
export const CHART_TOKENS = {
  up: "#dc2626",
  upSoft: "rgba(220, 38, 38, 0.28)",
  down: "#16a34a",
  downSoft: "rgba(22, 163, 74, 0.28)",
  primary: "#2563eb",
  secondary: "#7c3aed",
  benchmark: "#64748b",
  warning: "#d97706",
  ma5: "#f59e0b",
  ma10: "#8b5cf6",
  ma20: "#2563eb",
  ma60: "#0f766e",
  bollBand: "#94a3b8",
  macdDif: "#2563eb",
  macdDea: "#f59e0b",
  rsi: "#7c3aed",
  grid: "#e2e8f0",
  text: "#334155",
  mutedText: "#64748b",
  surface: "#ffffff",
} as const;

export const JOB_STAGE_LABELS: Record<string, string> = {
  queued: "排队等待执行",
  running: "正在执行",
  loading_bars: "正在加载本地历史日线",
  fetching_quotes: "正在拉取 14:30 实时盘口行情",
  allocating_orders: "正在计算信号与生成建议单",
  syncing_data: "正在同步行情数据",
  fetching_bars: "正在拉取最新盘口与日线",
  computing_signals: "正在计算信号与风控",
  saving_snapshot: "正在写入决策快照",
  completed: "已完成",
  failed: "执行失败",
  cancelled: "已取消",
};

export function formatAgeSeconds(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds)) return "-";
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}秒前`;
  if (s < 3600) return `${Math.floor(s / 60)}分钟前`;
  if (s < 86400) return `${Math.floor(s / 3600)}小时前`;
  return `${Math.floor(s / 86400)}天前`;
}

export function formatMoney(
  value: number | null | undefined,
  signed = false
): string {
  if (value == null || !Number.isFinite(value)) return "-";
  const sign = signed && value > 0 ? "+" : value < 0 ? "-" : "";
  const abs = Math.abs(value);
  return `${sign}¥${abs.toLocaleString("zh-CN", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

export function formatPct(
  value: number | null | undefined,
  signed = false
): string {
  if (value == null || !Number.isFinite(value)) return "-";
  const sign = signed && value > 0 ? "+" : "";
  return `${sign}${(value * 100).toFixed(2)}%`;
}

export const MARKET_REGIME_LABELS: Record<string, string> = {
  BULL: "牛市进攻",
  NEUTRAL: "震荡平衡",
  BEAR: "熊市防御",
  DEFENSIVE: "防御保守",
  RISK_OFF: "风控避险",
};

export const ORDER_KIND_LABELS: Record<string, string> = {
  STOP_LOSS: "硬止损",
  HARD_STOP: "硬止损",
  TRAILING_STOP: "移动止盈",
  BREAKOUT_BUY: "突破买入",
  PULLBACK_BUY: "回踩买入",
  LIMIT_BUY: "限价买入",
  LIMIT_SELL: "限价卖出",
  TAKE_PROFIT: "止盈卖出",
  BUY_TRIGGER: "买点触发",
  SELL_TRIGGER: "卖点警戒",
};

export const DIFF_CHANGE_LABELS: Record<string, string> = {
  added: "新增",
  removed: "移除",
  modified: "修改",
};

export const JOB_STATUS_LABELS: Record<string, string> = {
  queued: "排队中",
  running: "执行中",
  succeeded: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

export function formatPrice(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value) || value <= 0) return "-";
  return value < 10 ? value.toFixed(3) : value.toFixed(2);
}
