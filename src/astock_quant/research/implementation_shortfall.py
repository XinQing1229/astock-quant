"""Paper-vs-Backtest Implementation Shortfall reconciliation report.

Inspired by NautilusTrader `reconciliation_runtime`: compares live paper fills and
target weights against a frozen-release backtest over the same window to quantify
signal alignment, execution price slippage (bps), and NAV tracking gap.
"""

from __future__ import annotations

import numpy as np
from pydantic import BaseModel, Field


class FillShortfallRow(BaseModel):
    trade_date: str
    code: str
    side: str
    paper_price: float
    backtest_price: float
    notional: float
    shortfall_bps: float  # positive = unfavorable cost vs ideal backtest price


class ImplementationShortfallReport(BaseModel):
    account: str
    release_id: int | None = None
    start_date: str = ""
    end_date: str = ""
    signal_alignment_ratio: float = 1.0
    matched_fills: int = 0
    weighted_shortfall_bps: float = 0.0
    paper_cum_return: float = 0.0
    backtest_cum_return: float = 0.0
    nav_tracking_gap_bps: float = 0.0
    fill_details: list[FillShortfallRow] = Field(default_factory=list)


def compute_implementation_shortfall(
    *,
    account: str,
    paper_weights_by_date: dict[str, dict[str, float]],
    backtest_weights_by_date: dict[str, dict[str, float]],
    paper_fills: list[dict[str, object]],
    backtest_ref_prices: dict[tuple[str, str], float],
    paper_cum_return: float = 0.0,
    backtest_cum_return: float = 0.0,
    release_id: int | None = None,
    weight_tol: float = 0.02,
) -> ImplementationShortfallReport:
    """Compute signal alignment, notional-weighted execution shortfall (bps), and NAV gap."""
    common_dates = sorted(set(paper_weights_by_date.keys()) & set(backtest_weights_by_date.keys()))
    aligned_days = 0
    for d in common_dates:
        pw = paper_weights_by_date[d]
        bw = backtest_weights_by_date[d]
        all_codes = set(pw.keys()) | set(bw.keys())
        max_diff = max((abs(float(pw.get(c, 0.0)) - float(bw.get(c, 0.0))) for c in all_codes), default=0.0)
        if max_diff <= weight_tol:
            aligned_days += 1
    align_ratio = (aligned_days / len(common_dates)) if common_dates else 1.0

    rows: list[FillShortfallRow] = []
    total_notional = 0.0
    weighted_bps_sum = 0.0
    for f in paper_fills:
        td = str(f.get("trade_date", ""))
        code = str(f.get("code", ""))
        side = str(f.get("side", "BUY")).upper()
        p_px = float(f.get("price", 0.0) or 0.0)
        shares = int(f.get("shares", 0) or 0)
        bt_px = float(backtest_ref_prices.get((td, code), 0.0) or 0.0)
        if p_px <= 0.0 or bt_px <= 0.0 or shares <= 0:
            continue
        notional = p_px * shares
        # Positive shortfall_bps means paper executed worse than ideal backtest price
        if side == "BUY":
            sf_bps = (p_px / bt_px - 1.0) * 1e4
        else:
            sf_bps = (1.0 - p_px / bt_px) * 1e4
        rows.append(
            FillShortfallRow(
                trade_date=td,
                code=code,
                side=side,
                paper_price=round(p_px, 4),
                backtest_price=round(bt_px, 4),
                notional=round(notional, 2),
                shortfall_bps=round(sf_bps, 3),
            )
        )
        total_notional += notional
        weighted_bps_sum += notional * sf_bps

    weighted_sf = (weighted_bps_sum / total_notional) if total_notional > 0.0 else 0.0
    nav_gap_bps = (float(paper_cum_return) - float(backtest_cum_return)) * 1e4

    return ImplementationShortfallReport(
        account=account,
        release_id=release_id,
        start_date=common_dates[0] if common_dates else "",
        end_date=common_dates[-1] if common_dates else "",
        signal_alignment_ratio=round(align_ratio, 4),
        matched_fills=len(rows),
        weighted_shortfall_bps=round(weighted_sf, 3),
        paper_cum_return=round(float(paper_cum_return), 6),
        backtest_cum_return=round(float(backtest_cum_return), 6),
        nav_tracking_gap_bps=round(nav_gap_bps, 3),
        fill_details=rows,
    )
