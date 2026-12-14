export type LabTab = "backtest" | "compare_fills" | "sensitivity" | "factor_lab" | "walk_forward";

export const TAB_DEFS: Array<{ id: LabTab; label: string; jobType: string }> = [
  { id: "backtest", label: "历史回测", jobType: "run_backtest" },
  { id: "compare_fills", label: "执行差距 (4变体)", jobType: "compare_fills" },
  { id: "sensitivity", label: "参数敏感性", jobType: "sensitivity" },
  { id: "factor_lab", label: "因子实验室", jobType: "run_factor_lab" },
  { id: "walk_forward", label: "Walk-Forward 验证", jobType: "run_walk_forward" },
];

export const ETF_TAB_DEFS: Array<{ id: LabTab; label: string; jobType: string }> = [
  { id: "backtest", label: "历史回测", jobType: "run_backtest" },
  { id: "sensitivity", label: "配比与消融实验", jobType: "sensitivity" },
  { id: "compare_fills", label: "执行与成本压测", jobType: "compare_fills" },
  { id: "walk_forward", label: "Walk-Forward 验证", jobType: "run_walk_forward" },
];

export const ETF_SWEEP_PRESETS: Array<{ id: string; label: string }> = [
  { id: "core_sat_ratio", label: "Core / Satellite 配比全扫描 (12组 + 动态inv_vol)" },
  { id: "core_cap", label: "Core 单资产权重上限扫描 (40% ~ 无上限)" },
  { id: "E-01", label: "E-01 顶层 Core/Satellite 配比消融" },
  { id: "E-02", label: "E-02 Core A股底仓对比 (沪深300 / 红利 / 各半)" },
  { id: "E-04", label: "E-04 Core 定权与窗口对照 (IVW / ERC)" },
  { id: "E-05", label: "E-05 Core 调仓频率与死区对照" },
  { id: "E-06", label: "E-06 Satellite 候选池对比 (P1 ~ P4)" },
  { id: "E-07", label: "E-07 Satellite 动量因子与窗口对比" },
  { id: "E-08", label: "E-08 Satellite 趋势过滤与防御方式对照" },
  { id: "E-09", label: "E-09 Satellite Top-K / 频率 / 防抖对照" },
  { id: "E-11", label: "E-11 组合风控护栏消融" },
  { id: "E-12", label: "E-12 交易成本与执行方式压测" },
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
