import type { AutoFillMode } from "@/api/client";

export const SENTINEL_GLOBAL = "__global__";
export const SENTINEL_DEFAULT = "__default__";
export const SENTINEL_LATEST = "__latest__";

export const AUTO_FILL_OPTIONS: Array<{ value: AutoFillMode; label: string }> = [
  { value: "manual", label: "手动确认" },
  { value: "preclose_ref", label: "尾盘参考价自动入账" },
  { value: "review_close", label: "盘后收盘价自动入账" },
  { value: "next_open_catchup", label: "按需追平（开盘价自动成交）" },
];

export const PROFILE_OPTIONS = [
  { value: "", label: "跟随策略默认" },
  { value: "conservative", label: "保守型 (conservative)" },
  { value: "balanced", label: "均衡型 (balanced)" },
  { value: "aggressive", label: "进取型 (aggressive)" },
];

export interface CreatePaperAccountPayload {
  account: string;
  label: string;
  initial_capital: number;
  strategy_key: string | null;
  release_id: number | null;
  profile_name: string | null;
  auto_fill_mode: AutoFillMode;
}
