"""Candle helpers: merge index price with FUTURES volume, ATR, VWAP, volume ratio, volume profile, swings."""
from __future__ import annotations

import statistics
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from .models import Bar, Candle


def merge_bars(index: List[Candle], futures: List[Candle]) -> List[Bar]:
    """Index OHLC + the Nifty FUTURES volume of the same candle (matched on candle start time)."""
    fv: Dict[datetime, float] = {c.t: c.v for c in futures if c.v and c.v > 0}
    return [Bar(c.t, c.o, c.h, c.l, c.c, fv.get(c.t)) for c in sorted(index, key=lambda x: x.t)]


def closed_only(bars: List[Bar], now: datetime, minutes: int, buffer_s: int = 3) -> List[Bar]:
    lim = timedelta(minutes=minutes, seconds=buffer_s)
    return [b for b in bars if b.t + lim <= now]


def dedupe_sorted(bars: List[Bar]) -> List[Bar]:
    d = {b.t: b for b in bars}
    return [d[k] for k in sorted(d)]


def atr(bars: List[Bar], n: int = 14) -> float:
    if len(bars) < 2:
        return 0.0
    trs = []
    for prev, cur in zip(bars[:-1], bars[1:]):
        trs.append(max(cur.h - cur.l, abs(cur.h - prev.c), abs(cur.l - prev.c)))
    if not trs:
        return 0.0
    if len(trs) < n:
        return sum(trs) / len(trs)
    a = sum(trs[:n]) / n  # Wilder smoothing
    for tr in trs[n:]:
        a = (a * (n - 1) + tr) / n
    return a


def session_vwap(bars: List[Bar]) -> Optional[float]:
    num = den = 0.0
    for b in bars:
        if b.v and b.v > 0:
            num += (b.h + b.l + b.c) / 3.0 * b.v
            den += b.v
    return num / den if den > 0 else None


def volume_ratio(bars: List[Bar], i: int = -1, n: int = 20, min_hist: int = 10) -> Optional[float]:
    """Volume of bar i divided by the median volume of the previous n bars (None when volume is unavailable)."""
    if not bars:
        return None
    idx = i if i >= 0 else len(bars) + i
    cur = bars[idx].v
    if not cur or cur <= 0:
        return None
    prev = [b.v for b in bars[max(0, idx - n):idx] if b.v and b.v > 0]
    if len(prev) < min_hist:
        return None
    med = statistics.median(prev)
    return cur / med if med > 0 else None


def volume_profile(bars: List[Bar], bin_size: float, value_area: float = 0.70) -> Optional[Tuple[float, float, float]]:
    """(POC, VAH, VAL). Each bar's futures volume is spread evenly over the price bins its range covers."""
    vols: Dict[int, float] = {}
    for b in bars:
        if not b.v or b.v <= 0:
            continue
        lo, hi = int(b.l // bin_size), int(b.h // bin_size)
        n = hi - lo + 1
        for k in range(lo, hi + 1):
            vols[k] = vols.get(k, 0.0) + b.v / n
    if not vols:
        return None
    poc_bin = max(vols, key=lambda k: vols[k])
    total = sum(vols.values())
    acc = vols[poc_bin]
    lo_k = hi_k = poc_bin
    while acc < value_area * total:
        up = vols.get(hi_k + 1, 0.0)
        dn = vols.get(lo_k - 1, 0.0)
        if up == 0 and dn == 0:
            break
        if up >= dn:
            hi_k += 1
            acc += up
        else:
            lo_k -= 1
            acc += dn
    mid = lambda k: (k + 0.5) * bin_size
    return mid(poc_bin), (hi_k + 1) * bin_size, lo_k * bin_size


def swings(bars: List[Bar], k: int) -> Tuple[List[float], List[float]]:
    """Confirmed swing highs / lows (k candles on each side). The newest k candles can't be confirmed yet."""
    highs: List[float] = []
    lows: List[float] = []
    for i in range(k, len(bars) - k):
        left = bars[i - k:i]
        right = bars[i + 1:i + 1 + k]
        if bars[i].h >= max(b.h for b in left) and bars[i].h > max(b.h for b in right):
            highs.append(bars[i].h)
        if bars[i].l <= min(b.l for b in left) and bars[i].l < min(b.l for b in right):
            lows.append(bars[i].l)
    return highs, lows


def slot_baseline(futures: List[Candle], today, sessions: int = 10) -> Tuple[Dict, int]:
    """{time-of-day: [futures volume in earlier sessions]} and the number of sessions used. Sessions in which this
    contract traded less than half of its latest session's volume are dropped (e.g. before it became near-month)."""
    days: Dict = {}
    for c in futures:
        if c.t.date() < today and c.v and c.v > 0:
            days.setdefault(c.t.date(), []).append(c)
    recent = sorted(days)[-sessions:]
    if not recent:
        return {}, 0
    ref = sum(c.v for c in days[recent[-1]])
    used = [d for d in recent if sum(c.v for c in days[d]) >= 0.5 * ref]
    base: Dict = {}
    for d in used:
        for c in days[d]:
            base.setdefault(c.t.time(), []).append(c.v)
    return base, len(used)


def slot_volume_ratio(bar: Bar, base: Dict, min_sessions: int = 3) -> Optional[float]:
    """This candle's volume / median volume of the SAME time slot in earlier sessions."""
    prev = base.get(bar.t.time(), [])
    if not bar.v or len(prev) < min_sessions:
        return None
    return bar.v / statistics.median(prev)
