"""Live quotes for the dashboard and alerts.

Backends
  yahoo    delayed ~15 minutes. No account.
  shioaji  永豐模擬環境報價（simulation=true 強制）。填 paper/broker_secrets.json。
           此模組沒有 place_order / activate_ca。不下真單。

Paper fills stay t close / t+1 open in paper_daily.py.
"""
from __future__ import annotations

import atexit
import contextlib
import io
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import timezone, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("trade.quotes")

import pandas as pd

ROOT = Path(__file__).resolve().parent
PAPER = ROOT / "paper"
SECRETS_PATH = PAPER / "broker_secrets.json"
TZ = ZoneInfo("Asia/Taipei")
INDEX_YAHOO = "^TWII"
INDEX_SHIOAJI = "IX0001"  # 發行量加權股價指數（舊代碼 TSE001 在 contracts v2 已不用）
TXF_FRONT = "TXFR1"  # 臺股期貨近月 alias

SESSION_START = (9, 0)
SESSION_END = (13, 30)
POLL_SEC = 15

_YF_QUIET = False

# 重連相關
RECONNECT_MIN_INTERVAL = 90  # 兩次主動重連至少間隔秒數
TICK_STALE_SEC = 300  # 交易時段內 tick 超過這秒數沒更新視為斷線
SESSION_MAX_AGE_SEC = 12 * 3600  # 連線開超過 12 小時就主動重登
QUOTE_FRESH_SEC = 15 * 60  # 舊報價不能當成連線還活著
SCHEDULED_SLOTS = ((8, 40), (14, 50))  # 每日主動重連時段 (hour, minute)；過了這個時間還沒做，補做一次


def _quiet_yfinance() -> None:
    """Yahoo often prints 'possibly delisted' when a fetch is empty. Not true."""
    global _YF_QUIET
    if _YF_QUIET:
        return
    _YF_QUIET = True
    import logging
    import warnings

    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    logging.getLogger("yfinance.scrapers").setLevel(logging.CRITICAL)
    warnings.filterwarnings("ignore", message=".*possibly delisted.*")
    warnings.filterwarnings("ignore", message=".*no price data found.*")


@contextlib.contextmanager
def _yf_silent():
    _quiet_yfinance()
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        yield


@dataclass(frozen=True)
class Quote:
    ticker: str
    last: float
    open: float | None = None
    high: float | None = None
    low: float | None = None
    prev_close: float | None = None
    ts: datetime | None = None
    source: str = "yahoo"
    delayed: bool = True


class NotConfigured(RuntimeError):
    """Backend selected but credentials / package missing. Do not login here."""


def now_taipei() -> datetime:
    return datetime.now(TZ)


def in_cash_session(now: datetime | None = None) -> bool:
    now = now or now_taipei()
    from tw_calendar import is_trading_day
    if not is_trading_day(now.date()):
        return False
    start = now.replace(hour=SESSION_START[0], minute=SESSION_START[1], second=0, microsecond=0)
    end = now.replace(hour=SESSION_END[0], minute=SESSION_END[1], second=0, microsecond=0)
    return start <= now <= end


def txf_night_bounds(now: datetime | None = None) -> tuple[datetime, datetime] | None:
    """Current or most recent TX night window (15:00–next 05:00). None if none today."""
    now = now or now_taipei()
    if now.hour < 5:
        start_day = (now - timedelta(days=1)).date()
    else:
        start_day = now.date()
    wd = start_day.weekday()
    if wd >= 5:
        return None
    start = datetime(start_day.year, start_day.month, start_day.day, 15, 0, 0, tzinfo=TZ)
    end = start + timedelta(hours=14)
    return start, end


def in_txf_night(now: datetime | None = None) -> bool:
    now = now or now_taipei()
    bounds = txf_night_bounds(now)
    if bounds is None:
        return False
    start, end = bounds
    return start <= now < end


def _shioaji_keys(sec: dict | None = None) -> tuple[str, str]:
    sec = sec if sec is not None else (load_secrets().get("shioaji") or {})
    key = str(sec.get("api_key") or os.environ.get("SJ_API_KEY") or "").strip()
    secret = str(sec.get("secret_key") or os.environ.get("SJ_SEC_KEY") or "").strip()
    return key, secret


def _simulation_forced(sec: dict | None = None) -> bool:
    """This project never logs into production trading."""
    sec = sec if sec is not None else (load_secrets().get("shioaji") or {})
    raw = sec.get("simulation", True)
    if raw is False or str(raw).strip().lower() in ("0", "false", "no"):
        return False
    return True


def _backend_name() -> str:
    env = (os.environ.get("QUOTE_BACKEND") or "").strip().lower()
    if env in ("yahoo", "shioaji"):
        return env
    try:
        from ui_settings import load_raw

        raw = (load_raw().get("quote") or {}).get("backend")
        if str(raw or "").strip().lower() in ("yahoo", "shioaji"):
            return str(raw).strip().lower()
    except Exception:
        pass
    data = load_secrets()
    key, secret = _shioaji_keys(data.get("shioaji") or {})
    file_b = str(data.get("backend") or "").strip().lower()
    if key and secret:
        if file_b in ("yahoo", "shioaji"):
            return file_b
        return "shioaji"
    if file_b in ("yahoo", "shioaji"):
        return file_b
    return "yahoo"


def load_secrets() -> dict:
    if not SECRETS_PATH.exists():
        return {}
    try:
        data = json.loads(SECRETS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _to_taipei_naive(idx: pd.DatetimeIndex) -> pd.DatetimeIndex:
    idx = pd.to_datetime(idx)
    if getattr(idx, "tz", None) is not None:
        return idx.tz_convert(TZ).tz_localize(None)
    return idx


_cache: dict[str, tuple[float, object]] = {}


def _cached(key: str, ttl: float, fn):
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (now, val)
    return val


def _quote_is_fresh(ts: datetime | None) -> bool:
    """昨收或停住的舊報價不算連線還活著，否則開太久也不會重登。"""
    if ts is None:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=TZ)
    else:
        ts = ts.astimezone(TZ)
    return abs((now_taipei() - ts).total_seconds()) <= QUOTE_FRESH_SEC


def _yahoo_symbols(ticker: str) -> list[str]:
    """四碼代號 Yahoo 要加後綴。上市 .TW、上櫃 .TWO，呼叫端再挑有資料的。"""
    t = str(ticker or "").strip()
    if t.isdigit():
        return [f"{t}.TW", f"{t}.TWO"]
    return [t]


class YahooFeed:
    """Current live source. Delayed. No account."""

    name = "yahoo"
    label = "Yahoo（約延遲 15 分）"
    delayed = True

    def _pull_symbol(self, symbol: str) -> Quote | None:
        try:
            import yfinance as yf

            last = None
            prev = None
            o = h = l = None
            ts = None
            hist = None
            with _yf_silent():
                t = yf.Ticker(symbol)
                fi = getattr(t, "fast_info", None)
                if fi is not None:
                    def _get(obj, *keys):
                        for k in keys:
                            try:
                                v = obj[k] if not isinstance(obj, dict) else obj.get(k)
                            except Exception:
                                v = getattr(obj, k, None) if not isinstance(obj, dict) else None
                            if v is not None:
                                try:
                                    f = float(v)
                                except (TypeError, ValueError):
                                    continue
                                if f > 0:
                                    return f
                        return None

                    last = _get(fi, "lastPrice", "last_price", "regularMarketPrice")
                    prev = _get(fi, "previousClose", "previous_close")
                    o = _get(fi, "open", "regularMarketOpen")
                    h = _get(fi, "dayHigh", "day_high")
                    l = _get(fi, "dayLow", "day_low")
                hist = t.history(period="1d", interval="1m")
            if hist is not None and not hist.empty and "Close" in hist.columns:
                hist = hist.copy()
                hist.index = _to_taipei_naive(hist.index)
                last = float(hist["Close"].iloc[-1])
                o = float(hist["Open"].iloc[0]) if "Open" in hist.columns else o
                h = float(hist["High"].max()) if "High" in hist.columns else h
                l = float(hist["Low"].min()) if "Low" in hist.columns else l
                ts = pd.Timestamp(hist.index[-1]).to_pydatetime()
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=TZ)
            if last is None or last <= 0:
                return None
            return Quote(
                ticker=symbol,
                last=last,
                open=o,
                high=h,
                low=l,
                prev_close=prev,
                ts=ts or now_taipei(),
                source=self.name,
                delayed=True,
            )
        except Exception:
            return None

    def last(self, ticker: str) -> Quote | None:
        ticker = ticker or INDEX_YAHOO

        def _pull() -> Quote | None:
            found = None
            for symbol in _yahoo_symbols(ticker):
                q = self._pull_symbol(symbol)
                if q is None:
                    continue
                if q.prev_close:
                    return q
                found = found or q
            return found

        return _cached(f"yahoo:last:{ticker}", POLL_SEC, _pull)

    def intraday(self, ticker: str) -> pd.DataFrame:
        ticker = ticker or INDEX_YAHOO

        def _pull() -> pd.DataFrame:
            try:
                import yfinance as yf

                with _yf_silent():
                    hist = yf.Ticker(ticker).history(period="1d", interval="1m")
            except Exception:
                return pd.DataFrame()
            if hist is None or hist.empty:
                return pd.DataFrame()
            out = hist.copy()
            out.index = _to_taipei_naive(out.index)
            keep = [c for c in ("Open", "High", "Low", "Close") if c in out.columns]
            return out[keep].dropna()

        return _cached(f"yahoo:1m:{ticker}", POLL_SEC, _pull)

    def session_bar(self, ticker: str) -> dict | None:
        q = self.last(ticker)
        df = self.intraday(ticker)
        if df is not None and not df.empty:
            return {
                "Open": float(df["Open"].iloc[0]) if "Open" in df.columns else float(df["Close"].iloc[0]),
                "High": float(df["High"].max()) if "High" in df.columns else float(df["Close"].max()),
                "Low": float(df["Low"].min()) if "Low" in df.columns else float(df["Close"].min()),
                "Close": float(df["Close"].iloc[-1]),
                "ts": pd.Timestamp(df.index[-1]),
            }
        if q is None:
            return None
        if q.open is None or q.high is None or q.low is None:
            return None
        return {
            "Open": float(q.open),
            "High": float(q.high),
            "Low": float(q.low),
            "Close": float(q.last),
            "ts": pd.Timestamp(q.ts) if q.ts is not None else pd.Timestamp(now_taipei()),
        }


def _num(obj, *names) -> float | None:
    for n in names:
        try:
            v = obj[n] if isinstance(obj, dict) else getattr(obj, n, None)
        except Exception:
            v = None
        if v is None:
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f > 0:
            return f
    return None


def _parse_ts(raw) -> datetime:
    if raw is None:
        return now_taipei()
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=TZ)
        return raw.astimezone(TZ)
    try:
        n = int(raw)
        if n > 10**15:
            n = n / 1e9
        # Shioaji snapshot ts 是「台北時間當 UTC」的 epoch
        return datetime.fromtimestamp(n, tz=timezone.utc).replace(tzinfo=TZ)
    except (TypeError, ValueError, OSError):
        try:
            ts = pd.Timestamp(raw)
            if ts.tzinfo is None:
                ts = ts.tz_localize(TZ)
            return ts.to_pydatetime()
        except Exception:
            return now_taipei()


class ShioajiFeed:
    """永豐模擬環境報價。沒有 place_order。simulation 不是 true 就拒絕登入。"""

    name = "shioaji"
    label = "永豐 Shioaji 模擬"
    delayed = False
    INDEX = INDEX_SHIOAJI

    def __init__(self) -> None:
        self.api = None
        self._lock = threading.RLock()
        self._ticks: dict[str, Quote] = {}
        self._sub: set[str] = set()
        self._yahoo = YahooFeed()
        self._last_good = 0.0
        self._login_at = 0.0
        self._session_down = False
        self._last_reconnect_attempt = 0.0
        self._scheduled_done: set[str] = set()
        self._bg_started = False
        self._start_bg()

    def available(self) -> bool:
        try:
            import shioaji  # noqa: F401
        except ImportError:
            return False
        key, secret = _shioaji_keys()
        return bool(key and secret)

    def _start_bg(self) -> None:
        if self._bg_started:
            return
        self._bg_started = True
        t = threading.Thread(target=self._bg_loop, name="sj-reconnect", daemon=True)
        t.start()

    def _bg_loop(self) -> None:
        while True:
            try:
                time.sleep(45)
                self._maybe_session_down_reconnect()
                self._maybe_age_reconnect()
                self._maybe_scheduled_reconnect()
                self._maybe_stale_reconnect()
                self._maybe_ensure_login()
            except Exception as exc:
                log.warning("shioaji bg loop: %s", exc)

    def _maybe_session_down_reconnect(self) -> None:
        if not self._session_down:
            return
        log.info("shioaji session down, re-login")
        if self.force_reconnect(reason="session down"):
            self._session_down = False

    def _maybe_age_reconnect(self) -> None:
        if self.api is None or self._login_at <= 0:
            return
        age = time.time() - self._login_at
        if age >= SESSION_MAX_AGE_SEC:
            log.info("shioaji session age %.1fh, re-login", age / 3600)
            self.force_reconnect(reason="session age")

    def _maybe_scheduled_reconnect(self) -> None:
        now = now_taipei()
        key = now.strftime("%Y-%m-%d")
        for h, m in SCHEDULED_SLOTS:
            slot = f"{key}-{h:02d}{m:02d}"
            if slot in self._scheduled_done:
                continue
            target = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if now < target:
                continue
            logged_in_at = datetime.fromtimestamp(self._login_at, TZ) if self._login_at else None
            if logged_in_at is not None and logged_in_at >= target:
                self._scheduled_done.add(slot)
                continue
            log.info("shioaji scheduled re-login at %02d:%02d", h, m)
            if self.force_reconnect(reason=f"schedule {h:02d}:{m:02d}"):
                self._scheduled_done.add(slot)
            return

    def _maybe_stale_reconnect(self) -> None:
        if self.api is None:
            return
        if not (in_cash_session() or in_txf_night()):
            return
        age = time.time() - self._last_good
        if self._last_good > 0 and age > TICK_STALE_SEC:
            log.info("shioaji stale ticks (%.0fs), reconnect", age)
            self.force_reconnect(reason="stale ticks")

    def _maybe_ensure_login(self) -> None:
        """登出後或重登失敗時，下一輪再試，不讓連線空著等到明天。"""
        if self.api is not None:
            return
        log.info("shioaji logged out, re-login")
        self.force_reconnect(reason="logged out")

    def force_reconnect(self, reason: str = "") -> bool:
        """重登一次。距離上次嘗試太近就略過。成功回 True。"""
        now = time.time()
        if now - self._last_reconnect_attempt < RECONNECT_MIN_INTERVAL:
            return False
        self._last_reconnect_attempt = now
        with self._lock:
            log.info("shioaji force reconnect (%s)", reason or "manual")
            self._logout()
            self._sub.clear()
            self._ticks.clear()
            try:
                self.connect()
            except Exception as exc:
                log.warning("shioaji reconnect failed: %s", exc)
            return self.api is not None

    def _mark_good(self) -> None:
        self._last_good = time.time()

    def connect(self) -> None:
        if self.api is not None:
            return
        with self._lock:
            if self.api is not None:
                return
            if not _simulation_forced():
                raise NotConfigured("此專案只准 simulation=true，不下真單。請改 broker_secrets.json")
            try:
                import shioaji as sj
            except ImportError as exc:
                raise NotConfigured("尚未 pip install shioaji") from exc
            key, secret = _shioaji_keys()
            if not key or not secret:
                raise NotConfigured(
                    "沒有 API Key。複製 paper/broker_secrets.example.json → "
                    "paper/broker_secrets.json 再填 api_key / secret_key"
                )
            api = sj.Shioaji(simulation=True)
            log.info("shioaji login simulation=True (quotes only, no orders)")
            api.login(api_key=key, secret_key=secret)
            self._bind_ticks(api)
            self._bind_session_down(api)
            self.api = api
            self._login_at = time.time()
            self._session_down = False
            self._mark_good()
            atexit.register(self._logout)

    def _logout(self) -> None:
        api = self.api
        self.api = None
        if api is None:
            return
        try:
            api.logout()
        except Exception:
            pass

    def _bind_ticks(self, api) -> None:
        def _store(tick) -> None:
            code = str(getattr(tick, "code", "") or "")
            last = _num(tick, "close", "price", "last_price")
            if not code or not last:
                return
            open_ = _num(tick, "open", "open_price")
            high = _num(tick, "high", "high_price")
            low = _num(tick, "low", "low_price")
            prev = None
            chg = getattr(tick, "change_price", None)
            try:
                if chg is not None:
                    prev = last - float(chg)
                    if prev <= 0:
                        prev = None
            except (TypeError, ValueError):
                prev = None
            q = Quote(
                ticker=code,
                last=last,
                open=open_,
                high=high,
                low=low,
                prev_close=prev,
                ts=_parse_ts(getattr(tick, "datetime", None) or getattr(tick, "ts", None)),
                source=self.name,
                delayed=False,
            )
            self._ticks[code] = q
            if code == INDEX_SHIOAJI:
                self._ticks[INDEX_YAHOO] = q
            if code.startswith("TXF"):
                self._ticks[TXF_FRONT] = q
            self._mark_good()

        def _cb(*args):
            tick = args[-1] if args else None
            if tick is not None:
                _store(tick)

        try:
            api.set_on_tick_stk_v1_callback(_cb)
        except Exception as exc:
            log.warning("shioaji tick callback: %s", exc)
        try:
            api.set_on_quote_idx_v1_callback(_cb)
        except Exception as exc:
            log.warning("shioaji idx callback: %s", exc)
        try:
            api.set_on_tick_fop_v1_callback(_cb)
        except Exception as exc:
            log.warning("shioaji fop callback: %s", exc)

    def _bind_session_down(self, api) -> None:
        def _down(*_args) -> None:
            # SDK 執行緒只做記號。真正登出／重登交給背景迴圈，避免在 callback 裡互相卡住。
            log.warning("shioaji session down callback")
            self._session_down = True

        try:
            api.set_session_down_callback(_down)
        except Exception as exc:
            log.warning("shioaji session down callback: %s", exc)

    def contract(self, ticker: str):
        self.connect()
        api = self.api
        if api is None:
            return None
        code = self.to_contract_id(ticker)
        getter = getattr(getattr(api, "contracts", None), "get", None)
        if callable(getter):
            try:
                c = getter(code)
                if c is not None:
                    return c
            except Exception:
                pass
        return None

    def _subscribe(self, ticker: str) -> None:
        code = self.to_contract_id(ticker)
        if code in self._sub:
            return
        c = self.contract(ticker)
        if c is None:
            return
        try:
            if hasattr(self.api, "subscribe"):
                self.api.subscribe(c, quote_type="tick")
            else:
                self.api.quote.subscribe(c, quote_type="tick")
            self._sub.add(code)
        except Exception as exc:
            log.warning("shioaji subscribe %s: %s", code, exc)
            self.force_reconnect(reason=f"subscribe fail {code}")

    def last(self, ticker: str) -> Quote | None:
        """同一條 Solace 連線不可並行 snapshots。報價本體持有鎖，Yahoo 退回在鎖外。"""
        ticker = ticker or INDEX_YAHOO
        with self._lock:
            q = self._last_locked(ticker)
        if q is not None:
            return q
        if str(ticker).upper().startswith("TX"):
            return None
        return self._yahoo.last(ticker)

    def _last_locked(self, ticker: str) -> Quote | None:
        code = self.to_contract_id(ticker)
        try:
            self.connect()
            self._subscribe(ticker)
        except Exception as exc:
            log.warning("shioaji last (%s): %s", ticker, exc)
            self.force_reconnect(reason="last connect/subscribe")
            return None
        hit = self._ticks.get(code) or self._ticks.get(ticker)
        if hit is None and str(code).startswith("TXF"):
            for k, v in self._ticks.items():
                if str(k).startswith("TXF"):
                    hit = v
                    break
        if hit is not None and hit.prev_close:
            self._mark_good()
            return hit

        def _snap() -> Quote | None:
            c = self.contract(ticker)
            if c is None:
                return None
            try:
                snaps = self.api.snapshots([c])
            except Exception as exc:
                log.warning("shioaji snapshots fail (%s): %s", ticker, exc)
                self.force_reconnect(reason="snapshots error")
                return None
            if not snaps:
                return None
            s = snaps[0]
            last = _num(s, "close", "price")
            if not last:
                return None
            prev = None
            chg = getattr(s, "change_price", None)
            try:
                if chg is not None:
                    prev = last - float(chg)
                    if prev <= 0:
                        prev = None
            except (TypeError, ValueError):
                prev = None
            q = Quote(
                ticker=ticker,
                last=last,
                open=_num(s, "open"),
                high=_num(s, "high"),
                low=_num(s, "low"),
                prev_close=prev,
                ts=_parse_ts(getattr(s, "ts", None) or getattr(s, "datetime", None)),
                source=self.name,
                delayed=False,
            )
            self._ticks[code] = q
            if str(code).startswith("TXF"):
                self._ticks[TXF_FRONT] = q
            if _quote_is_fresh(q.ts):
                self._mark_good()
            return q

        try:
            ttl = 2.0 if str(code).startswith("TXF") else POLL_SEC
            return _cached(f"sj:snap:{code}", ttl, _snap)
        except Exception as exc:
            log.warning("shioaji snapshot fallback yahoo (%s): %s", ticker, exc)
            self.force_reconnect(reason="snapshot exception")
            return None

    def intraday(self, ticker: str) -> pd.DataFrame:
        ticker = ticker or INDEX_YAHOO
        day = now_taipei().strftime("%Y-%m-%d")

        def _pull() -> pd.DataFrame:
            try:
                self.connect()
                c = self.contract(ticker)
                if c is None:
                    return pd.DataFrame()
                try:
                    raw = self.api.kbars(c, start=day, end=day)
                except Exception as exc:
                    log.warning("shioaji kbars error (%s): %s", ticker, exc)
                    self.force_reconnect(reason="kbars error")
                    return self._yahoo.intraday(ticker)
                if raw is None:
                    return pd.DataFrame()
                if isinstance(raw, pd.DataFrame):
                    df = raw.copy()
                elif isinstance(raw, dict):
                    df = pd.DataFrame(raw)
                elif hasattr(raw, 'keys'):
                    # shioaji KBars is mapping-like; pd.DataFrame(raw) raises
                    # ValueError: DataFrame constructor not properly called!
                    df = pd.DataFrame({k: raw[k] for k in raw.keys()})
                elif getattr(raw, 'Close', None) is not None:
                    df = pd.DataFrame(
                        {
                            'Open': raw.Open,
                            'High': raw.High,
                            'Low': raw.Low,
                            'Close': raw.Close,
                            'Volume': getattr(raw, 'Volume', None),
                            'ts': getattr(raw, 'ts', None),
                        }
                    )
                else:
                    return pd.DataFrame()
                if df is None or df.empty:
                    return pd.DataFrame()
                if "ts" in df.columns:
                    df.index = pd.to_datetime(df["ts"])
                df.index = _to_taipei_naive(pd.DatetimeIndex(df.index))
                keep = [c for c in ("Open", "High", "Low", "Close") if c in df.columns]
                if len(keep) < 4:
                    lower = {str(c).lower(): c for c in df.columns}
                    mapped = {}
                    for need in ("Open", "High", "Low", "Close"):
                        src = lower.get(need.lower())
                        if src is not None:
                            mapped[need] = df[src]
                    df = pd.DataFrame(mapped, index=df.index) if mapped else df
                    keep = [c for c in ("Open", "High", "Low", "Close") if c in df.columns]
                self._mark_good()
                return df[keep].dropna() if keep else pd.DataFrame()
            except Exception as exc:
                log.warning("shioaji kbars fallback yahoo (%s): %s", ticker, exc)
                self.force_reconnect(reason="kbars exception")
                return self._yahoo.intraday(ticker)

        return _cached(f"sj:1m:{ticker}", POLL_SEC, _pull)

    def session_bar(self, ticker: str) -> dict | None:
        q = self.last(ticker)
        df = self.intraday(ticker)
        if df is not None and not df.empty:
            return {
                "Open": float(df["Open"].iloc[0]) if "Open" in df.columns else float(df["Close"].iloc[0]),
                "High": float(df["High"].max()) if "High" in df.columns else float(df["Close"].max()),
                "Low": float(df["Low"].min()) if "Low" in df.columns else float(df["Close"].min()),
                "Close": float(df["Close"].iloc[-1]),
                "ts": pd.Timestamp(df.index[-1]),
            }
        if q is None or q.open is None or q.high is None or q.low is None:
            return None
        return {
            "Open": float(q.open),
            "High": float(q.high),
            "Low": float(q.low),
            "Close": float(q.last),
            "ts": pd.Timestamp(q.ts) if q.ts is not None else pd.Timestamp(now_taipei()),
        }

    @staticmethod
    def to_contract_id(ticker: str) -> str:
        t = str(ticker or "")
        if t in (INDEX_YAHOO, "TWII", INDEX_SHIOAJI, "^TWII"):
            return INDEX_SHIOAJI
        if t.upper().startswith("TX"):
            return t.upper()
        return t.split(".")[0]


class QuoteFeed:
    """yahoo, or shioaji simulation quotes. Never production orders."""

    def __init__(self) -> None:
        self.wanted = _backend_name()
        self.fallback = False
        if self.wanted == "shioaji":
            sj = ShioajiFeed()
            if not sj.available():
                try:
                    import shioaji  # noqa: F401
                    why = "API Key 空白或讀不到 broker_secrets.json"
                except ImportError:
                    why = "尚未安裝 shioaji（請用 .venv 跑 python quotes.py）"
                log.warning("shioaji requested but %s; using Yahoo", why)
                self.impl = YahooFeed()
                self.fallback = True
                return
            try:
                sj.connect()
                self.impl = sj
            except Exception as exc:
                log.warning("shioaji login failed, using Yahoo: %s", exc)
                self.impl = YahooFeed()
                self.fallback = True
        else:
            self.impl = YahooFeed()

    @property
    def name(self) -> str:
        return self.impl.name

    @property
    def label(self) -> str:
        if self.wanted == "shioaji" and self.fallback:
            return "Yahoo（永豐未接上，已退回）"
        return getattr(self.impl, "label", self.impl.name)

    @property
    def delayed(self) -> bool:
        return bool(getattr(self.impl, "delayed", True))

    def last(self, ticker: str) -> Quote | None:
        return self.impl.last(ticker)

    def intraday(self, ticker: str) -> pd.DataFrame:
        return self.impl.intraday(ticker)

    def session_bar(self, ticker: str) -> dict | None:
        return self.impl.session_bar(ticker)


_feed_lock = threading.Lock()
_feed: QuoteFeed | None = None


def get_feed() -> QuoteFeed:
    global _feed
    with _feed_lock:
        if _feed is None:
            _feed = QuoteFeed()
        return _feed


_TXF_KB: dict = {"t": 0.0, "key": "", "kb": None}


def _txf_kbars_cached(api, contract, start_d: str, end_d: str):
    key = f"{start_d}:{end_d}"
    now = time.time()
    if _TXF_KB["kb"] is not None and _TXF_KB["key"] == key and now - _TXF_KB["t"] < 20:
        return _TXF_KB["kb"]
    kb = api.kbars(contract, start=start_d, end=end_d)
    _TXF_KB["t"] = now
    _TXF_KB["key"] = key
    _TXF_KB["kb"] = kb
    return kb


def _txf_kbars_index(kb) -> pd.DatetimeIndex | None:
    ts_list = list(getattr(kb, "ts", None) or [])
    if not ts_list:
        return None
    idx = pd.to_datetime(ts_list, unit="ns")
    if getattr(idx, "tz", None) is None:
        idx = idx.tz_localize(TZ)
    else:
        idx = idx.tz_convert(TZ)
    return idx


def _txf_session_closes(kb, start: datetime, end: datetime) -> list[float]:
    idx = _txf_kbars_index(kb)
    if idx is None:
        return []
    closes = list(kb.Close)
    out: list[float] = []
    for i, ts in enumerate(idx):
        ts = ts.to_pydatetime()
        if start <= ts < end:
            out.append(float(closes[i]))
    return out


def _txf_session_ohlc(kb, start: datetime, end: datetime) -> dict | None:
    idx = _txf_kbars_index(kb)
    if idx is None:
        return None
    opens, highs, lows, closes = list(kb.Open), list(kb.High), list(kb.Low), list(kb.Close)
    night_o: list[float] = []
    night_h: list[float] = []
    night_l: list[float] = []
    night_c: list[float] = []
    line = []
    last_ts = None
    for i, ts in enumerate(idx):
        ts = ts.to_pydatetime()
        if ts < start or ts > end:
            continue
        o, h, l, cl = float(opens[i]), float(highs[i]), float(lows[i]), float(closes[i])
        night_o.append(o)
        night_h.append(h)
        night_l.append(l)
        night_c.append(cl)
        last_ts = ts
        if (not line) or (ts.minute % 5 == 0):
            line.append({"time": int(ts.timestamp()), "value": cl})
    if not night_c:
        return None
    return {
        "open": night_o[0],
        "high": max(night_h),
        "low": min(night_l),
        "close": night_c[-1],
        "line": line,
        "asof": last_ts.strftime("%H:%M:%S") if last_ts else "",
    }


def txf_night_payload() -> dict:
    """大台近月盤後（夜盤）報價。不成交。沒有 Shioaji 就不拿現貨加權充數。"""
    now = now_taipei()
    live = in_txf_night(now)
    out: dict = {
        "ok": False,
        "code": TXF_FRONT,
        "name": "臺股期貨近月",
        "month": "",
        "status": "盤後中" if live else "未開",
        "last": None, "open": None, "high": None, "low": None, "close": None,
        "chg": None, "chg_pct": None, "ref": None, "ref_src": "", "asof": "",
        "line": [],
        "note": "",
    }
    bounds = txf_night_bounds(now)
    if bounds is None:
        out["status"] = "未開"
        out["note"] = "今晚沒有盤後"
        return out
    start, end = bounds
    if now >= end:
        out["status"] = "已收"
    elif now < start:
        out["status"] = "未開"
    feed = get_feed()
    if getattr(feed, "name", "") != "shioaji":
        out["note"] = "沒有盤後報價"
        return out
    impl = feed.impl
    try:
        impl.connect()
        c = impl.contract(TXF_FRONT)
        if c is None:
            out["note"] = "沒有盤後報價"
            return out
        info = None
        try:
            info = impl.api.contracts.info(c)
        except Exception:
            info = None
        if info is not None:
            out["name"] = str(getattr(info, "name", "") or out["name"])
            out["month"] = str(getattr(info, "delivery_month", "") or "")
            ref = _num(info, "reference")
            if ref:
                out["ref"] = ref
                out["ref_src"] = "reference"
        if now < start:
            out["status"] = "未開"
            out["ok"] = True
            return out
        prev_d = (start - timedelta(days=1)).date()
        while prev_d.weekday() >= 5:
            prev_d -= timedelta(days=1)
        prev_start = datetime(prev_d.year, prev_d.month, prev_d.day, 15, 0, tzinfo=TZ)
        prev_end = prev_start + timedelta(hours=14)
        try:
            kb_span = _txf_kbars_cached(
                impl.api,
                c,
                prev_start.strftime("%Y-%m-%d"),
                now.strftime("%Y-%m-%d"),
            )
        except Exception as exc:
            log.warning("txf kbars: %s", exc)
            if hasattr(impl, "force_reconnect"):
                impl.force_reconnect(reason="txf kbars")
            out["note"] = "沒有盤後報價"
            return out
        # 優先：夜盤開始那天的日盤收盤（08:45–13:45）
        day_d = start.date()
        day_start = datetime(day_d.year, day_d.month, day_d.day, 8, 45, tzinfo=TZ)
        day_end = datetime(day_d.year, day_d.month, day_d.day, 13, 46, tzinfo=TZ)
        day_closes = _txf_session_closes(kb_span, day_start, day_end)
        if day_closes:
            out["ref"] = day_closes[-1]
            out["ref_src"] = "day_close"
        else:
            # 退回前一夜盤最後收盤
            prev_closes = _txf_session_closes(kb_span, prev_start, prev_end)
            if prev_closes:
                out["ref"] = prev_closes[-1]
                out["ref_src"] = "prev_night"
            # 再不行保留上面 contracts.info 的 reference
        q = impl.last(TXF_FRONT)
        if q is not None and q.last:
            out["last"] = q.last
            out["close"] = q.last
        night = _txf_session_ohlc(kb_span, start, min(now, end))
        if night:
            out["open"] = night["open"]
            out["high"] = night["high"]
            out["low"] = night["low"]
            out["close"] = night["close"]
            if out["last"] is None:
                out["last"] = night["close"]
            out["line"] = night["line"]
            if out.get("asof"):
                pass
            elif night["asof"]:
                out["asof"] = night["asof"]
        last = out["last"]
        ref = out["ref"]
        if last and ref:
            out["chg"] = last - ref
            out["chg_pct"] = (last - ref) / ref * 100
        if out["last"]:
            out["ok"] = True
        else:
            out["note"] = "沒有盤後報價"
    except Exception as exc:
        log.warning("txf night: %s", exc)
        if hasattr(impl, "force_reconnect"):
            impl.force_reconnect(reason="txf night")
        out["note"] = "沒有盤後報價"
    return out


def ping() -> dict:
    """Login check. Never prints secrets."""
    wanted = _backend_name()
    keys = bool(_shioaji_keys()[0] and _shioaji_keys()[1])
    out = {
        "wanted": wanted,
        "has_keys": keys,
        "simulation_required": True,
        "simulation_ok": _simulation_forced(),
        "secrets_path": str(SECRETS_PATH),
        "secrets_exists": SECRETS_PATH.exists(),
    }
    feed = get_feed()
    out["active"] = feed.name
    out["label"] = feed.label
    out["fallback"] = feed.fallback
    q = feed.last(INDEX_YAHOO)
    out["twii_last"] = None if q is None else q.last
    out["twii_source"] = None if q is None else q.source
    return out


def apply_session_bar(daily: pd.DataFrame, bar: dict | None, day=None) -> pd.DataFrame:
    """Replace or append today's OHLC on the daily TWII frame."""
    if daily is None or daily.empty or not bar:
        return daily
    day = pd.Timestamp(day if day is not None else now_taipei().date()).normalize()
    out = daily.copy()
    out.index = pd.to_datetime(out.index).normalize()
    for col in ("Open", "High", "Low", "Close"):
        if col not in out.columns:
            out[col] = pd.NA
    out.loc[day, "Open"] = float(bar["Open"])
    out.loc[day, "High"] = float(bar["High"])
    out.loc[day, "Low"] = float(bar["Low"])
    out.loc[day, "Close"] = float(bar["Close"])
    return out.sort_index()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    print(json.dumps(ping(), ensure_ascii=False, indent=2, default=str))
