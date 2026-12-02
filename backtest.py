"""Backtest de la MISMA lógica que usa el bot en vivo, sobre histórico público de BingX.

Uso (en tu PC, no hace falta en Railway):
    pip install -r requirements.txt
    python backtest.py                         # 30 monedas más líquidas, 30 días
    python backtest.py --days 60 --top 50
    python backtest.py --symbols BTC-USDT,SOL-USDT,DOGE-USDT --mode reversal

Simulación (conservadora):
  * Entrada = cierre de la vela de señal. Una posición por símbolo a la vez + cooldown.
  * Si en una misma vela se toca el stop y el objetivo, se asume que salta PRIMERO el stop.
  * Se descuenta el coste ida y vuelta (COST_PCT) expresado en R.
  * Modelo A: todo al TP1.  Modelo B: 50% en TP1, stop a break-even y 50% a TP2.
  * Salida por tiempo a las 96 velas (8 h) al cierre.
Resultados en múltiplos de R (1R = riesgo de la operación). NO incluye funding ni latencia.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import logging
from collections import defaultdict
from dataclasses import replace
from typing import Dict, List, Optional, Sequence, Tuple

import indicators as ind
from bingx import INTERVAL_MS, BingXClient, Candle
from config import Config
from scanner import DAY_MS, M5_MS, select_symbols
from strategy import Signal, evaluate

MAX_HOLD = 96


def fetch_history(client, symbol: str, interval: str, days: int, now_ms: int) -> List[Candle]:
    step = INTERVAL_MS[interval]
    per_call = 1440
    start_all = now_ms - days * DAY_MS
    end = now_ms
    out: Dict[int, Candle] = {}
    while end > start_all:
        start = max(start_all, end - per_call * step)
        batch = client.klines(symbol, interval, limit=per_call, start_ms=start, end_ms=end)
        if not batch:
            break
        for c in batch:
            out[c.t] = c
        end = start
    return [out[k] for k in sorted(out)]


def simulate_trade(sig: Signal, future: Sequence[Candle]) -> Tuple[float, float, int, str]:
    """Devuelve (R_modelo_A, R_modelo_B, velas, resultado) antes de costes."""
    long_ = sig.direction == "LONG"
    risk = abs(sig.entry - sig.stop)

    def hit_stop(c: Candle, level: float) -> bool:
        return c.l <= level if long_ else c.h >= level

    def hit_tp(c: Candle, level: float) -> bool:
        return c.h >= level if long_ else c.l <= level

    def r_of(price: float) -> float:
        return ((price - sig.entry) if long_ else (sig.entry - price)) / risk

    tp1_hit_at = None
    for i, c in enumerate(future[:MAX_HOLD], start=1):
        if hit_stop(c, sig.stop):
            return -1.0, -1.0, i, "SL"
        if hit_tp(c, sig.tp1):
            tp1_hit_at = i
            break
    if tp1_hit_at is None:
        horizon = future[:MAX_HOLD]
        if not horizon:
            return 0.0, 0.0, 0, "NA"
        r = r_of(horizon[-1].c)
        return r, r, len(horizon), "TIEMPO"

    # Modelo B: tras TP1, stop a break-even y objetivo TP2 para la mitad restante
    r_a = sig.rr1
    rest = 0.0
    outcome = "TP1"
    for c in future[tp1_hit_at:MAX_HOLD]:
        if hit_stop(c, sig.entry):
            rest, outcome = 0.0, "TP1+BE"
            break
        if hit_tp(c, sig.tp2):
            rest, outcome = sig.rr2, "TP2"
            break
    else:
        tail = future[tp1_hit_at:MAX_HOLD]
        rest = r_of(tail[-1].c) if tail else sig.rr1
        outcome = "TP1+tiempo"
    return r_a, 0.5 * sig.rr1 + 0.5 * rest, tp1_hit_at, outcome


def run_symbol(symbol: str, c5: List[Candle], daily: List[Candle], cfg: Config, now_ms: int) -> List[dict]:
    closed_daily = [d for d in daily if d.t + DAY_MS <= now_ms]
    if len(closed_daily) < cfg.atr_daily_len + 2:
        return []
    atr_series = ind.atr([d.h for d in closed_daily], [d.l for d in closed_daily], [d.c for d in closed_daily], cfg.atr_daily_len)
    opens = [d.t for d in closed_daily]
    trades: List[dict] = []
    busy_until = -1
    last_signal_t = -10**18
    for j in range(60, len(c5) - 1):
        cur = c5[j]
        if cur.t < busy_until or cur.t - last_signal_t < cfg.cooldown_min * 60_000:
            continue
        # contexto del día de `cur`: usa solo velas diarias que cerraron ANTES de que abriera ese día
        day_open = (cur.t // DAY_MS) * DAY_MS
        k = bisect.bisect_left(opens, day_open) - 1  # última vela diaria cerrada antes de este día
        if k < cfg.atr_daily_len or atr_series[k] is None:
            continue
        prev_close, atr_d = closed_daily[k].c, atr_series[k]
        d = (cur.c - prev_close) / atr_d
        if not (cfg.zone_min <= abs(d) <= cfg.zone_max):
            continue
        window = c5[max(0, j + 1 - cfg.klines_5m_limit): j + 1]
        sig = evaluate(symbol, window, prev_close, atr_d, cfg)
        if sig is None:
            continue
        r_a, r_b, bars, outcome = simulate_trade(sig, c5[j + 1:])
        cost = sig.cost_r
        trades.append({
            "symbol": symbol, "time": cur.t, "direction": sig.direction, "setup": sig.setup,
            "score": sig.score, "d_atr": round(sig.d_atr, 2), "risk_pct": round(sig.risk_pct, 3),
            "rr1": round(sig.rr1, 2), "outcome": outcome, "bars": bars,
            "R_A": round(r_a - cost, 3), "R_B": round(r_b - cost, 3),
        })
        busy_until = cur.t + max(bars, 1) * M5_MS
        last_signal_t = cur.t
    return trades


def summarize(trades: List[dict], label: str) -> str:
    if not trades:
        return f"{label}: 0 operaciones"
    n = len(trades)
    wins_a = sum(1 for t in trades if t["R_A"] > 0)
    gp_a = sum(t["R_A"] for t in trades if t["R_A"] > 0)
    gl_a = -sum(t["R_A"] for t in trades if t["R_A"] <= 0)
    pf_a = gp_a / gl_a if gl_a > 0 else float("inf")
    avg_a = sum(t["R_A"] for t in trades) / n
    avg_b = sum(t["R_B"] for t in trades) / n
    return (
        f"{label}: {n} ops | acierto TP1 {wins_a / n * 100:.0f}% | "
        f"R medio A (todo TP1) {avg_a:+.2f} | R medio B (50/50+BE) {avg_b:+.2f} | PF(A) {pf_a:.2f}"
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--top", type=int, default=30, help="nº de monedas más líquidas (si no se da --symbols)")
    ap.add_argument("--symbols", type=str, default="", help="lista separada por comas")
    ap.add_argument("--mode", choices=["auto", "reversal", "continuation"], default=None)
    ap.add_argument("--csv", type=str, default="backtest_trades.csv")
    args = ap.parse_args()

    logging.basicConfig(level=logging.WARNING)
    cfg = Config.from_env()
    if args.mode:
        cfg = replace(cfg, signal_mode=args.mode)
    client = BingXClient(base_urls=cfg.bingx_base_urls, rps=cfg.rate_limit_rps)
    import time

    now_ms = int(time.time() * 1000)
    if args.symbols:
        symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    else:
        universe = set(select_symbols(client.contracts(), cfg))
        tickers = client.tickers()
        ranked = sorted((s for s in universe if s in tickers), key=lambda s: -tickers[s][1])
        symbols = ranked[: args.top]
    print(f"Backtest {args.days} días · {len(symbols)} símbolos · modo={cfg.signal_mode}")

    all_trades: List[dict] = []
    for i, sym in enumerate(symbols, start=1):
        try:
            daily = client.klines(sym, "1d", limit=min(args.days + 60, 1000))
            c5 = fetch_history(client, sym, "5m", args.days, now_ms)
            c5 = [c for c in c5 if c.t + M5_MS <= now_ms]
            tr = run_symbol(sym, c5, daily, cfg, now_ms)
        except Exception as exc:
            print(f"  [{i}/{len(symbols)}] {sym}: error {exc}")
            continue
        all_trades.extend(tr)
        print(f"  [{i}/{len(symbols)}] {sym}: {len(c5)} velas 5m, {len(tr)} operaciones")

    print("\n" + summarize(all_trades, "TOTAL"))
    groups: Dict[str, List[dict]] = defaultdict(list)
    for t in all_trades:
        groups[f"{t['setup']} {t['direction']}"].append(t)
    for key in sorted(groups):
        print("  " + summarize(groups[key], key))
    if all_trades:
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(all_trades[0].keys()))
            w.writeheader()
            w.writerows(all_trades)
        print(f"\nDetalle guardado en {args.csv}")
    print("\nAviso: histórico ≠ futuro. Con pocas operaciones (<100) las cifras no son concluyentes.")


if __name__ == "__main__":
    main()
