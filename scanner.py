"""Orquestación: carga el universo, el contexto diario y escanea tras cada cierre de vela de 5m.

Flujo eficiente (unas ~700 monedas en BingX):
  1. Una vez al día (tras el cierre diario) y en el arranque: 1 llamada de velas 1d por símbolo
     -> cierre de ayer y ATR diario.
  2. Cada vela de 5m cerrada: 1 llamada al ticker masivo -> posición en ATR de cada moneda.
     Solo las que están cerca de la zona 2-3 ATR (prefiltro) piden velas de 5m y se evalúan.
"""
from __future__ import annotations

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

import indicators as ind
from bingx import BingXError, Candle
from config import Config
from state import State
from strategy import Signal, evaluate
from telegram_bot import format_signal

log = logging.getLogger("scanner")

DAY_MS = 86_400_000
M5_MS = 300_000
CONTRACT_REFRESH_MS = 6 * 3_600_000
MIN_DAILY_REFRESH_GAP_MS = 600_000


@dataclass
class DailyCtx:
    prev_close: float
    atr: float
    last_closed_t: int  # apertura de la última vela diaria cerrada


def select_symbols(contracts: List[dict], cfg: Config) -> List[str]:
    """Contratos USDT-M online, sin TradFi (acciones/forex/materias primas) ni exclusiones."""
    exclude = re.compile(cfg.exclude_regex) if cfg.exclude_regex else None
    only = {s.upper() for s in cfg.only_symbols}
    banned = {s.upper() for s in cfg.exclude_symbols}
    out: List[str] = []
    for c in contracts:
        sym = str(c.get("symbol", "")).upper()
        if not sym.endswith("-USDT"):
            continue
        try:
            if int(c.get("status", 1)) != 1:  # 1 = online
                continue
        except (TypeError, ValueError):
            continue
        if exclude and exclude.match(sym):
            continue
        if sym in banned or (only and sym not in only):
            continue
        out.append(sym)
    return sorted(set(out))


class Scanner:
    def __init__(self, cfg: Config, client, notifier, state: State, clock: Callable[[], float] = time.time):
        self.cfg = cfg
        self.client = client
        self.notifier = notifier
        self.state = state
        self.clock = clock
        self.symbols: List[str] = []
        self.ctx: Dict[str, DailyCtx] = {}
        self.last_contract_refresh = 0
        self.last_daily_refresh = 0
        self.fail_count = 0
        self.ready_notified = False
        self.last_heartbeat = 0.0
        self.last_radar: List[Tuple[str, float]] = []
        self.last_stats = {"symbols": 0, "with_ctx": 0, "candidates": 0, "signals": 0}

    # --------------------------------------------------------------------------- utilidades
    def _pmap(self, fn, items):
        results = {}
        with ThreadPoolExecutor(max_workers=self.cfg.workers) as ex:
            futs = {ex.submit(fn, it): it for it in items}
            for fut in as_completed(futs):
                it = futs[fut]
                try:
                    results[it] = fut.result()
                except Exception as exc:  # un símbolo roto no debe parar el escaneo
                    log.warning("%s: %s", it, exc)
                    results[it] = None
        return results

    def notify(self, text: str) -> None:
        try:
            self.notifier.send(text)
        except Exception:
            log.exception("No pude enviar a Telegram")

    # --------------------------------------------------------------------------- carga de datos
    def refresh_contracts(self, now_ms: int) -> List[str]:
        raw = self.client.contracts()
        symbols = select_symbols(raw, self.cfg)
        if not symbols:
            raise RuntimeError("BingX no devolvió contratos utilizables")
        new = [s for s in symbols if s not in self.ctx]
        self.symbols = symbols
        self.last_contract_refresh = now_ms
        log.info("Contratos: %d crudos -> %d tras filtros (%d sin contexto diario)", len(raw), len(symbols), len(new))
        return new

    def _load_daily(self, symbol: str, now_ms: int) -> Optional[DailyCtx]:
        candles = self.client.klines(symbol, "1d", limit=self.cfg.klines_daily_limit)
        closed = [c for c in candles if c.t + DAY_MS <= now_ms]  # solo días ya cerrados
        if len(closed) < self.cfg.atr_daily_len + 1:
            return None
        atr_series = ind.atr([c.h for c in closed], [c.l for c in closed], [c.c for c in closed], self.cfg.atr_daily_len)
        atr_d = atr_series[-1]
        if not atr_d or atr_d <= 0:
            return None
        return DailyCtx(prev_close=closed[-1].c, atr=atr_d, last_closed_t=closed[-1].t)

    def refresh_daily(self, symbols: List[str], now_ms: int, full: bool = True) -> None:
        t0 = time.time()
        res = self._pmap(lambda s: self._load_daily(s, now_ms), symbols)
        ok = {s: r for s, r in res.items() if r is not None}
        for s in symbols:
            if s in ok:
                self.ctx[s] = ok[s]
            else:
                self.ctx.pop(s, None)  # sin histórico suficiente (listado reciente) o error
        if full:
            self.last_daily_refresh = now_ms
        log.info(
            "Contexto diario: %d/%d símbolos OK (%d sin histórico suficiente o con error) en %.0fs",
            len(ok), len(symbols), len(symbols) - len(ok), time.time() - t0,
        )

    def _ctx_stale(self, now_ms: int) -> bool:
        if not self.ctx:
            return True
        ts = sorted(c.last_closed_t for c in self.ctx.values())
        median_t = ts[len(ts) // 2]
        return now_ms >= median_t + 2 * DAY_MS  # ya cerró otra vela diaria

    # --------------------------------------------------------------------------- escaneo
    def _check_symbol(self, item) -> Optional[Signal]:
        symbol, qv, now_ms = item
        candles = self.client.klines(symbol, "5m", limit=self.cfg.klines_5m_limit)
        closed = [c for c in candles if c.t + M5_MS <= now_ms]
        if len(closed) < 60:
            return None
        if now_ms - (closed[-1].t + M5_MS) > M5_MS + 20_000:
            return None  # la última vela cerrada es vieja (sin datos recientes)
        c = self.ctx[symbol]
        return evaluate(symbol, closed, c.prev_close, c.atr, self.cfg, quote_volume=qv)

    def scan_once(self) -> List[Signal]:
        cfg = self.cfg
        now_ms = int(self.clock() * 1000)

        if not self.symbols or now_ms - self.last_contract_refresh > CONTRACT_REFRESH_MS:
            new = self.refresh_contracts(now_ms)
            if self.ctx and new:  # símbolos recién listados: carga solo esos
                self.refresh_daily(new, now_ms, full=False)
        if self._ctx_stale(now_ms) and now_ms - self.last_daily_refresh >= MIN_DAILY_REFRESH_GAP_MS:
            self.refresh_daily(self.symbols, now_ms)

        tickers = self.client.tickers()
        lo = cfg.zone_min - cfg.prefilter_margin
        hi = cfg.zone_max + cfg.prefilter_margin
        candidates: List[Tuple[str, float, int]] = []
        radar: List[Tuple[str, float]] = []
        for sym, ctx in self.ctx.items():
            if now_ms >= ctx.last_closed_t + 2 * DAY_MS:
                continue  # contexto diario desfasado (ya cerró otro día): no evaluar con datos viejos
            t = tickers.get(sym)
            if not t:
                continue
            last, qv = t
            if qv < cfg.min_quote_volume_usdt:
                continue
            d = (last - ctx.prev_close) / ctx.atr
            if lo <= abs(d) <= hi:
                candidates.append((sym, qv, now_ms))
            if cfg.zone_min <= abs(d) <= cfg.zone_max:
                radar.append((sym, d))
        radar.sort(key=lambda x: -abs(x[1]))
        self.last_radar = radar

        res = self._pmap(self._check_symbol, candidates) if candidates else {}
        signals = [s for s in res.values() if s is not None]
        signals = [s for s in signals if not self.state.in_cooldown(s.symbol, now_ms, cfg.cooldown_min)]
        signals.sort(key=lambda s: (-s.score, -s.rr1, s.symbol))

        self.last_stats = {
            "symbols": len(self.symbols), "with_ctx": len(self.ctx),
            "candidates": len(candidates), "signals": len(signals),
        }
        log.info(
            "Escaneo: %d símbolos con contexto, %d en/cerca de zona, %d señales nuevas",
            len(self.ctx), len(candidates), len(signals),
        )

        sent = signals[: cfg.max_signals_per_scan]
        for sig in sent:
            log.info("SEÑAL %s %s %s score=%d/%d D=%+.2f", sig.direction, sig.symbol, sig.setup, sig.score, sig.max_score, sig.d_atr)
            if self.notifier.send(format_signal(sig)):
                self.state.mark(sig.symbol, now_ms)
        if sent:
            self.state.save()
        extra = signals[cfg.max_signals_per_scan:]
        if extra:
            names = ", ".join(f"{s.direction} {s.symbol}" for s in extra[:15])
            self.notify(f"ℹ️ {len(extra)} señales más no enviadas (tope {cfg.max_signals_per_scan} por escaneo): {names}")

        self._maybe_heartbeat(now_ms)
        return sent

    # --------------------------------------------------------------------------- mensajes de estado
    def _maybe_heartbeat(self, now_ms: int) -> None:
        hours = self.cfg.heartbeat_hours
        if hours <= 0:
            return
        now_s = now_ms / 1000
        if self.last_heartbeat == 0.0:
            self.last_heartbeat = now_s  # el primer latido llega pasado el intervalo
            return
        if now_s - self.last_heartbeat < hours * 3600:
            return
        self.last_heartbeat = now_s
        zone = ", ".join(f"{s} {d:+.2f}" for s, d in self.last_radar[:10]) or "ninguna"
        self.notify(
            "✅ <b>Bot activo</b>\n"
            f"Monitorizando {self.last_stats['with_ctx']} monedas (de {self.last_stats['symbols']}).\n"
            f"En zona {self.cfg.zone_min:g}–{self.cfg.zone_max:g} ATR ahora: {zone}"
        )

    def _announce_ready(self) -> None:
        if self.ready_notified:
            return
        self.ready_notified = True
        cfg = self.cfg
        self.notify(
            "🚀 <b>Bot de señales iniciado</b>\n"
            f"Monedas monitorizadas: {len(self.ctx)} (de {len(self.symbols)} contratos cripto)\n"
            f"Zona: {cfg.zone_min:g}–{cfg.zone_max:g} ATR diario · modo: {cfg.signal_mode}\n"
            f"Vol 24h mínimo: {cfg.min_quote_volume_usdt:,.0f} USDT · escaneo cada vela de 5m cerrada"
        )

    # --------------------------------------------------------------------------- bucle principal
    def _sleep_until_next_candle(self) -> None:
        now = self.clock()
        target = (int(now // 300) + 1) * 300 + self.cfg.scan_delay_seconds
        time.sleep(max(0.0, target - now))

    def run_forever(self) -> None:
        log.info("Arrancando: primer escaneo inmediato (carga de contratos e histórico diario)")
        first = True
        while True:
            if not first:
                self._sleep_until_next_candle()
            first = False
            try:
                self.scan_once()
                self._announce_ready()
                self.fail_count = 0
            except Exception as exc:
                self.fail_count += 1
                if isinstance(exc, BingXError):
                    log.error("Fallo en el escaneo (%d seguidos): %s", self.fail_count, exc)
                else:
                    log.exception("Fallo inesperado en el escaneo (%d seguidos)", self.fail_count)
                if self.fail_count == 3:
                    self.notify(f"⚠️ El bot lleva 3 escaneos fallidos seguidos. Último error: {str(exc)[:300]}")
