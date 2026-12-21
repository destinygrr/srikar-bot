"""Offline simulation: a synthetic Nifty day + option chain, served through the same interface as the real
market-data layer. Used by `python main.py --simulate` and by the tests. Prices are SYNTHETIC - this only proves the
plumbing (signals -> orders -> stops -> alerts), it says nothing about profitability."""
from __future__ import annotations

import math
import random
from datetime import date, datetime, timedelta
from typing import Any, Dict, List

from .clock import IST, Clock
from .models import Candle, Quote

SIM_DAY = date(2026, 12, 21)  # a Monday
EXPIRIES = ["2026-12-22", "2026-12-29", "2027-01-05"]
LOT = 65
FUT_NEAR, FUT_NEXT = "NSE_FO|SIMFUT1", "NSE_FO|SIMFUT2"
BAR = timedelta(minutes=5)


def _ncdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs(S: float, K: float, T: float, iv: float, call: bool):
    T = max(T, 1e-6)
    d1 = (math.log(S / K) + 0.5 * iv * iv * T) / (iv * math.sqrt(T))
    d2 = d1 - iv * math.sqrt(T)
    price = S * _ncdf(d1) - K * _ncdf(d2) if call else K * _ncdf(-d2) - S * _ncdf(-d1)
    delta = _ncdf(d1) if call else _ncdf(d1) - 1
    gamma = math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) / (S * iv * math.sqrt(T))
    return max(price, 0.05), delta, gamma


def _session_start(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST)


def _interp(points: List[float], n: int) -> List[float]:
    out = []
    for i in range(n):
        x = i / (n - 1) * (len(points) - 1)
        k = min(int(x), len(points) - 2)
        out.append(points[k] + (points[k + 1] - points[k]) * (x - k))
    return out


def _candles(d: date, closes: List[float], rng: random.Random, vols: List[float]) -> List[Candle]:
    out, prev = [], closes[0] - 1
    for i, c in enumerate(closes):
        o = prev
        h = max(o, c) + rng.uniform(1, 4)
        l = min(o, c) - rng.uniform(1, 4)
        out.append(Candle(_session_start(d) + i * BAR, o, h, l, c, vols[i]))
        prev = c
    return out


class SimMarketData:
    def __init__(self, clock: Clock, scenario: str = "rally", seed: int = 7):
        self.clock, self.scenario = clock, scenario
        rng = random.Random(seed)
        self.hist_days = [date(2026, 12, 16), date(2026, 12, 17), date(2026, 12, 18)]
        self.idx_hist: List[Candle] = []
        self.fut_vol_hist: Dict[datetime, float] = {}
        way = {self.hist_days[0]: [24880, 24910, 24940, 24925, 24935], self.hist_days[1]: [24935, 24960, 24920, 24900, 24925],
               self.hist_days[2]: [24925, 24960, 24905, 24880, 24930]}
        for d in self.hist_days:
            closes = [c + rng.uniform(-3, 3) for c in _interp(way[d], 75)]
            vols = [rng.uniform(85000, 125000) for _ in range(75)]
            cs = _candles(d, closes, rng, vols)
            if d == self.hist_days[2]:  # make Friday's low/high exactly 24850 / 24990 (our PDL / PDH)
                for c in cs:
                    c.l, c.h = max(c.l, 24853.0), min(c.h, 24987.0)
                cs[50].l, cs[20].h = 24850.0, 24990.0
            self.idx_hist += cs
        # today: scripted path
        closes = _interp([24930, 24905], 6) + _interp([24905, 24868], 7)[1:] + [24868]  # 0..12
        closes = closes[:13]
        closes.append(24882 if scenario != "quiet" else 24866)  # bar 13 = the bounce candle (not in "quiet")
        tail = {"rally": [24890, 24902, 24915, 24930, 24945, 24960, 24975, 24985, 24990, 24992, 24992, 24990],
                "fail": [24835, 24825, 24820, 24818, 24820, 24822, 24820, 24818, 24819, 24820, 24820, 24819],
                "quiet": [24880, 24882, 24881, 24880, 24882, 24881, 24880, 24882, 24881, 24880, 24882, 24881]}[scenario]
        closes += tail
        closes += [closes[-1] + rng.uniform(-1.5, 1.5) for _ in range(75 - len(closes))]
        vols = [rng.uniform(85000, 125000) for _ in range(75)]
        if scenario != "quiet":
            vols[13] = 360000.0
        self.today_idx = _candles(SIM_DAY, closes, rng, vols)
        if scenario != "quiet":  # 'quiet' = an ordinary day with no support-bounce candle at all
            b = self.today_idx[13]
            b.o, b.h, b.l, b.c = 24868.0, 24884.0, 24848.0, 24882.0
        self.futs = {FUT_NEAR: 1.0, FUT_NEXT: 0.35}

    # ---- helpers -----------------------------------------------------------------------------------------------
    def _spot(self, now: datetime) -> float:
        for c in self.today_idx:
            if c.t <= now < c.t + BAR:
                f = (now - c.t).total_seconds() / BAR.total_seconds()
                return c.o + (c.c - c.o) * f
        past = [c for c in self.today_idx if c.t + BAR <= now]
        return past[-1].c if past else self.today_idx[0].o

    def _oi(self, strike: float, call: bool, now: datetime) -> float:
        base = 40000.0 + 60000 * math.exp(-((strike - (25000 if call else 24850)) / 120.0) ** 2) \
            + 20000 * math.exp(-((strike - (25100 if call else 24800)) / 120.0) ** 2)
        if not call and abs(strike - 24870) <= 150 and now.hour * 60 + now.minute >= 600:  # put build-up from 10:00
            base *= 1 + 0.05 * min(12, (now.hour * 60 + now.minute - 600) / 5)
        return base

    def _t(self, expiry: str, now: datetime) -> float:
        e = datetime.fromisoformat(expiry + "T15:30:00").replace(tzinfo=IST)
        return max((e - now).total_seconds() / (365 * 86400), 1e-6)

    # ---- interface used by the bot ---------------------------------------------------------------------------------
    def option_contracts(self, key: str) -> List[Dict[str, Any]]:
        return [{"expiry": e, "lot_size": LOT, "instrument_key": f"X|{e}", "strike_price": 24900.0} for e in EXPIRIES]

    def search_futures(self, symbol: str, kw: str) -> List[Dict[str, Any]]:
        if kw == "current_month":
            return [{"instrument_key": FUT_NEAR, "instrument_type": "FUT", "underlying_symbol": "NIFTY",
                     "expiry": "2026-12-29", "lot_size": LOT, "trading_symbol": "NIFTY FUT 29 DEC 26"}]
        return [{"instrument_key": FUT_NEXT, "instrument_type": "FUT", "underlying_symbol": "NIFTY",
                 "expiry": "2027-01-27", "lot_size": LOT, "trading_symbol": "NIFTY FUT 27 JAN 27"}]

    def _fut(self, cs: List[Candle], key: str) -> List[Candle]:
        m = self.futs.get(key, 1.0)
        return [Candle(c.t, c.o, c.h, c.l, c.c, c.v * m) for c in cs]

    def daily_candles(self, key: str, n: int, today: date) -> List[Candle]:
        out = []
        for d in self.hist_days:
            day = [c for c in self.idx_hist if c.t.date() == d]
            v = sum(c.v for c in day) * (self.futs.get(key, 1.0) if key in self.futs else 1.0)
            out.append(Candle(_session_start(d), day[0].o, max(c.h for c in day), min(c.l for c in day), day[-1].c, v))
        return out[-n:]

    def history_candles(self, key: str, minutes: int, frm: date, to: date) -> List[Candle]:
        cs = [c for c in self.idx_hist if frm <= c.t.date() <= to]
        return self._fut(cs, key) if key in self.futs else cs

    def intraday_candles(self, key: str, minutes: int) -> List[Candle]:
        now = self.clock.now()
        cs = [c for c in self.today_idx if c.t <= now]
        return self._fut(cs, key) if key in self.futs else cs

    def _leg(self, K: float, call: bool, expiry: str, S: float, now: datetime) -> Dict[str, Any]:
        iv = 0.14 if call else 0.15
        p, d, g = bs(S, K, self._t(expiry, now), iv, call)
        return {"instrument_key": f"OPT|{expiry}|{int(K)}|{'C' if call else 'P'}",
                "market_data": {"ltp": round(p, 2), "volume": 1000, "oi": self._oi(K, call, now), "prev_oi": 50000,
                                "bid_price": round(p - 0.5, 2), "ask_price": round(p + 0.5, 2)},
                "option_greeks": {"iv": iv * 100, "delta": d, "gamma": g, "theta": -10, "vega": 5}}

    def option_chain_raw(self, key: str, expiry: str) -> List[Dict[str, Any]]:
        now = self.clock.now()
        S = self._spot(now)
        return [{"expiry": expiry, "strike_price": float(K), "underlying_spot_price": S,
                 "call_options": self._leg(K, True, expiry, S, now), "put_options": self._leg(K, False, expiry, S, now)}
                for K in range(24000, 26001, 50)]

    def quotes(self, keys: List[str]) -> Dict[str, Quote]:
        now, out = self.clock.now(), {}
        S = self._spot(now)
        for k in keys:
            if not k.startswith("OPT|"):
                continue
            _, expiry, K, cp = k.split("|")
            p, _, _ = bs(S, float(K), self._t(expiry, now), 0.14 if cp == "C" else 0.15, cp == "C")
            out[k] = Quote(k, ltp=round(p, 2), bid=round(p - 0.5, 2), ask=round(p + 0.5, 2))
        return out
