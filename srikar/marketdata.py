"""Market data access. `UpstoxMarketData` talks to Upstox; the bot only depends on this small interface, so
tests and `--simulate` plug in a fake implementation."""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any, Dict, List

from .clock import IST
from .models import Candle, Quote
from .upstox import UpstoxClient, enc

log = logging.getLogger("srikar.marketdata")


def parse_candle_rows(rows: Any) -> List[Candle]:
    """Upstox candle row: [ISO timestamp, open, high, low, close, volume, oi], newest first -> oldest first list."""
    out: List[Candle] = []
    for r in rows or []:
        try:
            t = datetime.fromisoformat(str(r[0]).replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=IST)
            t = t.astimezone(IST)
            o, h, l, c = (float(r[1]), float(r[2]), float(r[3]), float(r[4]))
            v = float(r[5]) if len(r) > 5 and r[5] is not None else 0.0
            oi = float(r[6]) if len(r) > 6 and r[6] is not None else 0.0
        except (TypeError, ValueError, IndexError):
            continue
        if min(o, h, l, c) <= 0:
            continue
        out.append(Candle(t, o, h, l, c, v, oi))
    out.sort(key=lambda x: x.t)
    dedup: Dict[datetime, Candle] = {c.t: c for c in out}
    return [dedup[k] for k in sorted(dedup)]


def _num(x: Any) -> float:
    try:
        v = float(x)
        return v if v == v else 0.0
    except (TypeError, ValueError):
        return 0.0


class UpstoxMarketData:
    def __init__(self, client: UpstoxClient):
        self.c = client

    # ---- candles ---------------------------------------------------------------------------------------------
    def intraday_candles(self, key: str, minutes: int) -> List[Candle]:
        data = self.c.get(f"/v3/historical-candle/intraday/{enc(key)}/minutes/{minutes}")
        return parse_candle_rows((data or {}).get("candles"))

    def history_candles(self, key: str, minutes: int, from_date: date, to_date: date) -> List[Candle]:
        data = self.c.get(f"/v3/historical-candle/{enc(key)}/minutes/{minutes}/{to_date.isoformat()}/"
                          f"{from_date.isoformat()}")
        return parse_candle_rows((data or {}).get("candles"))

    def daily_candles(self, key: str, sessions: int, today: date) -> List[Candle]:
        frm = today - timedelta(days=int(sessions * 1.7) + 6)
        data = self.c.get(f"/v3/historical-candle/{enc(key)}/days/1/{today.isoformat()}/{frm.isoformat()}")
        return [c for c in parse_candle_rows((data or {}).get("candles")) if c.t.date() < today][-sessions:]

    # ---- instruments -----------------------------------------------------------------------------------------
    def search_futures(self, symbol: str, expiry_keyword: str) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for segment in ("FUT", "FO"):
            data = self.c.get("/v2/instruments/search", {"query": symbol, "exchanges": "NSE", "segments": segment,
                                                         "expiry": expiry_keyword, "records": 30})
            rows = [r for r in (data or []) if isinstance(r, dict)]
            if rows:
                break
        return rows

    def option_contracts(self, underlying_key: str) -> List[Dict[str, Any]]:
        return list(self.c.get("/v2/option/contract", {"instrument_key": underlying_key}) or [])

    def option_chain_raw(self, underlying_key: str, expiry_ymd: str) -> List[Dict[str, Any]]:
        return list(self.c.get("/v2/option/chain", {"instrument_key": underlying_key,
                                                      "expiry_date": expiry_ymd}) or [])

    # ---- quotes ----------------------------------------------------------------------------------------------
    def quotes(self, keys: List[str]) -> Dict[str, Quote]:
        data = self.c.get("/v2/market-quote/quotes", {"instrument_key": ",".join(keys)}) or {}
        out: Dict[str, Quote] = {}
        for v in data.values():
            if not isinstance(v, dict):
                continue
            key = v.get("instrument_token") or ""
            depth = v.get("depth") or {}
            buy = [d for d in depth.get("buy", []) if _num(d.get("price")) > 0]
            sell = [d for d in depth.get("sell", []) if _num(d.get("price")) > 0]
            out[key] = Quote(key=key, ltp=_num(v.get("last_price")),
                             bid=_num(buy[0]["price"]) if buy else 0.0,
                             ask=_num(sell[0]["price"]) if sell else 0.0,
                             volume=_num(v.get("volume")), oi=_num(v.get("oi")))
        return out
