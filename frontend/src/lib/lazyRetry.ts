import React from "react";

const RELOAD_GUARD_KEY = "astock:chunk-reload-ts";
const RELOAD_COOLDOWN_MS = 15_000;

export function isDynamicImportError(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error ?? "");
  return (
    /Failed to fetch dynamically imported module/i.test(message) ||
    /Importing a module script failed/i.test(message) ||
    /error loading dynamically imported module/i.test(message) ||
    /ChunkLoadError/i.test(message)
  );
}

/**
 * Reloads the page once (rate-limited via sessionStorage) when a Vite lazy chunk fails
 * to load due to a fresh build replacing hashed assets or a transient local server restart.
 * Returns true if a reload was initiated.
 */
export function reloadOnceForChunkError(): boolean {
  if (typeof window === "undefined") return false;
  try {
    const now = Date.now();
    const last = Number(window.sessionStorage.getItem(RELOAD_GUARD_KEY) || "0");
    if (Number.isFinite(last) && now - last < RELOAD_COOLDOWN_MS) {
      return false;
    }
    window.sessionStorage.setItem(RELOAD_GUARD_KEY, String(now));
  } catch {
    // sessionStorage unavailable; avoid unbounded reload loop and let ErrorBoundary offer manual retry
    return false;
  }
  window.location.reload();
  return true;
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
export function lazyWithRetry<T extends React.ComponentType<any>>(
  factory: () => Promise<{ default: T }>
): React.LazyExoticComponent<T> {
  return React.lazy(async () => {
    try {
      return await factory();
    } catch (err) {
      if (isDynamicImportError(err) && reloadOnceForChunkError()) {
        // Keep Suspense fallback visible while browser reloads fresh index.html
        return new Promise<{ default: T }>(() => {});
      }
      throw err;
    }
  });
}
