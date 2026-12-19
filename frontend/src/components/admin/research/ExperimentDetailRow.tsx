import React from "react";
import type { ExperimentRecord } from "@/api/client";
import { fmtNum, fmtPct } from "./researchFormatters";
import { fmtCount, fmtDays } from "./experimentUtils";
import { isEtfRotationStrategy } from "@/constants/strategyCapabilities";

interface ExperimentDetailRowProps {
  exp: ExperimentRecord;
  metrics: Record<string, unknown>;
}

export const ExperimentDetailRow: React.FC<ExperimentDetailRowProps> = ({ exp, metrics: m }) => {
  const params = (exp.params as Record<string, unknown> | undefined) ?? undefined;
  const configHash = String(params?.config_content_hash ?? "-");

  return (
    <tr className="bg-slate-50/90">
      <td colSpan={11} className="px-4 py-2.5">
        <div className="grid grid-cols-2 gap-x-6 gap-y-2 text-[11px] sm:grid-cols-3 lg:grid-cols-6">
          <div>
            <span className="text-slate-400">总收益率</span>
            <div className="font-mono font-medium text-slate-800">
              {fmtPct(m.total_return, true)}
            </div>
          </div>
          <div>
            <span className="text-slate-400">胜率 / 盈亏比</span>
            <div className="font-mono font-medium text-slate-800">
              {fmtPct(m.win_rate)} / {fmtNum(m.profit_loss_ratio)}
            </div>
          </div>
          <div>
            <span className="text-slate-400">盈利因子 (PF)</span>
            <div className="font-mono font-medium text-slate-800">{fmtNum(m.profit_factor)}</div>
          </div>
          <div>
            <span className="text-slate-400">交易笔数 / 均持</span>
            <div className="font-mono font-medium text-slate-800">
              {fmtCount(m.trade_count)} / {fmtDays(m.avg_holding_days, 1)}
            </div>
          </div>
          <div>
            <span className="text-slate-400">Sortino / 年化波动</span>
            <div className="font-mono font-medium text-slate-800">
              {fmtNum(m.sortino_ratio)} / {fmtPct(m.annual_volatility)}
            </div>
          </div>
          <div>
            <span className="text-slate-400">信息比率 (IR)</span>
            <div className="font-mono font-medium text-slate-800">
              {fmtNum(m.information_ratio)}
            </div>
          </div>
          <div>
            <span className="text-slate-400">Alpha / Beta</span>
            <div className="font-mono font-medium text-slate-800">
              {fmtPct(m.alpha, true)} / {fmtNum(m.beta)}
            </div>
          </div>
          <div>
            <span className="text-slate-400">最长水下修复</span>
            <div className="font-mono font-medium text-slate-800">
              {fmtDays(m.max_drawdown_recovery_days)}
            </div>
          </div>
          <div>
            <span className="text-slate-400">费用拖累占比</span>
            <div className="font-mono font-medium text-slate-800">{fmtPct(m.fee_drag_pct)}</div>
          </div>
          <div>
            <span className="text-slate-400">估测全收益超额</span>
            <div className="font-mono font-medium text-slate-800">
              {fmtPct(m.estimated_tr_excess_return, true)}
            </div>
          </div>
          <div>
            <span className="text-slate-400">最大连亏</span>
            <div className="font-mono font-medium text-slate-800">
              {fmtCount(m.max_consecutive_losses)}
            </div>
          </div>
          <div>
            <span className="text-slate-400">配置哈希</span>
            <div className="truncate font-mono text-slate-600" title={configHash}>
              {configHash.slice(0, 12)}
            </div>
          </div>
        </div>
        {isEtfRotationStrategy(exp.scoring_mode) && params && typeof params === "object" && (
          <div className="mt-2 flex flex-wrap items-center gap-2 border-t border-slate-200/70 pt-2 font-mono text-[11px] text-slate-600">
            <span className="rounded bg-slate-200/70 px-1.5 py-0.5 text-slate-800">
              配比{" "}
              {String(params.allocation_mode ?? "static") === "inv_vol"
                ? "动态 inv_vol"
                : `${Math.round(Number(params.core_weight ?? 0.6) * 100)}/${Math.round(Number(params.satellite_weight ?? 0.4) * 100)}`}
            </span>
            {params.core_max_asset_weight != null && (
              <span className="rounded bg-white px-1.5 py-0.5 ring-1 ring-slate-200">
                Core上限 {Math.round(Number(params.core_max_asset_weight) * 100)}%
              </span>
            )}
            {params.satellite_top_k != null && (
              <span className="rounded bg-white px-1.5 py-0.5 ring-1 ring-slate-200">
                Sat Top-{String(params.satellite_top_k)} ·{" "}
                {String(params.satellite_rebalance_freq ?? "weekly")}
              </span>
            )}
            {params.etf_gate_score != null && (
              <span
                className={`rounded px-1.5 py-0.5 font-semibold ${
                  params.etf_gate_passed
                    ? "bg-emerald-100 text-emerald-800"
                    : "bg-amber-100 text-amber-800"
                }`}
              >
                门禁 {String(params.etf_gate_score)}
              </span>
            )}
          </div>
        )}
      </td>
    </tr>
  );
};
