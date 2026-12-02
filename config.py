"""Configuración del bot. Todo se controla con variables de entorno (Railway -> Variables).

Cada campo de `Config` se puede sobrescribir con la variable de entorno del mismo nombre en
MAYÚSCULAS. Ejemplo: `zone_min` -> ZONE_MIN. Las listas se separan por comas.
"""
from __future__ import annotations

import dataclasses
import os
import re
from dataclasses import dataclass, field
from typing import List

# Símbolos TradFi de BingX (acciones NCSK*, materias primas NCCO*, forex NCFX*, índices NCSI*).
# Todos siguen el patrón NC??XXXX2USD-USDT. Se excluyen porque el bot es solo para cripto.
DEFAULT_EXCLUDE_REGEX = r"^NC(CO|FX|SK|SI)[A-Z0-9]+2[A-Z]{3}-USDT$"


@dataclass
class Config:
    # --- Telegram ---------------------------------------------------------------------------
    telegram_bot_token: str = ""
    telegram_chat_id: List[str] = field(default_factory=list)  # varios IDs separados por coma
    dry_run: bool = False  # True = no envía a Telegram, solo escribe en el log
    log_level: str = "INFO"

    # --- Zona de ATR diario -----------------------------------------------------------------
    zone_min: float = 2.0  # |precio - cierre de ayer| / ATR diario >= zone_min
    zone_max: float = 3.0  # ... y <= zone_max
    prefilter_margin: float = 0.4  # margen del prefiltro con el ticker masivo (ahorra llamadas)
    atr_daily_len: int = 14
    atr_5m_len: int = 14

    # --- Universo ---------------------------------------------------------------------------
    min_quote_volume_usdt: float = 1_000_000.0  # volumen 24h mínimo (evita monedas ilíquidas)
    exclude_regex: str = DEFAULT_EXCLUDE_REGEX
    exclude_symbols: List[str] = field(default_factory=list)  # p. ej. "USDC-USDT,FDUSD-USDT"
    only_symbols: List[str] = field(default_factory=list)  # si se rellena, solo analiza estos
    bingx_base_urls: List[str] = field(
        default_factory=lambda: ["https://open-api.bingx.com", "https://open-api.bingx.pro"]
    )

    # --- Señales ----------------------------------------------------------------------------
    signal_mode: str = "auto"  # auto | reversal | continuation
    min_confluence: int = 2  # confirmaciones extra necesarias (de 3) además de la obligatoria
    wick_ratio: float = 0.40  # mecha de rechazo mínima (fracción del rango de la vela)
    vol_mult: float = 1.5  # volumen "clímax" = x veces la media de 20 velas
    rsi_overbought: float = 70.0
    rsi_oversold: float = 30.0
    stretch_atr: float = 2.0  # distancia del extremo a la EMA21 (en ATR de 5m) para "estirado"
    breakout_lookback: int = 12  # continuación: ruptura del máximo/mínimo de las últimas N velas
    cont_body_ratio: float = 0.50  # continuación: cuerpo mínimo de la vela de impulso
    cont_close_pos: float = 0.70  # continuación: cierre en el 30% superior/inferior de la vela
    cont_rsi_max: float = 85.0  # continuación: RSI no agotado (LONG <= 85, SHORT >= 15)

    # --- Plan de trade ----------------------------------------------------------------------
    sl_lookback: int = 4  # reversión: el stop va más allá del extremo de las últimas N velas
    cont_sl_lookback: int = 2  # continuación: el stop va bajo/sobre la vela de impulso y la anterior
    sl_buffer_atr: float = 0.25  # colchón extra del stop (en ATR de 5m)
    min_risk_atr: float = 0.8  # riesgo mínimo (en ATR de 5m): evita stops dentro del ruido
    max_risk_atr: float = 3.5  # riesgo máximo (en ATR de 5m): si no cabe, no hay señal
    min_rr: float = 1.2  # beneficio/riesgo mínimo hasta TP1
    cost_pct: float = 0.16  # coste ida y vuelta (comisión + deslizamiento), en %
    max_cost_r: float = 0.25  # el coste no puede superar este múltiplo del riesgo

    # --- Ejecución --------------------------------------------------------------------------
    cooldown_min: int = 90  # no repetir señal del mismo símbolo durante estos minutos
    max_signals_per_scan: int = 8  # tope de mensajes por escaneo (en caídas masivas salen muchas)
    scan_delay_seconds: int = 8  # espera tras el cierre de cada vela de 5m antes de escanear
    rate_limit_rps: float = 8.0  # peticiones por segundo a BingX (conservador)
    workers: int = 4
    klines_5m_limit: int = 220
    klines_daily_limit: int = 120
    heartbeat_hours: float = 12.0  # 0 = desactivado
    state_file: str = "state.json"

    # ------------------------------------------------------------------------------------------
    @classmethod
    def from_env(cls) -> "Config":
        cfg = cls()
        for f in dataclasses.fields(cls):
            raw = os.getenv(f.name.upper())
            if raw is None or raw.strip() == "":
                continue
            setattr(cfg, f.name, _coerce(raw.strip(), getattr(cfg, f.name)))
        return cfg

    def validate(self) -> List[str]:
        problems: List[str] = []
        if not (0 < self.zone_min < self.zone_max):
            problems.append("ZONE_MIN debe ser > 0 y menor que ZONE_MAX")
        if self.signal_mode not in ("auto", "reversal", "continuation"):
            problems.append("SIGNAL_MODE debe ser auto, reversal o continuation")
        if not (0 <= self.min_confluence <= 3):
            problems.append("MIN_CONFLUENCE debe estar entre 0 y 3")
        if self.rate_limit_rps <= 0 or self.workers < 1:
            problems.append("RATE_LIMIT_RPS debe ser > 0 y WORKERS >= 1")
        try:
            re.compile(self.exclude_regex)
        except re.error as exc:
            problems.append(f"EXCLUDE_REGEX inválida: {exc}")
        return problems


def _coerce(raw: str, current):
    if isinstance(current, bool):
        return raw.lower() in ("1", "true", "yes", "y", "si", "sí", "on")
    if isinstance(current, int):
        return int(float(raw))
    if isinstance(current, float):
        return float(raw)
    if isinstance(current, list):
        return [x.strip() for x in raw.split(",") if x.strip()]
    return raw
