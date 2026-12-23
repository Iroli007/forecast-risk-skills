#!/usr/bin/env python3
"""Minimal zero-dependency market sentinel & daily digest for Linux/macOS VPS.

Data source policy:
  - Binance U-margined Perpetual Futures (`fapi.binance.com/fapi/v1/klines`) FIRST
    (with 72h candle freshness validation to reject delisted zombie tickers);
  - Automatic fallback to Yahoo Finance when a symbol is not on Binance Futures
    (e.g. DXY, USDJPY) or has insufficient daily history for rolling RV14 percentiles
    / backtests (e.g. newly listed stock perps like ANTUSDT < 90 daily candles).

Subcommands:
  python3 sentinel.py spike  [--dry-run]   # Check 1011-style sudden spikes (cron every 2 min, Bark critical)
  python3 sentinel.py news   [--dry-run]   # Push new BWEnews RSS items in near real time (cron every 2 min, Bark normal)
  python3 sentinel.py digest [--dry-run]   # Daily RV14 volatility regime summary (Bark passive + optional email)
  python3 sentinel.py test                 # Send one test Bark alert (+ optional email)
"""

from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import html
import json
import math
import os
import pathlib
import re
import smtplib
import statistics
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.message import EmailMessage

BASE_DIR = pathlib.Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
ENV_PATH = BASE_DIR / ".env"
LEGACY_STATE_PATH = BASE_DIR / "state.json"

BINANCE_FAPI = os.environ.get("BINANCE_FAPI_BASE", "https://fapi.binance.com").rstrip("/")
# Non-geo-blocked Binance public mirror used ONLY as fallback for verified active crypto/gold
# when fapi returns HTTP 451 (e.g. US VPS). Never used for stock perps like ANTUSDT / NVDAUSDT.
BINANCE_VISION_FALLBACK = "https://data-api.binance.vision"
VISION_SAFE_SYMBOLS = frozenset(
    {"BTCUSDT", "ETHUSDT", "PAXGUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"}
)
SWISSQUOTE_XAUUSD_URL = "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/XAU/USD"
OKX_API_BASE = os.environ.get("OKX_API_BASE", "https://www.okx.com").rstrip("/")
OKX_BAR_MAP = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "1h": "1H",
    "4h": "4H",
    "1d": "1Dutc",
}
OKX_BAR_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart"
USER_AGENT = "Mozilla/5.0 (compatible; MarketSentinel/1.4)"

FAPI_TO_YAHOO_MAP = {
    "BTCUSDT": "BTC-USD",
    "ETHUSDT": "ETH-USD",
    "PAXGUSDT": "GC=F",
    "XAUUSDT": "GC=F",
}


def load_env(path: pathlib.Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def load_json(path: pathlib.Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def state_path_for(cmd: str) -> pathlib.Path:
    """Per-subcommand state file prevents concurrent cron jobs from overwriting each other."""
    return BASE_DIR / f"state_{cmd}.json"


def load_cmd_state(cmd: str) -> dict:
    p = state_path_for(cmd)
    if p.exists():
        return load_json(p, {})
    if LEGACY_STATE_PATH.exists():
        return load_json(LEGACY_STATE_PATH, {})
    return {}


def save_json_atomic(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2))
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def http_get_bytes(url: str, timeout: int = 12) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def http_get_json(url: str, timeout: int = 12):
    return json.loads(http_get_bytes(url, timeout=timeout).decode("utf-8"))


def now_local_str(tz_hours: int) -> str:
    tz = dt.timezone(dt.timedelta(hours=tz_hours))
    return dt.datetime.now(tz).strftime("%Y-%m-%d %H:%M")


def resolve_symbol_pair(item: dict) -> tuple[str | None, str | None]:
    """Resolve (fapi_symbol, yahoo_symbol) for fapi-first -> Yahoo-fallback routing."""
    raw = str(item.get("symbol") or "").strip()
    source = str(item.get("source") or "auto").strip().lower()
    if source == "yahoo":
        return None, str(item.get("yahoo_symbol") or raw)
    if source == "xauusd_cfd":
        return None, str(item.get("yahoo_symbol") or "GC=F")

    fapi_sym = item.get("fapi_symbol")
    if not fapi_sym:
        if raw.endswith("USDT"):
            fapi_sym = raw
        elif re.fullmatch(r"[A-Z]{1,6}", raw):
            fapi_sym = f"{raw}USDT"

    yahoo_sym = item.get("yahoo_symbol")
    if not yahoo_sym:
        if raw in FAPI_TO_YAHOO_MAP:
            yahoo_sym = FAPI_TO_YAHOO_MAP[raw]
        elif raw.endswith("USDT"):
            yahoo_sym = raw[:-4]
        else:
            yahoo_sym = raw

    if source in ("binance", "fapi"):
        return fapi_sym, None
    return fapi_sym, yahoo_sym


def send_email(subject: str, text_body: str, html_body: str | None = None) -> tuple[bool, str]:
    host = os.environ.get("QQ_SMTP_HOST", "smtp.qq.com").strip()
    port = int(os.environ.get("QQ_SMTP_PORT", "465").strip() or "465")
    user = os.environ.get("QQ_SMTP_USER", "").strip()
    pw = os.environ.get("QQ_SMTP_PASS", "").strip()
    to_addr = os.environ.get("MAIL_TO", user).strip()

    if not user or not pw or not to_addr or "你的" in user or "你的" in pw:
        return False, "skipped (QQ_SMTP_USER / QQ_SMTP_PASS not configured)"

    msg = EmailMessage()
    msg["From"] = user
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg.set_content(text_body, subtype="plain", charset="utf-8")
    if html_body:
        msg.add_alternative(html_body, subtype="html", charset="utf-8")

    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=15) as s:
                s.login(user, pw)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as s:
                s.starttls()
                s.login(user, pw)
                s.send_message(msg)
        return True, f"sent to {to_addr}"
    except Exception as e:
        return False, f"email error: {e}"


def send_bark(
    title: str,
    body: str,
    critical: bool = False,
    level: str | None = None,
    group: str = "market-sentinel",
    url: str | None = None,
) -> tuple[bool, str]:
    key = os.environ.get("BARK_KEY", "").strip()
    server = os.environ.get("BARK_SERVER", "https://api.day.app").rstrip("/")
    if not key:
        return False, "skipped (BARK_KEY not configured)"

    payload: dict = {
        "title": title,
        "body": body,
        "group": group,
    }
    if url:
        payload["url"] = url
    if critical:
        payload.update({"level": "critical", "volume": 10, "call": 1})
    elif level:
        payload["level"] = level

    endpoint = f"{server}/{urllib.parse.quote(key, safe='')}"
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            resp.read()
            return True, f"bark http {resp.status}"
    except Exception as e:
        return False, f"bark error: {e}"


def fetch_fapi_klines(
    symbol: str,
    interval: str,
    limit: int,
    max_stale_hours: float = 72.0,
) -> list[dict]:
    """Fetch Binance U-margined Perpetual Futures klines with staleness guard."""
    url = (
        f"{BINANCE_FAPI}/fapi/v1/klines"
        f"?symbol={urllib.parse.quote(symbol)}&interval={interval}&limit={limit}"
    )
    rows = http_get_json(url)
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"empty fapi klines for {symbol}")
    out = []
    for r in rows:
        out.append(
            {
                "open_time": int(r[0]),
                "ts": int(r[0]) // 1000,
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "close_time": int(r[6]),
            }
        )
    age_ms = time.time() * 1000.0 - out[-1]["close_time"]
    if max_stale_hours > 0 and age_ms > max_stale_hours * 3600.0 * 1000.0:
        raise ValueError(
            f"stale fapi klines for {symbol} (last candle closed {age_ms / 3600000.0:.1f}h ago)"
        )
    return out


def fetch_vision_klines_safe(
    symbol: str,
    interval: str,
    limit: int,
    start_ms: int | None = None,
    end_ms: int | None = None,
    max_stale_hours: float = 72.0,
) -> list[dict]:
    """Geo-block fallback via data-api.binance.vision strictly for VISION_SAFE_SYMBOLS."""
    if symbol not in VISION_SAFE_SYMBOLS:
        raise ValueError(f"{symbol} not allowed on vision fallback (prevents stale/delisted ticker collision)")
    params = f"symbol={urllib.parse.quote(symbol)}&interval={interval}&limit={limit}"
    if start_ms is not None:
        params += f"&startTime={start_ms}"
    if end_ms is not None:
        params += f"&endTime={end_ms}"
    url = f"{BINANCE_VISION_FALLBACK}/api/v3/klines?{params}"
    rows = http_get_json(url)
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"empty vision klines for {symbol}")
    out = []
    for r in rows:
        out.append(
            {
                "open_time": int(r[0]),
                "ts": int(r[0]) // 1000,
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "close_time": int(r[6]),
            }
        )
    age_ms = time.time() * 1000.0 - out[-1]["close_time"]
    if max_stale_hours > 0 and age_ms > max_stale_hours * 3600.0 * 1000.0:
        raise ValueError(
            f"stale vision klines for {symbol} (last candle closed {age_ms / 3600000.0:.1f}h ago)"
        )
    return out


def _to_okx_swap_inst(symbol: str) -> str | None:
    """Convert 'BTCUSDT' / 'QQQUSDT' / 'NVDAUSDT' / 'XAUUSDT' -> 'BTC-USDT-SWAP'."""
    s = symbol.strip().upper()
    if s.endswith("-USDT-SWAP"):
        return s
    if s.endswith("USDT") and len(s) > 4:
        return f"{s[:-4]}-USDT-SWAP"
    return None


def fetch_okx_swap_klines(
    symbol: str,
    interval: str,
    limit: int = 100,
    start_ms: int | None = None,
    end_ms: int | None = None,
    max_stale_hours: float = 72.0,
) -> list[dict]:
    """Fetch OKX USDT-margined Perpetual Swap candles (works from US IPs; supports pagination >100)."""
    inst = _to_okx_swap_inst(symbol)
    bar = OKX_BAR_MAP.get(interval)
    step_ms = OKX_BAR_MS.get(interval, 86_400_000)
    if not inst or not bar:
        raise ValueError(f"unsupported OKX swap symbol/interval: {symbol}/{interval}")

    by_ts: dict[int, dict] = {}
    after_cursor: int | None = (end_ms + step_ms) if end_ms is not None else None
    remaining = max(1, limit)
    for _page in range(3):
        batch = min(100, remaining)
        url = f"{OKX_API_BASE}/api/v5/market/candles?instId={urllib.parse.quote(inst)}&bar={bar}&limit={batch}"
        if after_cursor is not None:
            url += f"&after={after_cursor}"
        data = http_get_json(url, timeout=10)
        rows = data.get("data") or []
        if not rows:
            break
        for r in rows:
            ts_ms = int(r[0])
            if start_ms is not None and ts_ms < start_ms:
                continue
            if end_ms is not None and ts_ms > end_ms:
                continue
            by_ts[ts_ms] = {
                "open_time": ts_ms,
                "ts": ts_ms // 1000,
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "close_time": ts_ms + step_ms - 1,
            }
        oldest_ms = min(int(r[0]) for r in rows)
        if start_ms is not None and oldest_ms <= start_ms:
            break
        if len(rows) < batch or len(by_ts) >= limit:
            break
        after_cursor = oldest_ms
        remaining = limit - len(by_ts)

    if not by_ts:
        raise ValueError(f"empty OKX swap klines for {inst}")
    out = [by_ts[k] for k in sorted(by_ts.keys())]
    if len(out) > limit:
        out = out[-limit:]
    age_ms = time.time() * 1000.0 - out[-1]["close_time"]
    if max_stale_hours > 0 and age_ms > max_stale_hours * 3600.0 * 1000.0:
        raise ValueError(f"stale OKX swap klines for {inst} ({age_ms / 3600000.0:.1f}h old)")
    return out


def fetch_fapi_or_vision_klines(
    symbol: str,
    interval: str,
    limit: int,
    start_ms: int | None = None,
    end_ms: int | None = None,
    max_stale_hours: float = 72.0,
) -> tuple[list[dict], str]:
    """Cascade: Binance Futures fapi -> OKX USDT-SWAP -> safe Binance Vision mirror (crypto/gold only)."""
    try:
        if start_ms is None and end_ms is None:
            return fetch_fapi_klines(symbol, interval, limit, max_stale_hours=max_stale_hours), "fapi"
        params = f"symbol={urllib.parse.quote(symbol)}&interval={interval}&limit={limit}"
        if start_ms is not None:
            params += f"&startTime={start_ms}"
        if end_ms is not None:
            params += f"&endTime={end_ms}"
        rows = http_get_json(f"{BINANCE_FAPI}/fapi/v1/klines?{params}")
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"empty fapi klines for {symbol}")
        out = [
            {
                "open_time": int(r[0]),
                "ts": int(r[0]) // 1000,
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "close_time": int(r[6]),
            }
            for r in rows
        ]
        return out, "fapi"
    except Exception:
        pass

    try:
        return (
            fetch_okx_swap_klines(
                symbol,
                interval,
                limit=limit,
                start_ms=start_ms,
                end_ms=end_ms,
                max_stale_hours=max_stale_hours,
            ),
            "okx",
        )
    except Exception:
        pass

    return (
        fetch_vision_klines_safe(
            symbol,
            interval,
            limit,
            start_ms=start_ms,
            end_ms=end_ms,
            max_stale_hours=max_stale_hours,
        ),
        "vision",
    )


def fetch_swissquote_xauusd() -> float:
    """Fetch institutional FX/CFD spot XAU/USD live mid price from Swissquote public BBO feed."""
    data = http_get_json(SWISSQUOTE_XAUUSD_URL, timeout=10)
    if not isinstance(data, list) or not data:
        raise ValueError("empty swissquote XAU/USD quote")
    profiles = (data[0] or {}).get("spreadProfilePrices") or []
    if not profiles:
        raise ValueError("no spreadProfilePrices in swissquote response")
    chosen = profiles[0]
    for pr in profiles:
        if str(pr.get("spreadProfile", "")).lower() in ("prime", "elite", "standard"):
            chosen = pr
            break
    bid = float(chosen["bid"])
    ask = float(chosen["ask"])
    if bid <= 0 or ask <= 0:
        raise ValueError("invalid swissquote bid/ask")
    return (bid + ask) / 2.0


def fetch_yahoo_candles(symbol: str, rng: str = "1y", interval: str = "1d") -> tuple[list[dict], dict]:
    enc = urllib.parse.quote(symbol, safe="")
    url = f"{YAHOO_CHART}/{enc}?interval={interval}&range={rng}"
    data = http_get_json(url)
    res = (data.get("chart") or {}).get("result") or []
    if not res:
        raise ValueError(f"no yahoo result for {symbol}")
    item = res[0]
    meta = item.get("meta") or {}
    ts_list = item.get("timestamp") or []
    quote = ((item.get("indicators") or {}).get("quote") or [{}])[0]
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []

    candles = []
    for i, ts in enumerate(ts_list):
        if i >= len(closes):
            break
        o, h, l, c = opens[i], highs[i], lows[i], closes[i]
        if None in (o, h, l, c) or c <= 0 or o <= 0:
            continue
        candles.append(
            {
                "ts": int(ts),
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
            }
        )
    return candles, meta


def fetch_daily_closed_with_fallback(
    item: dict,
    min_closed_candles: int = 90,
) -> tuple[list[dict], int, str, str]:
    """Fetch closed 1d candles: fapi FIRST -> OKX USDT-SWAP -> safe Vision mirror -> Yahoo Finance.

    Returns (closed_candles, effective_annual_days, resolved_source, resolved_symbol).
    """
    fapi_sym, yahoo_sym = resolve_symbol_pair(item)
    fapi_err: Exception | None = None

    if fapi_sym:
        try:
            kl = fetch_fapi_klines(fapi_sym, "1d", 220)
            if len(kl) >= 2:
                kl = kl[:-1]  # drop incomplete current UTC day candle
            if len(kl) >= min_closed_candles:
                fapi_ann = int(item.get("fapi_annual_days", 365))
                return kl, fapi_ann, "fapi", fapi_sym
            fapi_err = ValueError(
                f"{fapi_sym} has only {len(kl)} closed 1d fapi candles (<{min_closed_candles})"
            )
        except Exception as e:
            fapi_err = e

        # Tier 2: OKX USDT-SWAP perpetuals (accessible from US IPs, covers BTC/ETH/QQQ/NVDA/XAU)
        try:
            kl = fetch_okx_swap_klines(fapi_sym, "1d", limit=200)
            if len(kl) >= 2:
                kl = kl[:-1]
            if len(kl) >= min_closed_candles:
                okx_ann = int(item.get("fapi_annual_days", 365))
                return kl, okx_ann, "okx", fapi_sym
        except Exception:
            pass

        # Tier 3: Binance Vision mirror ONLY for verified active crypto/gold
        if fapi_sym in VISION_SAFE_SYMBOLS:
            try:
                kl = fetch_vision_klines_safe(fapi_sym, "1d", 220)
                if len(kl) >= 2:
                    kl = kl[:-1]
                if len(kl) >= min_closed_candles:
                    fapi_ann = int(item.get("fapi_annual_days", 365))
                    return kl, fapi_ann, "vision", fapi_sym
            except Exception:
                pass

    if yahoo_sym:
        kl, _ = fetch_yahoo_candles(yahoo_sym, rng="1y", interval="1d")
        now_utc = dt.datetime.now(dt.timezone.utc)
        if kl:
            last_day = dt.datetime.fromtimestamp(kl[-1]["ts"], dt.timezone.utc).date()
            if last_day == now_utc.date() and len(kl) >= 2:
                kl = kl[:-1]
        yahoo_ann = int(item.get("yahoo_annual_days", item.get("annual_days", 252)))
        return kl, yahoo_ann, "yahoo", yahoo_sym

    if fapi_err is not None:
        raise fapi_err
    raise ValueError(f"no valid data source for {item.get('symbol')}")


def in_cooldown(state: dict, key: str, cooldown_minutes: int, now_ts: float) -> bool:
    last = (state.get("cooldowns") or {}).get(key, 0)
    return (now_ts - float(last)) < cooldown_minutes * 60


def mark_cooldown(state: dict, key: str, now_ts: float) -> None:
    state.setdefault("cooldowns", {})[key] = now_ts


def cmd_spike(cfg: dict, dry_run: bool) -> int:
    tz_h = int(cfg.get("timezone_offset_hours", 8))
    now_ts = time.time()
    state_file = state_path_for("spike")
    state = load_cmd_state("spike")
    cd_crypto = int((cfg.get("cooldown_minutes") or {}).get("crypto", 60))
    cd_tradfi = int((cfg.get("cooldown_minutes") or {}).get("tradfi", 720))
    alerts: list[tuple[str, str, str]] = []  # (key, short_title, detail_line)
    errors: list[str] = []

    # 1. Crypto + 24/7 Perps (15m / 1h sudden move via Binance Futures fapi)
    spike_enabled = bool(cfg.get("spike_enabled", True))
    for item in (cfg.get("crypto_spike", []) if spike_enabled else []):
        fapi_sym, _ = resolve_symbol_pair(item)
        sym = fapi_sym or item["symbol"]
        label = item.get("label", sym)
        th15 = float(item.get("pct_15m", 4.0))
        th1h = float(item.get("pct_1h", 6.0))
        try:
            kl, _src = fetch_fapi_or_vision_klines(sym, "15m", 5)
            if len(kl) < 5:
                continue
            cur = kl[-1]
            # 15m move: net change OR intrabar wick range (catches fast snapback crashes)
            chg_15 = (cur["close"] - cur["open"]) / cur["open"] * 100.0
            rng_15 = (cur["high"] - cur["low"]) / cur["open"] * 100.0
            if max(abs(chg_15), rng_15) >= th15:
                k = f"spike:{sym}:15m"
                if dry_run or not in_cooldown(state, k, cd_crypto, now_ts):
                    direction = "急涨" if chg_15 >= 0 else "急跌"
                    alerts.append(
                        (
                            k,
                            f"{label} 15分钟{direction} {chg_15:+.2f}%",
                            f"{label}({sym}) 15m: 净变动 {chg_15:+.2f}% / 振幅 {rng_15:.2f}% (阈值 {th15:.1f}%) 现价 {cur['close']:.2f}",
                        )
                    )
            # 1h move: from open of candle[-4] to current close
            ref_1h = kl[-4]["open"]
            chg_1h = (cur["close"] - ref_1h) / ref_1h * 100.0
            if abs(chg_1h) >= th1h:
                k = f"spike:{sym}:1h"
                if dry_run or not in_cooldown(state, k, cd_crypto, now_ts):
                    direction = "急涨" if chg_1h >= 0 else "急跌"
                    alerts.append(
                        (
                            k,
                            f"{label} 1小时{direction} {chg_1h:+.2f}%",
                            f"{label}({sym}) 1h: 变动 {chg_1h:+.2f}% (阈值 {th1h:.1f}%) 现价 {cur['close']:.2f}",
                        )
                    )
        except Exception as e:
            errors.append(f"{sym}: {e}")

    # 2. TradFi / Equity Perps (Binance Futures fapi FIRST, automatic Yahoo fallback)
    tradfi_interval = int(cfg.get("tradfi_poll_interval_seconds", 600))
    last_tradfi = float(state.get("last_tradfi_poll", 0))
    if spike_enabled and (dry_run or (now_ts - last_tradfi >= tradfi_interval)):
        state["last_tradfi_poll"] = now_ts
        for item in cfg.get("tradfi_spike", []):
            raw_sym = item["symbol"]
            label = item.get("label", raw_sym)
            th1d = float(item.get("pct_1d", 2.0))
            fapi_sym, yahoo_sym = resolve_symbol_pair(item)
            try:
                used_sym = raw_sym
                price = None
                prev_close = None
                day_ts = None

                if fapi_sym:
                    try:
                        kl, src_used = fetch_fapi_or_vision_klines(fapi_sym, "1d", 2)
                        if len(kl) >= 2:
                            prev_close = kl[-2]["close"]
                            price = kl[-1]["close"]
                            day_ts = kl[-1]["ts"]
                            used_sym = fapi_sym if src_used == "fapi" else f"{fapi_sym}({src_used})"
                    except Exception:
                        price = None

                if price is None or prev_close is None:
                    if not yahoo_sym:
                        raise ValueError(f"fapi unavailable and no yahoo fallback for {raw_sym}")
                    candles, meta = fetch_yahoo_candles(yahoo_sym, rng="5d", interval="1d")
                    if not candles:
                        continue
                    last_c = candles[-1]
                    if (now_ts - last_c["ts"]) > 36 * 3600 and not dry_run:
                        continue
                    price = float(meta.get("regularMarketPrice") or last_c["close"])
                    if len(candles) >= 2:
                        prev_close = candles[-2]["close"]
                    else:
                        prev_close = float(meta.get("chartPreviousClose") or last_c["open"])
                    day_ts = last_c["ts"]
                    used_sym = yahoo_sym

                chg_1d = (price - prev_close) / prev_close * 100.0
                if abs(chg_1d) >= th1d:
                    day_tag = dt.datetime.fromtimestamp(day_ts, dt.timezone.utc).strftime("%Y-%m-%d")
                    k = f"spike:{raw_sym}:1d:{day_tag}"
                    if dry_run or not in_cooldown(state, k, cd_tradfi, now_ts):
                        direction = "大涨" if chg_1d >= 0 else "大跌"
                        alerts.append(
                            (
                                k,
                                f"{label} 日内{direction} {chg_1d:+.2f}%",
                                f"{label}({used_sym}) 日内: {chg_1d:+.2f}% (阈值 {th1d:.1f}%) 现价 {price:.4g} / 昨收 {prev_close:.4g}",
                            )
                        )
            except Exception as e:
                errors.append(f"{raw_sym}: {e}")

    # 3. One-shot horizontal price-level alerts (Binance Futures fapi FIRST, Yahoo fallback)
    fired_alert_ids = set(state.get("fired_price_alert_ids") or [])
    new_fired_ids = []
    normal_alerts: list[tuple[str, str, str]] = []
    for pa in cfg.get("price_alerts", []):
        if not pa.get("enabled", True):
            continue
        aid = str(pa.get("id") or f"{pa['symbol']}:{pa['op']}:{pa['price']}")
        if aid in fired_alert_ids and not dry_run:
            continue
        raw_sym = pa["symbol"]
        label = pa.get("label", raw_sym)
        op = pa["op"]  # "below" (<=) or "above" (>=)
        target = float(pa["price"])
        level = pa.get("level", "critical")
        note = pa.get("note", "")
        fapi_sym, yahoo_sym = resolve_symbol_pair(pa)
        try:
            price = None
            used_sym = raw_sym
            pa_src = str(pa.get("source") or "auto").strip().lower()
            if pa_src == "xauusd_cfd":
                price = fetch_swissquote_xauusd()
                used_sym = "XAUUSD"
            elif fapi_sym:
                try:
                    kl, src_used = fetch_fapi_or_vision_klines(fapi_sym, "1m", 2)
                    if kl:
                        price = kl[-1]["close"]
                        used_sym = fapi_sym if src_used == "fapi" else f"{fapi_sym}({src_used})"
                except Exception:
                    if not yahoo_sym:
                        raise
            if price is None:
                if not yahoo_sym:
                    continue
                candles, meta = fetch_yahoo_candles(yahoo_sym, rng="2d", interval="1d")
                if not candles:
                    continue
                price = float(meta.get("regularMarketPrice") or candles[-1]["close"])
                used_sym = yahoo_sym

            hit = (op == "below" and price <= target) or (op == "above" and price >= target)
            if hit:
                op_txt = "跌破" if op == "below" else "涨破"
                detail = f"{label}({used_sym}) 已{op_txt} {fmt_price(target)}，现价 {fmt_price(price)}" + (f"\n备注：{note}" if note else "")
                rec = (f"pa:{aid}", f"{label} 触及 {fmt_price(target)}", detail)
                if level == "critical":
                    alerts.append(rec)
                else:
                    normal_alerts.append(rec)
                new_fired_ids.append(aid)
        except Exception as e:
            errors.append(f"price_alert:{raw_sym}: {e}")

    ts_str = now_local_str(tz_h)
    if alerts:
        title = f"⚠️ 警报：{alerts[0][1]}" + (f" 等{len(alerts)}项" if len(alerts) > 1 else "")
        body = "\n".join(a[2] for a in alerts) + f"\n\n时间：{ts_str} (CST)\n提示：先确认风险与止损单，勿迷糊手动重仓反手。"
        if dry_run:
            print("[DRY-RUN SPIKE ALERT]", title)
            print(body)
        else:
            b_ok, b_msg = send_bark(title, body, critical=True, group="market-spike")
            e_ok, e_msg = send_email(title, body)
            print(f"ALERT fired ({len(alerts)}): bark={b_msg} | email={e_msg}")
            if b_ok or e_ok:
                for k, _, _ in alerts:
                    mark_cooldown(state, k, now_ts)
                if new_fired_ids:
                    fired_alert_ids.update(k.split("pa:", 1)[1] for k, _, _ in alerts if k.startswith("pa:"))
                    state["fired_price_alert_ids"] = list(fired_alert_ids)[-200:]

    if normal_alerts:
        for k, ntitle, nbody in normal_alerts:
            full_body = f"{nbody}\n\n时间：{ts_str} (CST)"
            if dry_run:
                print("[DRY-RUN NORMAL ALERT]", ntitle)
                print(full_body)
            else:
                b_ok, b_msg = send_bark(ntitle, full_body, level="active", group="price-level")
                print(f"PRICE_LEVEL fired ({k}): bark={b_msg}")
                if b_ok and k.startswith("pa:"):
                    fired_alert_ids.add(k.split("pa:", 1)[1])
                    state["fired_price_alert_ids"] = list(fired_alert_ids)[-200:]

    if not alerts and not normal_alerts:
        print(f"[{ts_str}] spike ok (0 alerts, errors={len(errors)})")

    if errors:
        print("ERRORS:", "; ".join(errors), file=sys.stderr)

    if not dry_run:
        save_json_atomic(state_file, state)
    return 0


def compute_vol_metrics(candles: list[dict], annual_days: int, low_pct_threshold: float) -> dict | None:
    # Need enough daily closed candles for rolling 14d RV percentile history
    if len(candles) < 90:
        return None
    closes = [c["close"] for c in candles]
    highs = [c["high"] for c in candles]
    lows = [c["low"] for c in candles]

    # Log returns (14-day realized volatility window — sample stdev ddof=1)
    log_rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    rv_series = []
    win = 14
    scale = math.sqrt(annual_days) * 100.0
    for i in range(win, len(log_rets) + 1):
        rv_series.append(statistics.stdev(log_rets[i - win : i]) * scale)

    lookback = min(180, len(rv_series))
    hist = rv_series[-lookback:]
    cur_rv = hist[-1]
    pct_rank = sum(1 for v in hist if v <= cur_rv) / len(hist) * 100.0

    # Threshold value at bottom X% of history
    sorted_hist = sorted(hist)
    cutoff_idx = max(0, min(len(sorted_hist) - 1, int(len(sorted_hist) * (low_pct_threshold / 100.0)) - 1))
    low_cutoff = sorted_hist[cutoff_idx]

    streak = 0
    for v in reversed(hist):
        if v <= low_cutoff:
            streak += 1
        else:
            break

    # 14d ATR%
    trs = []
    for i in range(1, len(closes)):
        tr = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        trs.append(tr)
    atr14 = sum(trs[-14:]) / min(14, len(trs))
    atr14_pct = atr14 / closes[-1] * 100.0

    # 24h / 1d change
    chg_1d = (closes[-1] - closes[-2]) / closes[-2] * 100.0

    return {
        "price": closes[-1],
        "chg_1d": chg_1d,
        "rv14": cur_rv,
        "rv14_pct": pct_rank,
        "atr14_pct": atr14_pct,
        "low_streak": streak,
        "lookback_days": len(hist),
    }


def fmt_price(p: float) -> str:
    if p >= 1000:
        return f"{p:,.1f}"
    if p >= 100:
        return f"{p:.2f}"
    if p >= 1:
        return f"{p:.3f}".rstrip("0").rstrip(".")
    return f"{p:.5f}".rstrip("0").rstrip(".")


def match_keywords(haystack: str, keywords: list[str]) -> list[str]:
    hits = []
    for kw in keywords:
        if kw.isascii() and kw.isalpha() and len(kw) <= 5:
            if re.search(rf"\b{re.escape(kw)}\b", haystack, re.IGNORECASE):
                hits.append(kw)
        else:
            if kw.lower() in haystack.lower():
                hits.append(kw)
    return hits


def fetch_rss_items(url: str, lookback_hours: int, keywords: list[str], max_items: int, seen_guids: set[str], allow_stale_fallback: bool) -> list[dict]:
    raw = http_get_bytes(url, timeout=15)
    root = ET.fromstring(raw)
    channel = root.find("channel")
    if channel is None:
        return []
    now_utc = dt.datetime.now(dt.timezone.utc)
    cutoff = now_utc - dt.timedelta(hours=lookback_hours)

    all_parsed = []
    fresh = []

    for item in channel.findall("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link or title).strip()
        pub_raw = (item.findtext("pubDate") or "").strip()
        desc = (item.findtext("description") or "").strip()
        pub_dt = None
        if pub_raw:
            try:
                pub_dt = email.utils.parsedate_to_datetime(pub_raw)
                if pub_dt.tzinfo is None:
                    pub_dt = pub_dt.replace(tzinfo=dt.timezone.utc)
            except Exception:
                pub_dt = None
        haystack = title + "\n" + desc
        hits = match_keywords(haystack, keywords)
        snippet_lines = [ln.strip() for ln in desc.splitlines() if ln.strip() and not ln.strip().startswith("完整内容：") and "AI 生成" not in ln]
        snippet = " | ".join(snippet_lines[:3])
        if len(snippet) > 160:
            snippet = snippet[:157] + "..."
        rec = {
            "title": title,
            "link": link,
            "guid": guid,
            "pub_dt": pub_dt,
            "hits": hits,
            "snippet": snippet,
        }
        all_parsed.append(rec)
        if guid not in seen_guids and (pub_dt is None or pub_dt >= cutoff):
            fresh.append(rec)

    chosen = fresh
    if not chosen and allow_stale_fallback:
        chosen = all_parsed[: min(8, max_items)]

    chosen.sort(key=lambda x: (1 if x["hits"] else 0, x["pub_dt"].timestamp() if x["pub_dt"] else 0), reverse=True)
    return chosen[:max_items]


def cmd_news(cfg: dict, dry_run: bool) -> int:
    tz_h = int(cfg.get("timezone_offset_hours", 8))
    tz = dt.timezone(dt.timedelta(hours=tz_h))
    rss_cfg = cfg.get("rss") or {}
    rss_url = rss_cfg.get("url", "")
    if not rss_url:
        print("news skipped (no rss.url)")
        return 0

    state_file = state_path_for("news")
    state = load_cmd_state("news")
    seen_list = list(state.get("seen_realtime_guids") or [])
    seen_set = set(seen_list)
    initialized = bool(state.get("realtime_rss_initialized", False))

    raw = http_get_bytes(rss_url, timeout=15)
    root = ET.fromstring(raw)
    channel = root.find("channel")
    if channel is None:
        print("news error (no channel)")
        return 1

    keywords = list(rss_cfg.get("priority_keywords") or [])
    blacklist_keywords = list(rss_cfg.get("blacklist_keywords") or [])
    push_all = bool(rss_cfg.get("realtime_push_all", True))
    max_per_run = int(rss_cfg.get("realtime_max_per_run", 5))

    parsed = []
    for item in channel.findall("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link or title).strip()
        pub_raw = (item.findtext("pubDate") or "").strip()
        desc = (item.findtext("description") or "").strip()
        pub_dt = None
        if pub_raw:
            try:
                pub_dt = email.utils.parsedate_to_datetime(pub_raw)
                if pub_dt.tzinfo is None:
                    pub_dt = pub_dt.replace(tzinfo=dt.timezone.utc)
            except Exception:
                pub_dt = None
        hits = match_keywords(title + "\n" + desc, keywords)
        clean_t = title.lstrip("* ").strip()
        is_blacklisted = any(bk.lower() in clean_t.lower() for bk in blacklist_keywords if bk)
        snippet_lines = [
            ln.strip()
            for ln in desc.splitlines()
            if ln.strip() and not ln.strip().startswith("完整内容：") and "AI 生成" not in ln
        ]
        snippet = " | ".join(snippet_lines[:3])
        if len(snippet) > 180:
            snippet = snippet[:177] + "..."
        parsed.append(
            {
                "title": title,
                "link": link,
                "guid": guid,
                "pub_dt": pub_dt,
                "hits": hits,
                "blacklisted": is_blacklisted,
                "snippet": snippet,
            }
        )

    # First run: seed existing items so we don't spam old backlog
    if not initialized and not dry_run:
        state["seen_realtime_guids"] = [it["guid"] for it in parsed][-400:]
        state["realtime_rss_initialized"] = True
        save_json_atomic(state_file, state)
        print(f"[{now_local_str(tz_h)}] news initialized with {len(parsed)} existing items")
        return 0

    new_items = [it for it in parsed if it["guid"] not in seen_set]
    if dry_run and not initialized:
        new_items = [it for it in parsed if not it["blacklisted"]][:3]
    else:
        new_items = [it for it in new_items if not it["blacklisted"]]
        if not push_all:
            new_items = [it for it in new_items if it["hits"]]

    new_items.sort(key=lambda x: x["pub_dt"].timestamp() if x["pub_dt"] else 0)
    to_send = new_items[:max_per_run]

    if not to_send:
        if not dry_run:
            # Record blacklisted / filtered seen GUIDs so they are not re-evaluated every run
            unseen_all = [it["guid"] for it in parsed if it["guid"] not in seen_set]
            if unseen_all:
                state["seen_realtime_guids"] = (seen_list + unseen_all)[-400:]
                save_json_atomic(state_file, state)
        print(f"[{now_local_str(tz_h)}] news ok (0 new)")
        return 0

    sent_guids = []
    for it in to_send:
        clean_title = it["title"].lstrip("* ").strip()
        if it["hits"]:
            tag = " / ".join(it["hits"][:2])
            title = f"重点 · {tag}"
        else:
            title = "方程式快讯"
        t_str = it["pub_dt"].astimezone(tz).strftime("%m-%d %H:%M") if it["pub_dt"] else now_local_str(tz_h)
        raw_lines = [ln.lstrip("*•- ").strip() for ln in it["snippet"].split(" | ") if ln.strip()]
        dedup_lines = [
            ln for ln in raw_lines
            if ln and ln != clean_title and not ln.startswith("AI 摘要") and not ln.startswith("AI 信息总览")
        ]
        body_parts = [clean_title]
        if dedup_lines:
            body_parts.append("\n".join(f"· {ln}" for ln in dedup_lines[:3]))
        body_parts.append(f"{t_str} · 点击看原文")
        body = "\n".join(body_parts)
        if dry_run:
            print("[DRY-RUN NEWS]", title)
            for ln in body.splitlines():
                print("  ", ln)
            print("   url=", it["link"])
            continue
        ok, msg = send_bark(title, body, level="active", group="bwenews", url=it["link"] or None)
        print(f"NEWS push: ok={ok} ({msg}) | {clean_title[:40]}")
        if ok:
            sent_guids.append(it["guid"])

    if not dry_run and sent_guids:
        unseen_non_sent = [
            it["guid"] for it in parsed
            if it["guid"] not in seen_set and it["guid"] not in set(sent_guids)
            and (it["blacklisted"] or (not push_all and not it["hits"]) or it in new_items[max_per_run:])
        ]
        state["seen_realtime_guids"] = (seen_list + sent_guids + unseen_non_sent)[-400:]
        save_json_atomic(state_file, state)
    return 0


def cmd_digest(cfg: dict, dry_run: bool) -> int:
    tz_h = int(cfg.get("timezone_offset_hours", 8))
    tz = dt.timezone(dt.timedelta(hours=tz_h))
    low_pct = float(cfg.get("low_vol_percentile", 25))
    warn_streak = int(cfg.get("low_vol_warn_streak_days", 5))
    state_file = state_path_for("digest")
    state = load_cmd_state("digest")
    seen_list = state.get("seen_rss_guids", [])
    seen_set = set(seen_list)

    vol_rows = []
    errors = []

    all_digest_items = list(cfg.get("digest_crypto", [])) + list(cfg.get("digest_tradfi", []))
    for item in all_digest_items:
        raw_sym = item["symbol"]
        label = item.get("label", raw_sym)
        item_src = str(item.get("source") or "auto").strip().lower()
        try:
            kl, eff_ann, src_used, resolved_sym = fetch_daily_closed_with_fallback(
                item, min_closed_candles=90
            )
            # Determine live current price for display (XAUUSD uses Swissquote FX/CFD spot mid)
            live_price = None
            if item_src == "xauusd_cfd":
                try:
                    live_price = fetch_swissquote_xauusd()
                except Exception:
                    live_price = None
            elif src_used in ("fapi", "okx", "vision"):
                try:
                    kl1, _ = fetch_fapi_or_vision_klines(resolved_sym, "1m", 2)
                    if kl1:
                        live_price = kl1[-1]["close"]
                except Exception:
                    live_price = None
            else:
                try:
                    _c, meta = fetch_yahoo_candles(resolved_sym, rng="2d", interval="1d")
                    live_price = float(meta.get("regularMarketPrice") or kl[-1]["close"])
                except Exception:
                    live_price = None

            m = compute_vol_metrics(kl, eff_ann, low_pct)
            if m:
                if live_price is not None and live_price > 0:
                    m["price"] = live_price
                m["label"] = label
                m["symbol"] = "XAUUSD" if item_src == "xauusd_cfd" else resolved_sym
                m["source"] = "cfd" if item_src == "xauusd_cfd" else src_used
                m["is_new_listing"] = False
                vol_rows.append(m)
            elif len(kl) >= 2:
                # Newly listed ticker (<90 daily candles, e.g. ANT): still display live price & daily change
                prev_close = kl[-2]["close"]
                disp_price = live_price if (live_price is not None and live_price > 0) else kl[-1]["close"]
                chg_1d = (disp_price - prev_close) / prev_close * 100.0 if prev_close > 0 else 0.0
                vol_rows.append(
                    {
                        "label": label,
                        "symbol": resolved_sym,
                        "source": "cfd" if item_src == "xauusd_cfd" else src_used,
                        "price": disp_price,
                        "chg_1d": chg_1d,
                        "rv14": None,
                        "rv14_pct": None,
                        "atr14_pct": None,
                        "low_streak": 0,
                        "lookback_days": len(kl),
                        "is_new_listing": True,
                    }
                )
        except Exception as e:
            errors.append(f"{raw_sym}: {e}")

    # Status labeling
    low_vol_alerts = []
    for m in vol_rows:
        if m.get("is_new_listing"):
            m["status"] = "🆕 新上市（不满90日暂无分位）"
            continue
        p = m["rv14_pct"]
        st = m["low_streak"]
        if p <= low_pct and st >= warn_streak:
            m["status"] = f"⚠️ 低波动安乐区 (连续{st}天)"
            low_vol_alerts.append(m["label"])
        elif p <= low_pct:
            m["status"] = f"🟡 偏低波动 ({st}天)"
        elif p >= 80:
            m["status"] = "🔴 高波动"
        else:
            m["status"] = "🟢 正常"

    # RSS items
    rss_cfg = cfg.get("rss") or {}
    rss_items = []
    if rss_cfg.get("url"):
        try:
            rss_items = fetch_rss_items(
                url=rss_cfg["url"],
                lookback_hours=int(rss_cfg.get("lookback_hours", 24)),
                keywords=list(rss_cfg.get("priority_keywords") or []),
                max_items=int(rss_cfg.get("max_items", 12)),
                seen_guids=seen_set,
                allow_stale_fallback=dry_run,
            )
        except Exception as e:
            errors.append(f"RSS: {e}")

    date_str = dt.datetime.now(tz).strftime("%Y-%m-%d")
    prefix = "⚠️低波提示 " if low_vol_alerts else ""
    subject = f"{prefix}晨报 {date_str} | 波动率状态 & 方程式快讯"

    # Plain-text body
    lines = [f"晨报 {date_str} (CST)", ""]
    if low_vol_alerts:
        lines.append(f"【安乐区提醒】{', '.join(low_vol_alerts)} 处于近半年低波动底部且持续 >= {warn_streak} 天。注意检查杠杆和止损，别拿低波 ATR 硬放大仓位。")
        lines.append("")
    lines.append("【一、波动率环境监控（14日实现波动率 RV14 / 近半年分位 / ATR14%）】")
    for m in vol_rows:
        if m.get("is_new_listing"):
            lines.append(
                f"- {m['label']}: 现价 {fmt_price(m['price'])} ({m['chg_1d']:+.2f}%) | RV14=新股暂无分位 | {m['status']}"
            )
        else:
            lines.append(
                f"- {m['label']}: 现价 {fmt_price(m['price'])} ({m['chg_1d']:+.2f}%) | RV14={m['rv14']:.1f}% (P{m['rv14_pct']:.0f}) | ATR14={m['atr14_pct']:.2f}% | {m['status']}"
            )
    lines.append("")
    lines.append(f"【二、方程式新闻 BWEnews 近24h（共 {len(rss_items)} 条）】")
    if not rss_items:
        lines.append("- 无新快讯")
    for it in rss_items:
        tag = f"[{','.join(it['hits'][:3])}] " if it["hits"] else ""
        t_str = it["pub_dt"].astimezone(tz).strftime("%m-%d %H:%M") if it["pub_dt"] else ""
        lines.append(f"- {tag}{it['title']} ({t_str})")
        if it["link"]:
            lines.append(f"  {it['link']}")
    if errors:
        lines.append("")
        lines.append("【采集异常】" + " ; ".join(errors))
    text_body = "\n".join(lines)

    # HTML body
    tr_html = []
    for m in vol_rows:
        if m.get("is_new_listing"):
            rv_cell = "新股"
            atr_cell = "-"
        else:
            rv_cell = f"{m['rv14']:.1f}% (P{m['rv14_pct']:.0f})"
            atr_cell = f"{m['atr14_pct']:.2f}%"
        tr_html.append(
            f"<tr>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'><b>{html.escape(m['label'])}</b></td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;text-align:right;'>{fmt_price(m['price'])} ({m['chg_1d']:+.2f}%)</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;text-align:right;'>{rv_cell}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;text-align:right;'>{atr_cell}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{html.escape(m['status'])}</td>"
            f"</tr>"
        )
    rss_html = []
    if not rss_items:
        rss_html.append("<p style='color:#666;'>近 24 小时无新快讯。</p>")
    for it in rss_items:
        t_str = it["pub_dt"].astimezone(tz).strftime("%m-%d %H:%M") if it["pub_dt"] else ""
        badge = ""
        if it["hits"]:
            badge = f"<span style='background:#fff3cd;color:#856404;padding:1px 6px;border-radius:4px;font-size:12px;margin-right:6px;'>{html.escape(' / '.join(it['hits'][:3]))}</span>"
        link_open = f"<a href='{html.escape(it['link'])}' style='color:#0b57d0;text-decoration:none;'>" if it["link"] else ""
        link_close = "</a>" if it["link"] else ""
        snip = f"<div style='color:#555;font-size:13px;margin-top:3px;'>{html.escape(it['snippet'])}</div>" if it["snippet"] else ""
        rss_html.append(
            f"<li style='margin-bottom:10px;'>{badge}{link_open}<b>{html.escape(it['title'])}</b>{link_close} "
            f"<span style='color:#888;font-size:12px;'>{t_str}</span>{snip}</li>"
        )
    banner = ""
    if low_vol_alerts:
        banner = (
            f"<div style='background:#fff8e1;border-left:4px solid #f59e0b;padding:10px 12px;margin-bottom:14px;font-size:14px;'>"
            f"<b>低波动安乐区提醒：</b>{html.escape(', '.join(low_vol_alerts))} 已连续 ≥ {warn_streak} 天处在近半年低波动区间。检查是否偷偷收窄止损或放大了杠杆。"
            f"</div>"
        )
    html_body = (
        f"<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;max-width:720px;color:#222;line-height:1.5;'>"
        f"<h2 style='margin:0 0 12px;'>晨报 {date_str}</h2>"
        f"{banner}"
        f"<h3 style='margin:16px 0 8px;'>一、波动率环境（14日实现波动率 RV14 / 近半年分位 / ATR14%）</h3>"
        f"<table style='border-collapse:collapse;width:100%;font-size:14px;'>"
        f"<tr style='background:#f6f8fa;text-align:left;'>"
        f"<th style='padding:6px 10px;'>标的</th><th style='padding:6px 10px;text-align:right;'>收盘价</th>"
        f"<th style='padding:6px 10px;text-align:right;'>RV14 (分位)</th><th style='padding:6px 10px;text-align:right;'>ATR14%</th>"
        f"<th style='padding:6px 10px;'>状态</th></tr>"
        f"{''.join(tr_html)}</table>"
        f"<h3 style='margin:20px 0 8px;'>二、方程式新闻 BWEnews（近 24h，关键词优先）</h3>"
        f"<ul style='padding-left:18px;font-size:14px;'>{''.join(rss_html)}</ul>"
        f"<p style='color:#999;font-size:12px;margin-top:20px;'>仅作信息聚合与环境提示，不构成交易建议。数据源：Binance Futures (fapi) 优先 / Yahoo Finance 自动回退 / 方程式新闻公开 RSS。</p>"
        f"</div>"
    )

    # Yesterday complete UTC day checks for BTC/ETH via Binance Futures fapi:
    # 1) >=17/24 red 1h candles AND ret <= -5% (no-resistance selloff)
    # 2) |day_ret| >= 10% (BTC) / 12% (ETH) (full-day steady giant pump/dump missed by 1h spikes)
    exhaust_alerts = []
    big_day_alerts = []
    big_day_thresholds = {"BTCUSDT": 10.0, "ETHUSDT": 12.0}
    now_utc = dt.datetime.now(dt.timezone.utc)
    y_day = now_utc.date() - dt.timedelta(days=1)
    y_start = int(dt.datetime(y_day.year, y_day.month, y_day.day, tzinfo=dt.timezone.utc).timestamp() * 1000)
    y_end = y_start + 24 * 3600 * 1000 - 1
    for item in cfg.get("digest_crypto", []):
        sym = item["symbol"]
        if sym not in ("BTCUSDT", "ETHUSDT"):
            continue
        label = item.get("label", sym)
        try:
            kl, _src = fetch_fapi_or_vision_klines(
                sym, "1h", 24, start_ms=y_start, end_ms=y_end, max_stale_hours=72.0
            )
            if len(kl) == 24:
                reds = sum(1 for r in kl if r["close"] < r["open"])
                o0, c_end = kl[0]["open"], kl[-1]["close"]
                ret = (c_end - o0) / o0 * 100.0
                if reds >= 17 and ret <= -5.0:
                    exhaust_alerts.append(f"{label} {reds}/24阴 ({ret:+.1f}%)")
                if abs(ret) >= big_day_thresholds.get(sym, 999.0):
                    big_day_alerts.append(f"{label} {ret:+.1f}%")
        except Exception as e:
            errors.append(f"exhaust:{sym}: {e}")

    # Compact, lock-screen-friendly volatility summary pushed silently via Bark
    short_names = {
        "XAUUSD": "XAUUSD",
        "美元指数(DXY)": "DXY",
        "USD/JPY": "USDJPY",
        "纳指QQQ": "纳指QQQ",
        "Anthropic(ANT)": "ANT",
    }
    bark_vol_lines = []
    for m in vol_rows:
        name = short_names.get(m["label"], m["label"])
        if m.get("is_new_listing"):
            bark_vol_lines.append(
                f"🆕 {name:<6} {fmt_price(m['price'])} ({m['chg_1d']:+.1f}%) · 新股"
            )
            continue
        p = m["rv14_pct"]
        st = m["low_streak"]
        if p <= low_pct and st >= warn_streak:
            icon, extra = "⚠️", f"·{st}d"
        elif p <= low_pct:
            icon, extra = "🟡", f"·{st}d"
        elif p >= 80:
            icon, extra = "🔴", ""
        else:
            icon, extra = "🟢", ""
        bark_vol_lines.append(
            f"{icon} {name:<6} {fmt_price(m['price'])} ({m['chg_1d']:+.1f}%) · P{p:.0f}{extra}"
        )
    short_date = dt.datetime.now(tz).strftime("%m-%d")
    if exhaust_alerts:
        bark_title = f"⚠️ 阴线极值 · 晨报 {short_date}"
    elif big_day_alerts:
        bark_title = f"⚠️ 大实体日 · 晨报 {short_date}"
    elif low_vol_alerts:
        bark_title = f"⚠️ 低波提示 · 晨报 {short_date}"
    else:
        bark_title = f"波动率晨报 · {short_date}"
    bark_body = "\n".join(bark_vol_lines) + "\n\n近半年RV14分位｜低波连趴勿加杠杆"
    if low_vol_alerts:
        bark_body = f"低波安乐区：{', '.join(low_vol_alerts)}\n\n" + bark_body
    if big_day_alerts:
        bark_body = f"昨日大实体日：{' / '.join(big_day_alerts)}\n\n" + bark_body
    if exhaust_alerts:
        bark_body = f"昨日无抵抗阴跌：{' / '.join(exhaust_alerts)}\n（先辨别是否内生暴雷，勿盲杀跌追空）\n\n" + bark_body
    if dry_run:
        print("=== DRY-RUN BARK DIGEST ===")
        print(bark_title)
        print(bark_body)
        if errors:
            print("ERRORS:", "; ".join(errors), file=sys.stderr)
        return 0
    ok_email, msg_email = send_email(subject, text_body, html_body)
    ok_bark, msg_bark = send_bark(bark_title, bark_body, level="passive", group="market-vol")
    print(f"DIGEST bark={msg_bark} | email={msg_email} | rows={len(vol_rows)} | rss={len(rss_items)} | errors={len(errors)}")
    if ok_email or ok_bark:
        new_seen = (seen_list + [it["guid"] for it in rss_items])[-300:]
        state["seen_rss_guids"] = new_seen
        save_json_atomic(state_file, state)
    return 0 if (ok_email or ok_bark) else 1


def cmd_test(cfg: dict) -> int:
    tz_h = int(cfg.get("timezone_offset_hours", 8))
    ts = now_local_str(tz_h)
    e_ok, e_msg = send_email(
        f"[测试] Market Sentinel 邮件通道正常 ({ts})",
        f"收到这封邮件说明 QQ SMTP 已跑通。\n时间：{ts} (CST)",
    )
    b_norm_ok, b_norm_msg = send_bark(
        "【方程式】实时新闻测试",
        f"这是一条普通强度的实时快讯测试（点击可打开链接）。时间：{ts}",
        level="active",
        group="bwenews",
        url="https://eqn.news/",
    )
    b_crit_ok, b_crit_msg = send_bark(
        "🔔 Market Sentinel 强叫醒测试",
        f"如果你在静音/勿扰下听到了持续响铃，说明 Bark 重要警告已生效 ({ts})",
        critical=True,
        group="market-spike",
    )
    print(f"BARK_NEWS: ok={b_norm_ok} ({b_norm_msg})")
    print(f"BARK_CRIT: ok={b_crit_ok} ({b_crit_msg})")
    print(f"EMAIL:     ok={e_ok} ({e_msg})")
    return 0 if (b_norm_ok or b_crit_ok or e_ok) else 1


def main() -> int:
    load_env(ENV_PATH)
    cfg = load_json(CONFIG_PATH, {})
    parser = argparse.ArgumentParser()
    parser.add_argument("cmd", choices=["spike", "news", "digest", "test"])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.cmd == "spike":
        return cmd_spike(cfg, dry_run=args.dry_run)
    if args.cmd == "news":
        return cmd_news(cfg, dry_run=args.dry_run)
    if args.cmd == "digest":
        return cmd_digest(cfg, dry_run=args.dry_run)
    return cmd_test(cfg)


if __name__ == "__main__":
    raise SystemExit(main())
