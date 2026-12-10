export function canRenderCanvas(): boolean {
  if (typeof document === "undefined") return false;
  if (typeof navigator !== "undefined" && /jsdom/i.test(navigator.userAgent)) {
    return false;
  }
  try {
    const c = document.createElement("canvas");
    return Boolean(c && typeof c.getContext === "function" && c.getContext("2d"));
  } catch {
    return false;
  }
}
