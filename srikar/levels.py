"""Support/resistance ladder: independent kinds of evidence are collected, merged into zones when they land at
the same price, and scored. Weights are hand-set, UNTUNED defaults (see README)."""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from . import chain as ch
from .candles import atr, session_vwap, swings, volume_profile
from .config import Settings
from .models import Bar, Candle, ChainSnapshot, Zone


@dataclass
class Level:
    price: float
    family: str  # options | prior | structure | volume | round
    weight: float
    label: str


WALL_WEIGHTS = (3.0, 2.0, 1.5)


def collect_levels(bars: List[Bar], daily: List[Candle], snap: Optional[ChainSnapshot], lot_size: int,
                   now: datetime, cfg: Settings) -> List[Level]:
    L: List[Level] = []

    def add(price, family, weight, label):
        if price and price > 0:
            L.append(Level(float(price), family, weight, label))

    today = now.date()
    todays = [b for b in bars if b.t.date() == today]
    prior_dates = sorted({b.t.date() for b in bars if b.t.date() < today})
    spot = bars[-1].c

    # --- prior sessions ---------------------------------------------------------------------------------------
    if daily:
        pd = daily[-1]
        add(pd.h, "prior", 2.5, "PDH")
        add(pd.l, "prior", 2.5, "PDL")
        add(pd.c, "prior", 1.5, "PDC")
        p = (pd.h + pd.l + pd.c) / 3.0
        bc = (pd.h + pd.l) / 2.0
        add(p, "prior", 1.5, "CPR-P")
        add(bc, "prior", 1.0, "CPR-BC")
        add(2 * p - bc, "prior", 1.0, "CPR-TC")
        mon = today - timedelta(days=today.weekday() + 7)
        wk = [c for c in daily if mon <= c.t.date() <= mon + timedelta(days=6)]
        if wk:
            add(max(c.h for c in wk), "prior", 2.0, "PWH")
            add(min(c.l for c in wk), "prior", 2.0, "PWL")

    # --- chart structure --------------------------------------------------------------------------------------
    if len(todays) >= 6:
        add(max(b.h for b in todays), "structure", 2.0, "Day-H")
        add(min(b.l for b in todays), "structure", 2.0, "Day-L")
    hs, ls = swings(bars[-3 * 75:], cfg.swing_k)
    for x in hs[-4:]:
        add(x, "structure", 1.5, "Swing-H")
    for x in ls[-4:]:
        add(x, "structure", 1.5, "Swing-L")

    # --- volume (NIFTY FUTURES volume on index price) ---------------------------------------------------------------
    vw = session_vwap(todays) if todays else None
    add(vw, "volume", 2.0, "VWAP")
    if prior_dates:
        prof = volume_profile([b for b in bars if b.t.date() == prior_dates[-1]], cfg.profile_bin)
        if prof:
            add(prof[0], "volume", 2.0, "pPOC")
            add(prof[1], "volume", 1.5, "pVAH")
            add(prof[2], "volume", 1.5, "pVAL")
    if len(todays) >= 12:
        prof = volume_profile(todays, cfg.profile_bin)
        if prof:
            add(prof[0], "volume", 2.0, "dPOC")
            add(prof[1], "volume", 1.5, "dVAH")
            add(prof[2], "volume", 1.5, "dVAL")

    # --- round numbers ------------------------------------------------------------------------------------------------
    lo, hi = spot * 0.97, spot * 1.03
    p = math.ceil(lo / 100) * 100
    while p <= hi:
        add(p, "round", 1.5 if p % 500 == 0 else 1.0, "Round")
        p += 100

    # --- options ---------------------------------------------------------------------------------------------------------
    if snap and snap.rows:
        calls, puts = ch.oi_walls(snap, len(WALL_WEIGHTS))
        for (k, oi), w in zip(calls, WALL_WEIGHTS):
            add(k, "options", w, f"CallWall {k:.0f}")
        for (k, oi), w in zip(puts, WALL_WEIGHTS):
            add(k, "options", w, f"PutWall {k:.0f}")
        add(ch.max_pain(snap), "options", 2.0, "MaxPain")
        add(ch.zero_gamma(snap, lot_size) if lot_size else None, "options", 1.0, "ZeroGamma")
    return L


def _make_zone(group: List[Level], tol: float, cap: float) -> Zone:
    by_fam: Dict[str, List[float]] = defaultdict(list)
    for lv in group:
        by_fam[lv.family].append(lv.weight)
    # Per family: strongest member counts fully, the rest at 25% -> several lines of ONE kind can't fake confluence.
    total = sum(max(w) + 0.25 * (sum(w) - max(w)) for w in by_fam.values())
    wsum = sum(lv.weight for lv in group)
    center = sum(lv.price * lv.weight for lv in group) / wsum
    return Zone(lo=min(lv.price for lv in group) - 0.25 * tol, hi=max(lv.price for lv in group) + 0.25 * tol,
                center=center, score=total, strength=int(min(100, round(total / cap * 100))),
                families=sorted(by_fam), labels=[lv.label for lv in group])


def cluster(levels: List[Level], tol: float, cap: float) -> List[Zone]:
    zones: List[Zone] = []
    cur: List[Level] = []
    for lv in sorted(levels, key=lambda x: x.price):
        if cur and (lv.price - cur[-1].price > tol or lv.price - cur[0].price > 2 * tol):
            zones.append(_make_zone(cur, tol, cap))
            cur = []
        cur.append(lv)
    if cur:
        zones.append(_make_zone(cur, tol, cap))
    return zones


def build_ladder(bars: List[Bar], daily: List[Candle], snap: Optional[ChainSnapshot], lot_size: int,
                 now: datetime, cfg: Settings) -> Tuple[List[Zone], float]:
    a = atr(bars)
    tol = max(cfg.zone_atr_frac * a, cfg.zone_min_points)
    zones = cluster(collect_levels(bars, daily, snap, lot_size, now, cfg), tol, cfg.strength_cap)
    return zones, a
