"""Cliente mínimo de la API pública de BingX (futuros perpetuos USDT-M). No necesita API key.

Endpoints usados (todos públicos):
  GET /openApi/swap/v2/quote/contracts   lista de contratos
  GET /openApi/swap/v2/quote/ticker      ticker 24h de TODOS los símbolos en una sola llamada
  GET /openApi/swap/v3/quote/klines      velas (máx. 1440 por llamada)
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

import requests

log = logging.getLogger("bingx")

INTERVAL_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "1d": 86_400_000}
DEFAULT_BASE_URLS = ["https://open-api.bingx.com", "https://open-api.bingx.pro"]
RATE_LIMIT_CODES = {"100410", "100421"}


class Candle(NamedTuple):
    t: int  # apertura, ms UTC
    o: float
    h: float
    l: float
    c: float
    v: float


class BingXError(Exception):
    pass


class RateLimiter:
    """Limitador global (seguro entre hilos): como mucho `rps` peticiones por segundo."""

    def __init__(self, rps: float):
        self.interval = 1.0 / max(rps, 0.1)
        self._next = 0.0
        self._lock = threading.Lock()

    def acquire(self) -> None:
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self.interval
            wait = start - now
        if wait > 0:
            time.sleep(wait)


def parse_klines(data) -> List[Candle]:
    """Acepta velas como lista [openTime, o, h, l, c, volume, closeTime] o como dict
    {open, high, low, close, volume, time}. Devuelve velas ordenadas, sin duplicados."""
    out: Dict[int, Candle] = {}
    for row in data or []:
        try:
            if isinstance(row, dict):
                t = int(row.get("time", row.get("openTime", row.get("t"))))
                o, h, l, c = (float(row[k]) for k in ("open", "high", "low", "close"))
                v = float(row.get("volume") or 0.0)
            else:
                t = int(row[0])
                o, h, l, c = float(row[1]), float(row[2]), float(row[3]), float(row[4])
                v = float(row[5]) if len(row) > 5 else 0.0
        except (KeyError, TypeError, ValueError, IndexError):
            continue
        if min(o, h, l, c) <= 0 or h < l:
            continue
        out[t] = Candle(t, o, h, l, c, v)
    return [out[k] for k in sorted(out)]


class BingXClient:
    def __init__(
        self,
        base_urls: Optional[Sequence[str]] = None,
        rps: float = 8.0,
        timeout: float = 15.0,
        max_retries: int = 4,
        session: Optional[requests.Session] = None,
    ):
        self.base_urls = list(base_urls or DEFAULT_BASE_URLS)
        self.timeout = timeout
        self.max_retries = max_retries
        self.limiter = RateLimiter(rps)
        self.session = session or requests.Session()
        self.session.headers.update(
            {"User-Agent": "Mozilla/5.0 (compatible; atr-signal-bot/1.0)", "Accept": "application/json"}
        )
        self._idx = 0
        self._needs_timestamp = False

    # ----------------------------------------------------------------------------------------
    def _rotate(self) -> None:
        if len(self.base_urls) > 1:
            self._idx = (self._idx + 1) % len(self.base_urls)

    def _request(self, path: str, params: Optional[dict] = None):
        last_err: object = None
        for attempt in range(self.max_retries):
            base = self.base_urls[self._idx % len(self.base_urls)]
            q = dict(params or {})
            if self._needs_timestamp:
                q["timestamp"] = int(time.time() * 1000)
            self.limiter.acquire()
            try:
                resp = self.session.get(base + path, params=q, timeout=self.timeout)
            except requests.RequestException as exc:
                last_err = exc
                self._rotate()
                time.sleep(min(2**attempt, 8))
                continue

            if resp.status_code in (403, 451):
                last_err = f"HTTP {resp.status_code} desde {base} (¿IP/región bloqueada? prueba otra región en Railway)"
                self._rotate()
                time.sleep(1.0)
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                last_err = f"HTTP {resp.status_code} desde {base}"
                time.sleep(min(2**attempt, 10))
                continue

            try:
                js = resp.json()
            except ValueError:
                last_err = "respuesta no es JSON"
                time.sleep(min(2**attempt, 8))
                continue

            if not isinstance(js, dict):
                return js
            code = str(js.get("code", 0))
            if code in ("0", ""):
                return js.get("data")
            msg = str(js.get("msg", ""))
            if "timestamp" in msg.lower() and not self._needs_timestamp:
                self._needs_timestamp = True  # este endpoint exige timestamp: reintenta con él
                continue
            if code in RATE_LIMIT_CODES or "rate limit" in msg.lower() or "too many" in msg.lower():
                last_err = f"límite de peticiones (code={code})"
                time.sleep(min(2 ** (attempt + 1), 15))
                continue
            raise BingXError(f"code={code} msg={msg} path={path} params={params}")
        raise BingXError(f"Fallo tras {self.max_retries} intentos en {path}: {last_err}")

    # ----------------------------------------------------------------------------------------
    def contracts(self) -> List[dict]:
        data = self._request("/openApi/swap/v2/quote/contracts")
        return [d for d in (data or []) if isinstance(d, dict)]

    def tickers(self) -> Dict[str, Tuple[float, float]]:
        """symbol -> (lastPrice, quoteVolume 24h en USDT)."""
        data = self._request("/openApi/swap/v2/quote/ticker")
        if isinstance(data, dict):
            data = [data]
        out: Dict[str, Tuple[float, float]] = {}
        for d in data or []:
            try:
                out[str(d["symbol"])] = (float(d["lastPrice"]), float(d.get("quoteVolume") or 0.0))
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def klines(
        self,
        symbol: str,
        interval: str,
        limit: int = 500,
        start_ms: Optional[int] = None,
        end_ms: Optional[int] = None,
    ) -> List[Candle]:
        params: dict = {"symbol": symbol, "interval": interval, "limit": min(int(limit), 1440)}
        if start_ms is not None:
            params["startTime"] = int(start_ms)
        if end_ms is not None:
            params["endTime"] = int(end_ms)
        return parse_klines(self._request("/openApi/swap/v3/quote/klines", params))
