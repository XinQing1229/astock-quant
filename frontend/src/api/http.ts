export class ApiError extends Error {
  status: number;
  detail: string;
  code?: string;
  constructor(status: number, detail: string, code?: string) {
    super(detail);
    this.status = status;
    this.detail = detail;
    this.code = code;
  }
}

export interface RequestOptions<T = unknown> extends RequestInit {
  timeoutMs?: number;
  /** Optional runtime validator for parsed JSON payloads. */
  validate?: (data: unknown) => T;
}

function formatApiErrorDetail(parsed: unknown, status: number): string {
  if (typeof parsed !== "object" || parsed === null || !("detail" in parsed)) {
    return `HTTP ${status}`;
  }
  const raw = (parsed as { detail: unknown }).detail;
  if (typeof raw === "string") {
    return raw || `HTTP ${status}`;
  }
  if (Array.isArray(raw)) {
    const parts = raw
      .map((item) => {
        if (typeof item === "string") return item;
        if (typeof item === "object" && item !== null) {
          const rec = item as { loc?: unknown; msg?: unknown };
          const loc = Array.isArray(rec.loc)
            ? rec.loc
                .filter((seg) => seg !== "body" && seg !== "query" && seg !== "path")
                .map(String)
                .join(".")
            : "";
          const msg = typeof rec.msg === "string" ? rec.msg : JSON.stringify(item);
          return loc ? `${loc}: ${msg}` : msg;
        }
        return String(item);
      })
      .filter(Boolean);
    return parts.length > 0 ? parts.join("；") : `HTTP ${status}`;
  }
  if (typeof raw === "object" && raw !== null) {
    try {
      return JSON.stringify(raw);
    } catch {
      return `HTTP ${status}`;
    }
  }
  return String(raw);
}

const DEFAULT_TIMEOUT_MS = 30_000;

export async function requestJson<T>(url: string, init?: RequestOptions<T>): Promise<T> {
  const {
    timeoutMs = DEFAULT_TIMEOUT_MS,
    signal: externalSignal,
    validate,
    ...fetchInit
  } = init ?? {};

  const controller = new AbortController();
  let timedOut = false;

  const onExternalAbort = () => controller.abort();
  if (externalSignal) {
    if (externalSignal.aborted) {
      controller.abort();
    } else {
      externalSignal.addEventListener("abort", onExternalAbort, { once: true });
    }
  }

  const timer =
    timeoutMs > 0
      ? setTimeout(() => {
          timedOut = true;
          controller.abort();
        }, timeoutMs)
      : null;

  try {
    const resp = await fetch(url, {
      ...fetchInit,
      signal: controller.signal,
      headers: {
        "Content-Type": "application/json",
        ...(fetchInit.headers ?? {}),
      },
    });
    const text = await resp.text();
    let parsed: unknown = null;
    let jsonParseFailed = false;
    if (text) {
      try {
        parsed = JSON.parse(text);
      } catch {
        jsonParseFailed = true;
        parsed = { detail: text };
      }
    }
    if (!resp.ok) {
      const detail = formatApiErrorDetail(parsed, resp.status);
      const code = resp.headers.get("X-Error-Code") ?? undefined;
      throw new ApiError(resp.status, detail, code);
    }
    if (jsonParseFailed) {
      throw new ApiError(502, `接口返回了非 JSON 响应 (${url})`);
    }
    if (validate) {
      return validate(parsed);
    }
    return parsed as T;
  } catch (err) {
    if (timedOut) {
      throw new ApiError(408, `请求超时（>${Math.round(timeoutMs / 1000)}s）`);
    }
    throw err;
  } finally {
    if (timer) clearTimeout(timer);
    if (externalSignal) {
      externalSignal.removeEventListener("abort", onExternalAbort);
    }
  }
}

export function createBatchUuid(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `batch-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`;
}
