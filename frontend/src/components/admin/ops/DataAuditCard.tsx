import React, { useMemo, useState } from "react";
import type { DataQualityReport } from "@/api/client";

export interface DataAuditCardProps {
  auditMode: "database" | "preclose";
  onAuditModeChange: (mode: "database" | "preclose") => void;
  audit?: DataQualityReport;
}

export const DataAuditCard: React.FC<DataAuditCardProps> = React.memo(
  ({ auditMode, onAuditModeChange, audit }) => {
    const [severityFilter, setSeverityFilter] = useState<"ALL" | "ERROR" | "WARN" | "INFO">("ALL");
    const [expandedCategories, setExpandedCategories] = useState<Record<string, boolean>>({});

    const groupedAuditIssues = useMemo(() => {
      const raw = audit?.issues ?? [];
      const filtered =
        severityFilter === "ALL" ? raw : raw.filter((i) => i.severity === severityFilter);
      const groups = new Map<
        string,
        { key: string; category: string; severity: string; items: typeof raw }
      >();
      for (const iss of filtered) {
        const key = `${iss.severity}:${iss.category}`;
        const existing = groups.get(key);
        if (existing) {
          existing.items.push(iss);
        } else {
          groups.set(key, { key, category: iss.category, severity: iss.severity, items: [iss] });
        }
      }
      const order: Record<string, number> = { ERROR: 0, WARN: 1, INFO: 2 };
      return Array.from(groups.values()).sort(
        (a, b) =>
          (order[a.severity] ?? 9) - (order[b.severity] ?? 9) || b.items.length - a.items.length
      );
    }, [audit?.issues, severityFilter]);

    return (
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-base font-bold text-slate-900">数据质量审计</h2>
          <div className="flex gap-1.5">
            {(["database", "preclose"] as const).map((m) => (
              <button
                key={m}
                type="button"
                onClick={() => onAuditModeChange(m)}
                className={`rounded-md px-2.5 py-1 text-xs font-medium ${
                  auditMode === m
                    ? "bg-slate-900 text-white"
                    : "bg-slate-100 text-slate-700 hover:bg-slate-200"
                }`}
              >
                {m === "database" ? "全库审计" : "决策就绪审计"}
              </button>
            ))}
          </div>
        </div>

        {audit ? (
          <div className="space-y-3 text-xs">
            <div className="grid grid-cols-3 gap-2">
              <div className="rounded bg-slate-50 p-2">
                <div className="text-slate-500">标的总数</div>
                <div className="font-mono text-sm font-bold">{audit.total_symbols}</div>
              </div>
              <div className="rounded bg-slate-50 p-2">
                <div className="text-slate-500">K 线总数</div>
                <div className="font-mono text-sm font-bold">{audit.total_bars}</div>
              </div>
              <div className="rounded bg-slate-50 p-2">
                <div className="text-slate-500">最新日线</div>
                <div className="font-mono text-sm font-bold">{audit.latest_trade_date || "-"}</div>
              </div>
            </div>
            {audit.issues && audit.issues.length > 0 ? (
              <div className="space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-slate-600">
                    共 <strong className="text-slate-900">{audit.issues.length}</strong>{" "}
                    条告警（按类别归并为 {groupedAuditIssues.length} 组）
                  </span>
                  <div className="inline-flex gap-1">
                    {(["ALL", "ERROR", "WARN", "INFO"] as const).map((sev) => (
                      <button
                        key={sev}
                        type="button"
                        onClick={() => setSeverityFilter(sev)}
                        className={`rounded px-2 py-0.5 text-[11px] font-medium ${
                          severityFilter === sev
                            ? "bg-slate-900 text-white"
                            : "bg-slate-100 text-slate-600 hover:bg-slate-200"
                        }`}
                      >
                        {sev === "ALL" ? "全部" : sev}
                      </button>
                    ))}
                  </div>
                </div>
                <div className="max-h-64 space-y-1.5 overflow-y-auto">
                  {groupedAuditIssues.map((grp) => {
                    const isOpen = Boolean(expandedCategories[grp.key]);
                    const badgeCls =
                      grp.severity === "ERROR"
                        ? "border-red-200 bg-red-50 text-red-700"
                        : grp.severity === "WARN"
                          ? "border-amber-200 bg-amber-50 text-amber-800"
                          : "border-slate-200 bg-slate-50 text-slate-700";
                    return (
                      <div key={grp.key} className={`rounded border ${badgeCls}`}>
                        <button
                          type="button"
                          onClick={() =>
                            setExpandedCategories((prev) => ({
                              ...prev,
                              [grp.key]: !prev[grp.key],
                            }))
                          }
                          className="flex w-full items-center justify-between px-2.5 py-1.5 text-left"
                        >
                          <span>
                            <span className="font-semibold">[{grp.severity}]</span>{" "}
                            <span className="font-mono">{grp.category}</span>
                            <span className="ml-1.5 opacity-80">（{grp.items.length} 条）</span>
                          </span>
                          <span className="text-[11px] underline">
                            {isOpen ? "收起" : "展开详情"}
                          </span>
                        </button>
                        {isOpen && (
                          <ul className="space-y-1 border-t border-black/10 px-2.5 py-1.5 text-[11px]">
                            {grp.items.slice(0, 50).map((iss, idx) => (
                              <li key={`${grp.key}-${idx}`}>{iss.message}</li>
                            ))}
                            {grp.items.length > 50 && (
                              <li className="italic opacity-75">
                                仅展示前 50 条，其余 {grp.items.length - 50} 条已折叠
                              </li>
                            )}
                          </ul>
                        )}
                      </div>
                    );
                  })}
                </div>
              </div>
            ) : (
              <p className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-emerald-800">
                未发现数据质量异常。
              </p>
            )}
          </div>
        ) : (
          <p className="text-xs text-slate-400">正在加载审计报告...</p>
        )}
      </section>
    );
  }
);
