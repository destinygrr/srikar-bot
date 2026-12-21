"""Append-only files under data/: trades.csv (one row per closed trade) and events.log (decisions + skip reasons)."""
from __future__ import annotations

import csv
import logging
import os
from dataclasses import asdict, fields
from datetime import datetime

from .models import TradeRecord

log = logging.getLogger("srikar.journal")


class Journal:
    def __init__(self, directory: str):
        self.dir = directory
        os.makedirs(directory, exist_ok=True)
        self.trades_path = os.path.join(directory, "trades.csv")
        self.events_path = os.path.join(directory, "events.log")

    def trade(self, t: TradeRecord) -> None:
        new = not os.path.exists(self.trades_path)
        with open(self.trades_path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=[x.name for x in fields(TradeRecord)])
            if new:
                w.writeheader()
            w.writerow(asdict(t))

    def event(self, now: datetime, text: str) -> None:
        with open(self.events_path, "a", encoding="utf-8") as f:
            f.write(f"{now:%Y-%m-%d %H:%M:%S} {text}\n")
