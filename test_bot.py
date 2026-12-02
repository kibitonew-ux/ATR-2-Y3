"""Pruebas offline con datos sintéticos. Ejecutar:  python -m unittest -v test_bot"""
from __future__ import annotations

import json
import os
import random
import tempfile
import unittest

import indicators as ind
from bingx import BingXClient, Candle, parse_klines
from config import Config
from scanner import DAY_MS, M5_MS, Scanner, select_symbols
from state import State
from strategy import evaluate
from telegram_bot import Telegram, fmt_price, format_signal

PREV_CLOSE = 100.0
ATR_D = 2.5


def make_candles(kind: str, t_end_open: int):
    """Velas de 5m sintéticas; la última abre en t_end_open. Cierre de ayer = 100, ATR diario = 2.5."""
    rnd = random.Random(7)
    rows = []  # (o, h, l, c, v)
    px = 100.0
    for _ in range(140):  # lateral alrededor de 100 (sin deriva)
        o = px
        c = 100.0 + rnd.uniform(-0.2, 0.2)
        h = max(o, c) + rnd.uniform(0.02, 0.12)
        l = min(o, c) - rnd.uniform(0.02, 0.12)
        rows.append((o, h, l, c, 100 + rnd.uniform(-10, 10)))
        px = c
    for i in range(14):  # rampa alcista fuerte (+0.42 por vela)
        o = px
        c = px + 0.42
        rows.append((o, c + 0.08, o - 0.03, c, 160 + i * 9))
        px = c
    if kind == "reversal_short":
        # vela de rechazo: abre arriba, mecha superior larga y cierra bajista
        rows.append((px + 0.2, px + 1.0, px - 0.45, px - 0.25, 330))
    elif kind == "continuation_long":
        # vela de impulso que rompe el máximo reciente y cierra en máximos
        rows.append((px, px + 0.95, px - 0.02, px + 0.92, 340))
    elif kind == "flat":
        rows.append((px, px + 0.1, px - 0.1, px + 0.02, 100))
    n = len(rows)
    start = t_end_open - (n - 1) * M5_MS
    return [Candle(start + i * M5_MS, *r[:4], r[4]) for i, r in enumerate(rows)]


def mirror(candles, pivot=PREV_CLOSE):
    """Refleja las velas respecto al cierre de ayer: convierte un escenario alcista en bajista."""
    return [Candle(c.t, 2 * pivot - c.o, 2 * pivot - c.l, 2 * pivot - c.h, 2 * pivot - c.c, c.v) for c in candles]


class IndicatorTests(unittest.TestCase):
    def test_atr_constant_range(self):
        h = [11.0] * 30
        l = [9.0] * 30
        c = [10.0] * 30
        self.assertAlmostEqual(ind.atr(h, l, c, 14)[-1], 2.0, places=9)

    def test_atr_wilder_matches_manual(self):
        h = [10, 12, 11, 13, 14, 12, 13]
        l = [8, 9, 9, 10, 11, 10, 11]
        c = [9, 11, 10, 12, 13, 11, 12]
        tr = ind.true_range(h, l, c)
        manual = sum(tr[:3]) / 3
        manual = (manual * 2 + tr[3]) / 3
        self.assertAlmostEqual(ind.atr(h, l, c, 3)[3], manual, places=9)

    def test_rsi_extremes(self):
        up = [float(i) for i in range(1, 40)]
        self.assertEqual(ind.rsi(up, 14)[-1], 100.0)
        down = [float(i) for i in range(40, 1, -1)]
        self.assertAlmostEqual(ind.rsi(down, 14)[-1], 0.0, places=9)

    def test_ema_constant(self):
        self.assertAlmostEqual(ind.ema([5.0] * 50, 9)[-1], 5.0, places=9)


class ParsingTests(unittest.TestCase):
    def test_parse_list_and_dict_formats(self):
        as_list = [[2000, "1", "2", "0.5", "1.5", "10", 2999], [1000, "1", "1.2", "0.9", "1.1", "5", 1999]]
        as_dict = [{"time": 1000, "open": "1", "high": "1.2", "low": "0.9", "close": "1.1", "volume": "5"}]
        a = parse_klines(as_list)
        self.assertEqual([c.t for c in a], [1000, 2000])  # ordena y acepta lista
        b = parse_klines(as_dict)
        self.assertEqual(b[0].c, 1.1)

    def test_parse_skips_garbage(self):
        self.assertEqual(parse_klines([[1, "x"], None, {"foo": 1}, [5, "0", "1", "1", "1", "1"]]), [])

    def test_select_symbols_filters_tradfi_and_offline(self):
        cfg = Config()
        contracts = [
            {"symbol": "BTC-USDT", "status": 1},
            {"symbol": "NCSKTSLA2USD-USDT", "status": 1},
            {"symbol": "NCCOGOLD2USD-USDT", "status": 1},
            {"symbol": "NCFXEUR2USD-USDT", "status": 1},
            {"symbol": "NCCO1OILWTI2USD-USDT", "status": 1},
            {"symbol": "OLD-USDT", "status": 0},
            {"symbol": "ETH-USDC", "status": 1},
            {"symbol": "NCASH-USDT", "status": 1},  # cripto real que empieza por NC: debe pasar
        ]
        self.assertEqual(select_symbols(contracts, cfg), ["BTC-USDT", "NCASH-USDT"])
        cfg.only_symbols = ["BTC-USDT"]
        self.assertEqual(select_symbols(contracts, cfg), ["BTC-USDT"])


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Config()
        self.t_end = 1_800_000_000_000

    def test_reversal_short_when_extended_up_with_rejection(self):
        candles = make_candles("reversal_short", self.t_end)
        sig = evaluate("TEST-USDT", candles, PREV_CLOSE, ATR_D, self.cfg, 5e6)
        self.assertIsNotNone(sig)
        self.assertEqual((sig.direction, sig.setup), ("SHORT", "REVERSAL"))
        self.assertGreater(sig.stop, sig.entry)
        self.assertLess(sig.tp1, sig.entry)
        self.assertLess(sig.tp2, sig.tp1)
        self.assertGreaterEqual(sig.rr1, self.cfg.min_rr)
        self.assertTrue(2.0 <= sig.d_atr <= 3.0)

    def test_reversal_long_mirror(self):
        candles = mirror(make_candles("reversal_short", self.t_end))
        sig = evaluate("TEST-USDT", candles, PREV_CLOSE, ATR_D, self.cfg, 5e6)
        self.assertIsNotNone(sig)
        self.assertEqual((sig.direction, sig.setup), ("LONG", "REVERSAL"))
        self.assertLess(sig.stop, sig.entry)
        self.assertGreater(sig.tp1, sig.entry)
        self.assertLess(sig.d_atr, 0)

    def test_continuation_long_and_short(self):
        candles = make_candles("continuation_long", self.t_end)
        sig = evaluate("TEST-USDT", candles, PREV_CLOSE, ATR_D, self.cfg)
        self.assertIsNotNone(sig)
        self.assertEqual((sig.direction, sig.setup), ("LONG", "CONTINUATION"))
        self.assertAlmostEqual(sig.rr1, 1.5, places=6)
        self.assertAlmostEqual(sig.rr2, 3.0, places=6)
        sig2 = evaluate("TEST-USDT", mirror(candles), PREV_CLOSE, ATR_D, self.cfg)
        self.assertEqual((sig2.direction, sig2.setup), ("SHORT", "CONTINUATION"))

    def test_mode_filters(self):
        cand = make_candles("reversal_short", self.t_end)
        self.cfg.signal_mode = "continuation"
        self.assertIsNone(evaluate("T", cand, PREV_CLOSE, ATR_D, self.cfg))
        cand = make_candles("continuation_long", self.t_end)
        self.cfg.signal_mode = "reversal"
        self.assertIsNone(evaluate("T", cand, PREV_CLOSE, ATR_D, self.cfg))

    def test_no_signal_without_confirmation(self):
        candles = make_candles("flat", self.t_end)  # en zona pero sin vela de rechazo ni impulso
        self.assertIsNone(evaluate("T", candles, PREV_CLOSE, ATR_D, self.cfg))

    def test_no_signal_outside_zone(self):
        candles = make_candles("reversal_short", self.t_end)
        self.assertIsNotNone(evaluate("T", candles, PREV_CLOSE, ATR_D, self.cfg))
        # ATR diario enorme -> |D| < 2 ;  ATR diario diminuto -> |D| > 3
        self.assertIsNone(evaluate("T", candles, PREV_CLOSE, 4.0, self.cfg))
        self.assertIsNone(evaluate("T", candles, PREV_CLOSE, 1.5, self.cfg))

    def test_cost_filter_blocks_tight_stops(self):
        candles = make_candles("reversal_short", self.t_end)
        self.cfg.max_cost_r = 0.01  # coste máximo casi nulo -> nada pasa
        self.assertIsNone(evaluate("T", candles, PREV_CLOSE, ATR_D, self.cfg))

    def test_needs_history(self):
        candles = make_candles("reversal_short", self.t_end)[-40:]
        self.assertIsNone(evaluate("T", candles, PREV_CLOSE, ATR_D, self.cfg))


class FakeNotifier:
    def __init__(self):
        self.messages = []

    def send(self, text):
        self.messages.append(text)
        return True


class FakeClient:
    """Cliente falso: un símbolo con setup de reversión, otro plano y uno TradFi."""

    def __init__(self, now_ms):
        self.now_ms = now_ms
        boundary = (now_ms // M5_MS) * M5_MS
        self.last_open = boundary - M5_MS  # última vela 5m cerrada
        self.calls = {"1d": 0, "5m": 0}
        self.last_price = {"HOT-USDT": 105.2, "COLD-USDT": 100.1}

    def contracts(self):
        return [
            {"symbol": "HOT-USDT", "status": 1},
            {"symbol": "COLD-USDT", "status": 1},
            {"symbol": "NCSKAAPL2USD-USDT", "status": 1},
        ]

    def tickers(self):
        return {
            "HOT-USDT": (self.last_price["HOT-USDT"], 9e6),
            "COLD-USDT": (self.last_price["COLD-USDT"], 9e6),
            "NCSKAAPL2USD-USDT": (200.0, 9e6),
        }

    def klines(self, symbol, interval, limit=500, start_ms=None, end_ms=None):
        self.calls[interval] += 1
        if interval == "1d":
            today_open = (self.now_ms // DAY_MS) * DAY_MS
            out = []
            for i in range(40, -1, -1):  # 40 días cerrados + el día en curso
                t = today_open - i * DAY_MS
                o = 100.0
                out.append(Candle(t, o, o + 1.25, o - 1.25, 100.0, 1000.0))
            return out
        if symbol == "HOT-USDT":
            candles = make_candles("reversal_short", self.last_open)
        else:
            candles = make_candles("flat", self.last_open)
        # añade la vela en curso (no cerrada): el bot debe ignorarla
        candles.append(Candle(self.last_open + M5_MS, 105.0, 105.5, 104.0, 104.2, 50.0))
        return candles


class ScannerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.now_ms = 1_800_000_000_000 + 8_000  # 8 s después de un cierre de 5m
        self.now_ms = (self.now_ms // M5_MS) * M5_MS + 8_000
        self.cfg = Config(state_file=os.path.join(self.tmp, "state.json"), heartbeat_hours=0)
        self.client = FakeClient(self.now_ms)
        self.notifier = FakeNotifier()
        self.state = State(self.cfg.state_file)
        self.scanner = Scanner(self.cfg, self.client, self.notifier, self.state, clock=lambda: self.now_ms / 1000)

    def test_end_to_end_sends_one_short_and_respects_cooldown(self):
        sent = self.scanner.scan_once()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].symbol, "HOT-USDT")
        self.assertEqual(sent[0].direction, "SHORT")
        self.assertEqual(len(self.notifier.messages), 1)
        msg = self.notifier.messages[0]
        self.assertIn("SHORT", msg)
        self.assertIn("HOT-USDT", msg)
        # El ATR diario sintético: TR = 2.5 en todas las velas -> ATR_d = 2.5, cierre de ayer = 100
        ctx = self.scanner.ctx["HOT-USDT"]
        self.assertAlmostEqual(ctx.atr, 2.5, places=6)
        self.assertEqual(ctx.prev_close, 100.0)
        self.assertNotIn("NCSKAAPL2USD-USDT", self.scanner.ctx)  # TradFi fuera
        # segundo escaneo inmediato: cooldown -> sin duplicados
        sent2 = self.scanner.scan_once()
        self.assertEqual(sent2, [])
        self.assertEqual(len(self.notifier.messages), 1)
        # el cooldown sobrevive a un reinicio (estado en disco)
        with open(self.cfg.state_file, encoding="utf-8") as fh:
            self.assertIn("HOT-USDT", json.load(fh)["last_signal"])

    def test_prefilter_saves_calls(self):
        self.scanner.scan_once()
        # COLD está a ~0.04 ATR: no debe pedir velas de 5m. Solo HOT las pide.
        self.assertEqual(self.client.calls["5m"], 1)

    def test_in_progress_daily_candle_is_ignored(self):
        self.scanner.scan_once()
        # la vela diaria en curso (ATR 2.5, cierre 100) no debe contaminar el contexto
        self.assertEqual(self.scanner.ctx["COLD-USDT"].last_closed_t, (self.now_ms // DAY_MS) * DAY_MS - DAY_MS)

    def test_daily_rollover_triggers_refresh(self):
        self.scanner.scan_once()
        calls_before = self.client.calls["1d"]
        self.now_ms += DAY_MS  # pasa un día
        self.client.now_ms = self.now_ms
        self.client.last_open = (self.now_ms // M5_MS) * M5_MS - M5_MS
        self.scanner.scan_once()
        self.assertGreater(self.client.calls["1d"], calls_before)

    def test_signal_cap_and_overflow_notice(self):
        self.cfg.max_signals_per_scan = 0
        sent = self.scanner.scan_once()
        self.assertEqual(sent, [])
        self.assertTrue(any("no enviadas" in m for m in self.notifier.messages))


class MessageTests(unittest.TestCase):
    def test_format_prices(self):
        self.assertEqual(fmt_price(65000.123), "65000.12")
        self.assertEqual(fmt_price(2.5), "2.5000")
        self.assertEqual(fmt_price(0.00001234), "0.000012340")

    def test_format_signal_contains_direction_and_levels(self):
        sig = evaluate("TEST-USDT", make_candles("reversal_short", 1_800_000_000_000), PREV_CLOSE, ATR_D, Config(), 5e6)
        text = format_signal(sig)
        for needle in ("SHORT", "TEST-USDT", "Entrada", "Stop", "TP1", "TP2", "Confluencias", "UTC"):
            self.assertIn(needle, text)
        self.assertLess(len(text), 4000)

    def test_token_never_logged(self):
        tg = Telegram("123:SECRET", ["1"])
        self.assertNotIn("SECRET", tg._clean("error en https://api.telegram.org/bot123:SECRET/sendMessage"))


class ClientTests(unittest.TestCase):
    def test_retries_and_host_fallback(self):
        calls = []

        class Resp:
            def __init__(self, status, js):
                self.status_code, self._js = status, js

            def json(self):
                return self._js

        class Sess:
            headers = {}

            def get(self, url, params=None, timeout=None):
                calls.append(url)
                if "bingx.com" in url:
                    return Resp(403, {})
                return Resp(200, {"code": 0, "data": [[1000, "1", "2", "0.5", "1.5", "10", 1999]]})

        client = BingXClient(["https://open-api.bingx.com", "https://open-api.bingx.pro"], rps=1000, session=Sess())
        out = client.klines("BTC-USDT", "5m", limit=5)
        self.assertEqual(len(out), 1)
        self.assertTrue(calls[0].startswith("https://open-api.bingx.com"))
        self.assertTrue(calls[-1].startswith("https://open-api.bingx.pro"))


class BacktestTests(unittest.TestCase):
    def _sig(self):
        cfg = Config()
        return evaluate("T", make_candles("reversal_short", 1_800_000_000_000), PREV_CLOSE, ATR_D, cfg)

    def test_simulate_trade_outcomes(self):
        import backtest

        sig = self._sig()
        t = 0
        mk = lambda hi, lo, cl: Candle(t, sig.entry, hi, lo, cl, 1.0)
        # a) cae directo a TP1 y luego a TP2
        fut = [mk(sig.entry, sig.tp1 - 0.01, sig.tp1), mk(sig.tp1, sig.tp2 - 0.01, sig.tp2)]
        r_a, r_b, bars, out = backtest.simulate_trade(sig, fut)
        self.assertAlmostEqual(r_a, sig.rr1, places=6)
        self.assertAlmostEqual(r_b, 0.5 * sig.rr1 + 0.5 * sig.rr2, places=6)
        self.assertEqual(out, "TP2")
        # b) toca el stop
        r_a, r_b, _, out = backtest.simulate_trade(sig, [mk(sig.stop + 0.01, sig.entry - 0.01, sig.entry)])
        self.assertEqual((r_a, r_b, out), (-1.0, -1.0, "SL"))
        # c) stop y TP1 en la misma vela -> se asume stop primero
        r_a, _, _, out = backtest.simulate_trade(sig, [mk(sig.stop + 0.01, sig.tp1 - 0.01, sig.entry)])
        self.assertEqual((r_a, out), (-1.0, "SL"))
        # d) TP1 y luego vuelve a la entrada -> break-even en la mitad restante
        fut = [mk(sig.entry, sig.tp1 - 0.01, sig.tp1), mk(sig.entry + 0.01, sig.tp1, sig.entry)]
        _, r_b, _, out = backtest.simulate_trade(sig, fut)
        self.assertAlmostEqual(r_b, 0.5 * sig.rr1, places=6)
        self.assertEqual(out, "TP1+BE")

    def test_run_symbol_replays_signal_without_lookahead(self):
        import backtest

        day_open = (1_800_000_000_000 // DAY_MS) * DAY_MS
        base = make_candles("reversal_short", day_open + 154 * M5_MS)
        self.assertEqual(base[0].t, day_open)
        c5 = list(base)
        px = base[-1].c
        for i in range(30):  # luego cae hasta superar TP1 (103.75)
            nxt = px - 0.12
            c5.append(Candle(c5[-1].t + M5_MS, px, px + 0.05, nxt - 0.05, nxt, 100.0))
            px = nxt
        daily = [Candle(day_open - (41 - i) * DAY_MS, 100.0, 101.25, 98.75, 100.0, 1.0) for i in range(41)]
        auto = backtest.run_symbol("T-USDT", c5, daily, Config(), day_open + DAY_MS)
        self.assertTrue(any(t["setup"] == "CONTINUATION" for t in auto))  # la rampa también es una continuación
        trades = backtest.run_symbol("T-USDT", c5, daily, Config(signal_mode="reversal"), day_open + DAY_MS)
        self.assertEqual(len(trades), 1)
        tr = trades[0]
        self.assertEqual((tr["direction"], tr["setup"]), ("SHORT", "REVERSAL"))
        self.assertIn(tr["outcome"], ("TP1", "TP2", "TP1+BE", "TP1+tiempo"))
        self.assertGreater(tr["R_A"], 0)
        self.assertIn("1 ops", backtest.summarize(trades, "x"))


if __name__ == "__main__":
    unittest.main()
