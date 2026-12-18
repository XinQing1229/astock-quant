from __future__ import annotations

import os
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

import httpx

from astock_quant.config import PROJECT_ROOT
from astock_quant.core.utils import safe_float as _safe_float
from astock_quant.data.corporate_actions import apply_multiplicative_adjustment
from astock_quant.data.symbol import (
    calc_limit_prices,
    default_limit_pct,
    normalize_code,
    to_hithink_code,
)
from astock_quant.models import AssetType, CorporateAction, DailyBar, RealtimeQuote, WatchlistItem

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)

_CST_TZ = timezone(timedelta(hours=8))


def _read_dotenv_var(key: str, env_path: Path | None = None) -> str:
    """Read a single variable from project .env without external dependencies."""
    path = env_path or (PROJECT_ROOT / ".env")
    if not path.is_file():
        return ""
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip().strip("'").strip('"')
    except OSError:
        return ""
    return ""


def resolve_hithink_api_key(explicit_key: str = "", *, allow_dotenv: bool = True) -> str:
    """Resolve Hithink Financial-API key from explicit config -> env -> project .env."""
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()
    env_val = os.getenv("HITHINK_FINANCE_API_KEY")
    if env_val is not None:
        return env_val.strip()
    if allow_dotenv and not os.getenv("PYTEST_CURRENT_TEST"):
        return _read_dotenv_var("HITHINK_FINANCE_API_KEY")
    return ""


def _ms_to_cst_date_time(ms: Any) -> tuple[str, str] | None:
    val = _safe_float(ms, 0.0)
    if val <= 0.0:
        return None
    try:
        dt = datetime.fromtimestamp(val / 1000.0, tz=_CST_TZ)
    except (OSError, OverflowError, ValueError):
        return None
    # Hithink snapshot timestamp reflects server clock on weekends; roll back to Friday close.
    if dt.weekday() == 5:
        dt = dt - timedelta(days=1)
        return dt.strftime("%Y-%m-%d"), "15:00:00"
    if dt.weekday() == 6:
        dt = dt - timedelta(days=2)
        return dt.strftime("%Y-%m-%d"), "15:00:00"
    return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M:%S")


def _ths_to_norm_code(thscode: Any, *, is_index: bool = False) -> str | None:
    s = str(thscode or "").strip().upper()
    if "." not in s:
        return None
    ticker, exch = s.split(".", 1)
    if exch in ("SH", "SZ", "BJ") and len(ticker) == 6 and ticker.isdigit():
        return f"{exch}{ticker}"
    try:
        return normalize_code(s, is_index=is_index)
    except ValueError:
        return None


class HithinkProvider:
    """Official Tonghuashun (HiThink) Financial-API provider.

    Uses Market Dumps Parquet (with local disk + in-memory TTL cache) for A-share stock
    daily bars and corporate actions, and REST snapshot endpoints for stock & index quotes.
    ETFs are intentionally skipped so CompositeMarketProvider falls through to Tencent/AKShare
    (preserving ETF daily bars and IOPV/premium_rate).
    """

    name = "hithink"

    def __init__(
        self,
        api_key: str = "",
        base_url: str = "https://fuyao.aicubes.cn",
        timeout_sec: float = 15.0,
        request_delay_sec: float = 0.0,
        cache_dir: str | Path = "data/cache/hithink",
        cache_ttl_sec: int = 14400,
        intraday_10d_ttl_sec: int = 300,
        finalized_cutoff_cst: tuple[int, int] = (15, 30),
        preopen_cutoff_cst: tuple[int, int] = (9, 0),
        now_fn: Callable[[], datetime] | None = None,
        client: httpx.Client | None = None,
        allow_dotenv: bool = True,
    ) -> None:
        self.api_key = resolve_hithink_api_key(api_key, allow_dotenv=allow_dotenv)
        self.base_url = (base_url or "https://fuyao.aicubes.cn").rstrip("/")
        self.timeout_sec = max(5.0, float(timeout_sec))
        self.request_delay_sec = max(0.0, float(request_delay_sec))
        p = Path(cache_dir)
        self.cache_dir = p if p.is_absolute() else (PROJECT_ROOT / p)
        self.cache_ttl_sec = max(60, int(cache_ttl_sec))
        self.intraday_10d_ttl_sec = max(30, min(self.cache_ttl_sec, int(intraday_10d_ttl_sec)))
        self.finalized_cutoff_cst = finalized_cutoff_cst
        self.preopen_cutoff_cst = preopen_cutoff_cst
        self._custom_now_fn = now_fn is not None
        self._now_fn: Callable[[], datetime] = now_fn or (lambda: datetime.now(_CST_TZ))
        self._external_client = client
        self._owned_client: httpx.Client | None = None
        self._client_lock = threading.Lock()
        self._dump_lock = threading.Lock()

        self._daily_10d_by_code: dict[str, list[DailyBar]] | None = None
        self._daily_10d_min_date: str | None = None
        self._daily_10d_loaded_at: float = 0.0

        self._daily_full_by_code: dict[str, list[DailyBar]] | None = None
        self._daily_full_loaded_at: float = 0.0

        self._ca_by_code: dict[str, list[CorporateAction]] | None = None
        self._ca_loaded_at: float = 0.0

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    def _auth_headers(self) -> dict[str, str]:
        return {
            "X-api-key": self.api_key,
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/json",
        }

    def _get_client(self) -> httpx.Client:
        if self._external_client is not None:
            return self._external_client
        with self._client_lock:
            if self._owned_client is None or self._owned_client.is_closed:
                self._owned_client = httpx.Client(
                    timeout=self.timeout_sec,
                    follow_redirects=True,
                )
            return self._owned_client

    def close(self) -> None:
        with self._client_lock:
            if self._owned_client is not None and not self._owned_client.is_closed:
                self._owned_client.close()
                self._owned_client = None

    def __del__(self) -> None:
        try:
            self.close()
        except (OSError, RuntimeError):
            pass

    def _now_cst(self) -> datetime:
        dt = self._now_fn()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=_CST_TZ)
        return dt.astimezone(_CST_TZ)

    def _is_dump_fresh(self, kind: Literal["10d", "full", "ca"], loaded_wall_ts: float) -> bool:
        """Tiered freshness policy separating finalized historical dumps from intraday dumps.

        - `full` (`daily_k_full.parquet`): expires on CST calendar day rollover.
        - `10d` (`daily_k_10d.parquet`): short intraday TTL before finalized cutoff (15:30 CST);
          forces a refresh once after 15:30 CST if cached earlier that day, then stays fresh for the day.
        - `ca` (`adjustment_factors.parquet`): forces refresh across pre-open (09:00 CST) and
          post-close (15:30 CST) boundaries, and expires on CST calendar day rollover.
        """
        if loaded_wall_ts <= 0.0:
            return False
        now_cst = self._now_cst()
        loaded_cst = datetime.fromtimestamp(loaded_wall_ts, tz=_CST_TZ)
        if loaded_cst.date() != now_cst.date():
            return False

        age = (now_cst - loaded_cst).total_seconds()
        if age < 0.0:
            age = 0.0

        if kind == "full":
            return True

        fin_h, fin_m = self.finalized_cutoff_cst
        finalized_dt = now_cst.replace(hour=fin_h, minute=fin_m, second=0, microsecond=0)

        if kind == "10d":
            if now_cst >= finalized_dt:
                return loaded_cst >= finalized_dt
            return age < self.intraday_10d_ttl_sec

        # kind == "ca"
        pre_h, pre_m = self.preopen_cutoff_cst
        preopen_dt = now_cst.replace(hour=pre_h, minute=pre_m, second=0, microsecond=0)
        if now_cst >= finalized_dt:
            return loaded_cst >= finalized_dt
        if now_cst >= preopen_dt:
            return loaded_cst >= preopen_dt and age < self.cache_ttl_sec
        return age < self.cache_ttl_sec

    def _is_fresh(self, loaded_at: float, kind: Literal["10d", "full", "ca"] = "10d") -> bool:
        return self._is_dump_fresh(kind, loaded_at)

    def _is_file_fresh(self, path: Path, kind: Literal["10d", "full", "ca"] = "10d") -> bool:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        return self._is_dump_fresh(kind, path.stat().st_mtime)

    def _download_dump_parquet(
        self,
        endpoint: str,
        filename: str,
        *,
        kind: Literal["10d", "full", "ca"] = "10d",
    ) -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        target = self.cache_dir / filename
        if self._is_file_fresh(target, kind=kind):
            return target

        client = self._get_client()
        sign_resp = client.get(f"{self.base_url}{endpoint}", headers=self._auth_headers())
        if sign_resp.status_code == 429:
            raise RuntimeError("Hithink API 限流 (HTTP 429)")
        sign_resp.raise_for_status()
        payload = sign_resp.json()
        if not isinstance(payload, dict) or payload.get("code") != 0:
            raise RuntimeError(
                f"Hithink dump sign failed ({endpoint}): code={payload.get('code') if isinstance(payload, dict) else 'invalid'} "
                f"msg={payload.get('message') if isinstance(payload, dict) else ''}"
            )
        presigned_url = str((payload.get("data") or {}).get("presigned_url") or "").strip()
        if not presigned_url:
            raise RuntimeError(f"Hithink dump missing presigned_url ({endpoint})")

        fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=str(self.cache_dir))
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            max_attempts = 4
            downloaded = 0
            expected_total: int | None = None
            last_exc: Exception | None = None
            for attempt in range(1, max_attempts + 1):
                req_headers: dict[str, str] = {}
                mode = "wb"
                if downloaded > 0:
                    req_headers["Range"] = f"bytes={downloaded}-"
                    mode = "ab"
                try:
                    with client.stream(
                        "GET",
                        presigned_url,
                        headers=req_headers,
                        timeout=max(60.0, self.timeout_sec * 4.0),
                    ) as dl_resp:
                        if downloaded > 0 and dl_resp.status_code == 200:
                            # Server ignored Range header; restart from byte 0
                            downloaded = 0
                            mode = "wb"
                        dl_resp.raise_for_status()
                        if expected_total is None:
                            cl = dl_resp.headers.get("content-length")
                            if cl and cl.isdigit():
                                expected_total = int(cl) + (downloaded if dl_resp.status_code == 206 else 0)
                        with tmp_path.open(mode) as fh:
                            for chunk in dl_resp.iter_bytes(1024 * 1024):
                                fh.write(chunk)
                                downloaded += len(chunk)
                    if expected_total is None or downloaded >= expected_total:
                        last_exc = None
                        break
                    last_exc = RuntimeError(
                        f"Incomplete dump download ({filename}): {downloaded}/{expected_total} bytes"
                    )
                except Exception as exc:
                    last_exc = exc
                    if attempt >= max_attempts:
                        raise
                    time.sleep(min(3.0, 0.5 * attempt))
            if last_exc is not None:
                raise last_exc
            os.replace(tmp_path, target)
            if self._custom_now_fn:
                ts = self._now_cst().timestamp()
                os.utime(target, (ts, ts))
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return target

    def _parse_daily_parquet(self, parquet_path: Path) -> tuple[dict[str, list[DailyBar]], str | None]:
        import pandas as pd

        df = pd.read_parquet(parquet_path)
        if df.empty:
            return {}, None
        by_code: dict[str, list[DailyBar]] = {}
        min_date: str | None = None

        dt_series = (
            pd.to_datetime(df["date_ms"], unit="ms", utc=True)
            .dt.tz_convert(_CST_TZ)
            .dt.strftime("%Y-%m-%d")
        )
        for thscode, td, o, h, l, c, vol, amt in zip(
            df["thscode"].tolist(),
            dt_series.tolist(),
            df["open_price"].tolist(),
            df["high_price"].tolist(),
            df["low_price"].tolist(),
            df["close_price"].tolist(),
            df["volume"].tolist(),
            df["turnover"].tolist(),
        ):
            norm_code = _ths_to_norm_code(thscode, is_index=False)
            if not norm_code or not td:
                continue
            raw_close = _safe_float(c, 0.0)
            if raw_close <= 0.0:
                continue
            raw_open = _safe_float(o, 0.0) or raw_close
            raw_high = _safe_float(h, 0.0) or max(raw_open, raw_close)
            raw_low = _safe_float(l, 0.0) or min(raw_open, raw_close)
            volume_lots = max(0.0, _safe_float(vol, 0.0) / 100.0)
            amount_rmb = max(0.0, _safe_float(amt, 0.0))
            if min_date is None or td < min_date:
                min_date = td
            by_code.setdefault(norm_code, []).append(
                DailyBar(
                    code=norm_code,
                    trade_date=td,
                    raw_open=raw_open,
                    raw_high=raw_high,
                    raw_low=raw_low,
                    raw_close=raw_close,
                    adj_open=raw_open,
                    adj_high=raw_high,
                    adj_low=raw_low,
                    adj_close=raw_close,
                    adj_factor=1.0,
                    volume=volume_lots,
                    amount=amount_rmb,
                    turnover_rate=None,
                    is_suspended=(volume_lots <= 0.0),
                    source=self.name,
                )
            )
        for bars in by_code.values():
            bars.sort(key=lambda b: b.trade_date)
        return by_code, min_date

    def _ensure_daily_10d(self) -> tuple[dict[str, list[DailyBar]], str | None]:
        with self._dump_lock:
            if self._daily_10d_by_code is not None and self._is_fresh(self._daily_10d_loaded_at, kind="10d"):
                return self._daily_10d_by_code, self._daily_10d_min_date
            path = self._download_dump_parquet(
                "/api/dump/market-dumps/daily-k-10d/download-url",
                "daily_k_10d.parquet",
                kind="10d",
            )
            by_code, min_date = self._parse_daily_parquet(path)
            self._daily_10d_by_code = by_code
            self._daily_10d_min_date = min_date
            self._daily_10d_loaded_at = self._now_cst().timestamp()
            return by_code, min_date

    def _ensure_daily_full(self) -> dict[str, list[DailyBar]]:
        with self._dump_lock:
            if self._daily_full_by_code is not None and self._is_fresh(self._daily_full_loaded_at, kind="full"):
                return self._daily_full_by_code
            path = self._download_dump_parquet(
                "/api/dump/market-dumps/daily-k/download-url",
                "daily_k_full.parquet",
                kind="full",
            )
            by_code, _ = self._parse_daily_parquet(path)
            self._daily_full_by_code = by_code
            self._daily_full_loaded_at = self._now_cst().timestamp()
            return by_code

    def _ensure_corporate_actions(self) -> dict[str, list[CorporateAction]]:
        with self._dump_lock:
            if self._ca_by_code is not None and self._is_fresh(self._ca_loaded_at, kind="ca"):
                return self._ca_by_code
            path = self._download_dump_parquet(
                "/api/dump/market-dumps/adjustment-factors/download-url",
                "adjustment_factors.parquet",
                kind="ca",
            )
            import pandas as pd

            df = pd.read_parquet(path)
            grouped: dict[tuple[str, str], tuple[float, float]] = {}
            if not df.empty:
                dt_series = (
                    pd.to_datetime(df["ex_date_ms"], unit="ms", utc=True)
                    .dt.tz_convert(_CST_TZ)
                    .dt.strftime("%Y-%m-%d")
                )
                div_col = df["dividend_per_share"].tolist() if "dividend_per_share" in df.columns else [0.0] * len(df)
                bon_col = df["per_share_bonus"].tolist() if "per_share_bonus" in df.columns else [0.0] * len(df)
                for thscode, ex_dt, div_v, bon_v in zip(df["thscode"].tolist(), dt_series.tolist(), div_col, bon_col):
                    norm_code = _ths_to_norm_code(thscode, is_index=False)
                    if not norm_code or not ex_dt:
                        continue
                    cash_ps = max(0.0, _safe_float(div_v, 0.0))
                    bonus_ratio = max(0.0, _safe_float(bon_v, 0.0))
                    if cash_ps <= 0.0 and bonus_ratio <= 0.0:
                        continue
                    prev_c, prev_b = grouped.get((norm_code, ex_dt), (0.0, 0.0))
                    grouped[(norm_code, ex_dt)] = (round(prev_c + cash_ps, 6), round(prev_b + bonus_ratio, 6))

            by_code: dict[str, list[CorporateAction]] = {}
            for (norm_code, ex_dt), (cash_ps, bonus_ratio) in sorted(grouped.items()):
                by_code.setdefault(norm_code, []).append(
                    CorporateAction(
                        code=norm_code,
                        ex_date=ex_dt,
                        cash_dividend_per_share=cash_ps,
                        bonus_shares_ratio=bonus_ratio,
                        source="provider",
                        note=f"同花顺官方分红送转: 派息 {cash_ps:.4f} 元/股, 送转 {bonus_ratio:.4f}",
                    )
                )
            self._ca_by_code = by_code
            self._ca_loaded_at = self._now_cst().timestamp()
            return by_code

    def fetch_corporate_actions(
        self,
        code: str,
        asset_type: AssetType,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[CorporateAction]:
        if not self.is_configured or asset_type != AssetType.STOCK:
            return []
        norm_code = normalize_code(code, is_index=False)
        all_ca = self._ensure_corporate_actions().get(norm_code, [])
        return [
            act
            for act in all_ca
            if (not start_date or act.ex_date >= start_date)
            and (not end_date or act.ex_date <= end_date)
        ]

    def fetch_history(
        self,
        code: str,
        asset_type: AssetType,
        start_date: str,
        end_date: str,
        *,
        raw_only: bool = False,
    ) -> list[DailyBar]:
        if not self.is_configured:
            return []
        if asset_type != AssetType.STOCK:
            return []

        norm_code = normalize_code(code, is_index=False)
        bars_10d, min_10d = self._ensure_daily_10d()
        if min_10d is not None and start_date >= min_10d:
            src_bars = bars_10d.get(norm_code, [])
        else:
            bars_full = self._ensure_daily_full()
            src_bars = bars_full.get(norm_code, [])
            extra_10d = bars_10d.get(norm_code, [])
            if extra_10d:
                merged = {b.trade_date: b for b in src_bars}
                for b in extra_10d:
                    merged[b.trade_date] = b
                src_bars = [merged[d] for d in sorted(merged.keys())]

        filtered = [b for b in src_bars if start_date <= b.trade_date <= end_date]
        if not filtered:
            return []
        if raw_only:
            return [b.model_copy() for b in filtered]

        cas = self._ensure_corporate_actions().get(norm_code, [])
        return apply_multiplicative_adjustment([b.model_copy() for b in filtered], cas)

    def _fetch_snapshot_group(
        self,
        endpoint: str,
        group_items: list[WatchlistItem],
        *,
        is_index: bool,
    ) -> dict[str, RealtimeQuote]:
        if not group_items:
            return {}
        item_by_norm = {it.code: it for it in group_items}
        ths_codes = [to_hithink_code(it.code) for it in group_items]
        quotes: dict[str, RealtimeQuote] = {}
        client = self._get_client()
        chunk_size = 50

        for offset in range(0, len(ths_codes), chunk_size):
            if offset > 0 and self.request_delay_sec > 0:
                time.sleep(self.request_delay_sec)
            chunk = ths_codes[offset : offset + chunk_size]
            resp = client.get(
                f"{self.base_url}{endpoint}",
                params={"thscodes": ",".join(chunk)},
                headers=self._auth_headers(),
            )
            if resp.status_code == 429:
                raise RuntimeError("Hithink snapshot 限流 (HTTP 429)")
            resp.raise_for_status()
            batch_fetch_ts = datetime.now().isoformat(timespec="milliseconds")
            payload = resp.json()
            if not isinstance(payload, dict) or payload.get("code") != 0:
                raise RuntimeError(
                    f"Hithink snapshot error ({endpoint}): code={payload.get('code') if isinstance(payload, dict) else 'invalid'}"
                )
            data = payload.get("data") or {}
            top_ts = data.get("timestamp") if isinstance(data, dict) else None
            rows = data.get("item") if isinstance(data, dict) else []
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                norm_code = _ths_to_norm_code(row.get("thscode"), is_index=is_index)
                if not norm_code:
                    continue
                item = item_by_norm.get(norm_code)
                parsed_ts = _ms_to_cst_date_time(row.get("timestamp") or top_ts)
                if not parsed_ts:
                    continue
                trade_date, quote_time = parsed_ts
                asset_type = item.asset_type if item is not None else (AssetType.INDEX if is_index else AssetType.STOCK)
                name = item.name if item is not None and item.name else norm_code

                price = _safe_float(row.get("last_price"), 0.0)
                prev_close = _safe_float(row.get("prev_price"), 0.0)
                open_price = _safe_float(row.get("open_price"), 0.0)
                high_price = _safe_float(row.get("high_price"), 0.0)
                low_price = _safe_float(row.get("low_price"), 0.0)
                volume_lots = max(0.0, _safe_float(row.get("volume"), 0.0) / 100.0)
                amount = max(0.0, _safe_float(row.get("turnover"), 0.0))

                is_suspended = (price <= 0.0 and prev_close > 0.0) or (volume_lots <= 0.0 and open_price <= 0.0 and not is_index)
                if price <= 0.0 and prev_close > 0.0:
                    price = prev_close
                if prev_close <= 0.0 and price > 0.0:
                    prev_close = price
                if open_price <= 0.0:
                    open_price = price
                if high_price <= 0.0:
                    high_price = max(price, open_price)
                if low_price <= 0.0:
                    low_price = min(price, open_price)

                limit_pct = item.limit_pct if item is not None else default_limit_pct(norm_code, asset_type, name=name)
                limit_up, limit_down = calc_limit_prices(prev_close, limit_pct, asset_type=asset_type)

                quotes[norm_code] = RealtimeQuote(
                    code=norm_code,
                    name=name,
                    trade_date=trade_date,
                    quote_time=quote_time,
                    price=price,
                    open=open_price,
                    high=high_price,
                    low=low_price,
                    prev_close=prev_close,
                    volume=volume_lots,
                    amount=amount,
                    limit_up=limit_up,
                    limit_down=limit_down,
                    is_suspended=is_suspended,
                    source=self.name,
                    fetch_ts=batch_fetch_ts,
                )
        return quotes

    def fetch_realtime_quotes(self, items: list[WatchlistItem]) -> dict[str, RealtimeQuote]:
        if not self.is_configured or not items:
            return {}
        stock_items = [it for it in items if it.asset_type == AssetType.STOCK]
        index_items = [it for it in items if it.asset_type == AssetType.INDEX]
        quotes: dict[str, RealtimeQuote] = {}
        if stock_items:
            quotes.update(
                self._fetch_snapshot_group("/api/a-share/prices/snapshot", stock_items, is_index=False)
            )
        if index_items:
            quotes.update(
                self._fetch_snapshot_group("/api/a-share-index/prices/snapshot", index_items, is_index=True)
            )
        return quotes
