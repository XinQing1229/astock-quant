from __future__ import annotations

from bisect import bisect_left
from bisect import bisect_right
import hashlib
import math
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

_FACTOR_MATRIX_CACHE_LOCK = threading.Lock()
_FACTOR_MATRIX_CACHE: OrderedDict[tuple[str, str], Any] = OrderedDict()
_FACTOR_MATRIX_CACHE_MAX = 8
_FACTOR_DISK_CACHE_MAX = 16
_FACTOR_DISK_MIN_CELLS = 20_000


def _resolve_factor_disk_cache_dir() -> Path | None:
    env_val = os.environ.get("ASTOCK_FACTOR_CACHE_DIR")
    if env_val is not None:
        v = env_val.strip()
        if not v or v.lower() in ("0", "off", "false", "none"):
            return None
        return Path(v)
    default_data = Path("data")
    if default_data.is_dir():
        return default_data / "cache" / "factors"
    return None


def _factor_disk_cache_path(dataset_hash: str, config_sig: str) -> Path | None:
    cache_dir = _resolve_factor_disk_cache_dir()
    if cache_dir is None:
        return None
    digest = hashlib.sha256(f"{dataset_hash}|{config_sig}".encode("utf-8")).hexdigest()[:32]
    return cache_dir / f"factors_{digest}.npz"


def _load_factor_matrix_from_disk(dataset_hash: str, config_sig: str) -> dict[str, pd.DataFrame] | None:
    path = _factor_disk_cache_path(dataset_hash, config_sig)
    if path is None or not path.exists():
        return None
    try:
        with np.load(path, allow_pickle=False) as npz:
            if "__dates__" not in npz or "__codes__" not in npz:
                return None
            dates = [str(x) for x in npz["__dates__"].tolist()]
            codes = [str(x) for x in npz["__codes__"].tolist()]
            out: dict[str, pd.DataFrame] = {}
            for k in npz.files:
                if k.startswith("f__"):
                    name = k[3:]
                    out[name] = pd.DataFrame(npz[k], index=dates, columns=codes, dtype=float)
        if not out:
            return None
        try:
            os.utime(path, None)
        except OSError:
            pass
        return out
    except Exception:
        return None


def _save_factor_matrix_to_disk(dataset_hash: str, config_sig: str, value: Any) -> None:
    if not isinstance(value, dict) or not value:
        return
    path = _factor_disk_cache_path(dataset_hash, config_sig)
    if path is None:
        return
    tmp_path: Path | None = None
    try:
        first_df = next(iter(value.values()))
        if not isinstance(first_df, pd.DataFrame) or first_df.empty:
            return
        if first_df.shape[0] * first_df.shape[1] < _FACTOR_DISK_MIN_CELLS:
            return
        dates = [str(x) for x in first_df.index]
        codes = [str(x) for x in first_df.columns]
        payload: dict[str, np.ndarray] = {
            "__dates__": np.asarray(dates, dtype=str),
            "__codes__": np.asarray(codes, dtype=str),
        }
        for name, df in value.items():
            if not isinstance(df, pd.DataFrame):
                return
            payload[f"f__{name}"] = df.to_numpy(dtype=np.float64, copy=False)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_path, "wb") as fh:
            np.savez(fh, **payload)
        os.replace(tmp_path, path)
        tmp_path = None
        # Bounded LRU eviction by mtime
        files = sorted(
            path.parent.glob("factors_*.npz"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        )
        while len(files) > _FACTOR_DISK_CACHE_MAX:
            oldest = files.pop(0)
            if oldest != path:
                try:
                    oldest.unlink()
                except OSError:
                    pass
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return


def get_cached_factor_matrix(dataset_hash: str, config_sig: str) -> Any | None:
    """Return cached factor matrix keyed by (dataset_hash, config_sig) with cross-process disk persistence."""
    key = (str(dataset_hash or ""), str(config_sig or ""))
    if not key[0]:
        return None
    with _FACTOR_MATRIX_CACHE_LOCK:
        if key in _FACTOR_MATRIX_CACHE:
            _FACTOR_MATRIX_CACHE.move_to_end(key)
            return _FACTOR_MATRIX_CACHE[key]
    disk_val = _load_factor_matrix_from_disk(key[0], key[1])
    if disk_val is not None:
        with _FACTOR_MATRIX_CACHE_LOCK:
            _FACTOR_MATRIX_CACHE[key] = disk_val
            _FACTOR_MATRIX_CACHE.move_to_end(key)
            while len(_FACTOR_MATRIX_CACHE) > _FACTOR_MATRIX_CACHE_MAX:
                _FACTOR_MATRIX_CACHE.popitem(last=False)
        return disk_val
    return None


def set_cached_factor_matrix(dataset_hash: str, config_sig: str, value: Any) -> None:
    """Store factor matrix in bounded process-level LRU cache and optional cross-process disk cache."""
    key = (str(dataset_hash or ""), str(config_sig or ""))
    if not key[0]:
        return
    with _FACTOR_MATRIX_CACHE_LOCK:
        _FACTOR_MATRIX_CACHE[key] = value
        _FACTOR_MATRIX_CACHE.move_to_end(key)
        while len(_FACTOR_MATRIX_CACHE) > _FACTOR_MATRIX_CACHE_MAX:
            _FACTOR_MATRIX_CACHE.popitem(last=False)
    _save_factor_matrix_to_disk(key[0], key[1], value)


def clear_factor_matrix_cache(clear_disk: bool = False) -> None:
    """Clear the process-level factor matrix cache (and optionally the disk cache)."""
    with _FACTOR_MATRIX_CACHE_LOCK:
        _FACTOR_MATRIX_CACHE.clear()
    if clear_disk:
        cache_dir = _resolve_factor_disk_cache_dir()
        if cache_dir is not None and cache_dir.is_dir():
            for p in cache_dir.glob("factors_*.npz"):
                try:
                    p.unlink()
                except OSError:
                    pass

from astock_quant.config import AppConfig
from astock_quant.models import FactorBreakdown, InstrumentMeta, SecurityStatusRecord, UniverseSnapshotRow, WatchlistItem
from astock_quant.strategy.factors import (
    FACTOR_REGISTRY,
    FactorInputs,
    build_factor_inputs,
    compute_factor_panels,
    normalize_cross_section_panel,
    normalize_cross_section_panels_batch,
)
from astock_quant.strategy.models import (
    ALPHA_MODEL_REGISTRY,
    AlphaContext,
    ScoreCalibrator,
)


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


def _rank_row_avg_ties(vals: np.ndarray) -> np.ndarray:
    """Average-tie ranking matching pandas Series.rank(method='average')."""
    n = len(vals)
    order = np.argsort(vals, kind="mergesort")
    sorted_v = vals[order]
    ranks = np.empty(n, dtype=float)
    i = 0
    while i < n:
        j = i + 1
        while j < n and sorted_v[j] == sorted_v[i]:
            j += 1
        avg_r = 0.5 * (i + j - 1) + 1.0
        ranks[order[i:j]] = avg_r
        i = j
    return ranks


def spearman_row_ic(factor_df: pd.DataFrame, fwd_df: pd.DataFrame, min_valid: int = 12) -> pd.Series:
    if factor_df.empty or fwd_df.empty:
        return pd.Series(dtype=float, index=factor_df.index)
    aligned_fwd = fwd_df.reindex(index=factor_df.index, columns=factor_df.columns)
    f_arr = factor_df.to_numpy(dtype=float, copy=False)
    r_arr = aligned_fwd.to_numpy(dtype=float, copy=False)
    mask = np.isfinite(f_arr) & np.isfinite(r_arr)
    T = f_arr.shape[0]
    ic_out = np.full(T, np.nan, dtype=float)

    for t in range(T):
        m = mask[t]
        cnt = int(np.sum(m))
        if cnt < min_valid:
            continue
        fv = f_arr[t, m]
        rv = r_arr[t, m]
        fr = _rank_row_avg_ties(fv)
        rr = _rank_row_avg_ties(rv)
        fc = fr - float(np.mean(fr))
        rc = rr - float(np.mean(rr))
        denom = float(np.sqrt(np.sum(fc * fc) * np.sum(rc * rc)))
        if denom > 1e-12:
            ic_out[t] = float(np.sum(fc * rc)) / denom

    return pd.Series(ic_out, index=factor_df.index, dtype=float)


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
    earnings_forecasts: list[Any] | None = None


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
        earnings_forecasts=spec.earnings_forecasts,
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
    earnings_forecasts: list[Any] | None = None,
    needed_fundamental_fields: set[str] | None = None,
) -> tuple[FactorInputs, pd.DataFrame, pd.DataFrame, pd.DataFrame | None, pd.DataFrame, pd.DataFrame]:
    """Assemble aligned (T x N) panels and strictly causal pre-scoring tradability mask."""
    codes = [it.code for it in items]
    n_codes = len(codes)

    all_dates_set: set[str] = set()
    sym_payloads: list[tuple[int, pd.DataFrame, list[str]]] = []
    for col_idx, it in enumerate(items):
        df = bars_by_code.get(it.code)
        if df is None or df.empty:
            continue
        td_s = df["trade_date"]
        pa_arr = getattr(td_s.array, "_pa_array", None)
        if pa_arr is not None:
            td_list = pa_arr.to_pylist()
        else:
            td_arr = td_s.to_numpy(copy=False)
            if td_arr.dtype.kind == "O" or td_arr.dtype.kind == "U":
                td_list = td_arr.tolist()
            else:
                td_list = td_arr.astype(str).tolist()
        all_dates_set.update(td_list)
        sym_payloads.append((col_idx, df, td_list))

    if not sym_payloads or not all_dates_set:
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

    dates_idx = sorted(str(d) for d in all_dates_set)
    n_dates = len(dates_idx)
    idx_obj = pd.Index(dates_idx, name="trade_date")
    col_obj = pd.Index(codes, name="code")
    date_to_pos = {d: i for i, d in enumerate(dates_idx)}

    open_arr = np.full((n_dates, n_codes), np.nan, dtype=np.float64)
    high_arr = np.full((n_dates, n_codes), np.nan, dtype=np.float64)
    low_arr = np.full((n_dates, n_codes), np.nan, dtype=np.float64)
    close_arr = np.full((n_dates, n_codes), np.nan, dtype=np.float64)
    raw_close_arr = np.full((n_dates, n_codes), np.nan, dtype=np.float64)
    vol_arr = np.zeros((n_dates, n_codes), dtype=np.float64)
    amt_arr = np.zeros((n_dates, n_codes), dtype=np.float64)
    susp_arr = np.zeros((n_dates, n_codes), dtype=bool)

    for col_idx, df, td_list in sym_payloads:
        row_idx = np.fromiter(map(date_to_pos.__getitem__, td_list), dtype=np.intp, count=len(td_list))
        col_pos = {c: i for i, c in enumerate(df.columns)}
        open_arr[row_idx, col_idx] = np.asarray(df._get_column_array(col_pos["adj_open"]), dtype=np.float64)
        high_arr[row_idx, col_idx] = np.asarray(df._get_column_array(col_pos["adj_high"]), dtype=np.float64)
        low_arr[row_idx, col_idx] = np.asarray(df._get_column_array(col_pos["adj_low"]), dtype=np.float64)
        c_vals = np.asarray(df._get_column_array(col_pos["adj_close"]), dtype=np.float64)
        close_arr[row_idx, col_idx] = c_vals
        rc_p = col_pos.get("raw_close")
        if rc_p is not None:
            raw_close_arr[row_idx, col_idx] = np.asarray(df._get_column_array(rc_p), dtype=np.float64)
        else:
            raw_close_arr[row_idx, col_idx] = c_vals
        v_vals = np.asarray(df._get_column_array(col_pos["volume"]), dtype=np.float64)
        vol_arr[row_idx, col_idx] = np.where(np.isnan(v_vals), 0.0, v_vals)
        a_vals = np.asarray(df._get_column_array(col_pos["amount"]), dtype=np.float64)
        amt_arr[row_idx, col_idx] = np.where(np.isnan(a_vals), 0.0, a_vals)
        sp_p = col_pos.get("is_suspended")
        if sp_p is not None:
            s_vals = np.asarray(df._get_column_array(sp_p))
            if s_vals.dtype == bool:
                susp_arr[row_idx, col_idx] = s_vals
            else:
                susp_arr[row_idx, col_idx] = np.nan_to_num(s_vals.astype(np.float64), nan=0.0) != 0.0

    open_ = pd.DataFrame(open_arr, index=idx_obj, columns=col_obj)
    high = pd.DataFrame(high_arr, index=idx_obj, columns=col_obj)
    low = pd.DataFrame(low_arr, index=idx_obj, columns=col_obj)
    close = pd.DataFrame(close_arr, index=idx_obj, columns=col_obj)
    raw_close = pd.DataFrame(raw_close_arr, index=idx_obj, columns=col_obj)
    volume = pd.DataFrame(vol_arr, index=idx_obj, columns=col_obj)
    amount = pd.DataFrame(amt_arr, index=idx_obj, columns=col_obj)
    susp = pd.DataFrame(susp_arr, index=idx_obj, columns=col_obj)

    not_na_close = ~np.isnan(close_arr)
    bar_count_arr = np.cumsum(not_na_close, axis=0)
    bar_count_per_sym = pd.DataFrame(bar_count_arr, index=idx_obj, columns=col_obj)
    min_bars = 20
    vm_arr = not_na_close & (close_arr > 0.0) & (~susp_arr) & (bar_count_arr >= min_bars)

    # Exact vectorized rolling(window=20, min_periods=10).mean() on NaN-free amt_arr
    adv20_arr = np.full((n_dates, n_codes), np.nan, dtype=np.float64)
    if n_dates >= 10:
        cs = np.empty((n_dates + 1, n_codes), dtype=np.float64)
        cs[0] = 0.0
        np.cumsum(amt_arr, axis=0, out=cs[1:])
        hi_init = min(19, n_dates)
        if hi_init > 9:
            denom = np.arange(10, hi_init + 1, dtype=np.float64)[:, None]
            adv20_arr[9:hi_init] = cs[10 : hi_init + 1] / denom
        if n_dates >= 20:
            adv20_arr[19:] = (cs[20:] - cs[:-20]) * 0.05
    log_adv20 = pd.DataFrame(np.log(np.maximum(adv20_arr, 1.0)), index=idx_obj, columns=col_obj)

    # Build optional log(float_mv) panel and apply pre-scoring causal filters
    equity_codes = [it.code for it in items if it.use_market_regime]
    code_to_col_idx = {c: idx for idx, c in enumerate(codes)}
    mv_arr = np.full((n_dates, n_codes), np.nan, dtype=np.float64)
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
            ci = code_to_col_idx[code]
            if use_meta_mv and meta.float_mv > 0.0:
                mv_arr[:, ci] = math.log(max(1.0, float(meta.float_mv)))
                has_any_mv = True
            if block_st and meta.is_st and code not in status_records_by_code:
                vm_arr[:, ci] = False
            if enable_fund_filter and meta.fundamental_risk:
                vm_arr[:, ci] = False
            if meta.delist_date:
                delist_cut = str(meta.delist_date)[:10]
                cut_t = bisect_left(dates_idx, delist_cut)
                if cut_t < n_dates:
                    vm_arr[cut_t:, ci] = False
            if min_list_days > 0 and meta.list_date:
                ldt = _parse_iso_dt(meta.list_date)
                if ldt is not None:
                    ok_from = (ldt + timedelta(days=min_list_days)).isoformat()
                    ok_t = bisect_left(dates_idx, ok_from)
                    if ok_t > 0:
                        vm_arr[:ok_t, ci] = False

    if status_records_by_code and equity_codes:
        block_st = bool(getattr(getattr(config, "strategy", None), "block_st_buy", True))
        for code in equity_codes:
            recs = status_records_by_code.get(code)
            if not recs:
                continue
            ci = code_to_col_idx[code]
            blocked = np.zeros(n_dates, dtype=bool)
            for rec in recs:
                st_type = str(rec.status_type or "").upper()
                eff_from = str(rec.effective_from or "")[:10]
                eff_to = str(rec.effective_to or "9999-12-31")[:10]
                t0 = bisect_left(dates_idx, eff_from)
                # eff_to is inclusive, so find first date > eff_to
                t1 = bisect_left(dates_idx, eff_to + "\xff")
                if t1 <= t0:
                    continue
                if st_type in ("DELISTED", "SUSPENDED") or (st_type == "ST" and block_st):
                    blocked[t0:t1] = True
                elif st_type == "NORMAL":
                    blocked[t0:t1] = False
            if np.any(blocked):
                vm_arr[blocked, ci] = False

    # Apply Point-in-Time universe snapshots if provided (vectorized interval slicing)
    if pit_snapshots and equity_codes:
        snap_dates = sorted(pit_snapshots.keys())
        enable_fund_filter = bool(
            getattr(getattr(config, "universe", None), "enable_fundamental_filter", True)
        )
        block_st = bool(getattr(getattr(config, "strategy", None), "block_st_buy", True))
        eq_col_idx = np.array([code_to_col_idx[c] for c in equity_codes], dtype=np.int64)
        n_snaps = len(snap_dates)
        for s_idx, s_date in enumerate(snap_dates):
            start_t = bisect_left(dates_idx, s_date)
            if start_t >= n_dates:
                break
            end_t = (
                bisect_left(dates_idx, snap_dates[s_idx + 1])
                if (s_idx + 1) < n_snaps
                else n_dates
            )
            if end_t <= start_t:
                continue
            snap_map = pit_snapshots[s_date]
            allow_vec = np.ones(len(equity_codes), dtype=bool)
            mv_vec = np.full(len(equity_codes), np.nan, dtype=float)
            snap_has_mv = False
            for j, code in enumerate(equity_codes):
                row = snap_map.get(code)
                if row is None:
                    allow_vec[j] = False
                    continue
                if block_st and row.is_st:
                    allow_vec[j] = False
                if enable_fund_filter and row.fundamental_risk:
                    allow_vec[j] = False
                if row.float_mv > 0.0:
                    mv_vec[j] = math.log(max(1.0, float(row.float_mv)))
                    snap_has_mv = True
            vm_arr[start_t:end_t, eq_col_idx] &= allow_vec[None, :]
            if snap_has_mv:
                has_any_mv = True
                fin_mv = np.isfinite(mv_vec)
                if np.any(fin_mv):
                    mv_arr[start_t:end_t, eq_col_idx[fin_mv]] = mv_vec[fin_mv][None, :]

    # Cross-sectional liquidity tail filter (only on large equity pools >= 30 symbols)
    if config is not None and len(equity_codes) >= 30:
        uni_cfg = getattr(config, "universe", None)
        liq_pct = float(getattr(uni_cfg, "liquidity_bottom_pct", 0.0)) if uni_cfg else 0.0
        min_amt = float(getattr(uni_cfg, "min_avg_daily_amount", 0.0)) if uni_cfg else 0.0
        eq_col_arr = np.array([code_to_col_idx[c] for c in equity_codes], dtype=np.int64)
        eq_adv_arr = adv20_arr[:, eq_col_arr]
        eq_valid_arr = vm_arr[:, eq_col_arr].copy()
        if min_amt > 0.0:
            has_amt = np.any(np.where(np.isnan(eq_adv_arr), 0.0, eq_adv_arr) > 0.0, axis=1)
            eq_valid_arr &= (~has_amt[:, None]) | (eq_adv_arr >= min_amt)
        if 0.0 < liq_pct < 0.8:
            masked_adv = np.where(eq_valid_arr, eq_adv_arr, np.nan)
            q_cut = pd.DataFrame(masked_adv).quantile(liq_pct, axis=1).to_numpy(dtype=np.float64)
            eq_valid_arr &= np.isnan(q_cut)[:, None] | (eq_adv_arr >= q_cut[:, None])
        vm_arr[:, eq_col_arr] = eq_valid_arr

    fundamentals: dict[str, pd.DataFrame] | None = None
    if pit_financials or corporate_actions_by_code or earnings_forecasts:
        from astock_quant.data.fundamentals import build_pit_fundamental_panels

        fundamentals = build_pit_fundamental_panels(
            pit_financials or [],
            dates=dates_idx,
            codes=codes,
            raw_close=raw_close,
            corporate_actions_by_code=corporate_actions_by_code,
            earnings_forecasts=earnings_forecasts,
            needed_fields=needed_fundamental_fields,
        )
        pit_log_mc = fundamentals.get("log_mkt_cap")
        if pit_log_mc is not None:
            pit_mc_arr = pit_log_mc.to_numpy(dtype=np.float64, copy=False)
            if np.any(np.isfinite(pit_mc_arr)):
                fill_mask = np.isnan(mv_arr) & np.isfinite(pit_mc_arr)
                if np.any(fill_mask):
                    mv_arr[fill_mask] = pit_mc_arr[fill_mask]
                has_any_mv = True
    if (
        config is not None
        and bool(getattr(config.strategy, "enable_pit_financial_risk_mask", False))
        and pit_financials
        and equity_codes
    ):
        from astock_quant.data.fundamentals import build_pit_financial_risk_mask

        list_dates_by_code = {
            c: str(instruments_by_code[c].list_date or "")
            for c in equity_codes
            if instruments_by_code and c in instruments_by_code and instruments_by_code[c].list_date
        }
        risk_mask = build_pit_financial_risk_mask(
            pit_financials,
            dates=dates_idx,
            codes=equity_codes,
            list_dates_by_code=list_dates_by_code,
        )
        eq_col_arr = np.array([code_to_col_idx[c] for c in equity_codes], dtype=np.int64)
        vm_arr[:, eq_col_arr] &= ~risk_mask.to_numpy(dtype=bool, copy=False)

    valid_mask = pd.DataFrame(vm_arr, index=idx_obj, columns=col_obj)
    log_float_mv = pd.DataFrame(mv_arr, index=idx_obj, columns=col_obj) if has_any_mv else None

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
    scoring_mode: str = "alpha_static_pit"
    component_scores: dict[str, pd.DataFrame] = field(default_factory=dict)
    component_labels: dict[str, str] = field(default_factory=dict)
    feature_importance: dict[str, float] = field(default_factory=dict)


def _build_pit_industry_map(
    dates: list[str],
    equity_codes: list[str],
    *,
    instruments_by_code: dict[str, InstrumentMeta] | None = None,
    industry_history: list[dict[str, str]] | None = None,
) -> dict[str, str] | pd.DataFrame:
    """Build static ``dict`` when no PIT history is given, or a causal ``(dates x codes)`` DataFrame.

    For each date ``t`` and code ``c``, selects the latest ``industry_history`` row with
    ``effective_from <= t``, falling back to static ``instruments_by_code[c].industry``.
    """
    static_map: dict[str, str] = {}
    if instruments_by_code:
        for c, meta in instruments_by_code.items():
            if meta.industry:
                static_map[c] = meta.industry
    if not industry_history or not dates or not equity_codes:
        return static_map

    hist_by_code: dict[str, tuple[list[str], list[str]]] = {}
    grouped: dict[str, list[tuple[str, str]]] = {}
    for row in industry_history:
        code = str(row.get("code") or "").strip()
        eff_from = str(row.get("effective_from") or "")[:10]
        ind = str(row.get("industry") or "").strip()
        if code and eff_from and ind:
            grouped.setdefault(code, []).append((eff_from, ind))
    if not grouped:
        return static_map

    for code, pairs in grouped.items():
        pairs.sort(key=lambda x: x[0])
        # Keep the last entry if duplicate effective_from dates exist
        dedup_dates: list[str] = []
        dedup_inds: list[str] = []
        for dt_s, ind_s in pairs:
            if dedup_dates and dedup_dates[-1] == dt_s:
                dedup_inds[-1] = ind_s
            else:
                dedup_dates.append(dt_s)
                dedup_inds.append(ind_s)
        hist_by_code[code] = (dedup_dates, dedup_inds)

    date_strs = [str(d)[:10] for d in dates]
    T = len(date_strs)
    N = len(equity_codes)
    mat = np.empty((T, N), dtype=object)
    for j, code in enumerate(equity_codes):
        fallback = static_map.get(code, "")
        entry = hist_by_code.get(code)
        if entry is None:
            mat[:, j] = fallback
            continue
        eff_dates, eff_inds = entry
        for i, dt_s in enumerate(date_strs):
            pos = bisect_right(eff_dates, dt_s) - 1
            mat[i, j] = eff_inds[pos] if pos >= 0 else fallback
    return pd.DataFrame(mat, index=dates, columns=equity_codes)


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
        scoring_mode: str = "legacy",
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        """Time-series risk-adjusted trend score on [0, 100] for non-regime cross-asset ETFs."""
        dates = list(inputs.close.index)
        if not defensive_codes:
            empty = pd.DataFrame(index=dates, columns=[], dtype=float)
            return empty, {fam: empty.copy() for fam in ALPHA_FAMILIES}

        c_def = inputs.close[defensive_codes]
        sharpe = atomic_panels["sharpe_60d"][defensive_codes].fillna(0.0)
        er60 = atomic_panels["trend_er60"][defensive_codes].fillna(0.0)
        neg_skew = atomic_panels["neg_skew_60d"][defensive_codes].fillna(0.0)

        tq_score = (50.0 + 30.0 * np.tanh(0.8 * sharpe) + 20.0 * np.clip(er60, -1.0, 1.0)).clip(0.0, 100.0)
        ts_score = (50.0 + 35.0 * np.tanh(0.6 * neg_skew)).clip(0.0, 100.0)
        vp_score = pd.DataFrame(50.0, index=dates, columns=defensive_codes, dtype=float)

        if scoring_mode == "trend_ma60":
            ma60_def = c_def.rolling(window=60, min_periods=30).mean()
            above_ma = c_def >= ma60_def
            pb_score = pd.DataFrame(50.0, index=dates, columns=defensive_codes, dtype=float)
            raw_score = (0.70 * tq_score + 0.30 * ts_score).clip(0.0, 100.0)
        else:
            ma20_def = c_def.rolling(window=20, min_periods=12).mean()
            above_ma = c_def >= ma20_def
            rev10 = atomic_panels["rev_10d"][defensive_codes].fillna(0.0)
            pb_score = (50.0 + 30.0 * np.tanh(4.0 * rev10)).clip(0.0, 100.0)
            raw_score = (0.55 * tq_score + 0.25 * ts_score + 0.20 * pb_score).clip(0.0, 100.0)

        gated_score = raw_score.where(above_ma, np.minimum(raw_score, 44.0))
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
        earnings_forecasts: list[Any] | None = None,
        industry_history: list[dict[str, str]] | None = None,
        only_total_scores: bool = False,
    ) -> AlphaPanelOutput:
        requested_mode = scoring_mode or self.config.strategy.scoring_mode
        eff_mode = requested_mode if ALPHA_MODEL_REGISTRY.has(requested_mode) else "alpha_static_pit"
        eff_config = self.config.resolve_effective_config(eff_mode)
        model = ALPHA_MODEL_REGISTRY.create(eff_mode)
        model_spec = model.spec
        active_fams = _active_families(eff_config)

        only_log_mc = (
            "fundamental_quality" not in active_fams
            and not model_spec.needs_all_factors
            and earnings_forecasts is None
        )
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
            earnings_forecasts=earnings_forecasts,
            needed_fundamental_fields={"log_mkt_cap"} if only_log_mc else None,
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
                    str(len(earnings_forecasts) if earnings_forecasts else 0),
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
        code_to_col = {c: i for i, c in enumerate(codes)}
        eq_col_idx = np.array([code_to_col[c] for c in equity_codes], dtype=np.int64)
        def_col_idx = np.array([code_to_col[c] for c in defensive_codes], dtype=np.int64)
        ind_map = _build_pit_industry_map(
            dates,
            equity_codes,
            instruments_by_code=instruments_by_code,
            industry_history=industry_history,
        )

        neutralize_strength = float(getattr(eff_config.strategy, "neutralize_strength", 0.70))
        use_mv_neut = bool(getattr(getattr(eff_config, "universe", None), "use_float_mv_neutralize", True))
        ema_span = max(1, int(getattr(eff_config.strategy, "alpha_ema_span", 5)))
        cal_method = str(
            getattr(eff_config.strategy, "score_calibration", "") or model_spec.calibration_method or "logistic"
        )
        prior_w = _prior_weights(eff_config)

        T_len, N_len = len(dates), len(codes)
        total_scores_arr = np.zeros((T_len, N_len), dtype=np.float64)
        composite_z_arr = np.zeros((T_len, N_len), dtype=np.float64)
        family_z_arrs: dict[str, np.ndarray] = {
            fam: np.zeros((T_len, N_len), dtype=np.float64) for fam in active_fams
        }
        family_scores_arrs: dict[str, np.ndarray] = {
            fam: np.full((T_len, N_len), 50.0, dtype=np.float64) for fam in active_fams
        }
        atomic_z_out: dict[str, pd.DataFrame] = {}
        weights_by_date: dict[str, dict[str, float]] = {dt: dict(prior_w) for dt in dates}
        component_scores: dict[str, pd.DataFrame] = {}
        component_labels: dict[str, str] = dict(FAMILY_LABELS)
        feature_importance: dict[str, float] = {}
        pending_extra_comps: dict[str, pd.DataFrame] = {}

        if equity_codes:
            eq_mask = valid_mask[equity_codes]
            eq_mask_arr = eq_mask.to_numpy(dtype=bool, copy=False)
            eq_adv = log_adv20[equity_codes]
            eq_mv = log_float_mv[equity_codes] if (use_mv_neut and log_float_mv is not None) else None
            eq_close = inputs.close[equity_codes]

            if len(equity_codes) < 3:
                eq_scores, eq_fam_scores = self._score_defensive_etfs(
                    inputs=inputs,
                    defensive_codes=equity_codes,
                    atomic_panels=atomic_raw,
                    ema_span=ema_span,
                    scoring_mode=str(getattr(eff_config.strategy, "defensive_etf_scoring_mode", "legacy") or "legacy"),
                )
                total_scores_arr[:, eq_col_idx] = np.where(eq_mask_arr, eq_scores.to_numpy(dtype=np.float64, copy=False), 0.0)
                for fam in ALPHA_FAMILIES:
                    fs_a = eq_fam_scores[fam].to_numpy(dtype=np.float64, copy=False)
                    family_scores_arrs[fam][:, eq_col_idx] = np.where(eq_mask_arr, fs_a, 50.0)
                    family_z_arrs[fam][:, eq_col_idx] = np.where(eq_mask_arr, (fs_a - 50.0) / 25.0, 0.0)
                composite_z_arr[:, eq_col_idx] = np.where(
                    eq_mask_arr, (eq_scores.to_numpy(dtype=np.float64, copy=False) - 50.0) / 25.0, 0.0
                )
            else:
                eq_atomic_z: dict[str, pd.DataFrame] = {}
                unique_active = {n for names in active_map.values() for n in names}
                norm_targets = set(needed_names) if model_spec.needs_all_factors else unique_active
                fam_neut_cfg = getattr(eff_config.strategy, "family_neutralize_strength", None) or {}
                factor_to_family: dict[str, str] = {}
                for fam, f_names in active_map.items():
                    for f_n in f_names:
                        factor_to_family[f_n] = fam
                neut_groups: dict[float, dict[str, pd.DataFrame]] = {}
                for f_name in sorted(norm_targets):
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
                    eff_neut = round(max(0.0, min(1.0, eff_neut)), 6)
                    neut_groups.setdefault(eff_neut, {})[f_name] = atomic_raw[f_name][equity_codes]

                norm_cache_sig = ""
                cached_norm: dict[str, pd.DataFrame] | None = None
                if dataset_hash and cache_sig:
                    uni_cfg = getattr(eff_config, "universe", None)
                    strat_cfg = getattr(eff_config, "strategy", None)
                    norm_sig_payload = "|".join(
                        [
                            "norm_v1",
                            cache_sig,
                            ",".join(f"{k}:{','.join(sorted(v.keys()))}" for k, v in sorted(neut_groups.items())),
                            f"mv={int(use_mv_neut)}",
                            f"pit={len(pit_snapshots) if pit_snapshots else 0}",
                            f"st={len(security_status_history) if security_status_history else 0}",
                            f"ih={len(industry_history) if industry_history else 0}",
                            f"lp={float(getattr(uni_cfg, 'liquidity_bottom_pct', 0.0)) if uni_cfg else 0.0}",
                            f"ma={float(getattr(uni_cfg, 'min_avg_daily_amount', 0.0)) if uni_cfg else 0.0}",
                            f"ef={int(bool(getattr(uni_cfg, 'enable_fundamental_filter', True))) if uni_cfg else 1}",
                            f"bs={int(bool(getattr(strat_cfg, 'block_st_buy', True))) if strat_cfg else 1}",
                            f"ml={int(getattr(strat_cfg, 'min_listing_days', 0)) if strat_cfg else 0}",
                            f"pfm={int(bool(getattr(strat_cfg, 'enable_pit_financial_risk_mask', False))) if strat_cfg else 0}",
                        ]
                    )
                    norm_cache_sig = hashlib.sha256(norm_sig_payload.encode("utf-8")).hexdigest()[:24]
                    maybe_norm = get_cached_factor_matrix(dataset_hash, norm_cache_sig)
                    expected_norm_names = [fn for gp in neut_groups.values() for fn in gp.keys()]
                    if isinstance(maybe_norm, dict) and all(fn in maybe_norm for fn in expected_norm_names):
                        cached_norm = {fn: maybe_norm[fn] for fn in expected_norm_names}

                if cached_norm is not None:
                    for f_name, norm_panel in cached_norm.items():
                        eq_atomic_z[f_name] = norm_panel
                        if f_name in unique_active:
                            atomic_z_out[f_name] = norm_panel
                else:
                    for eff_neut, group_panels in neut_groups.items():
                        norm_batch = normalize_cross_section_panels_batch(
                            group_panels,
                            valid_mask=eq_mask,
                            log_adv20=eq_adv,
                            log_float_mv=eq_mv,
                            industry_map=ind_map,
                            neutralize_strength=eff_neut,
                        )
                        for f_name, norm_panel in norm_batch.items():
                            eq_atomic_z[f_name] = norm_panel
                            if f_name in unique_active:
                                atomic_z_out[f_name] = norm_panel
                    if dataset_hash and norm_cache_sig and eq_atomic_z:
                        set_cached_factor_matrix(dataset_hash, norm_cache_sig, dict(eq_atomic_z))

                fam_raw_batch: dict[str, pd.DataFrame] = {}
                for fam in active_fams:
                    f_names = active_map[fam]
                    panels = [eq_atomic_z[n] for n in f_names if n in eq_atomic_z]
                    if not panels:
                        fam_raw = pd.DataFrame(0.0, index=dates, columns=equity_codes, dtype=float)
                    else:
                        stacked_arr = np.zeros((T_len, len(equity_codes)), dtype=np.float64)
                        cnt_arr = np.zeros((T_len, len(equity_codes)), dtype=np.float64)
                        for p in panels:
                            pa = p.to_numpy(dtype=np.float64, copy=False)
                            ok = ~np.isnan(pa)
                            stacked_arr += np.where(ok, pa, 0.0)
                            cnt_arr += ok
                        with np.errstate(divide="ignore", invalid="ignore"):
                            fam_raw_arr = np.where(cnt_arr > 0.0, stacked_arr / cnt_arr, np.nan)
                        fam_raw = pd.DataFrame(fam_raw_arr, index=dates, columns=equity_codes)
                    fam_raw_batch[fam] = fam_raw
                eq_family_z = normalize_cross_section_panels_batch(
                    fam_raw_batch,
                    valid_mask=eq_mask,
                    log_adv20=None,
                    industry_map=None,
                    neutralize_strength=0.0,
                )
                for fam, fam_norm in eq_family_z.items():
                    family_z_arrs[fam][:, eq_col_idx] = fam_norm.to_numpy(dtype=np.float64, copy=False)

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
                if model_res.raw_composite_z.index.equals(dates) and list(model_res.raw_composite_z.columns) == equity_codes:
                    eq_comp_raw = model_res.raw_composite_z
                else:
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
                composite_z_arr[:, eq_col_idx] = eq_comp_smooth.to_numpy(dtype=np.float64, copy=False)
                calibrated_eq = ScoreCalibrator.calibrate(
                    eq_comp_smooth,
                    method=cal_method,
                    valid_mask=eq_mask,
                )
                total_scores_arr[:, eq_col_idx] = np.where(
                    eq_mask_arr, calibrated_eq.to_numpy(dtype=np.float64, copy=False), 0.0
                )

                if not only_total_scores:
                    for fam in active_fams:
                        fam_sm = (
                            eq_family_z[fam].ewm(span=ema_span, min_periods=1, adjust=False).mean()
                            if ema_span > 1
                            else eq_family_z[fam]
                        )
                        log_arr = ScoreCalibrator.logistic(fam_sm.fillna(0.0)).to_numpy(dtype=np.float64, copy=False)
                        family_scores_arrs[fam][:, eq_col_idx] = np.where(eq_mask_arr, log_arr, 50.0)

                    for comp_key, comp_z_df in (model_res.component_z or {}).items():
                        if comp_key not in family_scores_arrs:
                            pending_extra_comps[comp_key] = comp_z_df

        if defensive_codes:
            def_scores, def_fam_scores = self._score_defensive_etfs(
                inputs=inputs,
                defensive_codes=defensive_codes,
                atomic_panels=atomic_raw,
                ema_span=ema_span,
                scoring_mode=str(getattr(eff_config.strategy, "defensive_etf_scoring_mode", "legacy") or "legacy"),
            )
            def_mask_arr = valid_mask[defensive_codes].to_numpy(dtype=bool, copy=False)
            def_scores_a = def_scores.to_numpy(dtype=np.float64, copy=False)
            total_scores_arr[:, def_col_idx] = np.where(def_mask_arr, def_scores_a, 0.0)
            for fam in ALPHA_FAMILIES:
                dfs_a = def_fam_scores[fam].to_numpy(dtype=np.float64, copy=False)
                family_scores_arrs[fam][:, def_col_idx] = np.where(def_mask_arr, dfs_a, 50.0)
                family_z_arrs[fam][:, def_col_idx] = np.where(def_mask_arr, (dfs_a - 50.0) / 25.0, 0.0)
            composite_z_arr[:, def_col_idx] = np.where(def_mask_arr, (def_scores_a - 50.0) / 25.0, 0.0)

        total_scores = pd.DataFrame(total_scores_arr, index=dates, columns=codes)
        composite_z = pd.DataFrame(composite_z_arr, index=dates, columns=codes)
        family_z = {fam: pd.DataFrame(arr, index=dates, columns=codes) for fam, arr in family_z_arrs.items()}
        family_scores = {fam: pd.DataFrame(arr, index=dates, columns=codes) for fam, arr in family_scores_arrs.items()}

        if pending_extra_comps:
            for comp_key, comp_z_df in pending_extra_comps.items():
                c_aligned = comp_z_df.reindex(index=dates, columns=equity_codes)
                c_sm = c_aligned.ewm(span=ema_span, min_periods=1, adjust=False).mean() if ema_span > 1 else c_aligned
                full_arr = np.full((T_len, N_len), 50.0, dtype=np.float64)
                full_arr[:, eq_col_idx] = np.where(
                    eq_mask_arr,
                    ScoreCalibrator.logistic(c_sm.fillna(0.0)).to_numpy(dtype=np.float64, copy=False),
                    50.0,
                )
                component_scores[comp_key] = pd.DataFrame(full_arr, index=dates, columns=codes)
            for fam in active_fams:
                if fam not in component_scores:
                    component_scores[fam] = family_scores[fam]
        else:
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
        earnings_forecasts: list[Any] | None = None,
        industry_history: list[dict[str, str]] | None = None,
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
            earnings_forecasts=earnings_forecasts,
            industry_history=industry_history,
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
