import React from "react";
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
  min_avg_daily_amount: "最低日均成交额 (元)",
  enable_fundamental_filter: "启用基本面排雷过滤",
  defensive_etfs_only: "仅保留防御型 ETF",
};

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

export const SchemaForm: React.FC<SchemaFormProps> = ({
  jsonSchema,
  groups,
  value,
  onChange,
  disabled = false,
}) => {
  const properties = jsonSchema?.properties ?? {};
  const [numericDrafts, setNumericDrafts] = React.useState<Record<string, string>>({});

  React.useEffect(() => {
    setNumericDrafts({});
  }, [value]);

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
          className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm"
        >
          <h3 className="mb-3 text-sm font-semibold text-slate-800">{group.title}</h3>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {group.fields.map((field) => {
              const prop = properties[field];
              const meta = resolveFieldMeta(prop);
              const cur = value[field];
              const label = FIELD_LABELS[field] ?? prop?.title ?? field;

              if (meta.kind === "boolean") {
                return (
                  <label
                    key={field}
                    className="flex cursor-pointer items-center justify-between rounded-lg border border-slate-200 px-3 py-2 text-xs"
                  >
                    <span className="font-medium text-slate-700">{label}</span>
                    <input
                      type="checkbox"
                      aria-label={label}
                      disabled={disabled}
                      checked={Boolean(cur)}
                      onChange={(e) => updateField(field, e.target.checked)}
                      className="h-4 w-4 cursor-pointer accent-slate-900"
                    />
                  </label>
                );
              }

              if (meta.kind === "enum" && meta.enumValues) {
                const nonEmptyOptions = meta.enumValues.filter((opt) => opt !== "");
                const selectedVal =
                  cur !== undefined && cur !== null && String(cur) !== "" ? String(cur) : undefined;
                return (
                  <div key={field} className="flex flex-col gap-1 text-xs">
                    <span className="font-medium text-slate-700">{label}</span>
                    <Select
                      disabled={disabled}
                      value={selectedVal}
                      onValueChange={(v) => updateField(field, v)}
                    >
                      <SelectTrigger aria-label={label}>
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
                const displayVal =
                  field in numericDrafts
                    ? numericDrafts[field]
                    : cur === undefined || cur === null
                      ? ""
                      : String(cur);
                return (
                  <label key={field} className="flex flex-col gap-1 text-xs">
                    <span className="font-medium text-slate-700">{label}</span>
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
                        setNumericDrafts((prev) => ({ ...prev, [field]: raw }));
                        if (raw === "" || raw === "-" || raw === "." || raw === "-.") {
                          return;
                        }
                        const num = meta.kind === "integer" ? parseInt(raw, 10) : parseFloat(raw);
                        if (!Number.isNaN(num)) {
                          updateField(field, num);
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
                      className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-xs text-slate-900"
                    />
                  </label>
                );
              }

              return (
                <label key={field} className="flex flex-col gap-1 text-xs">
                  <span className="font-medium text-slate-700">{label}</span>
                  <input
                    type="text"
                    aria-label={label}
                    disabled={disabled}
                    value={String(cur ?? "")}
                    onChange={(e) => updateField(field, e.target.value)}
                    className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900"
                  />
                </label>
              );
            })}
          </div>
        </section>
      ))}
    </div>
  );
};
