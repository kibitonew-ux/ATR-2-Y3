"""
Escaner personal de BINANCE FUTUROS (perpetuos USDT) en velas de 5m con alertas a tu Telegram.
NO ejecuta ordenes. Te avisa de la ENTRADA (con stop y objetivos) y despues de la SALIDA,
para que operes tu manualmente.

Disparador (al cierre de cada vela de 5m), LONG (SHORT = espejo):
  1. Volumen de la vela >= VOL_RATIO x el promedio de las ultimas WINDOW velas.
  2. Cuerpo entre MIN_BODY_ATR y MAX_BODY_ATR veces el ATR (fuerza real, pero no agotada).
  3. Cierra rompiendo el maximo de las ultimas WINDOW velas (ruptura de estructura).
  4. Cierra en el tramo alto de su rango (CLOSE_POS) -> sin mecha de rechazo.
  5. Flujo agresivo (taker buy) >= TAKER_MIN del volumen -> compradores empujando.
Salida (se vigila cada vela de 5m cerrada tras la senal): stop, TP1 (+1R, 50% y stop a BE),
TP2 (+2R), ruptura falsa, stop por tiempo y trailing tras TP1.
"""
import asyncio
import collections
import json
import logging
import os
import time

import httpx
import websockets

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

INTERVAL = "5m"
WINDOW = int(os.environ.get("WINDOW", "20"))                  # velas de referencia
ATR_LEN = int(os.environ.get("ATR_LEN", "14"))
VOL_RATIO = float(os.environ.get("VOL_RATIO", "3"))           # volumen vs promedio
MIN_QUOTE_VOL = float(os.environ.get("MIN_QUOTE_VOL", "150000"))   # USDT en la vela de senal
MIN_AVG_QUOTE = float(os.environ.get("MIN_AVG_QUOTE", "40000"))    # liquidez media por vela 5m
MIN_BODY_ATR = float(os.environ.get("MIN_BODY_ATR", "1.0"))
MAX_BODY_ATR = float(os.environ.get("MAX_BODY_ATR", "3.5"))   # evita entrar en velas ya agotadas
MAX_MOVE_PCT = float(os.environ.get("MAX_MOVE_PCT", "6"))
CLOSE_POS = float(os.environ.get("CLOSE_POS", "0.70"))        # cierre en el 30% extremo del rango
TAKER_MIN = float(os.environ.get("TAKER_MIN", "0.58"))        # % de agresion a favor
SIDES = os.environ.get("SIDES", "both").lower()               # both | long | short
STOP_ATR = float(os.environ.get("STOP_ATR", "1.5"))           # stop maximo en ATR
CHASE_ATR = float(os.environ.get("CHASE_ATR", "0.3"))         # no entrar si se alejo mas de esto
MIN_RISK_PCT = float(os.environ.get("MIN_RISK_PCT", "0.3"))   # stop demasiado corto = se lo comen las comisiones
TIME_STOP = int(os.environ.get("TIME_STOP", "6"))             # velas (6 = 30 min) sin llegar a TP1
COOLDOWN = int(os.environ.get("COOLDOWN", "1200"))            # seg entre senales por par
MAX_OPEN = int(os.environ.get("MAX_OPEN", "4"))               # senales abiertas a la vez
MAX_PER_HOUR = int(os.environ.get("MAX_PER_HOUR", "6"))
STREAMS_PER_CONN = int(os.environ.get("STREAMS_PER_CONN", "100"))
EXCLUDE = {x.strip().upper() for x in os.environ.get(
    "EXCLUDE", "XAU,XAG,XPT,XPD,EUR,GBP,BTCDOM,DEFI,TSLA,NVDA,AAPL,AMZN,GOOGL,MSFT,META,COIN,"
               "MSTR,CRCL,HOOD,PLTR,INTC,QQQ,SPY,NBIS,SNDK,SOXS").split(",") if x.strip()}
SKIP_TYPES = {"INDEX", "COMMODITY", "EQUITY", "TRADFI", "STOCK", "FX"}

REST = os.environ.get("BINANCE_REST_F", "https://fapi.binance.com")
# Desde 2026-04-23 los streams de mercado de futuros SOLO llegan por /market (el /ws y /stream
# antiguos conectan pero no envian nada).
WS_BASE = os.environ.get("BINANCE_WS_F", "wss://fstream.binance.com/market/stream?streams=")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)   # la URL de Telegram lleva el token
log = logging.getLogger("bot")

Candle = collections.namedtuple("Candle", "t o h l c q tq")
HIST: dict[str, collections.deque] = {}
OPEN: dict[str, dict] = {}
LAST_SIGNAL: dict[str, float] = {}
SENT_TIMES: list = []
STATS = {"n": 0, "wins": 0, "r": 0.0}
_tasks: set = set()
CLIENT: httpx.AsyncClient | None = None


def p(x: float) -> str:
    return f"{x:.6g}"


# ---------------------------------------------------------------- Telegram
async def _send(text: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for _ in range(3):
        try:
            r = await CLIENT.post(url, json={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                                             "disable_web_page_preview": True}, timeout=10)
            if r.status_code == 429:
                await asyncio.sleep(r.json().get("parameters", {}).get("retry_after", 3))
                continue
            if r.status_code >= 400:
                log.error("Telegram %s: %s", r.status_code, r.text)
            return
        except Exception as e:
            log.error("Error enviando a Telegram: %s", e)
            await asyncio.sleep(2)


def notify(text: str):
    t = asyncio.create_task(_send(text))
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


# ---------------------------------------------------------------- universo y precarga
async def fetch_symbols(client):
    for attempt in range(5):
        try:
            r = await client.get(REST + "/fapi/v1/exchangeInfo", timeout=20)
            r.raise_for_status()
            out, skipped = [], 0
            for s in r.json()["symbols"]:
                base = s.get("baseAsset", "")
                if (s.get("status") != "TRADING" or s.get("contractType") != "PERPETUAL"
                        or s.get("quoteAsset") != "USDT" or not base.isascii()):
                    continue
                if (base.upper() in EXCLUDE or base.upper().removeprefix("1000") in EXCLUDE
                        or s.get("underlyingType", "COIN").upper() in SKIP_TYPES):
                    skipped += 1
                    continue
                out.append(s["symbol"])
            log.info("Perpetuos USDT: %d (excluidos no-cripto: %d)", len(out), skipped)
            return out
        except Exception as e:
            log.warning("No pude leer exchangeInfo (%s), reintento %d", e, attempt + 1)
            await asyncio.sleep(10 * (attempt + 1))
    raise RuntimeError("No se pudo obtener la lista de pares de Binance Futures "
                       "(si ves 451/403, cambia la region del servicio en Railway)")


async def preload(client, symbols):
    """Precarga las ultimas velas cerradas para no esperar 100 min de calentamiento."""
    sem = asyncio.Semaphore(8)
    ok = 0

    async def one(sym):
        nonlocal ok
        async with sem:
            try:
                r = await client.get(REST + "/fapi/v1/klines",
                                     params={"symbol": sym, "interval": INTERVAL, "limit": WINDOW + 6},
                                     timeout=15)
                r.raise_for_status()
                rows = r.json()[:-1]                      # descarta la vela en curso
                HIST[sym] = collections.deque(
                    (Candle(int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]),
                            float(k[7]), float(k[10])) for k in rows), maxlen=WINDOW + 6)
                ok += 1
            except Exception:
                pass
            await asyncio.sleep(0.05)

    await asyncio.gather(*(one(s) for s in symbols))
    log.info("Historico precargado: %d/%d pares", ok, len(symbols))


# ---------------------------------------------------------------- disparador
def atr(h: list) -> float:
    last = h[-(ATR_LEN + 1):]
    trs = [max(c.h - c.l, abs(c.h - pc.c), abs(c.l - pc.c)) for pc, c in zip(last, last[1:])]
    return sum(trs) / len(trs) if trs else 0.0


def trigger(h: collections.deque, k: Candle):
    if len(h) < max(WINDOW, ATR_LEN + 1):
        return None
    prev = list(h)
    ref = prev[-WINDOW:]
    avg_q = sum(x.q for x in ref) / WINDOW
    if avg_q < MIN_AVG_QUOTE or k.q < MIN_QUOTE_VOL:
        return None
    ratio = k.q / avg_q
    if ratio < VOL_RATIO:
        return None
    a = atr(prev)
    rng, body = k.h - k.l, k.c - k.o
    if a <= 0 or rng <= 0 or k.o <= 0:
        return None
    if not (MIN_BODY_ATR * a <= abs(body) <= MAX_BODY_ATR * a) or abs(body) / k.o * 100 > MAX_MOVE_PCT:
        return None
    taker = k.tq / k.q if k.q else 0.5
    if body > 0 and SIDES in ("both", "long"):
        level = max(x.h for x in ref)
        if k.c > level and (k.c - k.l) / rng >= CLOSE_POS and taker >= TAKER_MIN:
            return 1, level, ratio, abs(body) / a, taker, a
    elif body < 0 and SIDES in ("both", "short"):
        level = min(x.l for x in ref)
        if k.c < level and (k.h - k.c) / rng >= CLOSE_POS and (1 - taker) >= TAKER_MIN:
            return -1, level, ratio, abs(body) / a, 1 - taker, a
    return None


def open_signal(sym: str, k: Candle, trig):
    s, level, ratio, body_atr, flow, a = trig
    now = time.time()
    SENT_TIMES[:] = [t for t in SENT_TIMES if t > now - 3600]
    if (sym in OPEN or now - LAST_SIGNAL.get(sym, 0) < COOLDOWN or len(OPEN) >= MAX_OPEN
            or len(SENT_TIMES) >= MAX_PER_HOUR):
        return
    entry = k.c
    stop = max(k.l - 0.1 * a, entry - STOP_ATR * a) if s > 0 else min(k.h + 0.1 * a, entry + STOP_ATR * a)
    r = (entry - stop) * s
    if r <= 0 or r / entry * 100 < MIN_RISK_PCT:
        return
    tp1, tp2 = entry + s * r, entry + s * 2 * r
    max_entry = entry + s * CHASE_ATR * a
    LAST_SIGNAL[sym] = now
    SENT_TIMES.append(now)
    OPEN[sym] = {"s": s, "entry": entry, "stop": stop, "r": r, "tp1": tp1, "tp2": tp2, "level": level,
                 "t": k.t, "n": 0, "hit1": False, "prev_ext": k.l if s > 0 else k.h}
    side = "LONG" if s > 0 else "SHORT"
    dot = "🟢" if s > 0 else "🔴"
    base = sym[:-4]
    notify(
        f"{dot} <b>ENTRADA {side} {sym}</b> (futuros, 5m)\n"
        f"Entrar a mercado AHORA solo si el precio {'≤' if s > 0 else '≥'} <b>{p(max_entry)}</b> "
        f"(cierre de la vela: {p(entry)}). Si ya se alejo, NO persigas.\n"
        f"Stop: <b>{p(stop)}</b> (-{r / entry * 100:.2f}%) - ponlo en el exchange al entrar\n"
        f"TP1: {p(tp1)} (+1R) -> cierra 50% y mueve el stop a {p(entry)}\n"
        f"TP2: {p(tp2)} (+2R) -> cierra el resto\n"
        f"Salida anticipada: vela 5m que cierre {'bajo' if s > 0 else 'sobre'} {p(level)} "
        f"(ruptura falsa) o {TIME_STOP * 5} min sin llegar a TP1. Te aviso.\n"
        f"Por que: volumen {ratio:.1f}x | cuerpo {body_atr:.1f}xATR | agresion {'compradora' if s > 0 else 'vendedora'} "
        f"{flow * 100:.0f}% | rompe el {'maximo' if s > 0 else 'minimo'} de {WINDOW} velas\n"
        f"Tamano: arriesga como mucho 1% de la cuenta (tamano = 1% de cuenta / {r / entry * 100:.2f}%)\n"
        f"https://www.binance.com/en/futures/{sym}")
    log.info("SENAL %s %s entry=%s stop=%s", side, sym, p(entry), p(stop))


# ---------------------------------------------------------------- seguimiento y salida
def finish(sym: str, pos: dict, r_total: float, title: str, detail: str):
    OPEN.pop(sym, None)
    STATS["n"] += 1
    STATS["wins"] += r_total > 0
    STATS["r"] += r_total
    side = "LONG" if pos["s"] > 0 else "SHORT"
    notify(f"⚪ <b>SALIDA {side} {sym}</b>: {title}\n{detail}\n"
           f"Resultado teorico: <b>{r_total:+.2f}R</b>\n"
           f"Sesion: {STATS['n']} senales | {STATS['wins'] / STATS['n'] * 100:.0f}% positivas | "
           f"media {STATS['r'] / STATS['n']:+.2f}R")


def update_position(sym: str, pos: dict, k: Candle):
    s, r, entry = pos["s"], pos["r"], pos["entry"]
    pos["n"] += 1
    adverse, fav = (k.l, k.h) if s > 0 else (k.h, k.l)
    stop_hit = (adverse - pos["stop"]) * s <= 0
    reach = lambda lvl: (fav - lvl) * s >= 0
    r_close = (k.c - entry) * s / r
    ext = k.l if s > 0 else k.h
    if not pos["hit1"]:
        if stop_hit:                      # si stop y TP caen en la misma vela, asumimos el stop (conservador)
            finish(sym, pos, -1.0, "STOP tocado", f"Cierra todo si no se ejecuto tu stop (nivel {p(pos['stop'])}).")
        elif reach(pos["tp1"]):
            pos["hit1"], pos["stop"] = True, entry
            if reach(pos["tp2"]):
                finish(sym, pos, 1.5, "TP1 y TP2 alcanzados", f"Cierra todo (TP2 {p(pos['tp2'])}).")
                return
            notify(f"🎯 <b>TP1 {sym}</b> alcanzado ({p(pos['tp1'])})\n"
                   f"Cierra 50% y mueve el stop a break-even <b>{p(entry)}</b>. Resto va a TP2 {p(pos['tp2'])}.")
        elif (k.c - pos["level"]) * s < 0 and pos["n"] <= 3:
            finish(sym, pos, r_close, "RUPTURA FALSA", f"La vela cerro de vuelta dentro del rango ({p(k.c)}). Sal a mercado.")
        elif pos["n"] >= TIME_STOP:
            finish(sym, pos, r_close, "STOP POR TIEMPO",
                   f"{TIME_STOP * 5} min sin llegar a TP1: el impulso se agoto. Sal a mercado ({p(k.c)}).")
    else:
        r_rest = 0.5 + 0.5 * r_close
        if stop_hit:
            finish(sym, pos, 0.5, "Break-even tras TP1", "Cierra el resto en break-even.")
        elif reach(pos["tp2"]):
            finish(sym, pos, 1.5, "TP2 alcanzado", f"Cierra el resto ({p(pos['tp2'])}).")
        elif (k.c - pos["prev_ext"]) * s < 0:
            finish(sym, pos, r_rest, "TRAILING", f"La vela cerro {'bajo el minimo' if s > 0 else 'sobre el maximo'} "
                                                 f"de la anterior. Cierra el resto a mercado ({p(k.c)}).")
        elif pos["n"] >= TIME_STOP * 2:
            finish(sym, pos, r_rest, "TIEMPO MAXIMO", f"Cierra el resto a mercado ({p(k.c)}).")
    pos["prev_ext"] = ext


# ---------------------------------------------------------------- websockets
def on_closed(sym: str, k: Candle):
    h = HIST.setdefault(sym, collections.deque(maxlen=WINDOW + 6))
    if h and k.t <= h[-1].t:
        return
    pos = OPEN.get(sym)
    if pos and k.t > pos["t"]:
        update_position(sym, pos, k)
    elif not pos:
        trig = trigger(h, k)
        if trig:
            open_signal(sym, k, trig)
    h.append(k)


async def watch_group(group):
    url = WS_BASE + "/".join(f"{s.lower()}@kline_{INTERVAL}" for s in group)
    backoff = 5
    while True:
        try:
            async with websockets.connect(url, ping_interval=20, max_size=2**22) as ws:
                log.info("Conectado a %d pares", len(group))
                backoff = 5
                async for raw in ws:
                    if '"x":true' not in raw:           # solo velas cerradas (evita parsear ~99% de mensajes)
                        continue
                    k = json.loads(raw).get("data", {}).get("k")
                    if k and k.get("x"):
                        on_closed(k["s"], Candle(int(k["t"]), float(k["o"]), float(k["h"]), float(k["l"]),
                                                 float(k["c"]), float(k["q"]), float(k["Q"])))
        except Exception as e:
            log.warning("Conexion caida (%s). Reintento en %ds", e, backoff)
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 120)


async def main():
    global CLIENT
    async with httpx.AsyncClient() as client:
        CLIENT = client
        symbols = await fetch_symbols(client)
        await preload(client, symbols)
        notify(f"<b>Bot iniciado (FUTUROS, 5m)</b>: {len(symbols)} perpetuos USDT.\n"
               f"Recibiras ENTRADA (con stop, TP1, TP2) y SALIDA de cada senal. "
               f"Volumen >= {VOL_RATIO:g}x + ruptura de {WINDOW} velas + agresion >= {TAKER_MIN * 100:.0f}%. "
               f"Maximo {MAX_PER_HOUR} senales/hora.")
        groups = [symbols[i:i + STREAMS_PER_CONN] for i in range(0, len(symbols), STREAMS_PER_CONN)]
        await asyncio.gather(*(watch_group(g) for g in groups))


if __name__ == "__main__":
    asyncio.run(main())
