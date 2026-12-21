"""Position levels and stop management, all on the OPTION premium."""
from __future__ import annotations

from typing import List, Optional, Tuple

from .config import Settings
from .models import Fill, OptionContract, Position, Signal


def tick(x: float) -> float:
    return round(round(x / 0.05) * 0.05, 2)


def open_position(cfg: Settings, contract: OptionContract, fill: Fill, sig: Signal) -> Position:
    e = fill.price
    sl = tick(e * (1 - cfg.sl_pct))
    return Position(contract=contract, qty=fill.qty, entry_price=e, entry_time=fill.time, sl=sl, initial_sl=sl,
                    target=tick(e * (1 + cfg.target_pct)), peak=e, invalidation=sig.invalidation, setup=sig.setup,
                    zone_desc=sig.zone.describe(), entry_charges=fill.charges, last_alert_sl=sl)


def on_tick(cfg: Settings, pos: Position, ltp: float, bid: float) -> Tuple[List[Tuple[str, float]], Optional[str]]:
    """Update peak/stop. Returns (events, exit_reason). events: ("BREAKEVEN"|"TRAIL", new_sl)."""
    events: List[Tuple[str, float]] = []
    if ltp <= 0:
        return events, None
    pos.peak = max(pos.peak, ltp)
    gain = pos.peak / pos.entry_price - 1.0
    if gain >= cfg.trail_start_pct:
        new_sl = tick(pos.peak - cfg.trail_giveback * (pos.peak - pos.entry_price))
        if new_sl > pos.sl:
            pos.sl, pos.stage = new_sl, "trailing"
            events.append(("TRAIL", new_sl))
    elif gain >= cfg.be_trigger_pct:
        be = tick(pos.entry_price * (1 + cfg.be_buffer_pct))
        if pos.sl < be:
            pos.sl, pos.stage = be, "breakeven"
            events.append(("BREAKEVEN", be))
    mark = bid if bid > 0 else ltp  # conservative: stops are tested against the bid
    if ltp >= pos.target:
        return events, "TARGET"
    if mark <= pos.sl:
        return events, "SL" if pos.stage == "initial" else "TRAIL_SL"
    return events, None
