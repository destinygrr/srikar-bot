"""Pick the NIFTY futures contract whose volume we use (instead of the NIFTYBEES ETF)."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Dict, Optional

from .upstox import UpstoxError

log = logging.getLogger("srikar.futures")


@dataclass
class FutContract:
    key: str
    symbol: str
    expiry: date
    lot_size: int = 0
    last_session_volume: float = 0.0


def _expiry_date(v) -> Optional[date]:
    try:
        if isinstance(v, (int, float)):
            from .clock import IST
            return datetime.fromtimestamp(float(v) / 1000.0, IST).date()
        return date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError):
        return None


def resolve_volume_future(md, today: date, symbol: str = "NIFTY") -> Optional[FutContract]:
    """Among the current-month and next-month NIFTY futures (excluding ones expiring today or earlier), choose the
    contract that traded the larger volume in the previous completed session. This avoids hard-coding a roll rule:
    volume migrates to the next contract by itself as expiry approaches, and the data tells us when."""
    cands: Dict[str, FutContract] = {}
    for kw in ("current_month", "next_month"):
        try:
            rows = md.search_futures(symbol, kw)
        except UpstoxError as exc:
            log.warning("Futures search %s failed: %s", kw, exc)
            continue
        for r in rows:
            if str(r.get("instrument_type", "")).upper() != "FUT":
                continue
            if str(r.get("underlying_symbol", "")).upper() != symbol.upper():
                continue
            exp = _expiry_date(r.get("expiry"))
            key = r.get("instrument_key")
            if not exp or not key or exp <= today:
                continue
            cands[key] = FutContract(key=key, symbol=str(r.get("trading_symbol", "")), expiry=exp,
                                     lot_size=int(r.get("lot_size") or 0))
    if not cands:
        return None
    for fc in cands.values():
        try:
            dc = md.daily_candles(fc.key, 3, today)
            fc.last_session_volume = dc[-1].v if dc else 0.0
        except UpstoxError as exc:
            log.warning("Daily candles for %s failed: %s", fc.key, exc)
    ordered = sorted(cands.values(), key=lambda f: f.expiry)
    best = max(ordered, key=lambda f: (f.last_session_volume, -f.expiry.toordinal()))
    if best.last_session_volume <= 0:
        best = ordered[0]  # no volume data at all -> nearest expiry
    log.info("Volume future: %s (last-session volume %.0f)", best.symbol, best.last_session_volume)
    return best
