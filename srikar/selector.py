"""Choose expiry and strike for the option to BUY."""
from __future__ import annotations

from datetime import date
from typing import List, Optional, Tuple

from .config import Settings
from .models import ChainSnapshot, Leg, OptionContract


def pick_expiry(expiries: List[str], today: date, min_dte: int) -> Optional[str]:
    """First listed expiry at least `min_dte` calendar days away (min_dte=1 never buys on expiry day)."""
    for e in sorted(expiries):
        try:
            if (date.fromisoformat(e) - today).days >= min_dte:
                return e
        except ValueError:
            continue
    return None


def select_option(snap: ChainSnapshot, side: str, lot_size: int, cfg: Settings,
                  symbol: str = "NIFTY") -> Tuple[Optional[OptionContract], Optional[Leg], str]:
    best = None
    rejected: List[str] = []
    for r in snap.rows:
        if abs(r.strike - snap.spot) > 3 * cfg.strike_step:
            continue
        leg = r.call if side == "CE" else r.put
        if not leg or not leg.key:
            continue
        d = abs(leg.delta)
        if leg.bid <= 0 or leg.ask <= 0:
            rejected.append(f"{r.strike:.0f}: no two-sided quote")
            continue
        mid = (leg.bid + leg.ask) / 2
        spread = (leg.ask - leg.bid) / mid * 100
        if spread > cfg.max_spread_pct:
            rejected.append(f"{r.strike:.0f}: spread {spread:.1f}%")
            continue
        if leg.ask < cfg.min_premium:
            rejected.append(f"{r.strike:.0f}: premium {leg.ask:.1f} < min")
            continue
        if not (cfg.delta_min <= d <= cfg.delta_max):
            rejected.append(f"{r.strike:.0f}: delta {d:.2f} outside band")
            continue
        score = abs(d - cfg.target_delta)
        if best is None or score < best[0]:
            best = (score, r.strike, leg)
    if not best:
        return None, None, "no strike passed liquidity/delta filters" + (f" ({'; '.join(rejected[:4])})" if rejected else "")
    _, strike, leg = best
    return (OptionContract(key=leg.key, strike=strike, side=side, expiry=snap.expiry, lot_size=lot_size,
                           symbol=f"{symbol} {strike:.0f} {side} {snap.expiry}"), leg, "ok")
