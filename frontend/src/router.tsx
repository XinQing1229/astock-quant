import React, { Suspense, lazy } from "react";
import { Navigate, Route, Routes } from "react-router-dom";
import { PreclosePage } from "./pages/front/PreclosePage";
import { ReviewPage } from "./pages/front/ReviewPage";
import { SymbolLookupPage } from "./pages/front/SymbolLookupPage";
import { ErrorBoundary } from "./components/common/ErrorBoundary";

const AdminLayout = lazy(() =>
  import("./components/admin/AdminLayout").then((m) => ({ default: m.AdminLayout }))
);
const ReleaseCenterPage = lazy(() =>
  import("./pages/admin/ReleaseCenterPage").then((m) => ({ default: m.ReleaseCenterPage }))
);
const UniversePage = lazy(() =>
  import("./pages/admin/UniversePage").then((m) => ({ default: m.UniversePage }))
);
const OpsJobsPage = lazy(() =>
  import("./pages/admin/OpsJobsPage").then((m) => ({ default: m.OpsJobsPage }))
);
const LedgerPage = lazy(() =>
  import("./pages/admin/LedgerPage").then((m) => ({ default: m.LedgerPage }))
);
const DiagnosticsPage = lazy(() =>
  import("./pages/admin/DiagnosticsPage").then((m) => ({ default: m.DiagnosticsPage }))
);
const ResearchLabPage = lazy(() =>
  import("./pages/admin/ResearchLabPage").then((m) => ({ default: m.ResearchLabPage }))
);

const AdminFallback: React.FC = () => (
  <div className="flex min-h-[240px] items-center justify-center text-xs text-slate-500">
    正在加载管理后台模块...
  </div>
);

const AdminRoutes: React.FC = () => (
  <ErrorBoundary scopeLabel="管理后台">
    <Suspense fallback={<AdminFallback />}>
      <AdminLayout>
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
      </AdminLayout>
    </Suspense>
  </ErrorBoundary>
);

export const AppRouter: React.FC = () => {
  return (
    <Routes>
      <Route path="/" element={<Navigate to="/front" replace />} />
      <Route path="/front" element={<PreclosePage />} />
      <Route path="/front/review" element={<ReviewPage />} />
      <Route path="/front/lookup" element={<SymbolLookupPage />} />
      <Route path="/admin/*" element={<AdminRoutes />} />
      <Route path="*" element={<Navigate to="/front" replace />} />
    </Routes>
  );
};
