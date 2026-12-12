import React from "react";
import { RotateCcw } from "lucide-react";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";

interface SchemaProperty {
  type?: string;
  title?: string;
  enum?: unknown[];
  minimum?: number;
  maximum?: number;
  exclusiveMinimum?: number;
  exclusiveMaximum?: number;
  anyOf?: Array<{ type?: string; enum?: unknown[] }>;
}

interface UiGroup {
  id: string;
  title: string;
  fields: string[];
}

export interface SchemaFormProps {
  jsonSchema?: {
    properties?: Record<string, SchemaProperty>;
  };
  groups: UiGroup[];
  value: Record<string, unknown>;
  onChange: (next: Record<string, unknown>) => void;
  disabled?: boolean;
  /** Field names whose current draft value differs from active production release */
  changedFields?: ReadonlySet<string>;
  /** Optional production baseline values for tooltip / quick restore */
  baselineValues?: Readonly<Record<string, unknown>>;
}

const FIELD_LABELS: Record<string, string> = {
  active_profile: "活跃风控档位",
  scoring_mode: "打分模型 (Scoring Mode)",
  score_calibration: "分数校准方式",
  alpha_ema_span: "Alpha EMA 平滑期",
  neutralize_strength: "行业/流动性中性化强度",
  rebalance_frequency: "调仓频率",
  rebalance_interval_days: "调仓间隔交易日",
  min_holding_days: "最小持有天数",
  max_positions: "最大持股数",
  max_positions_per_industry: "单行业最大持股数",
  max_industry_weight: "单行业最大权重",
  rebalance_deadband: "调仓死区阈值",
  enable_drawdown_guard: "启用账户回撤护栏",
  drawdown_warn_pct: "回撤降档预警阈值",
  drawdown_halt_pct: "回撤熔断停买阈值",
  drawdown_recover_pct: "回撤恢复阈值",
  enable_vol_targeting: "启用波动率目标缩放",
  stop_loss_cooldown_days: "硬止损冷却交易日",
  label: "档位显示名称",
  max_single_weight: "单标的最大权重",
  min_exposure: "最低总仓位",
  max_exposure: "最高总仓位",
  target_annual_vol: "目标年化波动率",
  hard_stop_pct: "硬止损上限比例",
  hard_stop_min_pct: "硬止损下限比例",
  hard_stop_atr_mult: "硬止损 ATR 倍数",
  trailing_activate_pct: "移动止盈激活盈利",
  trailing_drawdown_pct: "移动止盈回撤上限",
  trailing_min_pct: "移动止盈回撤下限",
  trailing_atr_mult: "移动止盈 ATR 倍数",
  preset: "标的池预设",
  exclude_beijing_exchange: "排除北交所股票",
  liquidity_bottom_pct: "剔除流动性尾部比例",
  min_avg_daily_amount: "最低日均成交额",
  enable_fundamental_filter: "启用基本面排雷过滤",
  defensive_etfs_only: "仅保留防御型 ETF",
};

const FIELD_UNITS: Record<string, string> = {
  alpha_ema_span: "日",
  rebalance_interval_days: "日",
  min_holding_days: "日",
  stop_loss_cooldown_days: "日",
  max_positions: "只",
  max_positions_per_industry: "只",
  max_industry_weight: "比例",
  rebalance_deadband: "比例",
  drawdown_warn_pct: "比例",
  drawdown_halt_pct: "比例",
  drawdown_recover_pct: "比例",
  max_single_weight: "比例",
  min_exposure: "比例",
  max_exposure: "比例",
  target_annual_vol: "比例",
  hard_stop_pct: "比例",
  hard_stop_min_pct: "比例",
  hard_stop_atr_mult: "×ATR",
  trailing_activate_pct: "比例",
  trailing_drawdown_pct: "比例",
  trailing_min_pct: "比例",
  trailing_atr_mult: "×ATR",
  liquidity_bottom_pct: "比例",
  min_avg_daily_amount: "元",
};

function formatRangeHint(min?: number, max?: number): string {
  if (min !== undefined && max !== undefined) return `${min}–${max}`;
  if (min !== undefined) return `≥ ${min}`;
  if (max !== undefined) return `≤ ${max}`;
  return "";
}

function resolveFieldMeta(prop?: SchemaProperty): {
  kind: "boolean" | "enum" | "integer" | "number" | "string";
  enumValues?: string[];
  min?: number;
  max?: number;
} {
  if (!prop) return { kind: "string" };
  if (Array.isArray(prop.enum) && prop.enum.length > 0) {
    return { kind: "enum", enumValues: prop.enum.map(String) };
  }
  if (prop.type === "boolean") return { kind: "boolean" };
  if (prop.type === "integer") {
    return { kind: "integer", min: prop.minimum, max: prop.maximum };
  }
  if (prop.type === "number") {
    return { kind: "number", min: prop.minimum, max: prop.maximum };
  }
  if (Array.isArray(prop.anyOf)) {
    for (const branch of prop.anyOf) {
      if (branch.enum && branch.enum.length > 0) {
        return { kind: "enum", enumValues: branch.enum.map(String) };
      }
      if (branch.type === "integer") return { kind: "integer" };
      if (branch.type === "number") return { kind: "number" };
      if (branch.type === "boolean") return { kind: "boolean" };
    }
  }
  return { kind: "string" };
}

export const SchemaForm: React.FC<SchemaFormProps> = React.memo(({
  jsonSchema,
  groups,
  value,
  onChange,
  disabled = false,
  changedFields,
  baselineValues,
}) => {
  const properties = jsonSchema?.properties ?? {};
  const [numericDrafts, setNumericDrafts] = React.useState<
    Record<string, { raw: string; committed: unknown }>
  >({});

  const updateField = (field: string, nextVal: unknown) => {
    onChange({
      ...value,
      [field]: nextVal,
    });
  };

  return (
    <div className="space-y-4">
      {groups.map((group) => (
        <section
          key={group.id}
          className="rounded-lg border border-slate-200/80 bg-slate-50/50 p-4"
        >
          <h3 className="mb-3 text-xs font-semibold tracking-wide text-slate-700">{group.title}</h3>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {group.fields.map((field) => {
              const prop = properties[field];
              const meta = resolveFieldMeta(prop);
              const cur = value[field];
              const label = FIELD_LABELS[field] ?? prop?.title ?? field;
              const isChanged = Boolean(changedFields?.has(field));
              const hasBaseline = Boolean(baselineValues && field in baselineValues);
              const unit = FIELD_UNITS[field];
              const rangeHint = formatRangeHint(meta.min, meta.max);

              const changedRing = isChanged
                ? "border-amber-300 bg-amber-50/40"
                : "border-slate-200 bg-white";

              const renderLabelHeader = () => (
                <span className="flex items-center justify-between gap-1.5">
                  <span className="inline-flex items-center gap-1.5 font-medium text-slate-700">
                    {isChanged && (
                      <span
                        className="h-1.5 w-1.5 shrink-0 rounded-full bg-amber-500"
                        title="相对生产版本已修改"
                      />
                    )}
                    <span>{label}</span>
                  </span>
                  <span className="inline-flex items-center gap-1.5">
                    {rangeHint && (
                      <span className="font-mono text-[10px] text-slate-400">{rangeHint}</span>
                    )}
                    {isChanged && hasBaseline && !disabled && (
                      <button
                        type="button"
                        onClick={(e) => {
                          e.preventDefault();
                          updateField(field, baselineValues![field]);
                        }}
                        title={`恢复生产值 (${JSON.stringify(baselineValues![field])})`}
                        className="inline-flex items-center gap-0.5 rounded px-1 py-0.5 text-[10px] font-medium text-amber-700 hover:bg-amber-100"
                      >
                        <RotateCcw className="h-2.5 w-2.5" />
                        还原
                      </button>
                    )}
                  </span>
                </span>
              );

              if (meta.kind === "boolean") {
                return (
                  <label
                    key={field}
                    className={`flex cursor-pointer items-center justify-between rounded-lg border px-3 py-2 text-xs transition ${changedRing}`}
                  >
                    <span className="inline-flex items-center gap-1.5 font-medium text-slate-700">
                      {isChanged && (
                        <span
                          className="h-1.5 w-1.5 shrink-0 rounded-full bg-amber-500"
                          title="相对生产版本已修改"
                        />
                      )}
                      <span>{label}</span>
                    </span>
                    <span className="inline-flex items-center gap-2">
                      {isChanged && hasBaseline && !disabled && (
                        <button
                          type="button"
                          onClick={(e) => {
                            e.preventDefault();
                            updateField(field, baselineValues![field]);
                          }}
                          title="恢复生产值"
                          className="rounded px-1 py-0.5 text-[10px] font-medium text-amber-700 hover:bg-amber-100"
                        >
                          还原
                        </button>
                      )}
                      <input
                        type="checkbox"
                        aria-label={label}
                        disabled={disabled}
                        checked={Boolean(cur)}
                        onChange={(e) => updateField(field, e.target.checked)}
                        className="h-4 w-4 cursor-pointer accent-slate-900"
                      />
                    </span>
                  </label>
                );
              }

              if (meta.kind === "enum" && meta.enumValues) {
                const nonEmptyOptions = meta.enumValues.filter((opt) => opt !== "");
                const selectedVal =
                  cur !== undefined && cur !== null && String(cur) !== "" ? String(cur) : undefined;
                return (
                  <div key={field} className="flex flex-col gap-1 text-xs">
                    {renderLabelHeader()}
                    <Select
                      disabled={disabled}
                      value={selectedVal}
                      onValueChange={(v) => updateField(field, v)}
                    >
                      <SelectTrigger
                        aria-label={label}
                        className={isChanged ? "border-amber-300 bg-amber-50/40" : "bg-white"}
                      >
                        <SelectValue placeholder="请选择" />
                      </SelectTrigger>
                      <SelectContent>
                        {nonEmptyOptions.map((opt) => (
                          <SelectItem key={opt} value={opt}>
                            {opt}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>
                );
              }

              if (meta.kind === "integer" || meta.kind === "number") {
                const draftEntry = numericDrafts[field];
                const displayVal =
                  draftEntry && Object.is(draftEntry.committed, cur)
                    ? draftEntry.raw
                    : cur === undefined || cur === null
                      ? ""
                      : String(cur);
                const pctPreview =
                  unit === "比例" && typeof cur === "number" && Number.isFinite(cur)
                    ? `${(cur * 100).toFixed(1)}%`
                    : null;
                return (
                  <label key={field} className="flex flex-col gap-1 text-xs">
                    {renderLabelHeader()}
                    <div
                      className={`flex items-center overflow-hidden rounded-lg border transition focus-within:border-slate-900 focus-within:ring-1 focus-within:ring-slate-900 ${changedRing}`}
                    >
                      <input
                        type="number"
                        aria-label={label}
                        disabled={disabled}
                        step={meta.kind === "integer" ? 1 : "any"}
                        min={meta.min}
                        max={meta.max}
                        value={displayVal}
                        onChange={(e) => {
                          const raw = e.target.value;
                          if (raw === "" || raw === "-" || raw === "." || raw === "-.") {
                            setNumericDrafts((prev) => ({
                              ...prev,
                              [field]: { raw, committed: cur },
                            }));
                            return;
                          }
                          const num = meta.kind === "integer" ? parseInt(raw, 10) : parseFloat(raw);
                          if (!Number.isNaN(num)) {
                            setNumericDrafts((prev) => ({
                              ...prev,
                              [field]: { raw, committed: num },
                            }));
                            updateField(field, num);
                          } else {
                            setNumericDrafts((prev) => ({
                              ...prev,
                              [field]: { raw, committed: cur },
                            }));
                          }
                        }}
                        onBlur={() => {
                          setNumericDrafts((prev) => {
                            if (!(field in prev)) return prev;
                            const next = { ...prev };
                            delete next[field];
                            return next;
                          });
                        }}
                        className="min-w-0 flex-1 bg-transparent px-2.5 py-1.5 font-mono text-xs text-slate-900 outline-none"
                      />
                      {(pctPreview || unit) && (
                        <span className="shrink-0 border-l border-slate-200/80 bg-slate-50 px-2 py-1.5 font-mono text-[10px] text-slate-500">
                          {pctPreview ?? unit}
                        </span>
                      )}
                    </div>
                  </label>
                );
              }

              return (
                <label key={field} className="flex flex-col gap-1 text-xs">
                  {renderLabelHeader()}
                  <input
                    type="text"
                    aria-label={label}
                    disabled={disabled}
                    value={String(cur ?? "")}
                    onChange={(e) => updateField(field, e.target.value)}
                    className={`rounded-lg border px-2.5 py-1.5 text-xs text-slate-900 focus:border-slate-900 focus:outline-none focus:ring-1 focus:ring-slate-900 ${changedRing}`}
                  />
                </label>
              );
            })}
          </div>
        </section>
      ))}
    </div>
  );
});
