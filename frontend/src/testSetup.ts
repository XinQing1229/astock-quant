import "@testing-library/jest-dom/vitest";
import { configure } from "@testing-library/react";

// Allow extra headroom for lazy-loaded routes compiled on-the-fly with React Compiler in parallel workers
configure({ asyncUtilTimeout: 3000 });

// Polyfills required by Radix UI primitives in jsdom
if (typeof globalThis.ResizeObserver === "undefined") {
  globalThis.ResizeObserver = class ResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
}

if (typeof Element !== "undefined") {
  if (!Element.prototype.hasPointerCapture) {
    Element.prototype.hasPointerCapture = () => false;
  }
  if (!Element.prototype.releasePointerCapture) {
    Element.prototype.releasePointerCapture = () => {};
  }
  if (!Element.prototype.scrollIntoView) {
    Element.prototype.scrollIntoView = () => {};
  }
}
