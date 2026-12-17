import type { ExperimentRecord } from "@/api/client";

export type ExpSortField =
  | "run_at"
  | "annual_return"
  | "sharpe_ratio"
  | "calmar_ratio"
  | "max_drawdown"
  | "excess_return"
  | "annual_turnover"
  | "win_rate"
  | "dsr";

export type SortDir = "desc" | "asc";

export const EXP_SORT_OPTIONS: Array<{ value: ExpSortField; label: string }> = [
  { value: "run_at", label: "实验时间" },
  { value: "annual_return", label: "年化收益" },
  { value: "sharpe_ratio", label: "夏普比率" },
  { value: "calmar_ratio", label: "卡玛比率" },
  { value: "max_drawdown", label: "最大回撤" },
  { value: "excess_return", label: "基准超额" },
  { value: "annual_turnover", label: "年化换手" },
  { value: "win_rate", label: "胜率" },
  { value: "dsr", label: "DSR" },
];

export function toFiniteNum(v: unknown): number | null {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

export function fmtTurnover(v: unknown): string {
  const n = toFiniteNum(v);
  if (n === null) return "-";
  return `${n.toFixed(2)}x`;
}

export function fmtDays(v: unknown, digits = 0): string {
  const n = toFiniteNum(v);
  if (n === null) return "-";
  return `${n.toFixed(digits)} 天`;
}

export function fmtCount(v: unknown): string {
  const n = toFiniteNum(v);
  if (n === null) return "-";
  return `${Math.round(n)} 笔`;
}

export function getExpSortValue(exp: ExperimentRecord, field: ExpSortField): number | null {
  const m = (exp.metrics as Record<string, unknown> | undefined) ?? {};
  switch (field) {
    case "run_at": {
      if (!exp.run_at) return null;
      const ts = Date.parse(exp.run_at);
      return Number.isFinite(ts) ? ts : null;
    }
    case "annual_return":
    case "sharpe_ratio":
    case "calmar_ratio":
    case "max_drawdown":
    case "excess_return":
    case "annual_turnover":
    case "win_rate":
      return toFiniteNum(m[field]);
    case "dsr":
      return exp.dsr != null && Number.isFinite(exp.dsr) ? exp.dsr : null;
  }
}

export function sortExperiments(
  list: ExperimentRecord[],
  field: ExpSortField,
  dir: SortDir
): ExperimentRecord[] {
  return [...list].sort((a, b) => {
    const va = getExpSortValue(a, field);
    const vb = getExpSortValue(b, field);
    if (va === null && vb === null) return (b.id ?? 0) - (a.id ?? 0);
    if (va === null) return 1;
    if (vb === null) return -1;
    if (va !== vb) return dir === "asc" ? va - vb : vb - va;
    return (b.id ?? 0) - (a.id ?? 0);
  });
}
