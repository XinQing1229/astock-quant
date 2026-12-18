import React, { Suspense } from "react";
import { Navigate, Route, Routes } from "react-router-dom";
import { PreclosePage } from "./pages/front/PreclosePage";
import { ErrorBoundary } from "./components/common/ErrorBoundary";
import { lazyWithRetry } from "./lib/lazyRetry";

const ReviewPage = lazyWithRetry(() =>
  import("./pages/front/ReviewPage").then((m) => ({ default: m.ReviewPage }))
);
const SymbolLookupPage = lazyWithRetry(() =>
  import("./pages/front/SymbolLookupPage").then((m) => ({
    default: m.SymbolLookupPage,
  }))
);

const AdminLayout = lazyWithRetry(() =>
  import("./components/admin/AdminLayout").then((m) => ({ default: m.AdminLayout }))
);
const ReleaseCenterPage = lazyWithRetry(() =>
  import("./pages/admin/ReleaseCenterPage").then((m) => ({ default: m.ReleaseCenterPage }))
);
const UniversePage = lazyWithRetry(() =>
  import("./pages/admin/UniversePage").then((m) => ({ default: m.UniversePage }))
);
const OpsJobsPage = lazyWithRetry(() =>
  import("./pages/admin/OpsJobsPage").then((m) => ({ default: m.OpsJobsPage }))
);
const LedgerPage = lazyWithRetry(() =>
  import("./pages/admin/LedgerPage").then((m) => ({ default: m.LedgerPage }))
);
const DiagnosticsPage = lazyWithRetry(() =>
  import("./pages/admin/DiagnosticsPage").then((m) => ({ default: m.DiagnosticsPage }))
);
const ResearchLabPage = lazyWithRetry(() =>
  import("./pages/admin/ResearchLabPage").then((m) => ({ default: m.ResearchLabPage }))
);

const PageFallback: React.FC<{ label?: string }> = ({ label = "正在加载页面..." }) => (
  <div className="flex min-h-[240px] items-center justify-center text-xs text-slate-500">
    {label}
  </div>
);

const FrontRoutes: React.FC = () => (
  <ErrorBoundary scopeLabel="前台交易决策">
    <Routes>
      <Route index element={<PreclosePage />} />
      <Route
        path="review"
        element={
          <Suspense fallback={<PageFallback label="正在加载盘后复盘..." />}>
            <ReviewPage />
          </Suspense>
        }
      />
      <Route
        path="lookup"
        element={
          <Suspense fallback={<PageFallback label="正在加载 ETF 诊断..." />}>
            <SymbolLookupPage />
          </Suspense>
        }
      />
      <Route path="*" element={<Navigate to="/front" replace />} />
    </Routes>
  </ErrorBoundary>
);

const AdminRoutes: React.FC = () => (
  <ErrorBoundary scopeLabel="管理后台">
    <Suspense fallback={<PageFallback label="正在加载管理后台..." />}>
      <AdminLayout>
        <Suspense fallback={<PageFallback label="正在加载管理后台模块..." />}>
          <Routes>
            <Route index element={<Navigate to="/admin/releases" replace />} />
            <Route path="releases" element={<ReleaseCenterPage />} />
            <Route path="universe" element={<UniversePage />} />
            <Route path="ops" element={<OpsJobsPage />} />
            <Route path="ledger" element={<LedgerPage />} />
            <Route path="diagnostics" element={<DiagnosticsPage />} />
            <Route path="studio" element={<ResearchLabPage />} />
            <Route path="research" element={<Navigate to="/admin/studio" replace />} />
            <Route path="*" element={<Navigate to="/admin/releases" replace />} />
          </Routes>
        </Suspense>
      </AdminLayout>
    </Suspense>
  </ErrorBoundary>
);

export const AppRouter: React.FC = () => {
  return (
    <Routes>
      <Route path="/" element={<Navigate to="/front" replace />} />
      <Route path="/front/*" element={<FrontRoutes />} />
      <Route path="/admin/*" element={<AdminRoutes />} />
      <Route path="*" element={<Navigate to="/front" replace />} />
    </Routes>
  );
};
