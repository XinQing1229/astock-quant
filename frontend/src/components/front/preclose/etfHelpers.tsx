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
    ? "border-[#d1d5db] bg-[#f3f4f6] text-[#111317]"
    : "border-[#e5e7eb] bg-[#f7f7f8] text-[#4b525c]";
  const weightText = targetWeight !== undefined ? formatPct(targetWeight) : "—";
  const hasPrem = typeof premiumRate === "number" && Number.isFinite(premiumRate);
  const premText = hasPrem ? formatPct(premiumRate, true) : "—";
  const premClass = !hasPrem
    ? "text-[#646a73]"
    : premiumRate > 0.08
      ? "font-semibold text-red-600"
      : premiumRate > 0.03
        ? "font-semibold text-amber-600"
        : "text-[#111317]";

  return (
    <div className="engine-cell font-mono">
      <span
        className={`engine-slot-tag rounded border px-1.5 py-0.5 font-sans text-[10px] font-semibold tracking-[0.01em] ${badgeClass}`}
      >
        {isCore ? "Core" : isSat ? "Sat" : engine}
      </span>
      <span className="engine-slot-weight text-[#111317]">{weightText}</span>
      <span className="text-[#d1d5db]">/</span>
      <span
        className={`engine-slot-prem ${premClass}`}
        title={hasPrem ? `QDII 实时溢价率 ${premText}` : "非 QDII 或暂无溢价数据"}
      >
        {premText}
      </span>
    </div>
  );
}
