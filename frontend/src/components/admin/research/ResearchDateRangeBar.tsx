import React from "react";
import { ArrowRight, Calendar } from "lucide-react";
import type { AdminResearchDataRange } from "@/api/client";
import type { DateRangeFields } from "./researchFormatters";

const DATE_INPUT_CLASS =
  "w-[116px] bg-transparent font-mono text-xs text-slate-800 outline-none " +
  "[&::-webkit-calendar-picker-indicator]:cursor-pointer " +
  "[&::-webkit-calendar-picker-indicator]:opacity-40 " +
  "[&::-webkit-calendar-picker-indicator]:transition-opacity " +
  "[&::-webkit-calendar-picker-indicator]:hover:opacity-90 " +
  "disabled:cursor-default disabled:text-slate-400 " +
  "disabled:[&::-webkit-calendar-picker-indicator]:hidden";

interface ResearchDateRangeBarProps {
  startDate: string;
  endDate: string;
  useLatestEnd: boolean;
  availableDateRange?: AdminResearchDataRange;
  dateRangeLoading: boolean;
  dateRangeError: boolean;
  dateError: string;
  onChange: (patch: Partial<DateRangeFields>) => void;
}

export const ResearchDateRangeBar: React.FC<ResearchDateRangeBarProps> = ({
  startDate,
  endDate,
  useLatestEnd,
  availableDateRange,
  dateRangeLoading,
  dateRangeError,
  dateError,
  onChange,
}) => {
  const earliestDate = availableDateRange?.earliest_date ?? "";
  const latestDate = availableDateRange?.latest_date ?? "";

  const deriveStartDate = (years: number) => {
    if (!latestDate) return "";
    const [year, month, day] = latestDate.split("-").map(Number);
    const targetYear = year - years;
    const maxDay = new Date(Date.UTC(targetYear, month, 0)).getUTCDate();
    const targetDay = Math.min(day, maxDay);
    const candidate = `${targetYear}-${String(month).padStart(2, "0")}-${String(targetDay).padStart(2, "0")}`;
    return earliestDate && candidate < earliestDate ? earliestDate : candidate;
  };

  const setDatePreset = (years?: number) => {
    const nextStart = years === undefined ? earliestDate : deriveStartDate(years);
    if (nextStart) {
      onChange({ startDate: nextStart, endDate: "", useLatestEnd: true });
    }
  };

  const toggleUseLatestEnd = () => {
    const next = !useLatestEnd;
    onChange({
      useLatestEnd: next,
      endDate: next ? "" : endDate || latestDate,
    });
  };

  const activePreset = useLatestEnd
    ? startDate === earliestDate && earliestDate
      ? "all"
      : ([1, 3, 5].find((years) => startDate === deriveStartDate(years)) ?? null)
    : null;

  return (
    <div className="mt-3.5 space-y-1.5">
      <div className="flex flex-wrap items-center justify-between gap-2.5">
        <div className="flex flex-wrap items-center gap-2.5">
          <span className="text-xs font-medium text-slate-600">回测区间</span>

          {/* Single-bar Range Input */}
          <div
            className={`inline-flex h-8.5 items-center rounded-lg border bg-white px-2.5 transition-[border-color,box-shadow] ${
              dateError
                ? "border-red-300 ring-2 ring-red-100"
                : "border-slate-200 hover:border-slate-300 focus-within:border-slate-900 focus-within:ring-2 focus-within:ring-slate-900/10"
            }`}
          >
            <Calendar className="mr-2 h-3.5 w-3.5 shrink-0 text-slate-400" />
            <input
              type="date"
              aria-label="起始日期"
              value={startDate}
              min={earliestDate || undefined}
              max={latestDate || undefined}
              onChange={(e) => onChange({ startDate: e.target.value })}
              className={DATE_INPUT_CLASS}
            />
            <ArrowRight className="mx-1.5 h-3 w-3 shrink-0 text-slate-300" />
            <input
              id="research-end-date"
              type="date"
              aria-label="结束日期"
              value={useLatestEnd ? latestDate : endDate}
              min={startDate || earliestDate || undefined}
              max={latestDate || undefined}
              disabled={useLatestEnd}
              onChange={(e) => onChange({ endDate: e.target.value })}
              className={DATE_INPUT_CLASS}
            />
            <div className="ml-1.5 border-l border-slate-200 pl-2">
              <button
                type="button"
                role="switch"
                aria-checked={useLatestEnd}
                onClick={toggleUseLatestEnd}
                title={
                  useLatestEnd ? "已锁定为最新行情日，点击可自定义结束日期" : "点击锁定为最新行情日"
                }
                className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium transition-colors ${
                  useLatestEnd
                    ? "bg-slate-900 text-white"
                    : "bg-slate-100 text-slate-500 hover:bg-slate-200 hover:text-slate-700"
                }`}
              >
                <span
                  className={`h-1.5 w-1.5 rounded-full ${
                    useLatestEnd ? "bg-emerald-400" : "bg-slate-400"
                  }`}
                />
                截至最新
              </button>
            </div>
          </div>

          {/* Segmented Quick Presets */}
          <div
            className="inline-flex h-8.5 items-center rounded-lg border border-slate-200/80 bg-slate-100/80 p-0.5 text-[11px]"
            aria-label="常用回测区间"
          >
            {[
              { label: "近 1 年", years: 1 },
              { label: "近 3 年", years: 3 },
              { label: "近 5 年", years: 5 },
            ].map(({ label, years }) => (
              <button
                key={years}
                type="button"
                disabled={!latestDate || !earliestDate}
                aria-pressed={activePreset === years}
                onClick={() => setDatePreset(years)}
                className={`h-full rounded-md px-2.5 font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-40 ${
                  activePreset === years
                    ? "bg-white text-slate-900"
                    : "text-slate-500 hover:text-slate-900"
                }`}
              >
                {label}
              </button>
            ))}
            <button
              type="button"
              disabled={!latestDate || !earliestDate}
              aria-pressed={activePreset === "all"}
              onClick={() => setDatePreset()}
              className={`h-full rounded-md px-2.5 font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-40 ${
                activePreset === "all"
                  ? "bg-white text-slate-900"
                  : "text-slate-500 hover:text-slate-900"
              }`}
            >
              全部
            </button>
          </div>
        </div>

        {/* Local Data Coverage Hint */}
        <span className="font-mono text-[11px] text-slate-400" aria-live="polite">
          {dateRangeLoading
            ? "正在读取本地行情日期…"
            : dateRangeError
              ? "本地行情日期暂不可用"
              : earliestDate && latestDate
                ? `本地行情 ${earliestDate} ~ ${latestDate}`
                : "暂无本地日线行情"}
        </span>
      </div>

      {dateError && (
        <p role="alert" className="text-[11px] text-red-600">
          {dateError}
        </p>
      )}
    </div>
  );
};
