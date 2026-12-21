"""Option-chain parsing and metrics: OI walls, max pain, PCR, ATM straddle/IV, 25-delta skew, GEX, OI shift."""
from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta
from typing import Any, Deque, Dict, List, Optional, Tuple

from .models import ChainSnapshot, Leg, StrikeRow


def _n(x: Any) -> float:
    try:
        v = float(x)
        return v if v == v else 0.0
    except (TypeError, ValueError):
        return 0.0


def _leg(d: Optional[Dict[str, Any]]) -> Optional[Leg]:
    if not isinstance(d, dict):
        return None
    md = d.get("market_data") or {}
    g = d.get("option_greeks") or {}
    return Leg(key=str(d.get("instrument_key") or ""), ltp=_n(md.get("ltp")), volume=_n(md.get("volume")),
               oi=_n(md.get("oi")), prev_oi=_n(md.get("prev_oi")), bid=_n(md.get("bid_price")),
               ask=_n(md.get("ask_price")), iv=_n(g.get("iv")), delta=_n(g.get("delta")), gamma=_n(g.get("gamma")),
               theta=_n(g.get("theta")), vega=_n(g.get("vega")))


def parse_chain(rows: List[Dict[str, Any]], asof: datetime, expiry: str) -> ChainSnapshot:
    spot = 0.0
    out: List[StrikeRow] = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        if not spot:
            spot = _n(r.get("underlying_spot_price"))
        strike = _n(r.get("strike_price"))
        if strike <= 0:
            continue
        out.append(StrikeRow(strike, _leg(r.get("call_options")), _leg(r.get("put_options"))))
    out.sort(key=lambda x: x.strike)
    return ChainSnapshot(asof=asof, expiry=expiry, spot=spot, rows=out)


def atm_row(s: ChainSnapshot) -> Optional[StrikeRow]:
    return min(s.rows, key=lambda r: abs(r.strike - s.spot)) if s.rows and s.spot else None


def oi_walls(s: ChainSnapshot, n: int = 3) -> Tuple[List[Tuple[float, float]], List[Tuple[float, float]]]:
    """(call_walls, put_walls) as [(strike, oi)] best first. Call walls above spot = resistance; put walls below = support."""
    calls = sorted(((r.strike, r.call.oi) for r in s.rows if r.call and r.strike > s.spot and r.call.oi > 0),
                   key=lambda x: -x[1])[:n]
    puts = sorted(((r.strike, r.put.oi) for r in s.rows if r.put and r.strike < s.spot and r.put.oi > 0),
                  key=lambda x: -x[1])[:n]
    return calls, puts


def max_pain(s: ChainSnapshot) -> Optional[float]:
    if not s.rows:
        return None
    strikes = [r.strike for r in s.rows]
    best_k, best = None, None
    for k in strikes:
        pain = 0.0
        for r in s.rows:
            if r.call:
                pain += r.call.oi * max(0.0, k - r.strike)
            if r.put:
                pain += r.put.oi * max(0.0, r.strike - k)
        if best is None or pain < best:
            best_k, best = k, pain
    return best_k


def pcr(s: ChainSnapshot) -> Optional[float]:
    c = sum(r.call.oi for r in s.rows if r.call)
    p = sum(r.put.oi for r in s.rows if r.put)
    return p / c if c > 0 else None


def atm_straddle(s: ChainSnapshot) -> Optional[float]:
    r = atm_row(s)
    if not r or not r.call or not r.put or r.call.ltp <= 0 or r.put.ltp <= 0:
        return None
    return r.call.ltp + r.put.ltp


def atm_iv(s: ChainSnapshot) -> Optional[float]:
    r = atm_row(s)
    if not r:
        return None
    ivs = [x.iv for x in (r.call, r.put) if x and x.iv > 0]
    return sum(ivs) / len(ivs) if ivs else None


def skew25(s: ChainSnapshot) -> Optional[float]:
    """IV(25-delta put) - IV(25-delta call), in IV points. Positive = downside protection is priced richer."""
    calls = [(abs(r.call.delta - 0.25), r.call.iv) for r in s.rows if r.call and r.call.delta > 0 and r.call.iv > 0]
    puts = [(abs(r.put.delta + 0.25), r.put.iv) for r in s.rows if r.put and r.put.delta < 0 and r.put.iv > 0]
    if not calls or not puts:
        return None
    return min(puts)[1] - min(calls)[1]


def gex_by_strike(s: ChainSnapshot, lot_size: int) -> List[Tuple[float, float]]:
    """Net gamma exposure per strike in rupees per 1% move, ASSUMING dealers are long calls / short puts.
    That sign convention is an assumption, not an observation (and a pre-registered test of it on Nifty expiries
    found no support for gamma pinning - see README), so it is used with a low weight."""
    out = []
    for r in s.rows:
        cg = (r.call.gamma * r.call.oi) if r.call else 0.0
        pg = (r.put.gamma * r.put.oi) if r.put else 0.0
        out.append((r.strike, (cg - pg) * lot_size * s.spot * s.spot * 0.01))
    return out


def zero_gamma(s: ChainSnapshot, lot_size: int) -> Optional[float]:
    """Strike nearest spot where the cumulative net GEX (low->high strikes) changes sign."""
    g = gex_by_strike(s, lot_size)
    cum, prev_sign, flips = 0.0, 0, []
    for k, v in g:
        cum += v
        sign = 1 if cum > 0 else (-1 if cum < 0 else 0)
        if prev_sign and sign and sign != prev_sign:
            flips.append(k)
        if sign:
            prev_sign = sign
    return min(flips, key=lambda k: abs(k - s.spot)) if flips else None


class ChainHistory:
    """Rolling intraday snapshots, so change-in-OI and IV change are measured over OUR OWN lookback window
    (Upstox's prev_oi is the previous day's OI, not an intraday baseline)."""

    def __init__(self, keep_minutes: int = 120):
        self.keep = timedelta(minutes=keep_minutes)
        self.snaps: Deque[ChainSnapshot] = deque()

    def add(self, snap: ChainSnapshot) -> None:
        self.snaps.append(snap)
        while self.snaps and snap.asof - self.snaps[0].asof > self.keep:
            self.snaps.popleft()

    def latest(self) -> Optional[ChainSnapshot]:
        return self.snaps[-1] if self.snaps else None

    def before(self, ts: datetime) -> Optional[ChainSnapshot]:
        """Newest snapshot taken at or before ts."""
        best = None
        for s in self.snaps:
            if s.asof <= ts:
                best = s
        return best

    def lookback(self, minutes: int) -> Optional[ChainSnapshot]:
        cur = self.latest()
        return self.before(cur.asof - timedelta(minutes=minutes)) if cur else None


def oi_shift(now: ChainSnapshot, then: ChainSnapshot, near: int, step: int) -> Optional[float]:
    """(delta put OI - delta call OI) / total near-ATM OI, over strikes ATM +/- near*step.
    Positive = put-heavy build-up (usually read as support/bullish), negative = call-heavy (resistance/bearish).
    CAVEAT: OI alone can't distinguish writers from buyers; this is a heuristic, not a measured fact."""
    r = atm_row(now)
    if not r:
        return None
    lo, hi = r.strike - near * step, r.strike + near * step
    then_rows = {x.strike: x for x in then.rows}
    dput = dcall = base = 0.0
    for row in now.rows:
        if not (lo <= row.strike <= hi):
            continue
        old = then_rows.get(row.strike)
        if not old:
            continue
        if row.put and old.put:
            dput += row.put.oi - old.put.oi
            base += old.put.oi
        if row.call and old.call:
            dcall += row.call.oi - old.call.oi
            base += old.call.oi
    return (dput - dcall) / base if base > 0 else None
