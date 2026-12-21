"""Wires settings, data source, broker and Telegram together."""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime
from typing import Optional, Tuple

from .bot import Srikar
from .broker import PaperBroker, UpstoxLiveBroker
from .clock import IST, Clock, FakeClock
from .config import load_settings
from .journal import Journal
from .marketdata import UpstoxMarketData
from .notifier import Alerts, ConsoleNotifier, TelegramNotifier
from .simulate import SIM_DAY, SimMarketData
from .upstox import UpstoxClient


def build_runtime(simulate: bool, scenario: str = "rally", telegram: bool = False) -> Tuple[Optional[Srikar], Optional[int]]:
    """Returns (bot, None) or (None, exit_code) when the bot must not start."""
    if simulate:
        cfg = load_settings({})
        cfg.mode, cfg.data_dir = "simulation", tempfile.mkdtemp(prefix="srikar-sim-")
        notifier = ConsoleNotifier()
        if telegram:
            real = load_settings()
            if not (real.telegram_token and real.telegram_chat_id):
                print("--telegram needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID", file=sys.stderr)
                return None, 2
            notifier = TelegramNotifier(real.telegram_token, real.telegram_chat_id)
        clock = FakeClock(datetime(SIM_DAY.year, SIM_DAY.month, SIM_DAY.day, 9, 10, tzinfo=IST))
        bot = Srikar(cfg, SimMarketData(clock, scenario), PaperBroker(cfg, clock),
                     Alerts(notifier, "simulation"), Journal(cfg.data_dir), clock)
        return bot, None

    cfg = load_settings()
    notifier = TelegramNotifier(cfg.telegram_token, cfg.telegram_chat_id) if (cfg.telegram_token and cfg.telegram_chat_id) else None
    problems = cfg.validate()
    if problems:
        text = "Bot NOT started - configuration problems:\n- " + "\n- ".join(problems)
        print(text, file=sys.stderr)
        if notifier:
            Alerts(notifier, cfg.mode).warn(text)
        return None, 2
    clock = Clock()
    data_client = UpstoxClient(cfg.data_token)
    md = UpstoxMarketData(data_client)
    if cfg.is_live:
        order_client = UpstoxClient(cfg.upstox_token, algo_name=cfg.upstox_algo_name)
        broker = UpstoxLiveBroker(cfg, order_client, clock, order_api=os.environ.get("SRIKAR_ORDER_API", "v2").lower())
    else:
        broker = PaperBroker(cfg, clock)
    return Srikar(cfg, md, broker, Alerts(notifier, cfg.mode), Journal(cfg.data_dir), clock), None
