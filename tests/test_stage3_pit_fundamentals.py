from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from astock_quant.config import load_config
from astock_quant.data.fundamentals import build_pit_fundamental_panels
from astock_quant.models import AssetType, CorporateAction, InstrumentMeta, WatchlistItem
from astock_quant.storage.db import QuantDB
from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION
from astock_quant.strategy.alpha_engine import AlphaEngine
from astock_quant.strategy.factors import FACTOR_REGISTRY


def _biz_dates(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def test_schema_v9_pit_financials_and_industry_history_crud(tmp_path: Path) -> None:
    """Schema v9 creates pit_financials (preserving restatements) & industry_history."""
    db = QuantDB(tmp_path / "stage3.db")
    assert db.get_schema_version() == LATEST_SCHEMA_VERSION >= 9

    rows = [
        {
            "code": "SH600519",
            "report_date": "2024-03-31",
            "announce_date": "2024-04-26",
            "eps": 19.16,
            "bps": 175.0,
            "roe": 0.11,
            "net_profit": 240e8,
            "cfo": 92e8,
            "total_equity": 2200e8,
            "total_shares": 12.56e8,
            "source": "test",
        },
        # Restatement of same report_date with later announce_date must be preserved separately!
        {
            "code": "SH600519",
            "report_date": "2024-03-31",
            "announce_date": "2024-08-15",
            "eps": 19.20,
            "bps": 176.0,
            "roe": 0.111,
            "net_profit": 241e8,
            "cfo": 93e8,
            "total_equity": 2210e8,
            "total_shares": 12.56e8,
            "source": "test_restate",
        },
    ]
    assert db.upsert_pit_financials(rows) == 2
    assert db.count_pit_financials() == 2
    fetched = db.list_pit_financials(codes=["SH600519"])
    assert len(fetched) == 2
    assert [r["announce_date"] for r in fetched] == ["2024-04-26", "2024-08-15"]

    ind_written = db.upsert_industry_history(
        [
            {"code": "SH600519", "effective_from": "2020-01-01", "industry": "食品饮料", "source": "test"},
            {"code": "SH600519", "effective_from": "2023-01-01", "industry": "白酒", "source": "test"},
        ]
    )
    assert ind_written == 2
    hist = db.list_industry_history(codes=["SH600519"])
    assert len(hist) == 2


def test_pit_fundamental_panels_strict_announce_date_causality() -> None:
    """Mutating or adding statements with announce_date > T must never change panels on or before T."""
    dates = _biz_dates(date(2024, 1, 2), 180)
    codes = ["SH600001", "SH600002"]
    raw_close = pd.DataFrame(
        {
            "SH600001": np.linspace(10.0, 12.0, len(dates)),
            "SH600002": np.linspace(20.0, 22.0, len(dates)),
        },
        index=dates,
    )
    base_rows = [
        {
            "code": "SH600001",
            "report_date": "2023-12-31",
            "announce_date": "2024-03-20",
            "net_profit": 10e8,
            "cfo": 12e8,
            "total_equity": 50e8,
            "total_shares": 5e8,
        },
        {
            "code": "SH600002",
            "report_date": "2023-12-31",
            "announce_date": "2024-03-25",
            "net_profit": 20e8,
            "cfo": 15e8,
            "total_equity": 100e8,
            "total_shares": 10e8,
        },
    ]
    future_rows = [
        *base_rows,
        {
            "code": "SH600001",
            "report_date": "2024-06-30",
            "announce_date": "2024-08-20",
            "net_profit": 999e8,
            "cfo": 999e8,
            "total_equity": 60e8,
            "total_shares": 5e8,
        },
    ]
    cas = {
        "SH600001": [
            CorporateAction(
                code="SH600001",
                ex_date="2024-05-15",
                cash_dividend_per_share=0.5,
                bonus_shares_ratio=0.0,
            )
        ]
    }
    p_base = build_pit_fundamental_panels(base_rows, dates=dates, codes=codes, raw_close=raw_close, corporate_actions_by_code=cas)
    p_fut = build_pit_fundamental_panels(future_rows, dates=dates, codes=codes, raw_close=raw_close, corporate_actions_by_code=cas)

    # Before 2024-03-20, SH600001 must be NaN (no lookahead into 2023-12-31 report before filing!)
    assert pd.isna(p_base["roe_ttm"].loc["2024-03-19", "SH600001"])
    assert p_base["roe_ttm"].loc["2024-03-20", "SH600001"] == pytest.approx(0.20, abs=1e-6)
    assert p_base["cfo_to_ni_ttm"].loc["2024-03-20", "SH600001"] == pytest.approx(1.20, abs=1e-6)

    # Dividend yield activates strictly on ex_date >= 2024-05-15
    assert pd.isna(p_base["div_yield_ttm"].loc["2024-05-14", "SH600001"])
    assert p_base["div_yield_ttm"].loc["2024-05-15", "SH600001"] > 0.0

    # Mutating future 2024-08-20 filing must produce byte-identical panels for all dates < 2024-08-20
    pre_dates = [d for d in dates if d < "2024-08-20"]
    for key in ("roe_ttm", "delta_roe_yoy", "cfo_to_ni_ttm", "ep_ttm", "div_yield_ttm", "log_mkt_cap"):
        pd.testing.assert_frame_equal(p_base[key].loc[pre_dates], p_fut[key].loc[pre_dates])


def test_alpha_engine_fifth_family_and_backward_compat() -> None:
    """When fundamental_quality weight == 0.0, scores match legacy 4-family exactly; > 0 enables 5th family & MV neut."""
    for name in ("roe_ttm", "delta_roe_yoy", "cfo_to_ni_ttm", "ep_ttm", "div_yield_ttm"):
        assert FACTOR_REGISTRY.has(name)

    rng = np.random.default_rng(11)
    dates = _biz_dates(date(2024, 1, 2), 140)
    n_stocks = 15
    items: list[WatchlistItem] = []
    bars_by_code: dict[str, pd.DataFrame] = {}
    insts: dict[str, InstrumentMeta] = {}
    pit_rows: list[dict[str, object]] = []
    inds = ["电子", "医药", "银行"]

    for i in range(n_stocks):
        code = f"SH60{i:04d}"
        items.append(WatchlistItem(code=code, name=f"股票{i}", asset_type=AssetType.STOCK))
        insts[code] = InstrumentMeta(code=code, name=f"股票{i}", asset_type=AssetType.STOCK, industry=inds[i % 3])
        c = 15.0 + i
        closes = [c]
        for _ in range(1, len(dates)):
            closes.append(max(2.0, closes[-1] * (1.0 + float(rng.normal(0.0005, 0.018)))))
        bars_by_code[code] = pd.DataFrame(
            [
                {
                    "code": code,
                    "trade_date": dt,
                    "raw_open": p * 0.995,
                    "raw_high": p * 1.015,
                    "raw_low": p * 0.985,
                    "raw_close": p,
                    "adj_open": p * 0.995,
                    "adj_high": p * 1.015,
                    "adj_low": p * 0.985,
                    "adj_close": p,
                    "volume": 1e6,
                    "amount": p * 1e6,
                    "is_suspended": False,
                }
                for dt, p in zip(dates, closes)
            ]
        )
        pit_rows.append(
            {
                "code": code,
                "report_date": "2023-12-31",
                "announce_date": "2024-02-01",
                "net_profit": float((i + 1) * 2e8),
                "cfo": float((i + 1) * 2.5e8),
                "total_equity": float((i + 2) * 15e8),
                "total_shares": float((i + 1) * 1e8),
            }
        )

    # 1. Backward compatibility: fundamental_quality == 0 and use_float_mv_neutralize == False -> identical with/without pit_financials
    cfg_base = load_config()
    cfg_base.strategy.scoring_mode = "alpha_static_pit"
    cfg_base.strategy.model_overrides = {
        "alpha_static_pit": {
            "universe": {"use_float_mv_neutralize": False},
            "weights": {
                "trend_quality": 0.20,
                "tail_stability": 0.30,
                "volume_price_alpha": 0.35,
                "pullback_control": 0.15,
                "fundamental_quality": 0.0,
            },
        }
    }
    p0 = AlphaEngine(cfg_base).compute_panel_scores(items, bars_by_code, instruments_by_code=insts)
    p1 = AlphaEngine(cfg_base).compute_panel_scores(
        items, bars_by_code, instruments_by_code=insts, pit_financials=pit_rows
    )
    assert "fundamental_quality" not in p0.family_scores
    pd.testing.assert_frame_equal(p0.total_scores, p1.total_scores)

    # 2. Enabling 5th family + real PIT log_mkt_cap neutralization changes scores and populates fundamental_quality
    cfg_s3 = load_config()
    cfg_s3.strategy.scoring_mode = "alpha_static_pit"
    p_s3 = AlphaEngine(cfg_s3).compute_panel_scores(
        items, bars_by_code, instruments_by_code=insts, pit_financials=pit_rows
    )
    assert "fundamental_quality" in p_s3.family_scores
    assert "fundamental_quality" in p_s3.weights_by_date[dates[-1]]
    assert not np.allclose(p0.total_scores.iloc[-1].to_numpy(), p_s3.total_scores.iloc[-1].to_numpy())


def test_alpha_static_pit_plugin_registration_and_isolation():
    from astock_quant.strategy.models import ALPHA_MODEL_REGISTRY, bootstrap_strategies

    bootstrap_strategies()
    assert ALPHA_MODEL_REGISTRY.has("alpha_static_pit")
    spec = ALPHA_MODEL_REGISTRY.get_spec("alpha_static_pit")
    assert spec.supports_factor_lab is True
    assert "alpha_static_pit" in ALPHA_MODEL_REGISTRY.all_names(factor_lab_only=True)

    # Default config now points to alpha_static_pit while raw base weights remain unmutated until resolved
    base_cfg = load_config()
    assert base_cfg.strategy.scoring_mode == "alpha_static_pit"
    assert base_cfg.universe.use_float_mv_neutralize is False
    assert float(base_cfg.strategy.weights.fundamental_quality) == 0.0

    # Resolving alpha_static_pit applies S3-Fund20-F3 overrides without mutating base_cfg
    pit_cfg = base_cfg.resolve_effective_config("alpha_static_pit")
    assert pit_cfg.strategy.scoring_mode == "alpha_static_pit"
    assert pit_cfg.universe.use_float_mv_neutralize is True
    assert pit_cfg.strategy.weights.fundamental_quality == pytest.approx(0.20)
    assert pit_cfg.strategy.weights.trend_quality == pytest.approx(0.16)
    assert pit_cfg.strategy.weights.tail_stability == pytest.approx(0.20)
    assert pit_cfg.strategy.weights.volume_price_alpha == pytest.approx(0.30)
    assert pit_cfg.strategy.weights.pullback_control == pytest.approx(0.14)
    assert "neg_idio_vol60" in pit_cfg.strategy.active_factors["tail_stability"]
    assert pit_cfg.strategy.active_factors["fundamental_quality"] == [
        "cfo_to_ni_ttm",
        "ep_ttm",
        "div_yield_ttm",
    ]
    # Base config remains completely unmutated
    assert base_cfg.universe.use_float_mv_neutralize is False
    assert float(base_cfg.strategy.weights.fundamental_quality) == 0.0
    assert "neg_idio_vol60" not in base_cfg.strategy.active_factors["tail_stability"]


def test_build_pit_industry_map_is_strictly_causal_and_falls_back() -> None:
    from astock_quant.models import AssetType, InstrumentMeta
    from astock_quant.strategy.alpha_engine import _build_pit_industry_map

    dates = ["2024-01-01", "2024-06-01", "2024-12-01"]
    codes = ["600000.SH", "000001.SZ", "600036.SH"]
    instruments = {
        "600000.SH": InstrumentMeta(code="600000.SH", name="浦发", asset_type=AssetType.STOCK, industry="银行"),
        "000001.SZ": InstrumentMeta(code="000001.SZ", name="平安", asset_type=AssetType.STOCK, industry="非银金融"),
    }
    history = [
        {"code": "600000.SH", "effective_from": "2024-05-01", "industry": "计算机"},
        {"code": "600000.SH", "effective_from": "2024-10-01", "industry": "银行"},
        {"code": "600036.SH", "effective_from": "2024-06-01", "industry": "银行"},
    ]

    mat = _build_pit_industry_map(
        dates,
        codes,
        instruments_by_code=instruments,
        industry_history=history,
    )
    assert isinstance(mat, pd.DataFrame)
    # 2024-01-01: no history yet -> falls back to static instruments_by_code (or "" for missing)
    assert mat.loc["2024-01-01", "600000.SH"] == "银行"
    assert mat.loc["2024-01-01", "600036.SH"] == ""
    # 2024-06-01: 600000.SH uses 2024-05-01 ("计算机"), ignores future 2024-10-01 ("银行")
    assert mat.loc["2024-06-01", "600000.SH"] == "计算机"
    assert mat.loc["2024-06-01", "600036.SH"] == "银行"
    # 2024-12-01: 600000.SH switches to 2024-10-01 ("银行"); 000001.SZ always falls back to "非银金融"
    assert mat.loc["2024-12-01", "600000.SH"] == "银行"
    assert mat.loc["2024-12-01", "000001.SZ"] == "非银金融"


def test_normalize_cross_section_panels_supports_pit_industry_matrix() -> None:
    from astock_quant.strategy.factors.registry import normalize_cross_section_panels_batch

    dates = ["2024-01-02", "2024-01-03"]
    cols = [f"6000{i:02d}.SH" for i in range(12)]
    raw_df = pd.DataFrame(
        [list(range(12)), list(range(12))],
        index=dates,
        columns=cols,
        dtype=float,
    )
    valid_mask = pd.DataFrame(True, index=dates, columns=cols)
    log_mv = pd.DataFrame(20.0, index=dates, columns=cols)

    # On day 0, split 6/6; on day 1, split 5/7 so industry group means differ
    ind_df = pd.DataFrame(
        [
            ["银行"] * 6 + ["医药"] * 6,
            ["银行"] * 5 + ["医药"] * 7,
        ],
        index=dates,
        columns=cols,
    )
    out = normalize_cross_section_panels_batch(
        {"f1": raw_df, "f2": raw_df * 2.0},
        valid_mask=valid_mask,
        log_float_mv=log_mv,
        industry_map=ind_df,
        neutralize_strength=1.0,
    )
    assert not out["f1"].isna().all().all()
    # Day 0 and Day 1 have identical raw values but swapped industries, so neutralization must differ
    assert not np.allclose(out["f1"].iloc[0].to_numpy(), out["f1"].iloc[1].to_numpy())
