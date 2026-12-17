import { formatPct } from "@/lib/format";

export function renderEtfEngineAndPremiumCell(
  engineType: "core" | "satellite" | "fallback" | null | undefined,
  engineLabel: string | null | undefined,
  targetWeight: number | undefined,
  premiumRate: number | null | undefined
) {
  const resolvedType =
    engineType ??
    (engineLabel?.includes("Core")
      ? "core"
      : engineLabel?.includes("Satellite")
        ? "satellite"
        : null);
  const isCore = resolvedType === "core";
  const isSat = resolvedType === "satellite";
  const engine = engineLabel || "ETF";
  const badgeClass = isCore
    ? "bg-indigo-50 text-indigo-700 ring-indigo-200/80"
    : isSat
      ? "bg-sky-50 text-sky-700 ring-sky-200/80"
      : "bg-slate-100 text-slate-600 ring-slate-200";
  const weightText = targetWeight !== undefined ? formatPct(targetWeight) : "—";
  const hasPrem = typeof premiumRate === "number" && Number.isFinite(premiumRate);
  const premText = hasPrem ? formatPct(premiumRate, true) : "—";
  const premClass = !hasPrem
    ? "text-slate-400"
    : premiumRate > 0.08
      ? "font-semibold text-red-600"
      : premiumRate > 0.03
        ? "font-semibold text-amber-600"
        : "text-slate-700";

  return (
    <div className="inline-flex items-center justify-end gap-1.5 font-mono text-[11px]">
      <span
        className={`inline-flex items-center rounded px-1.5 py-0.5 font-sans text-[10px] font-medium ring-1 ring-inset ${badgeClass}`}
      >
        {isCore ? "Core" : isSat ? "Sat" : engine}
      </span>
      <span className="text-slate-700">{weightText}</span>
      <span className="text-slate-300">/</span>
      <span
        className={premClass}
        title={hasPrem ? `QDII 实时溢价率 ${premText}` : "非 QDII 或暂无溢价数据"}
      >
        {premText}
      </span>
    </div>
  );
}
