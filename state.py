"""Estado persistente mínimo: cuándo se envió la última señal de cada símbolo (anti-duplicados).

En Railway el disco es efímero: sin un Volume, el estado se pierde en cada redeploy/reinicio.
Para conservarlo, monta un Volume en /data y pon STATE_FILE=/data/state.json.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from typing import Dict

log = logging.getLogger("state")


class State:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self.last_signal: Dict[str, int] = {}
        self.load()

    def load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.last_signal = {str(k): int(v) for k, v in data.get("last_signal", {}).items()}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as exc:
            log.warning("No pude leer %s (%s); empiezo con estado vacío", self.path, exc)

    def in_cooldown(self, symbol: str, now_ms: int, minutes: float) -> bool:
        last = self.last_signal.get(symbol)
        return last is not None and now_ms - last < minutes * 60_000

    def mark(self, symbol: str, now_ms: int) -> None:
        with self._lock:
            self.last_signal[symbol] = now_ms
            cutoff = now_ms - 2 * 86_400_000
            self.last_signal = {k: v for k, v in self.last_signal.items() if v >= cutoff}

    def save(self) -> None:
        tmp = self.path + ".tmp"
        try:
            with self._lock:
                payload = {"last_signal": dict(self.last_signal)}
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.replace(tmp, self.path)
        except OSError as exc:
            log.warning("No pude guardar el estado en %s: %s", self.path, exc)
