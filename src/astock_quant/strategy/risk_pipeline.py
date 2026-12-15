"""Five-stage pure functional pipeline building blocks: UniverseFilterPipeline & RiskOverlayPipeline.

Combines Freqtrade's `PairListManager` funnel audit with Lean's `RiskManagementModel`
pure target-weight transformation chain.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from pydantic import BaseModel, Field


class FunnelStageResult(BaseModel):
    stage_name: str
    input_count: int
    passed_count: int
    dropped_count: int
    dropped_reasons: dict[str, str] = Field(default_factory=dict)


class UniverseFunnelReport(BaseModel):
    initial_count: int
    final_count: int
    final_codes: list[str] = Field(default_factory=list)
    stages: list[FunnelStageResult] = Field(default_factory=list)


FilterFn = Callable[[list[str]], tuple[list[str], dict[str, str]]]


class UniverseFilterPipeline:
    """Ordered filter chain producing a full audit funnel of passed vs dropped symbols."""

    def __init__(self, stages: list[tuple[str, FilterFn]] | None = None) -> None:
        self._stages: list[tuple[str, FilterFn]] = list(stages or [])

    def add_stage(self, name: str, fn: FilterFn) -> "UniverseFilterPipeline":
        self._stages.append((str(name), fn))
        return self

    def run(self, initial_codes: list[str]) -> UniverseFunnelReport:
        current = list(dict.fromkeys(initial_codes))
        init_n = len(current)
        results: list[FunnelStageResult] = []

        for stage_name, fn in self._stages:
            in_n = len(current)
            passed, dropped_map = fn(current)
            passed_dedup = list(dict.fromkeys(passed))
            results.append(
                FunnelStageResult(
                    stage_name=stage_name,
                    input_count=in_n,
                    passed_count=len(passed_dedup),
                    dropped_count=max(0, in_n - len(passed_dedup)),
                    dropped_reasons=dict(dropped_map),
                )
            )
            current = passed_dedup

        return UniverseFunnelReport(
            initial_count=init_n,
            final_count=len(current),
            final_codes=current,
            stages=results,
        )


class RiskOverlay(Protocol):
    name: str

    def apply(self, weights: dict[str, float], context: dict[str, Any]) -> dict[str, float]: ...


class MaxSectorExposureOverlay:
    """Caps aggregate weight per industry/sector without mutating input weights."""

    name = "max_sector_exposure"

    def __init__(self, max_sector_weight: float = 0.35) -> None:
        self.max_sector_weight = max(0.01, min(1.0, float(max_sector_weight)))

    def apply(self, weights: dict[str, float], context: dict[str, Any]) -> dict[str, float]:
        sector_map: dict[str, str] = dict(context.get("sector_map") or {})
        out = {k: max(0.0, float(v)) for k, v in weights.items() if float(v) > 0.0}
        if not sector_map:
            return out

        by_sec: dict[str, list[str]] = {}
        for code in out:
            sec = sector_map.get(code, "UNKNOWN")
            by_sec.setdefault(sec, []).append(code)

        for _sec, codes in by_sec.items():
            sec_sum = sum(out[c] for c in codes)
            if sec_sum > self.max_sector_weight and sec_sum > 0.0:
                scale = self.max_sector_weight / sec_sum
                for c in codes:
                    out[c] = round(out[c] * scale, 6)
        return out


class MaxDrawdownDeleverageOverlay:
    """Scales down total portfolio exposure linearly when account drawdown breaches threshold."""

    name = "max_drawdown_deleverage"

    def __init__(self, trigger_drawdown: float = 0.08, target_scale: float = 0.5) -> None:
        self.trigger_drawdown = max(0.01, float(trigger_drawdown))
        self.target_scale = max(0.0, min(1.0, float(target_scale)))

    def apply(self, weights: dict[str, float], context: dict[str, Any]) -> dict[str, float]:
        dd = float(context.get("current_drawdown", 0.0) or 0.0)
        out = {k: max(0.0, float(v)) for k, v in weights.items() if float(v) > 0.0}
        if dd >= self.trigger_drawdown:
            return {k: round(v * self.target_scale, 6) for k, v in out.items()}
        return out


class QDIIPremiumCapOverlay:
    """Zeroes or scales down ETF weights whose live IOPV premium exceeds threshold."""

    name = "qdii_premium_cap"

    def __init__(self, block_premium_rate: float = 0.03) -> None:
        self.block_premium_rate = max(0.0, float(block_premium_rate))

    def apply(self, weights: dict[str, float], context: dict[str, Any]) -> dict[str, float]:
        prem_map: dict[str, float] = dict(context.get("premium_rates") or {})
        out: dict[str, float] = {}
        for code, w in weights.items():
            wf = max(0.0, float(w))
            if wf <= 0.0:
                continue
            prem = prem_map.get(code)
            if prem is not None and float(prem) > self.block_premium_rate:
                continue
            out[code] = wf
        return out


class RiskOverlayPipeline:
    """Pure target-weight transformation chain (`PortfolioTargets -> FilteredTargets`)."""

    def __init__(self, overlays: list[RiskOverlay] | None = None) -> None:
        self.overlays: list[RiskOverlay] = list(overlays or [])

    def apply(self, raw_weights: dict[str, float], context: dict[str, Any] | None = None) -> dict[str, float]:
        ctx = dict(context or {})
        cur = {k: max(0.0, float(v)) for k, v in raw_weights.items() if float(v) > 0.0}
        for overlay in self.overlays:
            cur = overlay.apply(cur, ctx)
        return cur
