"""Lógica de señales.

Contexto diario (solo días CERRADOS):
    cierre_ayer = cierre de la última vela diaria cerrada
    ATR_d       = ATR de Wilder (14) de las velas diarias cerradas
    D           = (cierre de la vela 5m - cierre_ayer) / ATR_d

Hay candidato cuando zone_min <= |D| <= zone_max (por defecto 2 a 3 ATR diarios).
La evidencia académica en cripto muestra que a corto plazo conviven momentum y reversión, así que
el bot NO adivina la dirección: exige confirmación en la vela de 5m cerrada y elige el setup:

  REVERSIÓN (contra el movimiento)   rechazo obligatorio + >= min_confluence de:
                                       RSI agotado, volumen clímax, precio estirado vs EMA21
  CONTINUACIÓN (a favor)             vela de impulso + ruptura obligatorias + >= min_confluence de:
                                       tendencia alineada (EMA9/EMA21), volumen, RSI sano

Si no hay confirmación, NO hay señal. Todo se evalúa sobre velas cerradas (no repinta).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

import indicators as ind
from bingx import Candle
from config import Config

LADDER = (3.0, 2.5, 2.0, 1.5, 1.0, 0.5, 0.0)  # niveles de ATR diario usados como objetivos


@dataclass
class Signal:
    symbol: str
    direction: str  # "LONG" | "SHORT"
    setup: str  # "REVERSAL" | "CONTINUATION"
    entry: float
    stop: float
    tp1: float
    tp2: float
    risk_pct: float
    rr1: float
    rr2: float
    cost_r: float
    d_atr: float  # posición del precio en ATR diarios respecto al cierre de ayer (con signo)
    prev_close: float
    atr_d: float
    rsi: float
    vol_ratio: float
    score: int
    max_score: int
    checks: List[Tuple[str, bool]] = field(default_factory=list)
    candle_t: int = 0  # apertura (ms) de la vela de 5m que generó la señal
    tp1_note: str = ""
    tp2_note: str = ""
    quote_volume: float = 0.0


def _mean(xs: Sequence[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _stop_and_risk(direction: str, entry: float, extreme: float, atr5: float, cfg: Config):
    buf = cfg.sl_buffer_atr * atr5
    if direction == "SHORT":
        structural = (extreme + buf) - entry
    else:
        structural = entry - (extreme - buf)
    risk = max(structural, cfg.min_risk_atr * atr5)
    if risk > cfg.max_risk_atr * atr5:
        return None
    stop = entry + risk if direction == "SHORT" else entry - risk
    return stop, risk


def _ladder_targets(ad: float, step: float = 0.5):
    """Próximos niveles diarios (múltiplos de 0.5 ATR) hacia el cierre de ayer, a >= `step` ATR."""
    levels = [k for k in LADDER if k <= ad - step + 1e-9]
    if not levels:
        return None
    return levels[0], (levels[1] if len(levels) > 1 else None)


def _finish(
    *, symbol, direction, setup, entry, risk, stop, tp1, tp2, tp1_note, tp2_note, d, prev_close, atr_d,
    rsi_now, vol_ratio, checks, score, max_score, candle_t, qv, cfg: Config
) -> Optional[Signal]:
    risk_pct = risk / entry * 100.0
    if risk_pct <= 0:
        return None
    cost_r = cfg.cost_pct / risk_pct
    if cost_r > cfg.max_cost_r:
        return None
    rr1 = abs(tp1 - entry) / risk
    rr2 = abs(tp2 - entry) / risk
    if rr1 < cfg.min_rr:
        return None
    return Signal(
        symbol=symbol, direction=direction, setup=setup, entry=entry, stop=stop, tp1=tp1, tp2=tp2,
        risk_pct=risk_pct, rr1=rr1, rr2=rr2, cost_r=cost_r, d_atr=d, prev_close=prev_close, atr_d=atr_d,
        rsi=rsi_now, vol_ratio=vol_ratio, score=score, max_score=max_score, checks=checks,
        candle_t=candle_t, tp1_note=tp1_note, tp2_note=tp2_note, quote_volume=qv,
    )


def evaluate(
    symbol: str,
    candles: Sequence[Candle],
    prev_close: float,
    atr_d: float,
    cfg: Config,
    quote_volume: float = 0.0,
) -> Optional[Signal]:
    """Evalúa la ÚLTIMA vela cerrada de 5m. `candles` debe contener solo velas cerradas."""
    if len(candles) < 60 or atr_d <= 0 or prev_close <= 0:
        return None
    last = candles[-1]
    d = (last.c - prev_close) / atr_d
    ad = abs(d)
    if not (cfg.zone_min <= ad <= cfg.zone_max):
        return None
    ext = 1 if d > 0 else -1

    highs = [c.h for c in candles]
    lows = [c.l for c in candles]
    closes = [c.c for c in candles]
    vols = [c.v for c in candles]

    atr5 = ind.atr(highs, lows, closes, cfg.atr_5m_len)[-1]
    rsi_s = ind.rsi(closes, 14)
    ema9 = ind.ema(closes, 9)
    ema21 = ind.ema(closes, 21)
    if not atr5 or atr5 <= 0 or rsi_s[-1] is None or ema9[-1] is None or ema21[-1] is None or ema21[-4] is None:
        return None
    if any(x is None for x in rsi_s[-6:]):
        return None

    found: List[Signal] = []
    if cfg.signal_mode in ("auto", "reversal"):
        s = _reversal(symbol, candles, ext, d, prev_close, atr_d, atr5, rsi_s, ema21, vols, cfg, quote_volume)
        if s:
            found.append(s)
    if cfg.signal_mode in ("auto", "continuation"):
        s = _continuation(symbol, candles, ext, d, prev_close, atr_d, atr5, rsi_s, ema9, ema21, vols, cfg, quote_volume)
        if s:
            found.append(s)
    if not found:
        return None
    return max(found, key=lambda s: (s.score, s.rr1))


# ---------------------------------------------------------------------------------------------
def _reversal(symbol, candles, ext, d, prev_close, atr_d, atr5, rsi_s, ema21, vols, cfg, qv) -> Optional[Signal]:
    c0, c1 = candles[-1], candles[-2]
    rng = c0.h - c0.l
    if rng <= 0:
        return None
    upper = c0.h - max(c0.o, c0.c)
    lower = min(c0.o, c0.c) - c0.l
    recent = candles[-6:]
    rsi_recent = [x for x in rsi_s[-6:] if x is not None]

    if ext == 1:  # precio muy por encima del cierre de ayer -> SHORT
        direction = "SHORT"
        rejection = c0.c < c0.o and (upper / rng >= cfg.wick_ratio or c0.c < c1.l)
        peak = max(c.h for c in recent)
        rsi_extreme = max(rsi_recent)
        rsi_ok = rsi_extreme >= cfg.rsi_overbought and rsi_s[-1] < rsi_extreme
        stretch = (peak - ema21[-1]) / atr5
        extreme = max(c.h for c in candles[-cfg.sl_lookback:])
    else:  # precio muy por debajo del cierre de ayer -> LONG
        direction = "LONG"
        rejection = c0.c > c0.o and (lower / rng >= cfg.wick_ratio or c0.c > c1.h)
        trough = min(c.l for c in recent)
        rsi_extreme = min(rsi_recent)
        rsi_ok = rsi_extreme <= cfg.rsi_oversold and rsi_s[-1] > rsi_extreme
        stretch = (ema21[-1] - trough) / atr5
        extreme = min(c.l for c in candles[-cfg.sl_lookback:])

    avg20 = _mean(vols[-23:-3])
    vol_ok = avg20 > 0 and max(vols[-3:]) >= cfg.vol_mult * avg20
    stretch_ok = stretch >= cfg.stretch_atr
    if not rejection:
        return None
    extras = [rsi_ok, vol_ok, stretch_ok]
    if sum(extras) < cfg.min_confluence:
        return None

    entry = c0.c
    sr = _stop_and_risk(direction, entry, extreme, atr5, cfg)
    if sr is None:
        return None
    stop, risk = sr
    targets = _ladder_targets(abs(d))
    if targets is None:
        return None
    k1, k2 = targets
    if k2 is None:
        k2 = max(k1 - 0.5, 0.0)
    sign = 1 if ext == 1 else -1
    tp1 = prev_close + sign * k1 * atr_d
    tp2 = prev_close + sign * k2 * atr_d
    if (direction == "SHORT" and tp1 >= entry) or (direction == "LONG" and tp1 <= entry):
        return None

    avg_prev = _mean(vols[-21:-1])
    return _finish(
        symbol=symbol, direction=direction, setup="REVERSAL", entry=entry, risk=risk, stop=stop,
        tp1=tp1, tp2=tp2, tp1_note=f"nivel {sign * k1 + 0.0:+.1f} ATR diario", tp2_note=f"nivel {sign * k2 + 0.0:+.1f} ATR diario",
        d=d, prev_close=prev_close, atr_d=atr_d, rsi_now=rsi_s[-1],
        vol_ratio=(c0.v / avg_prev) if avg_prev > 0 else 0.0,
        checks=[
            ("Rechazo en la vela de 5m", True),
            ("RSI agotado y girando", rsi_ok),
            ("Volumen clímax", vol_ok),
            ("Precio estirado vs EMA21", stretch_ok),
        ],
        score=1 + sum(extras), max_score=4, candle_t=c0.t, qv=qv, cfg=cfg,
    )


def _continuation(
    symbol, candles, ext, d, prev_close, atr_d, atr5, rsi_s, ema9, ema21, vols, cfg, qv
) -> Optional[Signal]:
    c0 = candles[-1]
    rng = c0.h - c0.l
    if rng <= 0:
        return None
    n = cfg.breakout_lookback
    if len(candles) < n + 2:
        return None
    body = abs(c0.c - c0.o)
    prior = candles[-1 - n:-1]
    rsi_now = rsi_s[-1]

    if ext == 1:  # impulso alcista -> LONG a favor
        direction = "LONG"
        strong = c0.c > c0.o and body / rng >= cfg.cont_body_ratio and (c0.c - c0.l) / rng >= cfg.cont_close_pos
        breakout = c0.c > max(c.h for c in prior)
        trend_ok = ema9[-1] > ema21[-1] and ema21[-1] > ema21[-4] and c0.c > ema9[-1]
        rsi_ok = 55.0 <= rsi_now <= cfg.cont_rsi_max
        extreme = min(c.l for c in candles[-cfg.cont_sl_lookback:])
    else:  # impulso bajista -> SHORT a favor
        direction = "SHORT"
        strong = c0.c < c0.o and body / rng >= cfg.cont_body_ratio and (c0.h - c0.c) / rng >= cfg.cont_close_pos
        breakout = c0.c < min(c.l for c in prior)
        trend_ok = ema9[-1] < ema21[-1] and ema21[-1] < ema21[-4] and c0.c < ema9[-1]
        rsi_ok = (100.0 - cfg.cont_rsi_max) <= rsi_now <= 45.0
        extreme = max(c.h for c in candles[-cfg.cont_sl_lookback:])

    avg_prev = _mean(vols[-21:-1])
    vol_ok = avg_prev > 0 and c0.v >= cfg.vol_mult * avg_prev
    if not (strong and breakout):
        return None
    extras = [trend_ok, vol_ok, rsi_ok]
    if sum(extras) < cfg.min_confluence:
        return None

    entry = c0.c
    sr = _stop_and_risk(direction, entry, extreme, atr5, cfg)
    if sr is None:
        return None
    stop, risk = sr
    m1 = max(1.5, cfg.min_rr)
    m2 = m1 * 2.0
    sgn = 1 if direction == "LONG" else -1
    tp1 = entry + sgn * m1 * risk
    tp2 = entry + sgn * m2 * risk

    return _finish(
        symbol=symbol, direction=direction, setup="CONTINUATION", entry=entry, risk=risk, stop=stop,
        tp1=tp1, tp2=tp2, tp1_note=f"{m1:.1f}R", tp2_note=f"{m2:.1f}R", d=d, prev_close=prev_close,
        atr_d=atr_d, rsi_now=rsi_now, vol_ratio=(c0.v / avg_prev) if avg_prev > 0 else 0.0,
        checks=[
            ("Vela de impulso + ruptura", True),
            ("Tendencia alineada (EMA9/EMA21)", trend_ok),
            ("Volumen en expansión", vol_ok),
            ("RSI con recorrido", rsi_ok),
        ],
        score=1 + sum(extras), max_score=4, candle_t=c0.t, qv=qv, cfg=cfg,
    )
