"""Signal engine: a closed 5-minute index candle interacts with a strong S/R zone AND is confirmed by independent
evidence (futures volume, option-OI shift, candle shape), unless vetoed (IV falling, extended candle, no room)."""
from __future__ import annotations

from typing import List, Optional, Tuple

from . import chain as ch
from .candles import slot_volume_ratio, volume_ratio
from .config import Settings
from .models import Bar, Signal, Zone


class SignalEngine:
    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self.baseline: dict = {}  # time-of-day futures-volume baseline, set by the bot at start-up

    def vol_ratio(self, bars: List[Bar]) -> Optional[float]:
        if bars and self.baseline:
            r = slot_volume_ratio(bars[-1], self.baseline)
            if r is not None:
                return r
        return volume_ratio(bars)

    # ---- evidence ---------------------------------------------------------------------------------------------------
    def _oi_direction(self, hist: ch.ChainHistory) -> Tuple[int, str]:
        cur = hist.latest()
        then = hist.lookback(self.cfg.oi_lookback_min)
        if not cur or not then:
            return 0, "OI history not long enough yet"
        val = ch.oi_shift(cur, then, self.cfg.oi_near_strikes, self.cfg.strike_step)
        if val is None:
            return 0, "OI shift unavailable"
        thr = self.cfg.oi_shift_threshold
        if val >= thr:
            return 1, f"put-heavy OI build-up near ATM ({val:+.1%} over {self.cfg.oi_lookback_min}m)"
        if val <= -thr:
            return -1, f"call-heavy OI build-up near ATM ({val:+.1%} over {self.cfg.oi_lookback_min}m)"
        return 0, f"OI shift neutral ({val:+.1%})"

    def _iv_veto(self, hist: ch.ChainHistory) -> Optional[str]:
        cur = hist.latest()
        then = hist.lookback(self.cfg.oi_lookback_min)
        if not cur or not then:
            return None
        a, b = ch.atm_iv(cur), ch.atm_iv(then)
        if a and b and b > 0 and (a / b - 1) <= -self.cfg.iv_drop_veto:
            return f"ATM IV fell {(a / b - 1):+.1%} in {self.cfg.oi_lookback_min}m (IV-crush risk for a buyer)"
        return None

    # ---- main -----------------------------------------------------------------------------------------------------------
    def evaluate(self, bars: List[Bar], zones: List[Zone], atr_v: float,
                 hist: ch.ChainHistory) -> Tuple[Optional[Signal], List[str]]:
        cfg = self.cfg
        skipped: List[str] = []
        if len(bars) < 3 or atr_v <= 0:
            return None, ["not enough candles"]
        b, p = bars[-1], bars[-2]
        rng = b.h - b.l
        if rng <= 0:
            return None, ["zero-range candle"]
        tol = max(cfg.zone_atr_frac * atr_v, cfg.zone_min_points)
        strong = [z for z in zones if z.strength >= cfg.min_zone_strength]

        cands: List[Tuple[str, str, Zone]] = []
        for z in strong:
            if z.center < b.c:  # zone is below the close
                if p.c > z.hi and z.lo - cfg.max_pierce_atr * atr_v <= b.l <= z.hi + tol and b.c > z.hi and b.c > b.o:
                    cands.append(("support_bounce", "CE", z))
                if p.c <= z.hi and b.c > z.hi + cfg.break_atr * atr_v:
                    cands.append(("breakout", "CE", z))
            if z.center > b.c:  # zone is above the close
                if p.c < z.lo and z.lo - tol <= b.h <= z.hi + cfg.max_pierce_atr * atr_v and b.c < z.lo and b.c < b.o:
                    cands.append(("resistance_rejection", "PE", z))
                if p.c >= z.lo and b.c < z.lo - cfg.break_atr * atr_v:
                    cands.append(("breakdown", "PE", z))
        if not cands:
            return None, ["no strong zone interaction on this candle"]
        order = {"support_bounce": 0, "resistance_rejection": 0, "breakout": 1, "breakdown": 1}
        cands.sort(key=lambda c: (-c[2].strength, order[c[0]]))

        vr = self.vol_ratio(bars)
        oi_dir, oi_note = self._oi_direction(hist)
        iv_veto = self._iv_veto(hist)

        for setup, side, z in cands:
            fams: List[str] = []
            notes: List[str] = []
            if vr is not None and vr >= cfg.vol_ratio_min:
                fams.append("volume")
                notes.append(f"NIFTY futures volume {vr:.1f}x median")
            elif vr is None:
                notes.append("futures volume unavailable for this candle")
            else:
                notes.append(f"futures volume only {vr:.1f}x median")
            if (side == "CE" and oi_dir > 0) or (side == "PE" and oi_dir < 0):
                fams.append("oi")
                notes.append(oi_note)
            else:
                notes.append(oi_note + " (no support for this side)" if oi_dir else oi_note)
            body = abs(b.c - b.o) / rng
            if setup in ("support_bounce", "resistance_rejection"):
                wick = ((min(b.o, b.c) - b.l) if side == "CE" else (b.h - max(b.o, b.c))) / rng
                if wick >= cfg.wick_frac:
                    fams.append("candle")
                    notes.append(f"rejection wick {wick:.0%} of range")
                else:
                    notes.append(f"rejection wick only {wick:.0%} (needs {cfg.wick_frac:.0%})")
            elif body >= cfg.body_frac:
                fams.append("candle")
                notes.append(f"strong close, body {body:.0%} of range")
            else:
                notes.append(f"close not strong: body {body:.0%} (needs {cfg.body_frac:.0%})")

            tag = f"{setup}/{side} at {z.describe()}"
            if len(fams) < cfg.min_evidence:
                skipped.append(f"{tag}: only {len(fams)} evidence ({', '.join(fams) or 'none'}) | " + "; ".join(notes))
                continue
            if setup in ("breakout", "breakdown") and "volume" not in fams:
                skipped.append(f"{tag}: breakout without futures-volume expansion | " + "; ".join(notes))
                continue
            veto = None
            # A rejection wick IS the evidence for a bounce, so only the body counts as 'extension' there;
            # for breakouts the whole range counts.
            ext = abs(b.c - b.o) if setup in ("support_bounce", "resistance_rejection") else rng
            if ext > cfg.max_bar_atr * atr_v:
                veto = f"extended candle ({ext / atr_v:.1f}x ATR) - not chasing"
            elif iv_veto:
                veto = iv_veto
            else:
                if side == "CE":
                    ahead = [x for x in strong if x is not z and x.center > b.c]
                    nxt = min(ahead, key=lambda x: x.center - b.c) if ahead else None
                    dist = (nxt.center - b.c) if nxt else None
                else:
                    ahead = [x for x in strong if x is not z and x.center < b.c]
                    nxt = min(ahead, key=lambda x: b.c - x.center) if ahead else None
                    dist = (b.c - nxt.center) if nxt else None
                if nxt is not None and dist < cfg.min_room_atr * atr_v:
                    veto = f"opposing zone {nxt.describe()} only {dist:.0f} pts away"
            if veto:
                skipped.append(f"{tag}: VETO {veto}")
                continue
            invalid = (z.lo - 0.1 * atr_v) if side == "CE" else (z.hi + 0.1 * atr_v)
            return Signal(side=side, setup=setup, zone=z, evidence=fams, bar_time=b.t, spot=b.c,
                          invalidation=invalid, notes=notes), skipped
        return None, skipped
