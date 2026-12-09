import React, { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { EChartsCoreOption } from "echarts/core";
import {
  deleteAdminExperiment,
  fetchAdminAlphaModels,
  fetchAdminExperiments,
  submitAdminJob,
  subscribeAdminJobEvents,
  type AsyncJobRecord,
} from "../../api/client";
import { StatChart } from "../../components/charts/StatChart";
import { CHART_TOKENS } from "../../theme/chartTokens";

type LabTab = "backtest" | "compare_fills" | "sensitivity" | "factor_lab" | "walk_forward";

const TAB_DEFS: Array<{ id: LabTab; label: string; jobType: string }> = [
  { id: "backtest", label: "历史回测", jobType: "run_backtest" },
  { id: "compare_fills", label: "执行差距 (4变体)", jobType: "compare_fills" },
  { id: "sensitivity", label: "参数敏感性", jobType: "sensitivity" },
  { id: "factor_lab", label: "因子实验室", jobType: "run_factor_lab" },
  { id: "walk_forward", label: "Walk-Forward 验证", jobType: "run_walk_forward" },
];

function fmtPct(v: unknown, signed = false): string {
  const n = Number(v);
  if (!Number.isFinite(n)) return "-";
  const sign = signed && n > 0 ? "+" : "";
  return `${sign}${(n * 100).toFixed(2)}%`;
}

function fmtNum(v: unknown, digits = 2): string {
  const n = Number(v);
  if (!Number.isFinite(n)) return "-";
  return n.toFixed(digits);
}

export const ResearchLabPage: React.FC = () => {
  const queryClient = useQueryClient();

  const [activeTab, setActiveTab] = useState<LabTab>("backtest");
  const [source, setSource] = useState<"release" | "draft">("draft");
  const [startDate, setStartDate] = useState<string>("2023-01-01");
  const [endDate, setEndDate] = useState<string>("");
  const [scoringMode, setScoringMode] = useState<string>("alpha_static");
  const [profileName, setProfileName] = useState<string>("aggressive");
  const [fillMode, setFillMode] = useState<"close" | "next_open">("close");
  const [usePit, setUsePit] = useState<boolean>(true);
  const [includeZoo, setIncludeZoo] = useState<boolean>(false);
  const [saveExperiment, setSaveExperiment] = useState<boolean>(false);
  const [expTag, setExpTag] = useState<string>("");
  const [wfTrainDays, setWfTrainDays] = useState<number>(252);
  const [wfTestDays, setWfTestDays] = useState<number>(126);
  const [wfStepDays, setWfStepDays] = useState<number>(126);
  const [wfMode, setWfMode] = useState<"expanding" | "rolling">("expanding");
  const [currentDatasetOnly, setCurrentDatasetOnly] = useState<boolean>(false);

  const [activeJob, setActiveJob] = useState<AsyncJobRecord | null>(null);
  const [resultsByTab, setResultsByTab] = useState<Record<string, Record<string, unknown>>>({});
  const unsubRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    return () => {
      unsubRef.current?.();
    };
  }, []);

  const alphaModelsQuery = useQuery({
    queryKey: ["admin-alpha-models"],
    queryFn: fetchAdminAlphaModels,
  });

  const experimentsQuery = useQuery({
    queryKey: ["admin-experiments", currentDatasetOnly],
    queryFn: () => fetchAdminExperiments({ limit: 50, currentDatasetOnly }),
  });

  const deleteExpMutation = useMutation({
    mutationFn: (expId: number) => deleteAdminExperiment(expId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["admin-experiments"] });
    },
  });

  const submitMutation = useMutation({
    mutationFn: async () => {
      const tabDef = TAB_DEFS.find((t) => t.id === activeTab)!;
      const payload: Record<string, unknown> = {
        source,
        start_date: startDate || null,
        end_date: endDate || null,
        scoring_mode: scoringMode,
        profile_name: profileName,
        fill_mode: fillMode,
        use_pit_snapshots: usePit,
      };
      if (activeTab === "backtest") {
        payload.save_experiment = saveExperiment;
        payload.exp_tag = expTag;
      } else if (activeTab === "factor_lab") {
        payload.include_zoo = includeZoo;
      } else if (activeTab === "walk_forward") {
        payload.train_days = wfTrainDays;
        payload.test_days = wfTestDays;
        payload.step_days = wfStepDays;
        payload.window_mode = wfMode;
        payload.save_experiment = saveExperiment;
        payload.exp_tag = expTag;
      }
      return submitAdminJob({
        job_type: tabDef.jobType,
        payload,
        cooldown_sec: 0,
      });
    },
    onSuccess: (resp) => {
      const job = resp.job;
      setActiveJob(job);
      unsubRef.current?.();
      if (job.status === "succeeded" && job.result_ref) {
        const ref = job.result_ref as Record<string, unknown>;
        const kind = String(ref.kind ?? activeTab);
        setResultsByTab((prev) => ({ ...prev, [kind]: ref }));
        if (ref.saved_experiment) {
          void queryClient.invalidateQueries({ queryKey: ["admin-experiments"] });
        }
        return;
      }
      if (job.status === "failed" || job.status === "cancelled") {
        return;
      }
      unsubRef.current = subscribeAdminJobEvents(job.job_id, (updated) => {
        setActiveJob(updated);
        if (updated.status === "succeeded" && updated.result_ref) {
          const ref = updated.result_ref as Record<string, unknown>;
          const kind = String(ref.kind ?? activeTab);
          setResultsByTab((prev) => ({ ...prev, [kind]: ref }));
          if (ref.saved_experiment) {
            void queryClient.invalidateQueries({ queryKey: ["admin-experiments"] });
          }
        }
      });
    },
  });

  const currentResult = resultsByTab[activeTab] as Record<string, unknown> | undefined;

  const backtestEquityOption = useMemo<EChartsCoreOption | null>(() => {
    const res = resultsByTab.backtest as Record<string, unknown> | undefined;
    const curve = (res?.equity_curve as Array<Record<string, unknown>> | undefined) ?? [];
    if (curve.length === 0) return null;
    const dates = curve.map((p) => String(p.trade_date ?? ""));
    const eq0 = Number(curve[0]?.equity ?? 1) || 1;
    const bm0 = Number(curve[0]?.benchmark ?? curve[0]?.benchmark_equity ?? 1) || 1;
    const eqNav = curve.map((p) => Number(((Number(p.equity ?? eq0) / eq0) * 100).toFixed(2)));
    const bmNav = curve.map((p) => {
      const raw = Number(p.benchmark ?? p.benchmark_equity ?? bm0);
      return Number(((raw / bm0) * 100).toFixed(2));
    });
    const ddSeries = curve.map((p) => {
      const dd = Number(p.drawdown ?? 0);
      return Number((dd * 100).toFixed(2));
    });
    return {
      animation: false,
      tooltip: { trigger: "axis" },
      legend: { top: 4, data: ["策略净值(基期100)", "基准净值(基期100)", "回撤(%)"] },
      grid: [
        { left: 56, right: 24, top: 32, height: "48%" },
        { left: 56, right: 24, top: "68%", height: "22%" },
      ],
      xAxis: [
        { type: "category", data: dates, gridIndex: 0, axisLabel: { show: false } },
        { type: "category", data: dates, gridIndex: 1, axisLabel: { fontSize: 10 } },
      ],
      yAxis: [
        { type: "value", gridIndex: 0, scale: true },
        { type: "value", gridIndex: 1, max: 0 },
      ],
      series: [
        {
          name: "策略净值(基期100)",
          type: "line",
          showSymbol: false,
          xAxisIndex: 0,
          yAxisIndex: 0,
          lineStyle: { width: 2, color: CHART_TOKENS.up },
          data: eqNav,
        },
        {
          name: "基准净值(基期100)",
          type: "line",
          showSymbol: false,
          xAxisIndex: 0,
          yAxisIndex: 0,
          lineStyle: { width: 1.5, type: "dashed", color: CHART_TOKENS.benchmark },
          data: bmNav,
        },
        {
          name: "回撤(%)",
          type: "line",
          showSymbol: false,
          xAxisIndex: 1,
          yAxisIndex: 1,
          areaStyle: { color: CHART_TOKENS.downSoft },
          lineStyle: { width: 1, color: CHART_TOKENS.down },
          data: ddSeries,
        },
      ],
    };
  }, [resultsByTab.backtest]);

  const compareBarOption = useMemo<EChartsCoreOption | null>(() => {
    const res = resultsByTab.compare_fills as Record<string, unknown> | undefined;
    const rows = (res?.rows as Array<Record<string, unknown>> | undefined) ?? [];
    if (rows.length === 0) return null;
    return {
      animation: false,
      tooltip: { trigger: "axis" },
      legend: { top: 4, data: ["年化收益(%)", "夏普比率"] },
      grid: { left: 52, right: 48, top: 32, bottom: 32 },
      xAxis: { type: "category", data: rows.map((r) => String(r.variant ?? "")) },
      yAxis: [
        { type: "value", name: "年化%" },
        { type: "value", name: "夏普" },
      ],
      series: [
        {
          name: "年化收益(%)",
          type: "bar",
          yAxisIndex: 0,
          itemStyle: { color: CHART_TOKENS.up },
          data: rows.map((r) => Number((Number(r.annual_return ?? 0) * 100).toFixed(2))),
        },
        {
          name: "夏普比率",
          type: "bar",
          yAxisIndex: 1,
          itemStyle: { color: CHART_TOKENS.primary },
          data: rows.map((r) => Number(Number(r.sharpe_ratio ?? 0).toFixed(2))),
        },
      ],
    };
  }, [resultsByTab.compare_fills]);

  const factorIcOption = useMemo<EChartsCoreOption | null>(() => {
    const res = resultsByTab.factor_lab as Record<string, unknown> | undefined;
    const rows = (res?.factor_metrics as Array<Record<string, unknown>> | undefined) ?? [];
    if (rows.length === 0) return null;
    const labels = rows.map((r) => `${String(r.factor)}(${String(r.horizon)}D)`);
    return {
      animation: false,
      tooltip: { trigger: "axis" },
      grid: { left: 56, right: 20, top: 24, bottom: 48 },
      xAxis: {
        type: "category",
        data: labels,
        axisLabel: { rotate: 20, fontSize: 10 },
      },
      yAxis: { type: "value", name: "RankIC" },
      series: [
        {
          name: "RankIC",
          type: "bar",
          data: rows.map((r) => {
            const v = Number(r.mean_rank_ic ?? 0);
            return {
              value: Number(v.toFixed(4)),
              itemStyle: { color: v >= 0 ? CHART_TOKENS.up : CHART_TOKENS.down },
            };
          }),
        },
      ],
    };
  }, [resultsByTab.factor_lab]);

  const wfWindowsOption = useMemo<EChartsCoreOption | null>(() => {
    const res = resultsByTab.walk_forward as Record<string, unknown> | undefined;
    const windows = (res?.windows as Array<Record<string, unknown>> | undefined) ?? [];
    if (windows.length === 0) return null;
    return {
      animation: false,
      tooltip: { trigger: "axis" },
      legend: { top: 4, data: ["窗口收益(%)", "基准超额(%)"] },
      grid: { left: 52, right: 20, top: 32, bottom: 32 },
      xAxis: {
        type: "category",
        data: windows.map((w) => `W${String(w.window_index ?? "")}`),
      },
      yAxis: { type: "value", name: "%" },
      series: [
        {
          name: "窗口收益(%)",
          type: "bar",
          itemStyle: { color: CHART_TOKENS.up },
          data: windows.map((w) => Number((Number(w.total_return ?? 0) * 100).toFixed(2))),
        },
        {
          name: "基准超额(%)",
          type: "bar",
          itemStyle: { color: CHART_TOKENS.primary },
          data: windows.map((w) => Number((Number(w.excess_return ?? 0) * 100).toFixed(2))),
        },
      ],
    };
  }, [resultsByTab.walk_forward]);

  const alphaModels = alphaModelsQuery.data?.models ?? [
    { name: "alpha_static", label: "先验静态 (alpha_static)", factor_lab_supported: true },
  ];

  return (
    <div className="space-y-4">
      {/* Research Context & Parameter Panel */}
      <section className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="text-base font-bold text-slate-900">策略研究实验室</h1>
            <p className="text-xs text-slate-500">
              所有重计算均通过独立异步 Worker 执行，支持在生产版本与未发布草稿间无副作用切换验证。
            </p>
          </div>

          <div className="flex items-center gap-2">
            <span className="text-xs text-slate-500">研究上下文：</span>
            <div className="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs">
              <button
                type="button"
                onClick={() => setSource("release")}
                className={`rounded-md px-2.5 py-1 font-medium ${
                  source === "release"
                    ? "bg-white text-slate-900 shadow-xs"
                    : "text-slate-600"
                }`}
              >
                生产发布版本
              </button>
              <button
                type="button"
                onClick={() => setSource("draft")}
                className={`rounded-md px-2.5 py-1 font-medium ${
                  source === "draft"
                    ? "bg-amber-500 text-white shadow-xs"
                    : "text-slate-600"
                }`}
              >
                未发布草稿
              </button>
            </div>
          </div>
        </div>

        {/* Tab Bar */}
        <div className="mt-3 flex flex-wrap gap-1 border-b border-slate-200 pb-2">
          {TAB_DEFS.map((t) => (
            <button
              key={t.id}
              type="button"
              onClick={() => setActiveTab(t.id)}
              className={`rounded-lg px-3 py-1.5 text-xs font-medium transition-colors ${
                activeTab === t.id
                  ? "bg-slate-900 text-white"
                  : "bg-slate-100 text-slate-700 hover:bg-slate-200"
              }`}
            >
              {t.label}
            </button>
          ))}
        </div>

        {/* Parameter Controls */}
        <div className="mt-3 grid grid-cols-2 gap-3 text-xs md:grid-cols-6">
          <label className="flex flex-col gap-1">
            <span className="text-slate-500">起始日期</span>
            <input
              type="text"
              value={startDate}
              onChange={(e) => setStartDate(e.target.value)}
              className="rounded-lg border border-slate-300 px-2 py-1.5"
            />
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-slate-500">结束日期（留空最新）</span>
            <input
              type="text"
              value={endDate}
              onChange={(e) => setEndDate(e.target.value)}
              placeholder="YYYY-MM-DD"
              className="rounded-lg border border-slate-300 px-2 py-1.5"
            />
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-slate-500">Alpha 模型</span>
            <select
              value={scoringMode}
              onChange={(e) => setScoringMode(e.target.value)}
              className="rounded-lg border border-slate-300 bg-white px-2 py-1.5"
            >
              {alphaModels.map((m) => (
                <option key={m.name} value={m.name}>
                  {m.label}
                </option>
              ))}
            </select>
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-slate-500">风险档位</span>
            <select
              value={profileName}
              onChange={(e) => setProfileName(e.target.value)}
              className="rounded-lg border border-slate-300 bg-white px-2 py-1.5"
            >
              <option value="aggressive">aggressive (进取)</option>
              <option value="balanced">balanced (均衡)</option>
              <option value="defensive">defensive (防守)</option>
            </select>
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-slate-500">撮合模式</span>
            <select
              value={fillMode}
              onChange={(e) => setFillMode(e.target.value as "close" | "next_open")}
              className="rounded-lg border border-slate-300 bg-white px-2 py-1.5"
            >
              <option value="close">收盘成交 (close)</option>
              <option value="next_open">次日开盘 (next_open)</option>
            </select>
          </label>
          <div className="flex flex-col justify-end gap-1">
            <button
              type="button"
              disabled={submitMutation.isPending}
              onClick={() => submitMutation.mutate()}
              className="rounded-lg bg-red-600 px-3 py-1.5 font-semibold text-white hover:bg-red-700 disabled:opacity-50"
            >
              {submitMutation.isPending ? "正在提交..." : "提交异步研究任务"}
            </button>
          </div>
        </div>

        {/* Context-specific options */}
        <div className="mt-2.5 flex flex-wrap items-center gap-4 text-xs text-slate-600">
          <label className="inline-flex items-center gap-1.5">
            <input
              type="checkbox"
              checked={usePit}
              onChange={(e) => setUsePit(e.target.checked)}
            />
            启用 PIT 历史股票池快照
          </label>

          {activeTab === "factor_lab" && (
            <label className="inline-flex items-center gap-1.5">
              <input
                type="checkbox"
                checked={includeZoo}
                onChange={(e) => setIncludeZoo(e.target.checked)}
              />
              全量扫描经典因子储备库 (Zoo)
            </label>
          )}

          {(activeTab === "backtest" || activeTab === "walk_forward") && (
            <>
              <label className="inline-flex items-center gap-1.5">
                <input
                  type="checkbox"
                  checked={saveExperiment}
                  onChange={(e) => setSaveExperiment(e.target.checked)}
                />
                完成后写入实验库并计算 DSR
              </label>
              {saveExperiment && (
                <input
                  type="text"
                  value={expTag}
                  onChange={(e) => setExpTag(e.target.value)}
                  placeholder="实验标签（如 iter_v2）"
                  className="rounded border border-slate-300 px-2 py-0.5 text-xs"
                />
              )}
            </>
          )}

          {activeTab === "walk_forward" && (
            <div className="flex flex-wrap items-center gap-2">
              <span>训练</span>
              <input
                type="number"
                value={wfTrainDays}
                onChange={(e) => setWfTrainDays(Number(e.target.value))}
                className="w-16 rounded border border-slate-300 px-1.5 py-0.5"
              />
              <span>测试</span>
              <input
                type="number"
                value={wfTestDays}
                onChange={(e) => setWfTestDays(Number(e.target.value))}
                className="w-16 rounded border border-slate-300 px-1.5 py-0.5"
              />
              <span>步长</span>
              <input
                type="number"
                value={wfStepDays}
                onChange={(e) => setWfStepDays(Number(e.target.value))}
                className="w-16 rounded border border-slate-300 px-1.5 py-0.5"
              />
              <select
                value={wfMode}
                onChange={(e) => setWfMode(e.target.value as "expanding" | "rolling")}
                className="rounded border border-slate-300 bg-white px-1.5 py-0.5"
              >
                <option value="expanding">expanding</option>
                <option value="rolling">rolling</option>
              </select>
            </div>
          )}
        </div>

        {/* Active Job Banner */}
        {activeJob && (
          <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs">
            <div>
              <span className="font-semibold text-slate-800">
                当前任务：{activeJob.job_type}
              </span>
              <span className="ml-2 text-slate-500">
                状态：{activeJob.status} · 阶段：{activeJob.stage || "-"} · 进度：
                {activeJob.progress_pct}%
              </span>
            </div>
            {activeJob.error_message && (
              <span className="text-red-600">错误：{activeJob.error_message}</span>
            )}
          </div>
        )}
      </section>

      {/* Result Display Area */}
      {activeTab === "backtest" && currentResult && (
        <section className="space-y-4 rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
          <h2 className="text-sm font-bold text-slate-900">
            回测结果汇总（{String(currentResult.start_date)} ~ {String(currentResult.end_date)} ·{" "}
            {String(currentResult.version_tag || currentResult.source)}）
          </h2>
          {(() => {
            const m = (currentResult.metrics as Record<string, unknown>) ?? {};
            const cards = [
              { label: "总收益率", value: fmtPct(m.total_return, true) },
              { label: "年化收益", value: fmtPct(m.annual_return, true) },
              { label: "最大回撤", value: fmtPct(m.max_drawdown) },
              { label: "夏普比率", value: fmtNum(m.sharpe_ratio) },
              { label: "卡玛比率", value: fmtNum(m.calmar_ratio) },
              { label: "基准超额", value: fmtPct(m.excess_return, true) },
              { label: "胜率", value: fmtPct(m.win_rate) },
              { label: "交易笔数", value: String(m.trade_count ?? "-") },
            ];
            return (
              <div className="grid grid-cols-2 gap-2.5 md:grid-cols-4">
                {cards.map((c) => (
                  <div key={c.label} className="rounded-lg border border-slate-100 bg-slate-50 p-2.5">
                    <div className="text-[11px] text-slate-500">{c.label}</div>
                    <div className="mt-0.5 font-mono text-sm font-bold text-slate-900">
                      {c.value}
                    </div>
                  </div>
                ))}
              </div>
            );
          })()}

          {backtestEquityOption && (
            <StatChart option={backtestEquityOption} height={320} testId="bt-equity-chart" />
          )}
        </section>
      )}

      {activeTab === "compare_fills" && currentResult && (
        <section className="space-y-3 rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
          <h2 className="text-sm font-bold text-slate-900">执行差距 4 变体对照</h2>
          <p className="text-xs text-slate-600">{String(currentResult.summary ?? "")}</p>
          {compareBarOption && (
            <StatChart option={compareBarOption} height={260} testId="compare-fills-chart" />
          )}
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 text-slate-500">
                <tr>
                  <th className="py-1.5">变体</th>
                  <th className="py-1.5 text-right">总收益</th>
                  <th className="py-1.5 text-right">年化</th>
                  <th className="py-1.5 text-right">夏普</th>
                  <th className="py-1.5 text-right">最大回撤</th>
                  <th className="py-1.5 text-right">基准超额</th>
                  <th className="py-1.5 text-right">笔数</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {((currentResult.rows as Array<Record<string, unknown>>) ?? []).map((r, i) => (
                  <tr key={i}>
                    <td className="py-1.5 font-medium text-slate-900">{String(r.variant ?? "")}</td>
                    <td className="py-1.5 text-right font-mono">{fmtPct(r.total_return, true)}</td>
                    <td className="py-1.5 text-right font-mono">{fmtPct(r.annual_return, true)}</td>
                    <td className="py-1.5 text-right font-mono">{fmtNum(r.sharpe_ratio)}</td>
                    <td className="py-1.5 text-right font-mono">{fmtPct(r.max_drawdown)}</td>
                    <td className="py-1.5 text-right font-mono">{fmtPct(r.excess_return, true)}</td>
                    <td className="py-1.5 text-right font-mono">{String(r.trade_count ?? "-")}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {activeTab === "sensitivity" && currentResult && (
        <section className="space-y-3 rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
          <h2 className="text-sm font-bold text-slate-900">参数敏感性稳定性矩阵</h2>
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 text-slate-500">
                <tr>
                  <th className="py-1.5">测试组</th>
                  <th className="py-1.5 text-right">总收益</th>
                  <th className="py-1.5 text-right">年化</th>
                  <th className="py-1.5 text-right">最大回撤</th>
                  <th className="py-1.5 text-right">夏普</th>
                  <th className="py-1.5 text-right">胜率</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {((currentResult.rows as Array<Record<string, unknown>>) ?? []).map((r, i) => (
                  <tr key={i}>
                    <td className="py-1.5 font-medium text-slate-900">
                      {String(r.label ?? r.name ?? `组#${i + 1}`)}
                    </td>
                    <td className="py-1.5 text-right font-mono">{fmtPct(r.total_return, true)}</td>
                    <td className="py-1.5 text-right font-mono">{fmtPct(r.annual_return, true)}</td>
                    <td className="py-1.5 text-right font-mono">{fmtPct(r.max_drawdown)}</td>
                    <td className="py-1.5 text-right font-mono">{fmtNum(r.sharpe_ratio)}</td>
                    <td className="py-1.5 text-right font-mono">{fmtPct(r.win_rate)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {activeTab === "factor_lab" && currentResult && (
        <section className="space-y-3 rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
          <h2 className="text-sm font-bold text-slate-900">Factor Lab 因子有效性体检</h2>
          <p className="rounded-lg bg-amber-50 p-2.5 text-xs text-amber-900">
            {String(currentResult.verdict ?? "完成因子体检")}
          </p>
          {factorIcOption && (
            <StatChart option={factorIcOption} height={260} testId="factor-ic-chart" />
          )}
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 text-slate-500">
                <tr>
                  <th className="py-1.5">因子</th>
                  <th className="py-1.5 text-right">前瞻期</th>
                  <th className="py-1.5 text-right">RankIC均值</th>
                  <th className="py-1.5 text-right">ICIR_NW</th>
                  <th className="py-1.5 text-right">t_stat_NW</th>
                  <th className="py-1.5 text-right">IC胜率</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {((currentResult.factor_metrics as Array<Record<string, unknown>>) ?? []).map(
                  (r, i) => (
                    <tr key={i}>
                      <td className="py-1.5 font-medium text-slate-900">{String(r.factor)}</td>
                      <td className="py-1.5 text-right font-mono">{String(r.horizon)}D</td>
                      <td className="py-1.5 text-right font-mono">{fmtNum(r.mean_rank_ic, 4)}</td>
                      <td className="py-1.5 text-right font-mono">{fmtNum(r.icir_nw, 3)}</td>
                      <td className="py-1.5 text-right font-mono">{fmtNum(r.t_stat_nw, 2)}</td>
                      <td className="py-1.5 text-right font-mono">{fmtPct(r.ic_positive_rate)}</td>
                    </tr>
                  )
                )}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {activeTab === "walk_forward" && currentResult && (
        <section className="space-y-3 rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
          <h2 className="text-sm font-bold text-slate-900">Walk-Forward 滚动样本外验证</h2>
          <div className="grid grid-cols-2 gap-2.5 md:grid-cols-4 text-xs">
            <div className="rounded-lg bg-slate-50 p-2.5">
              <div className="text-slate-500">正收益窗口胜率</div>
              <div className="mt-0.5 font-mono text-sm font-bold">
                {fmtPct(currentResult.oos_positive_window_rate)}
              </div>
            </div>
            <div className="rounded-lg bg-slate-50 p-2.5">
              <div className="text-slate-500">窗口中位夏普</div>
              <div className="mt-0.5 font-mono text-sm font-bold">
                {fmtNum(currentResult.oos_median_sharpe)}
              </div>
            </div>
            <div className="rounded-lg bg-slate-50 p-2.5">
              <div className="text-slate-500">窗口中位卡玛</div>
              <div className="mt-0.5 font-mono text-sm font-bold">
                {fmtNum(currentResult.oos_median_calmar)}
              </div>
            </div>
            <div className="rounded-lg bg-slate-50 p-2.5">
              <div className="text-slate-500">拼接年化收益</div>
              <div className="mt-0.5 font-mono text-sm font-bold">
                {fmtPct(
                  ((currentResult.stitched_metrics as Record<string, unknown>) ?? {})
                    .annual_return,
                  true
                )}
              </div>
            </div>
          </div>
          {wfWindowsOption && (
            <StatChart option={wfWindowsOption} height={260} testId="wf-windows-chart" />
          )}
        </section>
      )}

      {/* Experiment Tracking & DSR Table */}
      <section className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-bold text-slate-900">实验追踪台（按 dataset_hash 分组与 DSR）</h2>
            <p className="text-xs text-slate-500">
              当前数据集指纹：
              <code className="ml-1 rounded bg-slate-100 px-1.5 py-0.5 font-mono">
                {experimentsQuery.data?.current_dataset_hash || "-"}
              </code>
            </p>
          </div>
          <label className="inline-flex items-center gap-1.5 text-xs text-slate-700">
            <input
              type="checkbox"
              checked={currentDatasetOnly}
              onChange={(e) => setCurrentDatasetOnly(e.target.checked)}
            />
            仅看当前数据集实验
          </label>
        </div>

        {(experimentsQuery.data?.groups ?? []).length === 0 ? (
          <p className="mt-3 text-xs text-slate-500">
            暂无已保存的研究实验。勾选上方「完成后写入实验库并计算 DSR」后运行回测或 Walk-Forward 即可记录。
          </p>
        ) : (
          <div className="mt-3 space-y-3">
            {(experimentsQuery.data?.groups ?? []).map((grp) => (
              <div
                key={grp.dataset_hash}
                className="rounded-lg border border-slate-200 bg-slate-50/50 p-3"
              >
                <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-xs">
                  <div className="flex items-center gap-2">
                    <span className="font-mono font-semibold text-slate-800">
                      dataset: {grp.dataset_hash}
                    </span>
                    {grp.is_current_dataset && (
                      <span className="rounded-full bg-emerald-100 px-2 py-0.5 text-[11px] font-medium text-emerald-700">
                        当前数据集
                      </span>
                    )}
                    <span className="text-slate-500">共 {grp.count} 项</span>
                  </div>
                  <div className="text-slate-600">
                    最高 DSR：{grp.best_dsr != null ? grp.best_dsr.toFixed(3) : "-"} · 最高夏普：
                    {grp.best_sharpe != null ? grp.best_sharpe.toFixed(2) : "-"}
                  </div>
                </div>

                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead className="border-b border-slate-200 text-slate-500">
                      <tr>
                        <th className="py-1">ID</th>
                        <th className="py-1">标签</th>
                        <th className="py-1">区间</th>
                        <th className="py-1">模型</th>
                        <th className="py-1 text-right">年化</th>
                        <th className="py-1 text-right">夏普</th>
                        <th className="py-1 text-right">回撤</th>
                        <th className="py-1 text-right">DSR (试验数)</th>
                        <th className="py-1 text-right">操作</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100">
                      {(grp.experiments ?? []).map((exp) => {
                        const m = (exp.metrics as Record<string, unknown>) ?? {};
                        return (
                          <tr key={String(exp.id)}>
                            <td className="py-1.5 font-mono text-slate-500">#{exp.id}</td>
                            <td className="py-1.5 font-medium text-slate-900">
                              {exp.tag || "-"}
                            </td>
                            <td className="py-1.5 text-slate-600">
                              {exp.start_date}~{exp.end_date} ({exp.split_type})
                            </td>
                            <td className="py-1.5 text-slate-600">{exp.scoring_mode}</td>
                            <td className="py-1.5 text-right font-mono">
                              {fmtPct(m.annual_return, true)}
                            </td>
                            <td className="py-1.5 text-right font-mono">
                              {fmtNum(m.sharpe_ratio)}
                            </td>
                            <td className="py-1.5 text-right font-mono">
                              {fmtPct(m.max_drawdown)}
                            </td>
                            <td className="py-1.5 text-right font-mono">
                              {exp.dsr != null ? `${exp.dsr.toFixed(3)} (m=${exp.trial_count})` : "-"}
                            </td>
                            <td className="py-1.5 text-right">
                              {exp.id != null && (
                                <button
                                  type="button"
                                  onClick={() => deleteExpMutation.mutate(exp.id!)}
                                  className="text-red-600 hover:underline"
                                >
                                  删除
                                </button>
                              )}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>
    </div>
  );
};
