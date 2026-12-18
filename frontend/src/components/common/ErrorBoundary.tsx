import React from "react";
import { AlertTriangle, RotateCcw, Home } from "lucide-react";
import { isDynamicImportError } from "@/lib/lazyRetry";

interface ErrorBoundaryProps {
  children: React.ReactNode;
  scopeLabel?: string;
}

interface ErrorBoundaryState {
  hasError: boolean;
  errorMessage: string;
  isChunkError: boolean;
}

export class ErrorBoundary extends React.Component<ErrorBoundaryProps, ErrorBoundaryState> {
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = { hasError: false, errorMessage: "", isChunkError: false };
  }

  static getDerivedStateFromError(error: unknown): ErrorBoundaryState {
    const message = error instanceof Error ? error.message : String(error || "未知渲染异常");
    return {
      hasError: true,
      errorMessage: message,
      isChunkError: isDynamicImportError(error),
    };
  }

  componentDidCatch(error: unknown, info: React.ErrorInfo): void {
    // Keep console output for local debugging
    console.error("[ErrorBoundary]", error, info.componentStack);
  }

  private handleReset = () => {
    if (this.state.isChunkError && typeof window !== "undefined") {
      window.location.reload();
      return;
    }
    this.setState({ hasError: false, errorMessage: "", isChunkError: false });
  };

  render() {
    if (!this.state.hasError) {
      return this.props.children;
    }

    return (
      <div
        role="alert"
        data-testid="error-boundary-fallback"
        className="mx-auto my-12 max-w-lg rounded-lg border border-red-200 bg-white p-6"
      >
        <div className="flex items-start gap-3">
          <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-red-600" />
          <div className="min-w-0 flex-1 space-y-2 text-sm">
            <h2 className="font-semibold tracking-tight text-[#111317]">
              {this.props.scopeLabel ? `${this.props.scopeLabel}加载异常` : "页面渲染异常"}
            </h2>
            <p className="text-xs text-[#4b525c]">
              {this.state.isChunkError
                ? "检测到前端资源版本已更新或服务短暂中断，请刷新页面加载最新资源。"
                : "组件在渲染过程中遇到未预期错误，已拦截以避免整页白屏。"}
            </p>
            {this.state.errorMessage && (
              <pre className="max-h-28 overflow-auto whitespace-pre-wrap break-all rounded-md border border-red-200/80 bg-red-50/70 p-2.5 font-mono text-[11px] text-red-800">
                {this.state.errorMessage}
              </pre>
            )}
            <div className="flex flex-wrap items-center gap-2 pt-2">
              <button
                type="button"
                onClick={this.handleReset}
                className="inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-md bg-[#111317] px-3 text-xs font-medium text-white transition hover:bg-[#262a33]"
              >
                <RotateCcw className="h-3.5 w-3.5" />
                {this.state.isChunkError ? "刷新页面重试" : "重试渲染"}
              </button>
              <a
                href="/front"
                className="inline-flex h-8 items-center gap-1.5 rounded-md border border-[#e5e7eb] bg-white px-3 text-xs font-medium text-[#111317] transition hover:border-[#d1d5db] hover:bg-[#f7f7f8]"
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
