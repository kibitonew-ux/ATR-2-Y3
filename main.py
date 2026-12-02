"""Punto de entrada: bot de señales ATR diario (zona 2-3) para todos los perpetuos cripto de BingX."""
from __future__ import annotations

import logging
import sys

from bingx import BingXClient
from config import Config
from scanner import Scanner
from state import State
from telegram_bot import Telegram


def main() -> None:
    cfg = Config.from_env()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    log = logging.getLogger("main")

    problems = cfg.validate()
    if not cfg.dry_run:
        if not cfg.telegram_bot_token:
            problems.append("Falta la variable TELEGRAM_BOT_TOKEN")
        if not cfg.telegram_chat_id:
            problems.append("Falta la variable TELEGRAM_CHAT_ID")
    if problems:
        for p in problems:
            log.error("Configuración inválida: %s", p)
        sys.exit(1)

    client = BingXClient(base_urls=cfg.bingx_base_urls, rps=cfg.rate_limit_rps)
    notifier = Telegram(cfg.telegram_bot_token, cfg.telegram_chat_id, dry_run=cfg.dry_run)
    state = State(cfg.state_file)
    Scanner(cfg, client, notifier, state).run_forever()


if __name__ == "__main__":
    main()
