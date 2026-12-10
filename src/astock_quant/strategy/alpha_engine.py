from __future__ import annotations

import hashlib
import math
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd

_FACTOR_MATRIX_CACHE: OrderedDict[tuple[str, str], Any] = OrderedDict()
_FACTOR_MATRIX_CACHE_MAX = 8


def get_cached_factor_matrix(dataset_hash: str, config_sig: str) -> Any | None:
    """Return cached factor matrix keyed by (dataset_hash, config_sig) without extra storage engines (R2-2)."""
    key = (str(dataset_hash or ""), str(config_sig or ""))
    if not key[0] or key not in _FACTOR_MATRIX_CACHE:
        return None
    _FACTOR_MATRIX_CACHE.move_to_end(key)
    return _FACTOR_MATRIX_CACHE[key]


def set_cached_factor_matrix(dataset_hash: str, config_sig: str, value: Any) -> None:
    """Store factor matrix in bounded process-level LRU cache keyed by (dataset_hash, config_sig)."""
    key = (str(dataset_hash or ""), str(config_sig or ""))
    if not key[0]:
        return
    _FACTOR_MATRIX_CACHE[key] = value
    _FACTOR_MATRIX_CACHE.move_to_end(key)
    while len(_FACTOR_MATRIX_CACHE) > _FACTOR_MATRIX_CACHE_MAX:
        _FACTOR_MATRIX_CACHE.popitem(last=False)


def clear_factor_matrix_cache() -> None:
    """Clear the process-level factor matrix cache."""
    _FACTOR_MATRIX_CACHE.clear()

from astock_quant.config import AppConfig
from astock_quant.models import FactorBreakdown, InstrumentMeta, SecurityStatusRecord, UniverseSnapshotRow, WatchlistItem
from astock_quant.strategy.factors import (
    FACTOR_REGISTRY,
    FactorInputs,
    build_factor_inputs,
    compute_factor_panels,
    normalize_cross_section_panel,
)
from astock_quant.strategy.models import (
    ALPHA_MODEL_REGISTRY,
    AlphaContext,
    ScoreCalibrator,
)
from astock_quant.strategy.models.icir_alpha import spearman_row_ic

ALPHA_FAMILIES: tuple[str, ...] = (
    "trend_quality",
    "tail_stability",
    "volume_price_alpha",
    "pullback_control",
)

OPTIONAL_ALPHA_FAMILIES: tuple[str, ...] = ("fundamental_quality",)

FAMILY_LABELS: dict[str, str] = {
    "trend_quality": "趋势质量",
    "tail_stability": "尾部稳健",
    "volume_price_alpha": "量价Alpha",
    "pullback_control": "回踩控制",
    "fundamental_quality": "基本面质量",
}


def _active_families(config: AppConfig) -> tuple[str, ...]:
    w_cfg = config.strategy.weights
    fams = list(ALPHA_FAMILIES)
    if float(getattr(w_cfg, "fundamental_quality", 0.0) or 0.0) > 0.0:
        fams.append("fundamental_quality")
    return tuple(fams)


def _logistic_score_df(z_df: pd.DataFrame, slope: float = 1.15) -> pd.DataFrame:
    return ScoreCalibrator.logistic(z_df, slope=slope)


def _spearman_row_ic(factor_df: pd.DataFrame, fwd_df: pd.DataFrame, min_valid: int = 12) -> pd.Series:
    return spearman_row_ic(factor_df, fwd_df, min_valid=min_valid)


def _prior_weights(config: AppConfig) -> dict[str, float]:
    w_cfg = config.strategy.weights
    raw = {
        "trend_quality": max(0.0, float(w_cfg.trend_quality)),
        "tail_stability": max(0.0, float(w_cfg.tail_stability)),
        "volume_price_alpha": max(0.0, float(w_cfg.volume_price_alpha)),
        "pullback_control": max(0.0, float(w_cfg.pullback_control)),
    }
    fq_w = max(0.0, float(getattr(w_cfg, "fundamental_quality", 0.0) or 0.0))
    if fq_w > 0.0:
        raw["fundamental_quality"] = fq_w
    total = sum(raw.values())
    if total <= 0.0:
        return {fam: 0.25 for fam in ALPHA_FAMILIES}
    return {fam: val / total for fam, val in raw.items()}


def _parse_iso_dt(raw: str) -> date | None:
    s = str(raw or "").strip()
    if len(s) < 10:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


@dataclass
class PanelSpec:
    """Public specification for constructing aligned (T x N) alpha/research panels."""

    items: list[WatchlistItem]
    bars_by_code: dict[str, pd.DataFrame]
    benchmark_df: pd.DataFrame | None = None
    instruments_by_code: dict[str, InstrumentMeta] | None = None
    config: AppConfig | None = None
    pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None
    security_status_history: list[SecurityStatusRecord] | None = None
    pit_financials: list[dict[str, object]] | None = None
    corporate_actions_by_code: dict[str, list[Any]] | None = None


@dataclass
class PanelBuildResult:
    """Result of `build_panel(spec)`, including explicit degraded-mode disclosures."""

    inputs: FactorInputs
    valid_mask: pd.DataFrame
    log_adv20: pd.DataFrame
    log_float_mv: pd.DataFrame | None
    is_suspended: pd.DataFrame
    bar_count_per_sym: pd.DataFrame
    degraded_warnings: list[str] = field(default_factory=list)


def build_panel(spec: PanelSpec) -> PanelBuildResult:
    """Public single-source panel builder shared by AlphaEngine and FactorLab."""
    degraded_warnings: list[str] = []
    has_equity = any(it.use_market_regime for it in spec.items)
    if has_equity:
        if not spec.instruments_by_code:
            degraded_warnings.append(
                "面板构建降级：未提供 instruments_by_code，ST/基本面/上市天数/市值中性化过滤未启用"
            )
        if spec.config is None:
            degraded_warnings.append(
                "面板构建降级：未提供 config，流动性尾部过滤未启用"
            )
        if not spec.pit_snapshots:
            degraded_warnings.append(
                "面板构建提示：未提供 pit_snapshots，使用当前静态元数据代替历史 PIT 成分快照"
            )
    inputs, valid_mask, log_adv20, log_float_mv, susp, bar_count_per_sym = _build_panel_matrices(
        items=spec.items,
        bars_by_code=spec.bars_by_code,
        benchmark_df=spec.benchmark_df,
        instruments_by_code=spec.instruments_by_code,
        config=spec.config,
        pit_snapshots=spec.pit_snapshots,
        security_status_history=spec.security_status_history,
        pit_financials=spec.pit_financials,
        corporate_actions_by_code=spec.corporate_actions_by_code,
    )
    return PanelBuildResult(
        inputs=inputs,
        valid_mask=valid_mask,
        log_adv20=log_adv20,
        log_float_mv=log_float_mv,
        is_suspended=susp,
        bar_count_per_sym=bar_count_per_sym,
        degraded_warnings=degraded_warnings,
    )


def _build_panel_matrices(
    items: list[WatchlistItem],
    bars_by_code: dict[str, pd.DataFrame],
    benchmark_df: pd.DataFrame | None = None,
    *,
    instruments_by_code: dict[str, InstrumentMeta] | None = None,
    config: AppConfig | None = None,
    pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
    security_status_history: list[SecurityStatusRecord] | None = None,
    pit_financials: list[dict[str, object]] | None = None,
    corporate_actions_by_code: dict[str, list[Any]] | None = None,
) -> tuple[FactorInputs, pd.DataFrame, pd.DataFrame, pd.DataFrame | None, pd.DataFrame, pd.DataFrame]:
    """Assemble aligned (T x N) panels and strictly causal pre-scoring tradability mask."""
    codes = [it.code for it in items]
    frames: list[pd.DataFrame] = []
    for it in items:
        df = bars_by_code.get(it.code)
        if df is None or df.empty:
            continue
        sub = df[
            [
                "trade_date",
                "adj_open",
                "adj_high",
                "adj_low",
                "adj_close",
                "volume",
                "amount",
                *(["raw_close"] if "raw_close" in df.columns else []),
                *(["is_suspended"] if "is_suspended" in df.columns else []),
            ]
        ].copy()
        sub["trade_date"] = sub["trade_date"].astype(str)
        sub["code"] = it.code
        if "raw_close" not in sub.columns:
            sub["raw_close"] = sub["adj_close"]
        if "is_suspended" not in sub.columns:
            sub["is_suspended"] = False
        frames.append(sub)

    if not frames:
        empty_df = pd.DataFrame()
        empty_inputs = build_factor_inputs(
            open_=empty_df,
            high=empty_df,
            low=empty_df,
            close=empty_df,
            volume=empty_df,
            amount=empty_df,
        )
        return empty_inputs, empty_df, empty_df, None, empty_df, empty_df

    big = pd.concat(frames, ignore_index=True)
    big = big.drop_duplicates(subset=["trade_date", "code"], keep="last")

    def _piv(col: str, fill_val: float | None = None) -> pd.DataFrame:
        p = big.pivot(index="trade_date", columns="code", values=col)
        p = p.sort_index().reindex(columns=codes)
        if fill_val is not None:
            p = p.fillna(fill_val)
        return p.astype(float)

    open_ = _piv("adj_open")
    high = _piv("adj_high")
    low = _piv("adj_low")
    close = _piv("adj_close")
    raw_close = _piv("raw_close")
    volume = _piv("volume", 0.0)
    amount = _piv("amount", 0.0)
    susp_raw = big.pivot(index="trade_date", columns="code", values="is_suspended")
    susp = (
        susp_raw.sort_index()
        .reindex(index=close.index, columns=codes)
        .astype(float)
        .fillna(0.0)
        .astype(bool)
    )

    bar_count_per_sym = close.notna().cumsum(axis=0)
    min_bars = 20
    valid_mask = close.notna() & (close > 0.0) & (~susp) & (bar_count_per_sym >= min_bars)
    adv20 = amount.rolling(window=20, min_periods=10).mean()
    log_adv20 = np.log(adv20.clip(lower=1.0))

    # Build optional log(float_mv) panel and apply pre-scoring causal filters
    dates_idx = [str(d) for d in close.index]
    equity_codes = [it.code for it in items if it.use_market_regime]
    mv_panel = pd.DataFrame(np.nan, index=close.index, columns=codes, dtype=float)
    has_any_mv = False

    status_records_by_code: dict[str, list[SecurityStatusRecord]] = {}
    if security_status_history:
        for rec in security_status_history:
            status_records_by_code.setdefault(rec.code, []).append(rec)
        for recs in status_records_by_code.values():
            recs.sort(key=lambda r: (str(r.effective_from), str(r.updated_at)))

    if instruments_by_code:
        enable_fund_filter = bool(
            getattr(getattr(config, "universe", None), "enable_fundamental_filter", True)
        )
        block_st = bool(getattr(getattr(config, "strategy", None), "block_st_buy", True))
        min_list_days = max(0, int(getattr(getattr(config, "strategy", None), "min_listing_days", 0)))
        # In PIT backtests, historical float_mv must come from snapshots only; seeding today's
        # market cap across all dates would leak future size information into neutralization.
        use_meta_mv = not (pit_snapshots and equity_codes)
        for code in equity_codes:
            meta = instruments_by_code.get(code)
            if meta is None:
                continue
            if use_meta_mv and meta.float_mv > 0.0:
                mv_panel[code] = math.log(max(1.0, float(meta.float_mv)))
                has_any_mv = True
            if block_st and meta.is_st and code not in status_records_by_code:
                valid_mask[code] = False
            if enable_fund_filter and meta.fundamental_risk:
                valid_mask[code] = False
            if meta.delist_date:
                delist_cut = str(meta.delist_date)[:10]
                valid_mask.loc[valid_mask.index >= delist_cut, code] = False
            if min_list_days > 0 and meta.list_date:
                ldt = _parse_iso_dt(meta.list_date)
                if ldt is not None:
                    ok_from = (ldt + timedelta(days=min_list_days)).isoformat()
                    valid_mask.loc[valid_mask.index < ok_from, code] = False

    if status_records_by_code and equity_codes:
        block_st = bool(getattr(getattr(config, "strategy", None), "block_st_buy", True))
        idx_str = valid_mask.index.astype(str)
        for code in equity_codes:
            recs = status_records_by_code.get(code)
            if not recs:
                continue
            blocked = pd.Series(False, index=valid_mask.index, dtype=bool)
            for rec in recs:
                st_type = str(rec.status_type or "").upper()
                eff_from = str(rec.effective_from or "")[:10]
                eff_to = str(rec.effective_to or "9999-12-31")[:10]
                in_win = (idx_str >= eff_from) & (idx_str <= eff_to)
                if st_type in ("DELISTED", "SUSPENDED") or (st_type == "ST" and block_st):
                    blocked.loc[in_win] = True
                elif st_type == "NORMAL":
                    blocked.loc[in_win] = False
            if blocked.any():
                valid_mask.loc[blocked, code] = False

    # Apply Point-in-Time universe snapshots if provided
    if pit_snapshots and equity_codes:
        snap_dates = sorted(pit_snapshots.keys())
        enable_fund_filter = bool(
            getattr(getattr(config, "universe", None), "enable_fundamental_filter", True)
        )
        block_st = bool(getattr(getattr(config, "strategy", None), "block_st_buy", True))
        snap_ptr = -1
        for dt in dates_idx:
            while snap_ptr + 1 < len(snap_dates) and snap_dates[snap_ptr + 1] <= dt:
                snap_ptr += 1
            if snap_ptr < 0:
                continue
            snap_map = pit_snapshots[snap_dates[snap_ptr]]
            for code in equity_codes:
                row = snap_map.get(code)
                if row is None:
                    valid_mask.at[dt, code] = False
                    continue
                if block_st and row.is_st:
                    valid_mask.at[dt, code] = False
                if enable_fund_filter and row.fundamental_risk:
                    valid_mask.at[dt, code] = False
                if row.float_mv > 0.0:
                    mv_panel.at[dt, code] = math.log(max(1.0, float(row.float_mv)))
                    has_any_mv = True

    # Cross-sectional liquidity tail filter (only on large equity pools >= 30 symbols)
    if config is not None and len(equity_codes) >= 30:
        uni_cfg = getattr(config, "universe", None)
        liq_pct = float(getattr(uni_cfg, "liquidity_bottom_pct", 0.0)) if uni_cfg else 0.0
        min_amt = float(getattr(uni_cfg, "min_avg_daily_amount", 0.0)) if uni_cfg else 0.0
        eq_adv = adv20[equity_codes]
        eq_valid = valid_mask[equity_codes].copy()
        if min_amt > 0.0:
            has_amt = (eq_adv.fillna(0.0) > 0.0).any(axis=1)
            eq_valid = eq_valid & (~has_amt.to_numpy()[:, None] | (eq_adv >= min_amt))
        if 0.0 < liq_pct < 0.8:
            q_cut = eq_adv.where(eq_valid).quantile(liq_pct, axis=1)
            eq_valid = eq_valid & (q_cut.isna().to_numpy()[:, None] | (eq_adv >= q_cut.to_numpy()[:, None]))
        valid_mask[equity_codes] = eq_valid

    fundamentals: dict[str, pd.DataFrame] | None = None
    if pit_financials or corporate_actions_by_code:
        from astock_quant.data.fundamentals import build_pit_fundamental_panels

        fundamentals = build_pit_fundamental_panels(
            pit_financials or [],
            dates=dates_idx,
            codes=codes,
            raw_close=raw_close,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        pit_log_mc = fundamentals.get("log_mkt_cap")
        if pit_log_mc is not None and pit_log_mc.notna().any().any():
            mv_panel = mv_panel.combine_first(pit_log_mc)
            has_any_mv = True

    log_float_mv = mv_panel if has_any_mv else None

    bench_ret1: pd.Series | None = None
    if benchmark_df is not None and not benchmark_df.empty:
        bdf = benchmark_df.sort_values("trade_date").drop_duplicates("trade_date", keep="last")
        b_close = pd.to_numeric(
            bdf["adj_close"] if "adj_close" in bdf.columns else bdf["raw_close"],
            errors="coerce",
        )
        b_series = pd.Series(b_close.to_numpy(dtype=float), index=bdf["trade_date"].astype(str))
        bench_ret1 = b_series.pct_change(1, fill_method=None).reindex(close.index)

    inputs = build_factor_inputs(
        open_=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
        amount=amount,
        bench_ret1=bench_ret1,
        fundamentals=fundamentals,
    )
    return inputs, valid_mask, log_adv20, log_float_mv, susp, bar_count_per_sym


@dataclass
class AlphaPanelOutput:
    dates: list[str]
    codes: list[str]
    total_scores: pd.DataFrame
    family_scores: dict[str, pd.DataFrame]
    family_z: dict[str, pd.DataFrame]
    composite_z: pd.DataFrame
    atomic_z: dict[str, pd.DataFrame]
    weights_by_date: dict[str, dict[str, float]] = field(default_factory=dict)
    barra_panels: dict[str, pd.DataFrame] = field(default_factory=dict)
    scoring_mode: str = "alpha_static"
    component_scores: dict[str, pd.DataFrame] = field(default_factory=dict)
    component_labels: dict[str, str] = field(default_factory=dict)
    feature_importance: dict[str, float] = field(default_factory=dict)


class AlphaEngine:
    """Strictly causal cross-sectional multi-factor Alpha & defensive ETF scoring pipeline.

    Delegates equity alpha synthesis to pluggable models registered in `ALPHA_MODEL_REGISTRY`.
    """

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def _resolve_active_factors(self, cfg: AppConfig | None = None) -> dict[str, list[str]]:
        eff_cfg = cfg or self.config
        configured = getattr(eff_cfg.strategy, "active_factors", None) or {}
        out: dict[str, list[str]] = {}
        for fam in _active_families(eff_cfg):
            names = [n for n in configured.get(fam, []) if FACTOR_REGISTRY.has(n)]
            if not names:
                names = [
                    spec.name
                    for spec in FACTOR_REGISTRY.list_specs(family=fam, status="active")
                ]
            if not names and fam in OPTIONAL_ALPHA_FAMILIES:
                names = [
                    spec.name
                    for spec in FACTOR_REGISTRY.list_specs(family=fam)
                ]
            out[fam] = names
        return out

    def _score_defensive_etfs(
        self,
        *,
        inputs: FactorInputs,
        defensive_codes: list[str],
        atomic_panels: dict[str, pd.DataFrame],
        ema_span: int,
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        """Time-series risk-adjusted trend score on [0, 100] for non-regime cross-asset ETFs."""
        dates = list(inputs.close.index)
        if not defensive_codes:
            empty = pd.DataFrame(index=dates, columns=[], dtype=float)
            return empty, {fam: empty.copy() for fam in ALPHA_FAMILIES}

        c_def = inputs.close[defensive_codes]
        ma20_def = c_def.rolling(window=20, min_periods=12).mean()
        above_ma20 = c_def >= ma20_def

        sharpe = atomic_panels["sharpe_60d"][defensive_codes].fillna(0.0)
        er60 = atomic_panels["trend_er60"][defensive_codes].fillna(0.0)
        neg_skew = atomic_panels["neg_skew_60d"][defensive_codes].fillna(0.0)
        rev10 = atomic_panels["rev_10d"][defensive_codes].fillna(0.0)

        tq_score = (50.0 + 30.0 * np.tanh(0.8 * sharpe) + 20.0 * np.clip(er60, -1.0, 1.0)).clip(0.0, 100.0)
        ts_score = (50.0 + 35.0 * np.tanh(0.6 * neg_skew)).clip(0.0, 100.0)
        vp_score = pd.DataFrame(50.0, index=dates, columns=defensive_codes, dtype=float)
        pb_score = (50.0 + 30.0 * np.tanh(4.0 * rev10)).clip(0.0, 100.0)

        raw_score = (0.55 * tq_score + 0.25 * ts_score + 0.20 * pb_score).clip(0.0, 100.0)
        gated_score = raw_score.where(above_ma20, np.minimum(raw_score, 44.0))
        if ema_span > 1:
            gated_score = gated_score.ewm(span=ema_span, min_periods=1, adjust=False).mean()
        gated_score = gated_score.round(2)

        fam_scores = {
            "trend_quality": tq_score.round(2),
            "tail_stability": ts_score.round(2),
            "volume_price_alpha": vp_score.round(2),
            "pullback_control": pb_score.round(2),
        }
        return gated_score, fam_scores

    def compute_panel_scores(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        *,
        benchmark_df: pd.DataFrame | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        scoring_mode: str | None = None,
        compute_barra: bool = False,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        security_status_history: list[SecurityStatusRecord] | None = None,
        dataset_hash: str | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        corporate_actions_by_code: dict[str, list[Any]] | None = None,
    ) -> AlphaPanelOutput:
        requested_mode = scoring_mode or self.config.strategy.scoring_mode
        eff_mode = requested_mode if ALPHA_MODEL_REGISTRY.has(requested_mode) else "alpha_static"
        eff_config = self.config.resolve_effective_config(eff_mode)
        model = ALPHA_MODEL_REGISTRY.create(eff_mode)
        model_spec = model.spec
        active_fams = _active_families(eff_config)

        inputs, valid_mask, log_adv20, log_float_mv, _, _ = _build_panel_matrices(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            instruments_by_code=instruments_by_code,
            config=eff_config,
            pit_snapshots=pit_snapshots,
            security_status_history=security_status_history,
            pit_financials=pit_financials,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        dates = [str(d) for d in inputs.close.index]
        codes = [it.code for it in items]
        if not dates or not codes:
            empty = pd.DataFrame()
            return AlphaPanelOutput(
                dates=[],
                codes=codes,
                total_scores=empty,
                family_scores={fam: empty for fam in active_fams},
                family_z={fam: empty for fam in active_fams},
                composite_z=empty,
                atomic_z={},
                weights_by_date={},
                barra_panels={},
                scoring_mode=eff_mode,
                component_scores={},
                component_labels=dict(FAMILY_LABELS),
                feature_importance={},
            )

        active_map = self._resolve_active_factors(eff_config)
        needed_names: list[str] = []
        for fam in active_fams:
            needed_names.extend(active_map[fam])
        if model_spec.needs_all_factors:
            for spec in FACTOR_REGISTRY.list_specs():
                if spec.family in OPTIONAL_ALPHA_FAMILIES and not (pit_financials or corporate_actions_by_code):
                    continue
                if spec.name not in needed_names:
                    needed_names.append(spec.name)
        for base_name in ("sharpe_60d", "trend_er60", "neg_skew_60d", "rev_10d"):
            if base_name not in needed_names:
                needed_names.append(base_name)
        if compute_barra:
            for b_name in ("barra_beta60", "barra_hsigma60", "barra_cmra120", "barra_liq20", "barra_rstr120"):
                if b_name not in needed_names:
                    needed_names.append(b_name)

        atomic_raw: dict[str, pd.DataFrame] | None = None
        cache_sig = ""
        if dataset_hash:
            sig_payload = "|".join(
                [
                    ",".join(sorted(needed_names)),
                    dates[0],
                    dates[-1],
                    str(len(dates)),
                    ",".join(codes),
                    "1" if (benchmark_df is not None and not benchmark_df.empty) else "0",
                    str(len(pit_financials) if pit_financials else 0),
                    str(len(corporate_actions_by_code) if corporate_actions_by_code else 0),
                ]
            )
            cache_sig = hashlib.sha256(sig_payload.encode("utf-8")).hexdigest()[:24]
            cached_panels = get_cached_factor_matrix(dataset_hash, cache_sig)
            if isinstance(cached_panels, dict) and all(name in cached_panels for name in needed_names):
                atomic_raw = {name: cached_panels[name] for name in needed_names}
        if atomic_raw is None:
            atomic_raw = compute_factor_panels(inputs, names=needed_names)
            if dataset_hash and cache_sig:
                set_cached_factor_matrix(dataset_hash, cache_sig, dict(atomic_raw))

        equity_codes = [it.code for it in items if it.use_market_regime]
        defensive_codes = [it.code for it in items if not it.use_market_regime]
        ind_map: dict[str, str] = {}
        if instruments_by_code:
            for c, meta in instruments_by_code.items():
                if meta.industry:
                    ind_map[c] = meta.industry

        neutralize_strength = float(getattr(eff_config.strategy, "neutralize_strength", 0.70))
        use_mv_neut = bool(getattr(getattr(eff_config, "universe", None), "use_float_mv_neutralize", True))
        ema_span = max(1, int(getattr(eff_config.strategy, "alpha_ema_span", 5)))
        cal_method = str(
            getattr(eff_config.strategy, "score_calibration", "") or model_spec.calibration_method or "logistic"
        )
        prior_w = _prior_weights(eff_config)

        total_scores = pd.DataFrame(0.0, index=dates, columns=codes, dtype=float)
        composite_z = pd.DataFrame(0.0, index=dates, columns=codes, dtype=float)
        family_z: dict[str, pd.DataFrame] = {
            fam: pd.DataFrame(0.0, index=dates, columns=codes, dtype=float)
            for fam in active_fams
        }
        family_scores: dict[str, pd.DataFrame] = {
            fam: pd.DataFrame(50.0, index=dates, columns=codes, dtype=float)
            for fam in active_fams
        }
        atomic_z_out: dict[str, pd.DataFrame] = {}
        weights_by_date: dict[str, dict[str, float]] = {dt: dict(prior_w) for dt in dates}
        component_scores: dict[str, pd.DataFrame] = {}
        component_labels: dict[str, str] = dict(FAMILY_LABELS)
        feature_importance: dict[str, float] = {}

        if equity_codes:
            eq_mask = valid_mask[equity_codes]
            eq_adv = log_adv20[equity_codes]
            eq_mv = log_float_mv[equity_codes] if (use_mv_neut and log_float_mv is not None) else None
            eq_close = inputs.close[equity_codes]

            if len(equity_codes) < 3:
                eq_scores, eq_fam_scores = self._score_defensive_etfs(
                    inputs=inputs,
                    defensive_codes=equity_codes,
                    atomic_panels=atomic_raw,
                    ema_span=ema_span,
                )
                total_scores[equity_codes] = eq_scores.where(eq_mask, 0.0)
                for fam in ALPHA_FAMILIES:
                    family_scores[fam][equity_codes] = eq_fam_scores[fam].where(eq_mask, 50.0)
                    family_z[fam][equity_codes] = ((eq_fam_scores[fam] - 50.0) / 25.0).where(eq_mask, 0.0)
                composite_z[equity_codes] = ((eq_scores - 50.0) / 25.0).where(eq_mask, 0.0)
            else:
                eq_atomic_z: dict[str, pd.DataFrame] = {}
                unique_active = {n for names in active_map.values() for n in names}
                norm_targets = set(needed_names) if model_spec.needs_all_factors else unique_active
                fam_neut_cfg = getattr(eff_config.strategy, "family_neutralize_strength", None) or {}
                factor_to_family: dict[str, str] = {}
                for fam, f_names in active_map.items():
                    for f_n in f_names:
                        factor_to_family[f_n] = fam
                for f_name in norm_targets:
                    if f_name not in atomic_raw:
                        continue
                    f_fam = factor_to_family.get(f_name, "")
                    if not f_fam and FACTOR_REGISTRY.has(f_name):
                        f_fam = str(FACTOR_REGISTRY.get(f_name).family or "")
                    eff_neut = (
                        float(fam_neut_cfg[f_fam])
                        if (f_fam and f_fam in fam_neut_cfg)
                        else neutralize_strength
                    )
                    eff_neut = max(0.0, min(1.0, eff_neut))
                    norm_panel = normalize_cross_section_panel(
                        atomic_raw[f_name][equity_codes],
                        valid_mask=eq_mask,
                        log_adv20=eq_adv,
                        log_float_mv=eq_mv,
                        industry_map=ind_map,
                        neutralize_strength=eff_neut,
                    )
                    eq_atomic_z[f_name] = norm_panel
                    if f_name in unique_active:
                        atomic_z_out[f_name] = norm_panel

                eq_family_z: dict[str, pd.DataFrame] = {}
                for fam in active_fams:
                    f_names = active_map[fam]
                    panels = [eq_atomic_z[n] for n in f_names if n in eq_atomic_z]
                    if not panels:
                        fam_raw = pd.DataFrame(0.0, index=dates, columns=equity_codes, dtype=float)
                    else:
                        stacked = sum(p.fillna(0.0) for p in panels)
                        cnt = sum(p.notna().astype(float) for p in panels).replace(0.0, np.nan)
                        fam_raw = stacked / cnt
                    fam_norm = normalize_cross_section_panel(
                        fam_raw,
                        valid_mask=eq_mask,
                        log_adv20=None,
                        industry_map=None,
                        neutralize_strength=0.0,
                    )
                    eq_family_z[fam] = fam_norm
                    family_z[fam][equity_codes] = fam_norm

                ctx = AlphaContext(
                    dates=dates,
                    equity_codes=equity_codes,
                    config=eff_config,
                    equity_close=eq_close,
                    equity_mask=eq_mask,
                    equity_atomic_z=eq_atomic_z,
                    equity_family_z=eq_family_z,
                    prior_weights=prior_w,
                    log_float_mv=eq_mv,
                    log_adv20=eq_adv,
                    industry_map=ind_map,
                    neutralize_strength=neutralize_strength,
                )
                model_res = model.compute_equity_z(ctx)
                eq_comp_raw = model_res.raw_composite_z.reindex(index=dates, columns=equity_codes)
                if model_res.weights_by_date:
                    weights_by_date = model_res.weights_by_date
                if model_res.component_labels:
                    component_labels = dict(model_res.component_labels)
                if model_res.feature_importance:
                    feature_importance = dict(model_res.feature_importance)

                eq_comp_z = normalize_cross_section_panel(
                    eq_comp_raw,
                    valid_mask=eq_mask,
                    log_adv20=None,
                    industry_map=None,
                    neutralize_strength=0.0,
                )
                if ema_span > 1:
                    eq_comp_smooth = eq_comp_z.ewm(span=ema_span, min_periods=1, adjust=False).mean()
                else:
                    eq_comp_smooth = eq_comp_z

                eq_comp_smooth = eq_comp_smooth.where(eq_mask, np.nan)
                composite_z[equity_codes] = eq_comp_smooth
                calibrated_eq = ScoreCalibrator.calibrate(
                    eq_comp_smooth,
                    method=cal_method,
                    valid_mask=eq_mask,
                )
                total_scores[equity_codes] = calibrated_eq.where(eq_mask, 0.0)

                for fam in active_fams:
                    fam_sm = (
                        eq_family_z[fam].ewm(span=ema_span, min_periods=1, adjust=False).mean()
                        if ema_span > 1
                        else eq_family_z[fam]
                    )
                    family_scores[fam][equity_codes] = ScoreCalibrator.logistic(fam_sm.fillna(0.0)).where(
                        eq_mask, 50.0
                    )

                # Build generalized dynamic component score panels for any custom/extra dimensions
                for comp_key, comp_z_df in (model_res.component_z or {}).items():
                    if comp_key in family_scores:
                        component_scores[comp_key] = family_scores[comp_key]
                        continue
                    c_aligned = comp_z_df.reindex(index=dates, columns=equity_codes)
                    c_sm = c_aligned.ewm(span=ema_span, min_periods=1, adjust=False).mean() if ema_span > 1 else c_aligned
                    full_panel = pd.DataFrame(50.0, index=dates, columns=codes, dtype=float)
                    full_panel[equity_codes] = ScoreCalibrator.logistic(c_sm.fillna(0.0)).where(eq_mask, 50.0)
                    component_scores[comp_key] = full_panel

        if defensive_codes:
            def_scores, def_fam_scores = self._score_defensive_etfs(
                inputs=inputs,
                defensive_codes=defensive_codes,
                atomic_panels=atomic_raw,
                ema_span=ema_span,
            )
            def_mask = valid_mask[defensive_codes]
            total_scores[defensive_codes] = def_scores.where(def_mask, 0.0)
            for fam in ALPHA_FAMILIES:
                family_scores[fam][defensive_codes] = def_fam_scores[fam].where(def_mask, 50.0)
                family_z[fam][defensive_codes] = ((def_fam_scores[fam] - 50.0) / 25.0).where(def_mask, 0.0)
            composite_z[defensive_codes] = ((def_scores - 50.0) / 25.0).where(def_mask, 0.0)

        if not component_scores:
            component_scores = {fam: family_scores[fam] for fam in active_fams}

        barra_panels: dict[str, pd.DataFrame] = {}
        if compute_barra:
            for b_name in ("barra_beta60", "barra_hsigma60", "barra_cmra120", "barra_liq20", "barra_rstr120"):
                if b_name in atomic_raw:
                    barra_panels[b_name] = atomic_raw[b_name]

        return AlphaPanelOutput(
            dates=dates,
            codes=codes,
            total_scores=total_scores,
            family_scores=family_scores,
            family_z=family_z,
            composite_z=composite_z,
            atomic_z=atomic_z_out,
            weights_by_date=weights_by_date,
            barra_panels=barra_panels,
            scoring_mode=eff_mode,
            component_scores=component_scores,
            component_labels=component_labels,
            feature_importance=feature_importance,
        )

    def score_cross_section(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        *,
        as_of_date: str | None = None,
        benchmark_df: pd.DataFrame | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        scoring_mode: str | None = None,
        security_status_history: list[SecurityStatusRecord] | None = None,
        dataset_hash: str | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        corporate_actions_by_code: dict[str, list[Any]] | None = None,
    ) -> dict[str, FactorBreakdown]:
        """Score the latest (or `as_of_date`) cross-section for live/preclose/review decisions."""
        panel = self.compute_panel_scores(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            instruments_by_code=instruments_by_code,
            scoring_mode=scoring_mode,
            compute_barra=False,
            security_status_history=security_status_history,
            dataset_hash=dataset_hash,
            pit_financials=pit_financials,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        if not panel.dates:
            return {}

        if as_of_date:
            if as_of_date not in panel.dates:
                # D0-3: Strictly forbid cross-date scoring fallback when as_of_date has no bars
                return {}
            target_dt = as_of_date
        else:
            target_dt = panel.dates[-1]
        active_w = panel.weights_by_date.get(target_dt, _prior_weights(self.config))

        row_totals = panel.total_scores.loc[target_dt]
        valid_eq = [it.code for it in items if it.use_market_regime and float(row_totals.get(it.code, 0.0)) > 0.0]
        eq_ranks = row_totals.reindex(valid_eq).rank(pct=True) if valid_eq else pd.Series(dtype=float)

        breakdowns: dict[str, FactorBreakdown] = {}
        for item in items:
            code = item.code
            tot = float(panel.total_scores.at[target_dt, code]) if code in panel.total_scores.columns else 0.0
            tq = float(panel.family_scores["trend_quality"].at[target_dt, code]) if code in panel.total_scores.columns else 50.0
            ts = float(panel.family_scores["tail_stability"].at[target_dt, code]) if code in panel.total_scores.columns else 50.0
            vp = float(panel.family_scores["volume_price_alpha"].at[target_dt, code]) if code in panel.total_scores.columns else 50.0
            pb = float(panel.family_scores["pullback_control"].at[target_dt, code]) if code in panel.total_scores.columns else 50.0
            comp_z = float(panel.composite_z.at[target_dt, code]) if code in panel.composite_z.columns else 0.0
            if not math.isfinite(tot):
                tot = 0.0
            safe_comp_z = round(comp_z if math.isfinite(comp_z) else 0.0, 4)

            reasons: list[str] = []
            if not item.use_market_regime:
                reasons.append(f"跨类避险时序趋势评分 {tot:.1f}")
            else:
                pct = float(eq_ranks.get(code, 0.5)) if code in eq_ranks.index else 0.5
                top_pct = max(1, math.ceil(round((1.0 - pct) * 100.0, 6)))
                bottom_pct = max(1, math.ceil(round(pct * 100.0, 6)))
                if pct >= 0.90:
                    reasons.append(f"截面Alpha全池前{top_pct}% (Z={safe_comp_z:+.2f})")
                elif pct >= 0.75:
                    reasons.append(f"截面Alpha强势梯队 (前{top_pct}%)")
                elif pct <= 0.25:
                    reasons.append(f"截面Alpha靠后 (后{bottom_pct}%)")

            if tq >= 65.0:
                reasons.append(f"风险调整趋势领先 ({tq:.1f})")
            elif tq <= 38.0:
                reasons.append(f"趋势动量偏弱 ({tq:.1f})")

            if ts >= 65.0:
                reasons.append(f"尾部偏度与量波稳健 ({ts:.1f})")
            elif ts <= 35.0:
                reasons.append(f"尾部波动偏陡峭 ({ts:.1f})")

            if vp >= 65.0:
                reasons.append(f"WQ/Qlib量价背离蓄势 ({vp:.1f})")
            elif vp <= 35.0:
                reasons.append(f"量价拥挤承压 ({vp:.1f})")

            if pb >= 65.0:
                reasons.append(f"GTJA均价健康回踩 ({pb:.1f})")
            elif pb <= 35.0:
                reasons.append(f"短线偏离过热 ({pb:.1f})")

            metrics: dict[str, float] = {
                "composite_z": safe_comp_z,
                "trend_quality_z": round(
                    float(panel.family_z["trend_quality"].at[target_dt, code])
                    if code in panel.family_z["trend_quality"].columns
                    and math.isfinite(float(panel.family_z["trend_quality"].at[target_dt, code]))
                    else 0.0,
                    4,
                ),
                "tail_stability_z": round(
                    float(panel.family_z["tail_stability"].at[target_dt, code])
                    if code in panel.family_z["tail_stability"].columns
                    and math.isfinite(float(panel.family_z["tail_stability"].at[target_dt, code]))
                    else 0.0,
                    4,
                ),
                "volume_price_z": round(
                    float(panel.family_z["volume_price_alpha"].at[target_dt, code])
                    if code in panel.family_z["volume_price_alpha"].columns
                    and math.isfinite(float(panel.family_z["volume_price_alpha"].at[target_dt, code]))
                    else 0.0,
                    4,
                ),
                "pullback_z": round(
                    float(panel.family_z["pullback_control"].at[target_dt, code])
                    if code in panel.family_z["pullback_control"].columns
                    and math.isfinite(float(panel.family_z["pullback_control"].at[target_dt, code]))
                    else 0.0,
                    4,
                ),
            }
            for f_name, f_panel in panel.atomic_z.items():
                if code in f_panel.columns and target_dt in f_panel.index:
                    v = float(f_panel.at[target_dt, code])
                    if math.isfinite(v):
                        metrics[f"z_{f_name}"] = round(v, 4)

            comp_scores_row: dict[str, float] = {}
            for c_key, c_df in panel.component_scores.items():
                if code in c_df.columns and target_dt in c_df.index:
                    cv = float(c_df.at[target_dt, code])
                    comp_scores_row[c_key] = round(cv if math.isfinite(cv) else 50.0, 2)

            breakdowns[code] = FactorBreakdown(
                trend_quality_score=round(tq if math.isfinite(tq) else 50.0, 2),
                tail_stability_score=round(ts if math.isfinite(ts) else 50.0, 2),
                volume_price_score=round(vp if math.isfinite(vp) else 50.0, 2),
                pullback_score=round(pb if math.isfinite(pb) else 50.0, 2),
                total_score=round(tot if math.isfinite(tot) else 0.0, 2),
                component_scores=comp_scores_row,
                component_labels=dict(panel.component_labels),
                raw_signal=safe_comp_z,
                reasons=reasons,
                metrics=metrics,
                family_weights=dict(active_w),
            )

        return breakdowns
