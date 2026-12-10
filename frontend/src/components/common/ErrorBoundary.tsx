import React from "react";
import { AlertTriangle, RotateCcw, Home } from "lucide-react";

interface ErrorBoundaryProps {
  children: React.ReactNode;
  scopeLabel?: string;
}

interface ErrorBoundaryState {
  hasError: boolean;
  errorMessage: string;
}

export class ErrorBoundary extends React.Component<
  ErrorBoundaryProps,
  ErrorBoundaryState
> {
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = { hasError: false, errorMessage: "" };
  }

  static getDerivedStateFromError(error: unknown): ErrorBoundaryState {
    const message =
      error instanceof Error ? error.message : String(error || "未知渲染异常");
    return { hasError: true, errorMessage: message };
  }

  componentDidCatch(error: unknown, info: React.ErrorInfo): void {
    // Keep console output for local debugging
    console.error("[ErrorBoundary]", error, info.componentStack);
  }

  private handleReset = () => {
    this.setState({ hasError: false, errorMessage: "" });
  };

  render() {
    if (!this.state.hasError) {
      return this.props.children;
    }

    return (
      <div
        role="alert"
        data-testid="error-boundary-fallback"
        className="mx-auto my-10 max-w-lg rounded-2xl border border-red-200 bg-white p-6 shadow-sm"
      >
        <div className="flex items-start gap-3">
          <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-red-600" />
          <div className="space-y-2 text-sm">
            <h2 className="font-bold text-slate-900">
              {this.props.scopeLabel ? `${this.props.scopeLabel}加载异常` : "页面渲染异常"}
            </h2>
            <p className="text-xs text-slate-600">
              组件在渲染过程中遇到未预期错误，已拦截以避免整页白屏。
            </p>
            {this.state.errorMessage && (
              <pre className="max-h-28 overflow-auto rounded-lg bg-red-50 p-2.5 font-mono text-[11px] text-red-800 whitespace-pre-wrap break-all">
                {this.state.errorMessage}
              </pre>
            )}
            <div className="flex flex-wrap items-center gap-2 pt-2">
              <button
                type="button"
                onClick={this.handleReset}
                className="inline-flex items-center gap-1.5 rounded-lg bg-slate-900 px-3 py-1.5 text-xs font-semibold text-white hover:bg-slate-800 cursor-pointer"
              >
                <RotateCcw className="h-3.5 w-3.5" />
                重试渲染
              </button>
              <a
                href="/front"
                className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
              >
                <Home className="h-3.5 w-3.5" />
                返回决策前台
              </a>
            </div>
          </div>
        </div>
      </div>
    );
  }
}
