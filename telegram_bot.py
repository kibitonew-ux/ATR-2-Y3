"""Envío de mensajes a Telegram y formato de las señales."""
from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timezone
from typing import List, Optional

import requests

from strategy import Signal

log = logging.getLogger("telegram")

SETUP_TEXT = {
    "REVERSAL": "Reversión (contra el movimiento)",
    "CONTINUATION": "Continuación (a favor del movimiento)",
}


def fmt_price(x: float) -> str:
    """Precio con ~5 cifras significativas (sirve igual para BTC que para monedas de 0.00001)."""
    if x == 0:
        return "0"
    decimals = max(2, 4 - int(math.floor(math.log10(abs(x)))))
    return f"{x:.{decimals}f}"


def fmt_money(x: float) -> str:
    if x >= 1e9:
        return f"{x / 1e9:.2f}B"
    if x >= 1e6:
        return f"{x / 1e6:.1f}M"
    if x >= 1e3:
        return f"{x / 1e3:.0f}K"
    return f"{x:.0f}"


def format_signal(sig: Signal) -> str:
    icon = "🟢" if sig.direction == "LONG" else "🔴"
    arrow = "↑" if sig.d_atr > 0 else "↓"

    def pct(target: float) -> float:
        return (target / sig.entry - 1.0) * 100.0

    candle_close = datetime.fromtimestamp((sig.candle_t + 300_000) / 1000, tz=timezone.utc)
    checks = " ".join(("✅" if ok else "▫️") + " " + label for label, ok in sig.checks)
    lines = [
        f"{icon} <b>{sig.direction} · {sig.symbol}</b>",
        f"Setup: {SETUP_TEXT.get(sig.setup, sig.setup)}",
        f"Posición: <b>{sig.d_atr:+.2f} ATR diario</b> {arrow} (zona 2–3 del cierre de ayer)",
        "",
        f"Entrada: <code>{fmt_price(sig.entry)}</code> (cierre vela 5m)",
        f"Stop: <code>{fmt_price(sig.stop)}</code> ({pct(sig.stop):+.2f}%)",
        f"TP1: <code>{fmt_price(sig.tp1)}</code> ({pct(sig.tp1):+.2f}% · {sig.rr1:.1f}R · {sig.tp1_note})",
        f"TP2: <code>{fmt_price(sig.tp2)}</code> ({pct(sig.tp2):+.2f}% · {sig.rr2:.1f}R · {sig.tp2_note})",
        "",
        f"Cierre ayer: <code>{fmt_price(sig.prev_close)}</code> · ATR diario: <code>{fmt_price(sig.atr_d)}</code> "
        f"({sig.atr_d / sig.prev_close * 100:.1f}% del precio)",
        f"RSI 5m: {sig.rsi:.0f} · Volumen vela: {sig.vol_ratio:.1f}× media · Vol 24h: {fmt_money(sig.quote_volume)} USDT",
        f"Riesgo: {sig.risk_pct:.2f}% · coste/riesgo: {sig.cost_r:.2f}R",
        f"Confluencias {sig.score}/{sig.max_score}: {checks}",
        f"🕒 {candle_close:%Y-%m-%d %H:%M} UTC",
        "⚠️ <i>Orientativo. No es consejo financiero.</i>",
    ]
    return "\n".join(lines)


class Telegram:
    def __init__(
        self,
        token: str,
        chat_ids: List[str],
        dry_run: bool = False,
        session: Optional[requests.Session] = None,
    ):
        self.token = token
        self.chat_ids = chat_ids
        self.dry_run = dry_run
        self.session = session or requests.Session()

    def _clean(self, text: object) -> str:
        """Evita que el token acabe en los logs (requests incluye la URL en sus excepciones)."""
        s = str(text)
        return s.replace(self.token, "***") if self.token else s

    def send(self, text: str) -> bool:
        if self.dry_run:
            log.info("[DRY_RUN] mensaje:\n%s", text)
            return True
        if not self.token or not self.chat_ids:
            log.error("Falta TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID")
            return False
        ok_all = True
        for chat_id in self.chat_ids:
            ok_all &= self._send_one(chat_id, text[:4000])
            time.sleep(0.4)  # Telegram: ~1 msg/s por chat
        return ok_all

    def _send_one(self, chat_id: str, text: str) -> bool:
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        for attempt in range(4):
            try:
                resp = self.session.post(url, json=payload, timeout=15)
            except requests.RequestException as exc:
                log.warning("Telegram error de red: %s", self._clean(exc))
                time.sleep(2**attempt)
                continue
            if resp.status_code == 200:
                return True
            if resp.status_code == 429:
                try:
                    wait = int(resp.json().get("parameters", {}).get("retry_after", 5))
                except (ValueError, AttributeError):
                    wait = 5
                log.warning("Telegram 429: espero %ss", wait)
                time.sleep(min(wait + 1, 60))
                continue
            log.error("Telegram HTTP %s: %s", resp.status_code, self._clean(resp.text[:300]))
            if 400 <= resp.status_code < 500:
                return False  # token/chat mal configurado: reintentar no sirve
            time.sleep(2**attempt)
        return False
