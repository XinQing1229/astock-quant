import type { ActionableOrderView } from "@/api/client";

export function getBatchEligibleOrders(orders: ActionableOrderView[]): ActionableOrderView[] {
  return orders
    .filter((o) => {
      if (o.status === "filled" || o.status === "skipped") return false;
      if (o.remaining_shares <= 0) return false;
      if (o.side === "BUY" && o.protected_holding) return false;
      const unitPrice = Number(o.suggested_limit_price || o.ref_price || 0);
      return unitPrice > 0;
    })
    .sort((a, b) => (a.side === "SELL" ? 0 : 1) - (b.side === "SELL" ? 0 : 1));
}
