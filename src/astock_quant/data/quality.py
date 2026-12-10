from __future__ import annotations

import math
from datetime import datetime

from astock_quant.models import AssetType, DailyBar, DataQualityIssue, DataQualityReport
from astock_quant.storage.db import QuantDB
from astock_quant.core.time_utils import now_cn


def _is_valid_date_str(value: str) -> bool:
    if not value or len(value) != 10:
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def validate_bars_on_ingest(
    bars: list[DailyBar],
    asset_type: AssetType | None = None,
    known_ca_dates: set[str] | None = None,
    *,
    vwap_tolerance: float = 0.02,
    rejected_out: list[tuple[DailyBar, str, str]] | None = None,
) -> tuple[list[DailyBar], list[DataQualityIssue]]:
    """Clean, deduplicate, repair minor OHLC envelope violations, and reject dirty adj_factor / VWAP bars."""
    if not bars:
        return [], []

    issues: list[DataQualityIssue] = []
    dedup: dict[str, DailyBar] = {}
    dropped_count = 0
    ohlc_fixed_count = 0
    null_turnover_count = 0
    jump_dates: list[str] = []
    dirty_reset_dates: list[str] = []
    collapse_dates: list[str] = []
    vwap_mismatch_dates: list[str] = []

    for bar in bars:
        if not _is_valid_date_str(bar.trade_date):
            dropped_count += 1
            continue
        if (
            not math.isfinite(bar.raw_close)
            or not math.isfinite(bar.adj_close)
            or not math.isfinite(bar.adj_factor)
            or bar.raw_close <= 0.0
            or bar.adj_close <= 0.0
            or bar.adj_factor <= 0.0
        ):
            dropped_count += 1
            continue

        raw_open = bar.raw_open if (math.isfinite(bar.raw_open) and bar.raw_open > 0.0) else bar.raw_close
        raw_high = bar.raw_high if (math.isfinite(bar.raw_high) and bar.raw_high > 0.0) else max(raw_open, bar.raw_close)
        raw_low = bar.raw_low if (math.isfinite(bar.raw_low) and bar.raw_low > 0.0) else min(raw_open, bar.raw_close)

        adj_open = bar.adj_open if (math.isfinite(bar.adj_open) and bar.adj_open > 0.0) else raw_open * bar.adj_factor
        adj_high = bar.adj_high if (math.isfinite(bar.adj_high) and bar.adj_high > 0.0) else max(adj_open, bar.adj_close)
        adj_low = bar.adj_low if (math.isfinite(bar.adj_low) and bar.adj_low > 0.0) else min(adj_open, bar.adj_close)

        fixed_raw_high = max(raw_high, raw_open, bar.raw_close)
        fixed_raw_low = min(raw_low, raw_open, bar.raw_close)
        fixed_adj_high = max(adj_high, adj_open, bar.adj_close)
        fixed_adj_low = min(adj_low, adj_open, bar.adj_close)

        if (
            fixed_raw_high != bar.raw_high
            or fixed_raw_low != bar.raw_low
            or raw_open != bar.raw_open
            or fixed_adj_high != bar.adj_high
            or fixed_adj_low != bar.adj_low
            or adj_open != bar.adj_open
        ):
            ohlc_fixed_count += 1

        vol = max(0.0, float(bar.volume)) if math.isfinite(bar.volume) else 0.0
        amt = max(0.0, float(bar.amount)) if math.isfinite(bar.amount) else 0.0
        if bar.turnover_rate is None and asset_type != AssetType.INDEX:
            null_turnover_count += 1

        cleaned = bar.model_copy(
            update={
                "raw_open": raw_open,
                "raw_high": fixed_raw_high,
                "raw_low": fixed_raw_low,
                "adj_open": adj_open,
                "adj_high": fixed_adj_high,
                "adj_low": fixed_adj_low,
                "volume": vol,
                "amount": amt,
                "is_suspended": bool(bar.is_suspended or (vol <= 0.0 and asset_type != AssetType.INDEX)),
            }
        )
        dedup[cleaned.trade_date] = cleaned

    raw_ordered = [dedup[dt] for dt in sorted(dedup.keys())]
    sample_code = raw_ordered[0].code if raw_ordered else (bars[0].code if bars else "")
    ca_dates = known_ca_dates or set()

    # D0-1 / D0-4 / D1-1: reject dirty adj_factor resets, collapses, and VWAP unit mismatches
    ordered: list[DailyBar] = []
    tol = max(0.0, float(vwap_tolerance))
    for bar in raw_ordered:
        if asset_type != AssetType.INDEX:
            if bar.volume > 0.0 and bar.amount > 0.0 and bar.raw_low > 0.0 and bar.raw_high > 0.0:
                vwap = bar.amount / (bar.volume * 100.0)
                if vwap < bar.raw_low * (1.0 - tol) or vwap > bar.raw_high * (1.0 + tol):
                    vwap_mismatch_dates.append(bar.trade_date)
                    if rejected_out is not None:
                        rejected_out.append(
                            (
                                bar,
                                "vwap_unit_mismatch",
                                f"vwap={vwap:.4f} outside [{bar.raw_low*(1.0-tol):.4f}, {bar.raw_high*(1.0+tol):.4f}]",
                            )
                        )
                    continue
            if ordered:
                prev_af = ordered[-1].adj_factor
                cur_af = bar.adj_factor
                if prev_af > 1.01 and abs(cur_af - 1.0) < 1e-6:
                    dirty_reset_dates.append(bar.trade_date)
                    if rejected_out is not None:
                        rejected_out.append((bar, "dirty_adj_factor_reset", f"prev_af={prev_af:.6f}, cur_af={cur_af:.6f}"))
                    continue
                if prev_af > 0.0 and (cur_af / prev_af) < 0.50 and bar.trade_date not in ca_dates:
                    collapse_dates.append(bar.trade_date)
                    if rejected_out is not None:
                        rejected_out.append((bar, "adj_factor_collapse", f"prev_af={prev_af:.6f}, cur_af={cur_af:.6f}"))
                    continue
        ordered.append(bar)

    for idx in range(1, len(ordered)):
        prev_ac = ordered[idx - 1].adj_close
        cur_ac = ordered[idx].adj_close
        if prev_ac > 0.0 and abs(cur_ac / prev_ac - 1.0) > 0.35 and not sample_code.startswith("BJ"):
            jump_dates.append(ordered[idx].trade_date)

    if dirty_reset_dates:
        issues.append(
            DataQualityIssue(
                severity="ERROR",
                code=sample_code,
                category="dirty_adj_factor_reset",
                message=f"拦截 {len(dirty_reset_dates)} 条复权因子异常归 1 的脏 K 线 ({', '.join(dirty_reset_dates[:5])})",
                count=len(dirty_reset_dates),
            )
        )
    if collapse_dates:
        issues.append(
            DataQualityIssue(
                severity="ERROR",
                code=sample_code,
                category="adj_factor_collapse",
                message=f"拦截 {len(collapse_dates)} 条无除权事件但复权因子单日跌幅超 50% 的异常 K 线 ({', '.join(collapse_dates[:5])})",
                count=len(collapse_dates),
            )
        )
    if vwap_mismatch_dates:
        issues.append(
            DataQualityIssue(
                severity="ERROR",
                code=sample_code,
                category="vwap_unit_mismatch",
                message=f"拦截 {len(vwap_mismatch_dates)} 条量额单位异常 (VWAP 越界) K 线 ({', '.join(vwap_mismatch_dates[:5])})",
                count=len(vwap_mismatch_dates),
            )
        )
    if dropped_count > 0:
        issues.append(
            DataQualityIssue(
                severity="WARN",
                code=sample_code,
                category="invalid_bars_dropped",
                message=f"丢弃 {dropped_count} 条无效日期或非正价格 K 线",
                count=dropped_count,
            )
        )
    if ohlc_fixed_count > 0:
        issues.append(
            DataQualityIssue(
                severity="WARN",
                code=sample_code,
                category="ohlc_repaired",
                message=f"自动修正 {ohlc_fixed_count} 条 OHLC 包络异常记录",
                count=ohlc_fixed_count,
            )
        )
    if null_turnover_count > 0 and null_turnover_count == len(ordered):
        issues.append(
            DataQualityIssue(
                severity="INFO",
                code=sample_code,
                category="missing_turnover_rate",
                message="当前数据源未返回换手率 (turnover_rate 全空)",
                count=null_turnover_count,
            )
        )
    if jump_dates:
        issues.append(
            DataQualityIssue(
                severity="WARN",
                code=sample_code,
                category="adj_price_jump",
                message=f"检测到 {len(jump_dates)} 个交易日复权价单日跳变超过 35%（可能为新股首日或复权源切换）",
                count=len(jump_dates),
            )
        )

    return ordered, issues


def check_latest_adj_factor_integrity(
    bars_by_code: dict[str, object],
    as_of_date: str,
    *,
    max_dirty_ratio: float = 0.01,
) -> tuple[bool, float, list[str]]:
    """Pre-decision D0-1 gate: check fraction of symbols on `as_of_date` with adj_factor==1 after >1.01."""
    checked = 0
    dirty_codes: list[str] = []
    target = str(as_of_date)[:10]
    for code, df in bars_by_code.items():
        if df is None or getattr(df, "empty", True) or len(df) < 2:
            continue
        last_dt = str(df.iloc[-1]["trade_date"])[:10]
        if last_dt != target:
            continue
        checked += 1
        cur_af = float(df.iloc[-1]["adj_factor"])
        prior_window = df.iloc[max(0, len(df) - 6) : len(df) - 1]["adj_factor"]
        prev_max_af = float(prior_window.max()) if len(prior_window) > 0 else float(df.iloc[-2]["adj_factor"])
        if prev_max_af > 1.01 and abs(cur_af - 1.0) < 1e-6:
            dirty_codes.append(code)
    if checked == 0:
        return True, 0.0, []
    ratio = len(dirty_codes) / float(checked)
    return ratio <= max_dirty_ratio, ratio, sorted(dirty_codes)


def audit_preclose_readiness(
    db: QuantDB,
    reference_date: str,
    benchmark_code: str = "SH000300",
) -> DataQualityReport:
    """Lightweight fail-closed preclose audit (R0-1): dirty latest adj_factor, calendar freshness, benchmark coverage."""
    checked_at = now_cn().strftime("%Y-%m-%d %H:%M:%S")
    schema_version = db.get_schema_version()
    eff_ref = str(reference_date)[:10]
    issues: list[DataQualityIssue] = []

    with db._conn() as conn:
        agg = conn.execute(
            """
            SELECT COUNT(*) AS total_bars,
                   COUNT(DISTINCT code) AS total_symbols,
                   COALESCE(MAX(trade_date), '') AS max_dt
            FROM daily_bars
            """
        ).fetchone()
        latest_dt_val = str(agg["max_dt"] or "")
        total_bars = int(agg["total_bars"] or 0)
        total_symbols = int(agg["total_symbols"] or 0)

        dirty_latest_af1 = 0
        if latest_dt_val:
            dirty_latest_af1 = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM daily_bars d
                    WHERE d.trade_date = ? AND ABS(d.adj_factor - 1.0) < 1e-6
                      AND EXISTS (
                          SELECT 1 FROM daily_bars p
                          WHERE p.code = d.code AND p.trade_date < d.trade_date AND p.adj_factor > 1.01
                      )
                    """,
                    (latest_dt_val,),
                ).fetchone()[0]
            )
        cal_table_max = conn.execute(
            "SELECT MAX(trade_date) FROM trading_calendar WHERE is_open = 1"
        ).fetchone()[0]
        cal_days_cnt = int(
            conn.execute("SELECT COUNT(*) FROM trading_calendar WHERE is_open = 1").fetchone()[0]
        )
        bench_max = conn.execute(
            "SELECT MAX(trade_date) FROM daily_bars WHERE code = ?",
            (benchmark_code,),
        ).fetchone()[0]

    if dirty_latest_af1 > 0:
        issues.append(
            DataQualityIssue(
                severity="ERROR",
                category="dirty_latest_adj_factor",
                message=f"最新交易日 {latest_dt_val} 存在 {dirty_latest_af1} 条复权因子异常归 1 的脏 K 线",
                count=dirty_latest_af1,
            )
        )
    if cal_table_max and eff_ref and str(cal_table_max) < eff_ref:
        issues.append(
            DataQualityIssue(
                severity="ERROR",
                category="stale_trading_calendar",
                message=f"trading_calendar 最大日期 {cal_table_max} 落后于尾盘日期 {eff_ref}",
                count=1,
            )
        )
    prev_td = db.get_prev_trading_date(eff_ref) if eff_ref else None
    if prev_td and (not bench_max or str(bench_max) < prev_td):
        issues.append(
            DataQualityIssue(
                severity="ERROR",
                code=benchmark_code,
                category="stale_benchmark_preclose",
                message=f"基准 {benchmark_code} 最新日线 {bench_max or '无'} 落后于上一交易日 {prev_td}",
                count=1,
            )
        )

    return DataQualityReport(
        checked_at=checked_at,
        schema_version=schema_version,
        total_symbols=total_symbols,
        total_bars=total_bars,
        latest_trade_date=latest_dt_val,
        null_turnover_count=0,
        zero_amount_count=0,
        bad_ohlc_count=0,
        suspended_count=0,
        corporate_actions_count=0,
        calendar_days_count=cal_days_cnt,
        issues=issues,
    )


def audit_database_quality(
    db: QuantDB,
    codes: list[str] | None = None,
    benchmark_code: str = "SH000300",
) -> DataQualityReport:
    """Audit persisted daily_bars, corporate_actions, and trading_calendar completeness."""
    checked_at = now_cn().strftime("%Y-%m-%d %H:%M:%S")
    schema_version = db.get_schema_version()

    target_codes = list(dict.fromkeys(c for c in (codes or db.list_bar_codes()) if c))
    issues: list[DataQualityIssue] = []

    with db._conn() as conn:
        if target_codes:
            ph = ",".join("?" for _ in target_codes)
            agg = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_bars,
                    COUNT(DISTINCT code) AS total_symbols,
                    COALESCE(MAX(trade_date), '') AS max_dt,
                    SUM(CASE WHEN turnover_rate IS NULL THEN 1 ELSE 0 END) AS null_turn,
                    SUM(CASE WHEN amount <= 0 THEN 1 ELSE 0 END) AS zero_amt,
                    SUM(CASE WHEN raw_high < raw_low OR raw_high < raw_open OR raw_high < raw_close
                             OR raw_low > raw_open OR raw_low > raw_close THEN 1 ELSE 0 END) AS bad_ohlc,
                    SUM(CASE WHEN is_suspended = 1 THEN 1 ELSE 0 END) AS susp_cnt
                FROM daily_bars
                WHERE code IN ({ph})
                """,
                target_codes,
            ).fetchone()
            per_sym_rows = conn.execute(
                f"""
                SELECT code, MIN(trade_date) AS min_dt, MAX(trade_date) AS max_dt,
                       COUNT(*) AS cnt,
                       SUM(CASE WHEN turnover_rate IS NULL THEN 1 ELSE 0 END) AS null_turn,
                       SUM(CASE WHEN amount <= 0 THEN 1 ELSE 0 END) AS zero_amt
                FROM daily_bars
                WHERE code IN ({ph})
                GROUP BY code
                ORDER BY code ASC
                """,
                target_codes,
            ).fetchall()
        else:
            agg = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_bars,
                    COUNT(DISTINCT code) AS total_symbols,
                    COALESCE(MAX(trade_date), '') AS max_dt,
                    SUM(CASE WHEN turnover_rate IS NULL THEN 1 ELSE 0 END) AS null_turn,
                    SUM(CASE WHEN amount <= 0 THEN 1 ELSE 0 END) AS zero_amt,
                    SUM(CASE WHEN raw_high < raw_low OR raw_high < raw_open OR raw_high < raw_close
                             OR raw_low > raw_open OR raw_low > raw_close THEN 1 ELSE 0 END) AS bad_ohlc,
                    SUM(CASE WHEN is_suspended = 1 THEN 1 ELSE 0 END) AS susp_cnt
                FROM daily_bars
                """
            ).fetchone()
            per_sym_rows = conn.execute(
                """
                SELECT code, MIN(trade_date) AS min_dt, MAX(trade_date) AS max_dt,
                       COUNT(*) AS cnt,
                       SUM(CASE WHEN turnover_rate IS NULL THEN 1 ELSE 0 END) AS null_turn,
                       SUM(CASE WHEN amount <= 0 THEN 1 ELSE 0 END) AS zero_amt
                FROM daily_bars
                GROUP BY code
                ORDER BY code ASC
                """
            ).fetchall()

        ca_count = int(conn.execute("SELECT COUNT(*) FROM corporate_actions").fetchone()[0])
        neg_ca_count = int(
            conn.execute("SELECT COUNT(*) FROM corporate_actions WHERE bonus_shares_ratio < 0").fetchone()[0]
        )
        cal_table_max = conn.execute(
            "SELECT MAX(trade_date) FROM trading_calendar WHERE is_open = 1"
        ).fetchone()[0]
        cal_dates = [
            str(r[0])
            for r in conn.execute(
                "SELECT trade_date FROM trading_calendar WHERE is_open = 1 ORDER BY trade_date ASC"
            ).fetchall()
        ]
        if not cal_dates:
            cal_dates = [
                str(r[0])
                for r in conn.execute(
                    "SELECT trade_date FROM daily_bars WHERE code = ? ORDER BY trade_date ASC",
                    (benchmark_code,),
                ).fetchall()
            ]
        adj_drift_syms = int(
            conn.execute(
                "SELECT COUNT(*) FROM (SELECT code FROM daily_bars GROUP BY code HAVING MAX(adj_factor) - MIN(adj_factor) > 0.005)"
            ).fetchone()[0]
        )
        latest_dt_val = str(agg["max_dt"] or "")
        dirty_latest_af1 = 0
        if latest_dt_val:
            dirty_latest_af1 = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM daily_bars d
                    WHERE d.trade_date = ? AND ABS(d.adj_factor - 1.0) < 1e-6
                      AND EXISTS (
                          SELECT 1 FROM daily_bars p
                          WHERE p.code = d.code AND p.trade_date < d.trade_date AND p.adj_factor > 1.01
                      )
                    """,
                    (latest_dt_val,),
                ).fetchone()[0]
            )
        vwap_mismatch_cnt = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM daily_bars
                WHERE code NOT LIKE 'SH000%' AND code NOT LIKE 'SZ399%'
                  AND volume > 0 AND amount > 0 AND raw_low > 0 AND raw_high > 0
                  AND (
                      (amount / (volume * 100.0)) < raw_low * 0.98
                      OR (amount / (volume * 100.0)) > raw_high * 1.02
                  )
                """
            ).fetchone()[0]
        )

    total_bars = int(agg["total_bars"] or 0)
    total_symbols = int(agg["total_symbols"] or 0)
    latest_trade_date = str(agg["max_dt"] or "")
    null_turn = int(agg["null_turn"] or 0)
    zero_amt = int(agg["zero_amt"] or 0)
    bad_ohlc = int(agg["bad_ohlc"] or 0)
    susp_cnt = int(agg["susp_cnt"] or 0)

    if dirty_latest_af1 > 0:
        issues.append(
            DataQualityIssue(
                severity="ERROR",
                category="dirty_latest_adj_factor",
                message=f"最新交易日 {latest_trade_date} 存在 {dirty_latest_af1} 条复权因子异常归 1 的脏 K 线",
                count=dirty_latest_af1,
            )
        )
    if vwap_mismatch_cnt > 0:
        issues.append(
            DataQualityIssue(
                severity="ERROR",
                category="vwap_unit_mismatch",
                message=f"存在 {vwap_mismatch_cnt} 条非指数日线量额单位异常 (VWAP 越界，可能将股误作手)",
                count=vwap_mismatch_cnt,
            )
        )
    if neg_ca_count > 0:
        issues.append(
            DataQualityIssue(
                severity="ERROR",
                category="negative_bonus_ca",
                message=f"corporate_actions 存在 {neg_ca_count} 条负送转异常记录",
                count=neg_ca_count,
            )
        )
    if cal_table_max and latest_trade_date and str(cal_table_max) < latest_trade_date:
        issues.append(
            DataQualityIssue(
                severity="ERROR",
                category="stale_trading_calendar",
                message=f"trading_calendar 最大日期 {cal_table_max} 落后于行情最新日期 {latest_trade_date}",
                count=1,
            )
        )
    if bad_ohlc > 0:
        issues.append(
            DataQualityIssue(
                severity="ERROR",
                category="bad_ohlc",
                message=f"存在 {bad_ohlc} 条 OHLC 价格包络违例记录",
                count=bad_ohlc,
            )
        )
    if total_bars > 0 and null_turn == total_bars:
        issues.append(
            DataQualityIssue(
                severity="WARN",
                category="turnover_all_null",
                message="所有日线记录换手率 (turnover_rate) 均为空，量能分位指标将降级使用成交量",
                count=null_turn,
            )
        )
    elif null_turn > 0:
        issues.append(
            DataQualityIssue(
                severity="INFO",
                category="turnover_partial_null",
                message=f"有 {null_turn} 条日线换手率为空",
                count=null_turn,
            )
        )
    if zero_amt > 0:
        issues.append(
            DataQualityIssue(
                severity="WARN",
                category="zero_amount",
                message=f"存在 {zero_amt} 条成交额 (amount <= 0) 记录",
                count=zero_amt,
            )
        )
    if adj_drift_syms > 0 and ca_count == 0:
        issues.append(
            DataQualityIssue(
                severity="WARN",
                category="corporate_actions_unbackfilled",
                message=f"检测到 {adj_drift_syms} 只标的复权因子发生过变化，但 corporate_actions 表为空（建议执行 backfill）",
                count=adj_drift_syms,
            )
        )
    if not cal_dates:
        issues.append(
            DataQualityIssue(
                severity="WARN",
                category="missing_trading_calendar",
                message="trading_calendar 为空且缺少基准日线，无法核验交易日缺口",
                count=0,
            )
        )

    today_str = now_cn().strftime("%Y-%m-%d")
    elapsed_cal = [d for d in cal_dates if d <= today_str]
    if elapsed_cal:
        bench_latest = elapsed_cal[-1]
        if (
            bench_latest == today_str
            and latest_trade_date
            and latest_trade_date < today_str
            and now_cn().strftime("%H:%M") < "15:15"
        ):
            bench_latest = elapsed_cal[-2] if len(elapsed_cal) >= 2 else latest_trade_date
    else:
        bench_latest = latest_trade_date
    # R2-2: Only emit per-symbol stale_symbol WARN for actively tracked symbols
    # (enabled watchlist, held positions, or benchmark); summarize untracked/historical stale symbols
    # into a single INFO issue to eliminate 2,000+ alert noise.
    tracked_codes: set[str] = {str(benchmark_code)}
    try:
        tracked_codes.update(it.code for it in db.list_watchlist(enabled_only=True))
        tracked_codes.update(db.list_all_held_codes())
    except Exception:
        pass
    untracked_stale_count = 0
    for row in per_sym_rows:
        sym = str(row["code"])
        min_dt = str(row["min_dt"])
        max_dt = str(row["max_dt"])
        cnt = int(row["cnt"])
        if bench_latest and max_dt < bench_latest:
            if sym in tracked_codes or len(tracked_codes) <= 1:
                issues.append(
                    DataQualityIssue(
                        severity="WARN",
                        code=sym,
                        category="stale_symbol",
                        message=f"{sym} 最新日线 {max_dt} 落后基准日 {bench_latest}",
                        count=1,
                    )
                )
            else:
                untracked_stale_count += 1
        if cal_dates:
            expected = sum(1 for d in cal_dates if min_dt <= d <= max_dt)
            missing = expected - cnt
            if missing > 0:
                issues.append(
                    DataQualityIssue(
                        severity="INFO",
                        code=sym,
                        category="missing_trading_days",
                        message=f"{sym} 在 {min_dt}~{max_dt} 期间存在 {missing} 个缺失交易日（可能为停牌或源缺漏）",
                        count=missing,
                    )
                )
    if untracked_stale_count > 0:
        issues.append(
            DataQualityIssue(
                severity="INFO",
                code="",
                category="stale_untracked_symbols",
                message=f"另有 {untracked_stale_count} 只非启用/历史留存标的最新日线落后基准日 {bench_latest}（已归并降噪）",
                count=untracked_stale_count,
            )
        )

    return DataQualityReport(
        checked_at=checked_at,
        schema_version=schema_version,
        total_symbols=total_symbols,
        total_bars=total_bars,
        latest_trade_date=latest_trade_date,
        null_turnover_count=null_turn,
        zero_amount_count=zero_amt,
        bad_ohlc_count=bad_ohlc,
        suspended_count=susp_cnt,
        corporate_actions_count=ca_count,
        calendar_days_count=len(cal_dates),
        issues=issues,
    )
