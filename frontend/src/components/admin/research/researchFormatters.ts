export type LabTab = "backtest" | "compare_fills" | "sensitivity" | "factor_lab" | "walk_forward";

export const TAB_DEFS: Array<{ id: LabTab; label: string; jobType: string }> = [
  { id: "backtest", label: "历史回测", jobType: "run_backtest" },
  { id: "compare_fills", label: "执行差距 (4变体)", jobType: "compare_fills" },
  { id: "sensitivity", label: "参数敏感性", jobType: "sensitivity" },
  { id: "factor_lab", label: "因子实验室", jobType: "run_factor_lab" },
  { id: "walk_forward", label: "Walk-Forward 验证", jobType: "run_walk_forward" },
];

export function fmtPct(v: unknown, signed = false): string {
  const n = Number(v);
  if (!Number.isFinite(n)) return "-";
  const sign = signed && n > 0 ? "+" : "";
  return `${sign}${(n * 100).toFixed(2)}%`;
}

export function fmtNum(v: unknown, digits = 2): string {
  const n = Number(v);
  if (!Number.isFinite(n)) return "-";
  return n.toFixed(digits);
}

export function formatRunAt(raw?: string | null): string {
  if (!raw) return "-";
  const dt = new Date(raw);
  if (!Number.isNaN(dt.getTime())) {
    const pad = (n: number) => String(n).padStart(2, "0");
    return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())} ${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
  }
  return raw.replace("T", " ").slice(0, 16);
}

export interface DateRangeFields {
  startDate: string;
  endDate: string;
  useLatestEnd: boolean;
}

export function validateResearchDateRange(
  fields: DateRangeFields,
  earliestDate: string,
  latestDate: string
): string {
  if (!fields.startDate) return "请选择起始日期。";
  if (earliestDate && fields.startDate < earliestDate) {
    return `起始日期早于本地最早行情 ${earliestDate}。`;
  }
  if (latestDate && fields.startDate > latestDate) {
    return `起始日期不能晚于最新行情 ${latestDate}。`;
  }
  if (!fields.useLatestEnd && !fields.endDate) {
    return "请选择结束日期，或开启“截至最新”。";
  }
  if (!fields.useLatestEnd && fields.endDate < fields.startDate) {
    return "结束日期不能早于起始日期。";
  }
  if (latestDate && !fields.useLatestEnd && fields.endDate > latestDate) {
    return `结束日期不能晚于最新行情 ${latestDate}。`;
  }
  return "";
}
