from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional


@dataclass
class Candle:
    t: datetime  # candle START time, IST-aware
    o: float
    h: float
    l: float
    c: float
    v: float = 0.0
    oi: float = 0.0


@dataclass
class Bar:
    """Nifty INDEX price candle with the NIFTY FUTURES volume of the same candle (None = unavailable)."""
    t: datetime
    o: float
    h: float
    l: float
    c: float
    v: Optional[float] = None


@dataclass
class Leg:
    key: str = ""
    ltp: float = 0.0
    volume: float = 0.0
    oi: float = 0.0
    prev_oi: float = 0.0  # previous DAY's OI as sent by Upstox (not an intraday baseline)
    bid: float = 0.0
    ask: float = 0.0
    iv: float = 0.0
    delta: float = 0.0
    gamma: float = 0.0
    theta: float = 0.0
    vega: float = 0.0


@dataclass
class StrikeRow:
    strike: float
    call: Optional[Leg] = None
    put: Optional[Leg] = None


@dataclass
class ChainSnapshot:
    asof: datetime
    expiry: str  # YYYY-MM-DD
    spot: float
    rows: List[StrikeRow] = field(default_factory=list)


@dataclass
class OptionContract:
    key: str
    strike: float
    side: str  # "CE" | "PE"
    expiry: str
    lot_size: int
    symbol: str = ""


@dataclass
class Quote:
    key: str
    ltp: float = 0.0
    bid: float = 0.0
    ask: float = 0.0
    volume: float = 0.0
    oi: float = 0.0


@dataclass
class Zone:
    lo: float
    hi: float
    center: float
    score: float
    strength: int  # 0..100 confluence score (NOT a probability)
    families: List[str] = field(default_factory=list)
    labels: List[str] = field(default_factory=list)

    def describe(self) -> str:
        fam = "+".join(sorted(set(self.families)))
        return f"{self.lo:.0f}-{self.hi:.0f} (strength {self.strength}, {fam})"


@dataclass
class Signal:
    side: str  # "CE" | "PE"
    setup: str  # support_bounce | resistance_rejection | breakout | breakdown
    zone: Zone
    evidence: List[str]
    bar_time: datetime
    spot: float
    invalidation: float  # index level beyond which the setup has failed
    notes: List[str] = field(default_factory=list)


@dataclass
class Fill:
    order_id: str
    price: float
    qty: int
    charges: float
    time: datetime


@dataclass
class Position:
    contract: OptionContract
    qty: int
    entry_price: float
    entry_time: datetime
    sl: float
    initial_sl: float
    target: float
    peak: float
    invalidation: float
    setup: str
    zone_desc: str
    stage: str = "initial"  # initial | breakeven | trailing
    entry_charges: float = 0.0
    last_alert_sl: float = 0.0


@dataclass
class TradeRecord:
    date: str
    symbol: str
    side: str
    setup: str
    qty: int
    entry_time: str
    entry_price: float
    exit_time: str
    exit_price: float
    exit_reason: str
    gross_pnl: float
    charges: float
    net_pnl: float
    zone: str
    mode: str
