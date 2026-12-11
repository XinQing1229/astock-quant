/**
 * Shared A-share chart visual design tokens for lightweight-charts and ECharts.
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
