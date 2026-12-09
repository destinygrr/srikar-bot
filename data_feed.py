# ════════════════════════════════════════════════════════════════
# FILE 2: data_feed.py
# Nifty Options Expiry Day BUYING Bot
# All data fetching — Candles, Option Chain, Change OI, Greeks,
#                     VIX, Max Pain, PCR, Order Book (5-level),
#                     WebSocket LTP + Depth
# API: Upstox V3 (candles) + V2 (option chain, greeks, change-oi)
#      + V3 WebSocket (market data feed — protobuf)
# ════════════════════════════════════════════════════════════════

import requests
import time
import json
import threading
import logging
from datetime import datetime, date, timedelta
from typing import Optional, Dict, List, Tuple, Any

import upstox_client
from upstox_client.rest import ApiException

from config import (
    UPSTOX_ACCESS_TOKEN,
    NIFTY_INDEX_KEY,
    NIFTY_FUT_KEY,
    NIFTY_SYMBOL,
    LOT_SIZE,
    API_RATE_LIMIT_DELAY,
    ORDER_BOOK_LEVELS,
    MAX_BID_ASK_SPREAD,
    MAX_IMPACT_COST,
    MIN_BID_DEPTH_MULTIPLIER,
)

logger = logging.getLogger("data_feed")


# ════════════════════════════════════════════════════════════════
# SECTION 1: API CLIENT SETUP
# ════════════════════════════════════════════════════════════════

class UpstoxDataFeed:
    """
    Single class handling ALL data fetching for the bot.
    Methods grouped by data type. All return plain dicts/lists
    so indicators.py and gates.py never touch the API directly.
    """

    BASE_URL_V2 = "https://api.upstox.com/v2"
    BASE_URL_V3 = "https://api.upstox.com/v3"

    def __init__(self, access_token: str = UPSTOX_ACCESS_TOKEN):
        self.access_token = access_token
        self.headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
        }
        # SDK configuration (used for WebSocket + SDK calls)
        self.config = upstox_client.Configuration()
        self.config.access_token = access_token
        self.api_client = upstox_client.ApiClient(self.config)

        # WebSocket state
        self._ws_streamer = None
        self._ws_connected = False
        self._market_data_cache: Dict[str, dict] = {}
        self._depth_cache: Dict[str, dict] = {}
        self._ws_lock = threading.Lock()

        logger.info("UpstoxDataFeed initialized")

    def _rate_limit(self):
        """Respect Upstox API rate limits."""
        time.sleep(API_RATE_LIMIT_DELAY)

    def _get(self, url: str, params: dict = None) -> Optional[dict]:
        """Generic GET request with error handling."""
        try:
            resp = requests.get(url, headers=self.headers, params=params, timeout=15)
            if resp.status_code == 200:
                data = resp.json()
                if data.get("status") == "success":
                    return data.get("data")
                else:
                    logger.warning(f"API non-success: {url} → {data}")
                    return None
            elif resp.status_code == 429:
                logger.warning("Rate limited. Waiting 1s...")
                time.sleep(1)
                return self._get(url, params)  # Retry once
            else:
                logger.error(f"API error {resp.status_code}: {url} → {resp.text[:200]}")
                return None
        except requests.exceptions.RequestException as e:
            logger.error(f"Request failed: {url} → {e}")
            return None


    # ════════════════════════════════════════════════════════════
    # SECTION 2: NIFTY SPOT PRICE (LTP)
    # ════════════════════════════════════════════════════════════

    def get_nifty_ltp(self) -> Optional[float]:
        """
        Fetch Nifty 50 last traded price via REST.
        Used during initialization before WebSocket is up.
        Once WebSocket is running, use get_ws_ltp() instead.
        """
        url = f"{self.BASE_URL_V2}/market-quote/ltp"
        params = {"instrument_key": NIFTY_INDEX_KEY}
        data = self._get(url, params)
        if data and NIFTY_INDEX_KEY in data:
            ltp = data[NIFTY_INDEX_KEY].get("last_price")
            logger.info(f"Nifty LTP (REST): {ltp}")
            return ltp
        logger.error("Failed to fetch Nifty LTP")
        return None


    # ════════════════════════════════════════════════════════════
    # SECTION 3: ATM / ITM STRIKE CALCULATION
    # ════════════════════════════════════════════════════════════

    def get_atm_strike(self, nifty_price: float) -> int:
        """Round Nifty price to nearest 50 → ATM strike."""
        return int(round(nifty_price / 50) * 50)

    def get_itm_strike(self, nifty_price: float, direction: str) -> int:
        """
        1-strike ITM on expiry day.
        CE: ATM - 50 (lower strike = ITM for calls)
        PE: ATM + 50 (higher strike = ITM for puts)
        """
        atm = self.get_atm_strike(nifty_price)
        if direction == "CE":
            return atm - 50
        elif direction == "PE":
            return atm + 50
        else:
            raise ValueError(f"Invalid direction: {direction}. Must be CE or PE.")


    # ════════════════════════════════════════════════════════════
    # SECTION 4: EXPIRY DATE
    # ════════════════════════════════════════════════════════════

    def get_current_expiry(self) -> str:
        """
        Return today's date as expiry (bot only runs on Tuesday = expiry day).
        Format: YYYY-MM-DD
        """
        today = date.today()
        return today.strftime("%Y-%m-%d")

    def get_option_instrument_key(self, strike: int, option_type: str, expiry: str) -> Optional[str]:
        """
        Build the instrument key for a Nifty option.
        Uses /v2/option/contract to find exact instrument key.
        
        Args:
            strike: Strike price (e.g., 24500)
            option_type: 'CE' or 'PE'
            expiry: 'YYYY-MM-DD'
        
        Returns:
            Instrument key string like 'NSE_FO|NIFTY24500CE' or None
        """
        url = f"{self.BASE_URL_V2}/option/contract"
        params = {
            "instrument_key": NIFTY_INDEX_KEY,
            "expiry_date": expiry,
        }
        data = self._get(url, params)
        self._rate_limit()
        if not data:
            logger.error("Failed to fetch option contracts")
            return None

        # Search through contracts for matching strike + type
        for contract in data:
            if (contract.get("strike_price") == strike and
                contract.get("option_type") == option_type):
                inst_key = contract.get("instrument_key")
                logger.info(f"Option key found: {inst_key} "
                           f"(strike={strike}, type={option_type})")
                return inst_key

        logger.warning(f"No contract found: strike={strike}, type={option_type}, expiry={expiry}")
        return None


    # ════════════════════════════════════════════════════════════
    # SECTION 5: INDIA VIX
    # ════════════════════════════════════════════════════════════

    def get_india_vix(self) -> Optional[float]:
        """
        Fetch India VIX current value.
        Instrument key: NSE_INDEX|India VIX
        """
        vix_key = "NSE_INDEX|India VIX"
        url = f"{self.BASE_URL_V2}/market-quote/ltp"
        params = {"instrument_key": vix_key}
        data = self._get(url, params)
        self._rate_limit()
        if data and vix_key in data:
            vix = data[vix_key].get("last_price")
            logger.info(f"India VIX: {vix}")
            return vix
        logger.error("Failed to fetch India VIX")
        return None


    # ════════════════════════════════════════════════════════════
    # SECTION 6: CANDLE DATA (5-MIN + 15-MIN) — V3 API
    # ════════════════════════════════════════════════════════════
    # V2 only supports 1minute and 30minute for intraday.
    # V3 supports any minute interval (1-300) for intraday.
    # We use V3 for 5-min and 15-min candles.
    # 1-min data comes from WebSocket (Section 11) for position
    # monitoring — NOT from candle API.
    # ════════════════════════════════════════════════════════════

    def get_intraday_candles_v3(
        self,
        instrument_key: str,
        interval_minutes: int,
    ) -> Optional[List[dict]]:
        """
        Fetch intraday candles for current trading day using V3 API.
        
        Args:
            instrument_key: e.g., 'NSE_INDEX|Nifty 50'
            interval_minutes: 5 or 15 (or any 1-300)
        
        Returns:
            List of dicts with keys:
            [{'timestamp', 'open', 'high', 'low', 'close', 'volume', 'oi'}, ...]
            Sorted oldest first (ascending time).
            Returns None on failure.
        
        API: GET /v3/historical-candle/intraday/{instrument_key}/minutes/{interval}
        No auth header needed for intraday candles (public endpoint).
        """
        encoded_key = requests.utils.quote(instrument_key, safe="")
        url = (
            f"{self.BASE_URL_V3}/historical-candle/intraday/"
            f"{encoded_key}/minutes/{interval_minutes}"
        )
        try:
            resp = requests.get(
                url,
                headers={"Accept": "application/json"},
                timeout=15,
            )
            if resp.status_code != 200:
                logger.error(
                    f"V3 candle error {resp.status_code}: "
                    f"interval={interval_minutes}m → {resp.text[:200]}"
                )
                return None

            payload = resp.json()
            if payload.get("status") != "success":
                logger.warning(f"V3 candle non-success: {payload}")
                return None

            raw_candles = payload.get("data", {}).get("candles", [])
            if not raw_candles:
                logger.warning(
                    f"No candles returned: {instrument_key} @ {interval_minutes}m"
                )
                return None

            # Raw format: [[timestamp, O, H, L, C, volume, oi], ...]
            # Upstox returns newest first → reverse to oldest first
            candles = []
            for c in reversed(raw_candles):
                candles.append({
                    "timestamp": c[0],
                    "open": float(c[1]),
                    "high": float(c[2]),
                    "low": float(c[3]),
                    "close": float(c[4]),
                    "volume": int(c[5]),
                    "oi": int(c[6]) if c[6] else 0,
                })

            logger.info(
                f"Candles fetched: {instrument_key} @ {interval_minutes}m "
                f"→ {len(candles)} candles "
                f"({candles[0]['timestamp']} to {candles[-1]['timestamp']})"
            )
            return candles

        except (requests.exceptions.RequestException, KeyError, IndexError) as e:
            logger.error(f"V3 candle exception: {e}")
            return None

    def get_nifty_5min_candles(self) -> Optional[List[dict]]:
        """5-min candles for Nifty Index — entry trigger, breakout, volume."""
        self._rate_limit()
        return self.get_intraday_candles_v3(NIFTY_INDEX_KEY, 5)

    def get_nifty_15min_candles(self) -> Optional[List[dict]]:
        """15-min candles for Nifty Index — trend, RSI, S&R, VWAP."""
        self._rate_limit()
        return self.get_intraday_candles_v3(NIFTY_INDEX_KEY, 15)


    # ════════════════════════════════════════════════════════════
    # SECTION 7: OPTION CHAIN (Full — OI, Greeks, Premium, prev_oi)
    # ════════════════════════════════════════════════════════════

    def get_option_chain(self, expiry: str = None) -> Optional[List[dict]]:
        """
        Fetch full option chain for Nifty 50.
        Returns all strikes with call/put data, OI, greeks, premium.
        
        API: GET /v2/option/chain
        Params: instrument_key, expiry_date
        
        Returns list of strike dicts, each containing:
        {
            'strike_price': int,
            'call': {
                'instrument_key': str,
                'ltp': float,
                'oi': int,
                'prev_oi': int,
                'change_oi': int,  # computed: oi - prev_oi
                'volume': int,
                'bid_price': float,
                'ask_price': float,
                'delta': float,
                'theta': float,
                'gamma': float,
                'vega': float,
                'iv': float,
            },
            'put': { ...same fields... }
        }
        """
        if expiry is None:
            expiry = self.get_current_expiry()

        url = f"{self.BASE_URL_V2}/option/chain"
        params = {
            "instrument_key": NIFTY_INDEX_KEY,
            "expiry_date": expiry,
        }
        data = self._get(url, params)
        self._rate_limit()
        if not data:
            logger.error("Failed to fetch option chain")
            return None

        chain = []
        for item in data:
            strike = item.get("strike_price")
            if strike is None:
                continue

            parsed = {"strike_price": int(strike)}

            for side in ["call_options", "put_options"]:
                side_key = "call" if "call" in side else "put"
                side_data = item.get(side, {})
                md = side_data.get("market_data", {})
                greeks = side_data.get("option_greeks", {})

                oi = md.get("oi", 0) or 0
                prev_oi = md.get("prev_oi", 0) or 0

                parsed[side_key] = {
                    "instrument_key": side_data.get("instrument_key", ""),
                    "ltp": md.get("ltp", 0.0),
                    "oi": oi,
                    "prev_oi": prev_oi,
                    "change_oi": oi - prev_oi,  # Derived field
                    "volume": md.get("volume", 0),
                    "bid_price": md.get("bid_price", 0.0),
                    "ask_price": md.get("ask_price", 0.0),
                    "delta": greeks.get("delta", 0.0),
                    "theta": greeks.get("theta", 0.0),
                    "gamma": greeks.get("gamma", 0.0),
                    "vega": greeks.get("vega", 0.0),
                    "iv": greeks.get("iv", 0.0),
                }

            chain.append(parsed)

        logger.info(f"Option chain fetched: {len(chain)} strikes for expiry {expiry}")
        return chain


    # ════════════════════════════════════════════════════════════
    # SECTION 8: CHANGE IN OPEN INTEREST (Dedicated API)
    # ════════════════════════════════════════════════════════════
    # This supplements Section 7's oi-prev_oi with the dedicated
    # /market/change-oi endpoint for more granular data.
    # ════════════════════════════════════════════════════════════

    def get_change_in_oi(self, expiry: str = None, interval: int = 1) -> Optional[dict]:
        """
        Fetch change in OI per strike from dedicated API.
        
        API: GET /v2/market/change-oi
        Params: instrument_key, expiry, date, interval
        
        Args:
            expiry: 'YYYY-MM-DD' (defaults to today)
            interval: Number of days for OI change comparison (default 1 = today vs yesterday)
        
        Returns:
            {
                'total_put_change_oi': int,
                'total_call_change_oi': int,
                'expiry': str,
                'strikes': [
                    {
                        'strike_price': float,
                        'call_change_oi': int,
                        'put_change_oi': int
                    },
                    ...
                ]
            }
        """
        if expiry is None:
            expiry = self.get_current_expiry()

        today_str = date.today().strftime("%Y-%m-%d")

        url = f"{self.BASE_URL_V2}/market/change-oi"
        params = {
            "instrument_key": NIFTY_INDEX_KEY,
            "expiry": expiry,
            "date": today_str,
            "interval": interval,
        }
        data = self._get(url, params)
        self._rate_limit()
        if not data:
            logger.error("Failed to fetch Change in OI")
            return None

        result = {
            "total_put_change_oi": data.get("total_put_change_oi", 0),
            "total_call_change_oi": data.get("total_call_change_oi", 0),
            "expiry": data.get("expiry", expiry),
            "strikes": [],
        }

        for item in data.get("call_put_oi_data_list", []):
            result["strikes"].append({
                "strike_price": item.get("strike_price", 0),
                "call_change_oi": item.get("call_change_oi", 0),
                "put_change_oi": item.get("put_change_oi", 0),
            })

        logger.info(
            f"Change OI fetched: {len(result['strikes'])} strikes, "
            f"total_call_Δ={result['total_call_change_oi']}, "
            f"total_put_Δ={result['total_put_change_oi']}"
        )
        return result


    # ════════════════════════════════════════════════════════════
    # SECTION 9: PCR (Put-Call Ratio)
    # ════════════════════════════════════════════════════════════
    # Upstox has /market/pcr endpoint. We also compute from
    # option chain as backup.
    # ════════════════════════════════════════════════════════════

    def get_pcr(self, expiry: str = None) -> Optional[float]:
        """
        Fetch Put-Call Ratio from Upstox API.
        
        API: GET /v2/market/pcr
        Falls back to computing from option chain if API fails.
        
        Returns: PCR as float (e.g., 1.15)
        """
        if expiry is None:
            expiry = self.get_current_expiry()

        # Try dedicated PCR endpoint
        url = f"{self.BASE_URL_V2}/market/pcr"
        params = {
            "instrument_key": NIFTY_INDEX_KEY,
            "expiry": expiry,
        }
        data = self._get(url, params)
        self._rate_limit()
        if data and "pcr" in data:
            pcr_val = float(data["pcr"])
            logger.info(f"PCR (API): {pcr_val}")
            return pcr_val

        # Fallback: compute from option chain
        logger.warning("PCR API failed, computing from option chain")
        chain = self.get_option_chain(expiry)
        if not chain:
            return None

        total_put_oi = sum(s["put"]["oi"] for s in chain if "put" in s)
        total_call_oi = sum(s["call"]["oi"] for s in chain if "call" in s)

        if total_call_oi == 0:
            logger.error("Total call OI is 0, cannot compute PCR")
            return None

        pcr_val = round(total_put_oi / total_call_oi, 4)
        logger.info(f"PCR (computed): {pcr_val} "
                    f"(put_oi={total_put_oi}, call_oi={total_call_oi})")
        return pcr_val


    # ════════════════════════════════════════════════════════════
    # SECTION 10: MAX PAIN
    # ════════════════════════════════════════════════════════════

    def get_max_pain(self, expiry: str = None) -> Optional[float]:
        """
        Fetch Max Pain from Upstox API.
        
        API: GET /v2/market/max-pain
        
        Max Pain = strike price where total buyer losses
        (combined call + put) are maximized = where price
        tends to gravitate on expiry day.
        
        Returns: Max pain strike price as float
        """
        if expiry is None:
            expiry = self.get_current_expiry()

        url = f"{self.BASE_URL_V2}/market/max-pain"
        params = {
            "instrument_key": NIFTY_INDEX_KEY,
            "expiry": expiry,
        }
        data = self._get(url, params)
        self._rate_limit()

        if data and "max_pain" in data:
            mp = float(data["max_pain"])
            logger.info(f"Max Pain: {mp}")
            return mp

        # Fallback: compute from option chain
        logger.warning("Max Pain API failed, computing from option chain")
        return self._compute_max_pain_from_chain(expiry)

    def _compute_max_pain_from_chain(self, expiry: str) -> Optional[float]:
        """
        Compute Max Pain manually from option chain.
        For each strike S, calculate total pain:
          Call pain = sum of max(0, S - K) * call_oi for all strikes K
          Put pain  = sum of max(0, K - S) * put_oi for all strikes K
          Total pain = Call pain + Put pain
        Max Pain = strike with MINIMUM total pain for writers
                 = strike with MAXIMUM total pain for buyers
        
        Standard method: for each hypothetical expiry price (each strike),
        calculate total intrinsic value paid out. Max Pain = strike
        where total payout is MINIMUM.
        """
        chain = self.get_option_chain(expiry)
        if not chain:
            return None

        strikes_data = []
        for s in chain:
            sp = s["strike_price"]
            call_oi = s.get("call", {}).get("oi", 0)
            put_oi = s.get("put", {}).get("oi", 0)
            strikes_data.append((sp, call_oi, put_oi))

        if not strikes_data:
            return None

        min_pain = float("inf")
        max_pain_strike = None

        for expiry_price, _, _ in strikes_data:
            total_pain = 0
            for strike, call_oi, put_oi in strikes_data:
                # Call buyers' pain at this expiry price
                call_itm = max(0, expiry_price - strike)
                total_pain += call_itm * call_oi
                # Put buyers' pain at this expiry price
                put_itm = max(0, strike - expiry_price)
                total_pain += put_itm * put_oi

            if total_pain < min_pain:
                min_pain = total_pain
                max_pain_strike = expiry_price

        logger.info(f"Max Pain (computed): {max_pain_strike}")
        return float(max_pain_strike) if max_pain_strike else None


    # ════════════════════════════════════════════════════════════
    # SECTION 11: OPTION GREEKS (Dedicated API — for single strike)
    # ════════════════════════════════════════════════════════════

    def get_option_greeks(self, instrument_key: str) -> Optional[dict]:
        """
        Fetch live greeks for a specific option instrument.
        
        API: GET /v2/market-quote/option-greek
        
        Args:
            instrument_key: Option instrument key (e.g., 'NSE_FO|...')
        
        Returns:
            {
                'delta': float,
                'theta': float,
                'gamma': float,
                'vega': float,
                'iv': float,
                'ltp': float,
                'volume': int,
                'oi': int
            }
        """
        url = f"{self.BASE_URL_V2}/market-quote/option-greek"
        params = {"instrument_key": instrument_key}
        data = self._get(url, params)
        self._rate_limit()

        if not data or instrument_key not in data:
            logger.error(f"Failed to fetch greeks for {instrument_key}")
            return None

        gd = data[instrument_key]
        greeks = {
            "delta": gd.get("delta", 0.0),
            "theta": gd.get("theta", 0.0),
            "gamma": gd.get("gamma", 0.0),
            "vega": gd.get("vega", 0.0),
            "iv": gd.get("iv", 0.0),
            "ltp": gd.get("last_price", 0.0),
            "volume": gd.get("volume", 0),
            "oi": gd.get("oi", 0),
        }
        logger.info(f"Greeks for {instrument_key}: δ={greeks['delta']}, "
                    f"θ={greeks['theta']}, IV={greeks['iv']}")
        return greeks


    # ════════════════════════════════════════════════════════════
    # SECTION 12: WEBSOCKET — MARKET DATA FEED V3
    # ════════════════════════════════════════════════════════════
    # Uses Upstox Python SDK's MarketDataStreamerV3.
    # Protobuf-encoded. Mode: "full" (5-level depth).
    # Provides: LTP, 5-level bid-ask, OI, OHLC, volume
    #
    # Used for:
    #   - Real-time Nifty LTP (position monitoring)
    #   - Real-time option LTP (SL / T1 / T2 / Trail)
    #   - 5-level order book depth (Gate 12)
    #   - Nifty Futures depth (directional imbalance)
    # ════════════════════════════════════════════════════════════

    def start_websocket(self, instrument_keys: List[str]):
        """
        Start WebSocket V3 connection in background thread.
        Subscribes to given instrument keys in 'full' mode (5-level depth).
        
        Args:
            instrument_keys: List of keys to subscribe.
                e.g., ['NSE_INDEX|Nifty 50', 'NSE_FO|...']
        """
        try:
            self._ws_streamer = upstox_client.MarketDataStreamerV3(
                self.api_client, instrument_keys, "full"
            )

            def on_open():
                self._ws_connected = True
                logger.info(
                    f"WebSocket V3 connected. Subscribed: {instrument_keys}"
                )

            def on_message(message):
                self._process_ws_message(message)

            def on_error(error):
                logger.error(f"WebSocket error: {error}")

            def on_close():
                self._ws_connected = False
                logger.warning("WebSocket disconnected")

            self._ws_streamer.on("open", on_open)
            self._ws_streamer.on("message", on_message)
            self._ws_streamer.on("error", on_error)
            self._ws_streamer.on("close", on_close)

            self._ws_streamer.connect()
            logger.info("WebSocket V3 connection initiated")

        except Exception as e:
            logger.error(f"WebSocket start failed: {e}")

    def _process_ws_message(self, message):
        """
        Process decoded protobuf WebSocket message.
        The SDK's MarketDataStreamerV3 handles protobuf decoding
        internally and returns a parsed object/dict.
        
        Extracts: LTP, 5-level depth, OI, volume
        Stores in _market_data_cache and _depth_cache.
        """
        try:
            # SDK returns message as MarketUpdateV3 object
            # with feeds dict: {instrument_key: feed_data}
            if not hasattr(message, "feeds"):
                return

            for inst_key, feed in message.feeds.items():
                with self._ws_lock:
                    # Extract LTP and market data
                    ff = None
                    if hasattr(feed, "ff") and feed.ff:
                        ff = feed.ff
                    elif hasattr(feed, "firstLevelWithGreeks") and feed.firstLevelWithGreeks:
                        ff = feed.firstLevelWithGreeks

                    if not ff:
                        continue

                    # LTP
                    ltp_data = {}
                    if hasattr(ff, "ltpc") and ff.ltpc:
                        ltp_data = {
                            "ltp": ff.ltpc.ltp,
                            "ltt": ff.ltpc.ltt,
                            "ltq": getattr(ff.ltpc, "ltq", 0),
                            "cp": getattr(ff.ltpc, "cp", 0),
                        }

                    # Extended data
                    ext_data = {}
                    if hasattr(ff, "eFeedDetails") and ff.eFeedDetails:
                        ef = ff.eFeedDetails
                        ext_data = {
                            "oi": getattr(ef, "oi", 0),
                            "poi": getattr(ef, "poi", 0),
                            "total_buy_qty": getattr(ef, "totalBuyQty", 0),
                            "total_sell_qty": getattr(ef, "totalSellQty", 0),
                            "volume": getattr(ef, "vol", 0),
                        }

                    self._market_data_cache[inst_key] = {
                        **ltp_data,
                        **ext_data,
                        "updated_at": datetime.now().isoformat(),
                    }

                    # 5-level depth
                    if hasattr(ff, "marketLevel") and ff.marketLevel:
                        depth = self._parse_depth(ff.marketLevel)
                        self._depth_cache[inst_key] = depth

        except Exception as e:
            logger.error(f"WS message processing error: {e}")

    def _parse_depth(self, market_level) -> dict:
        """
        Parse 5-level bid-ask from WebSocket market level data.
        
        Returns:
            {
                'bids': [{'price': float, 'qty': int, 'orders': int}, ...],  # 5 levels
                'asks': [{'price': float, 'qty': int, 'orders': int}, ...],  # 5 levels
                'total_bid_qty': int,
                'total_ask_qty': int,
                'imbalance_ratio': float,  # total_bid / total_ask
            }
        """
        bids = []
        asks = []

        quotes = []
        if hasattr(market_level, "bidAskQuote"):
            quotes = market_level.bidAskQuote
        elif isinstance(market_level, dict):
            quotes = market_level.get("bidAskQuote", [])

        for q in quotes[:ORDER_BOOK_LEVELS]:  # Limit to configured levels (5)
            if hasattr(q, "bp"):
                bids.append({
                    "price": float(q.bp),
                    "qty": int(q.bq),
                    "orders": int(getattr(q, "bno", 0)),
                })
                asks.append({
                    "price": float(q.ap),
                    "qty": int(q.aq),
                    "orders": int(getattr(q, "ano", 0)),
                })
            elif isinstance(q, dict):
                bids.append({
                    "price": float(q.get("bp", 0)),
                    "qty": int(q.get("bq", 0)),
                    "orders": int(q.get("bno", 0)),
                })
                asks.append({
                    "price": float(q.get("ap", 0)),
                    "qty": int(q.get("aq", 0)),
                    "orders": int(q.get("ano", 0)),
                })

        total_bid = sum(b["qty"] for b in bids)
        total_ask = sum(a["qty"] for a in asks)
        imbalance = round(total_bid / total_ask, 4) if total_ask > 0 else 999.0

        return {
            "bids": bids,
            "asks": asks,
            "total_bid_qty": total_bid,
            "total_ask_qty": total_ask,
            "imbalance_ratio": imbalance,
        }

    def ws_subscribe(self, instrument_keys: List[str], mode: str = "full"):
        """Subscribe additional instrument keys to WebSocket."""
        if self._ws_streamer and self._ws_connected:
            self._ws_streamer.subscribe(instrument_keys, mode)
            logger.info(f"WS subscribed: {instrument_keys} (mode={mode})")
        else:
            logger.warning("Cannot subscribe — WebSocket not connected")

    def ws_unsubscribe(self, instrument_keys: List[str]):
        """Unsubscribe instrument keys from WebSocket."""
        if self._ws_streamer and self._ws_connected:
            self._ws_streamer.unsubscribe(instrument_keys)
            logger.info(f"WS unsubscribed: {instrument_keys}")

    def stop_websocket(self):
        """Gracefully disconnect WebSocket."""
        if self._ws_streamer:
            self._ws_streamer.disconnect()
            self._ws_connected = False
            logger.info("WebSocket V3 disconnected")


    # ════════════════════════════════════════════════════════════
    # SECTION 13: REAL-TIME DATA ACCESSORS (from WebSocket cache)
    # ════════════════════════════════════════════════════════════

    def get_ws_ltp(self, instrument_key: str) -> Optional[float]:
        """Get cached LTP from WebSocket for any instrument."""
        with self._ws_lock:
            data = self._market_data_cache.get(instrument_key)
            if data:
                return data.get("ltp")
        return None

    def get_ws_depth(self, instrument_key: str) -> Optional[dict]:
        """
        Get cached 5-level depth from WebSocket.
        Returns the full depth dict or None.
        """
        with self._ws_lock:
            return self._depth_cache.get(instrument_key)

    def get_ws_market_data(self, instrument_key: str) -> Optional[dict]:
        """Get full cached market data from WebSocket."""
        with self._ws_lock:
            return self._market_data_cache.get(instrument_key)

    def is_ws_connected(self) -> bool:
        """Check if WebSocket is currently connected."""
        return self._ws_connected


    # ════════════════════════════════════════════════════════════
    # SECTION 14: ORDER BOOK DEPTH ANALYSIS (Gate 12 helpers)
    # ════════════════════════════════════════════════════════════
    # These methods read from _depth_cache (populated by WebSocket)
    # and compute: imbalance ratio, spread, impact cost, exit liquidity
    # ════════════════════════════════════════════════════════════

    def get_directional_imbalance(self, futures_key: str = None) -> Optional[dict]:
        """
        Compute bid-ask imbalance from Nifty Futures depth.
        
        Args:
            futures_key: Instrument key for Nifty Futures.
                         Defaults to NIFTY_FUT_KEY from config.
        
        Returns:
            {
                'imbalance_ratio': float,   # bid/ask ratio
                'total_bid_qty': int,
                'total_ask_qty': int,
                'signal': str,              # 'BULLISH' / 'BEARISH' / 'NEUTRAL'
                'bid_wall': dict or None,   # Largest bid level if abnormal
                'ask_wall': dict or None,   # Largest ask level if abnormal
            }
        """
        key = futures_key or NIFTY_FUT_KEY
        depth = self.get_ws_depth(key)

        if not depth:
            logger.warning(f"No depth data for {key}")
            return None

        result = {
            "imbalance_ratio": depth["imbalance_ratio"],
            "total_bid_qty": depth["total_bid_qty"],
            "total_ask_qty": depth["total_ask_qty"],
            "signal": "NEUTRAL",
            "bid_wall": None,
            "ask_wall": None,
        }

        # Directional signal
        ratio = depth["imbalance_ratio"]
        if ratio >= 1.3:
            result["signal"] = "BULLISH"
        elif ratio <= 0.7:
            result["signal"] = "BEARISH"

        # Wall detection: check if any single level has
        # disproportionate qty (> 40% of total side qty)
        for bid in depth["bids"]:
            if depth["total_bid_qty"] > 0:
                pct = bid["qty"] / depth["total_bid_qty"]
                if pct > 0.40:
                    result["bid_wall"] = {
                        "price": bid["price"],
                        "qty": bid["qty"],
                        "pct_of_total": round(pct * 100, 1),
                    }
                    break

        for ask in depth["asks"]:
            if depth["total_ask_qty"] > 0:
                pct = ask["qty"] / depth["total_ask_qty"]
                if pct > 0.40:
                    result["ask_wall"] = {
                        "price": ask["price"],
                        "qty": ask["qty"],
                        "pct_of_total": round(pct * 100, 1),
                    }
                    break

        logger.info(
            f"Directional imbalance: ratio={ratio}, signal={result['signal']}, "
            f"bid_wall={'YES' if result['bid_wall'] else 'NO'}, "
            f"ask_wall={'YES' if result['ask_wall'] else 'NO'}"
        )
        return result

    def get_option_execution_quality(self, option_key: str) -> Optional[dict]:
        """
        Check execution quality for the target option strike.
        Uses 5-level depth to assess:
          - Bid-ask spread
          - Impact cost (simulated fill for LOT_SIZE)
          - Exit liquidity (total bid depth)
        
        Args:
            option_key: Instrument key of the option to trade
        
        Returns:
            {
                'spread': float,            # ask1 - bid1
                'spread_ok': bool,          # spread <= MAX_BID_ASK_SPREAD
                'impact_cost': float,       # extra cost to fill LOT_SIZE
                'impact_ok': bool,          # impact_cost <= MAX_IMPACT_COST
                'exit_liquidity': int,      # total bid qty across 5 levels
                'exit_ok': bool,            # exit_liquidity >= LOT_SIZE * multiplier
                'all_ok': bool,             # all checks pass
                'best_bid': float,
                'best_ask': float,
            }
        """
        depth = self.get_ws_depth(option_key)
        if not depth or not depth["bids"] or not depth["asks"]:
            logger.warning(f"No depth data for option {option_key}")
            return None

        best_bid = depth["bids"][0]["price"]
        best_ask = depth["asks"][0]["price"]
        spread = round(best_ask - best_bid, 2)
        spread_ok = spread <= MAX_BID_ASK_SPREAD

        # Impact cost: simulate filling LOT_SIZE from ask side
        remaining = LOT_SIZE
        total_cost = 0.0
        for ask in depth["asks"]:
            fill_qty = min(remaining, ask["qty"])
            total_cost += fill_qty * ask["price"]
            remaining -= fill_qty
            if remaining <= 0:
                break

        if remaining > 0:
            # Not enough liquidity in 5 levels to fill our order
            impact_cost = 999.0  # Flag as very high
            logger.warning(
                f"Insufficient ask depth for {option_key}: "
                f"need {LOT_SIZE}, available {LOT_SIZE - remaining}"
            )
        else:
            weighted_avg = total_cost / LOT_SIZE
            impact_cost = round(weighted_avg - best_ask, 2)

        impact_ok = impact_cost <= MAX_IMPACT_COST

        # Exit liquidity: total bid-side quantity
        exit_liquidity = depth["total_bid_qty"]
        exit_ok = exit_liquidity >= LOT_SIZE * MIN_BID_DEPTH_MULTIPLIER

        all_ok = spread_ok and impact_ok and exit_ok

        result = {
            "spread": spread,
            "spread_ok": spread_ok,
            "impact_cost": impact_cost,
            "impact_ok": impact_ok,
            "exit_liquidity": exit_liquidity,
            "exit_ok": exit_ok,
            "all_ok": all_ok,
            "best_bid": best_bid,
            "best_ask": best_ask,
        }

        logger.info(
            f"Execution quality {option_key}: "
            f"spread=₹{spread} ({'OK' if spread_ok else 'FAIL'}), "
            f"impact=₹{impact_cost} ({'OK' if impact_ok else 'FAIL'}), "
            f"exit_liq={exit_liquidity} ({'OK' if exit_ok else 'FAIL'})"
        )
        return result


    # ════════════════════════════════════════════════════════════
    # SECTION 15: FULL MARKET SNAPSHOT (Convenience method)
    # ════════════════════════════════════════════════════════════

    def get_full_snapshot(self) -> dict:
        """
        Single call to gather ALL data needed for gate checks.
        Called once per 1-minute loop iteration.
        
        Returns a dict with all data, any field can be None on failure.
        Candle fetches (5m, 15m) are only called when needed
        (not every minute — controlled by main.py loop logic).
        
        This method fetches REST data only. WebSocket data is
        accessed separately via get_ws_* methods.
        """
        expiry = self.get_current_expiry()

        snapshot = {
            "timestamp": datetime.now().isoformat(),
            "expiry": expiry,
            "nifty_ltp": self.get_ws_ltp(NIFTY_INDEX_KEY) or self.get_nifty_ltp(),
            "vix": self.get_india_vix(),
            "pcr": self.get_pcr(expiry),
            "max_pain": self.get_max_pain(expiry),
            "option_chain": self.get_option_chain(expiry),
            "change_oi": self.get_change_in_oi(expiry),
        }

        logger.info(
            f"Full snapshot: ltp={snapshot['nifty_ltp']}, "
            f"vix={snapshot['vix']}, pcr={snapshot['pcr']}, "
            f"max_pain={snapshot['max_pain']}"
        )
        return snapshot

    def get_candle_snapshot(self) -> dict:
        """
        Fetch 5-min and 15-min candles.
        Called less frequently than full_snapshot (e.g., every 5 min).
        """
        return {
            "candles_5m": self.get_nifty_5min_candles(),
            "candles_15m": self.get_nifty_15min_candles(),
            "fetched_at": datetime.now().isoformat(),
        }


# ════════════════════════════════════════════════════════════════
# MODULE-LEVEL CONVENIENCE
# ════════════════════════════════════════════════════════════════

# Singleton instance — created once, imported everywhere
_feed_instance: Optional[UpstoxDataFeed] = None

def get_feed() -> UpstoxDataFeed:
    """Get or create the singleton data feed instance."""
    global _feed_instance
    if _feed_instance is None:
        _feed_instance = UpstoxDataFeed()
    return _feed_instance


if __name__ == "__main__":
    # Quick test
    logging.basicConfig(level=logging.INFO)
    feed = get_feed()

    print("=== Nifty LTP ===")
    ltp = feed.get_nifty_ltp()
    print(f"LTP: {ltp}")

    if ltp:
        print(f"\n=== ATM Strike ===")
        atm = feed.get_atm_strike(ltp)
        print(f"ATM: {atm}")
        print(f"ITM CE: {feed.get_itm_strike(ltp, 'CE')}")
        print(f"ITM PE: {feed.get_itm_strike(ltp, 'PE')}")

    print("\n=== India VIX ===")
    print(f"VIX: {feed.get_india_vix()}")

    print("\n=== 5-Min Candles (last 3) ===")
    candles = feed.get_nifty_5min_candles()
    if candles:
        for c in candles[-3:]:
            print(c)

    print("\n=== 15-Min Candles (last 3) ===")
    candles = feed.get_nifty_15min_candles()
    if candles:
        for c in candles[-3:]:
            print(c)

    print("\n=== PCR ===")
    print(f"PCR: {feed.get_pcr()}")

    print("\n=== Max Pain ===")
    print(f"Max Pain: {feed.get_max_pain()}")

    print("\n=== Change in OI ===")
    coi = feed.get_change_in_oi()
    if coi:
        print(f"Total Call ΔOI: {coi['total_call_change_oi']}")
        print(f"Total Put ΔOI: {coi['total_put_change_oi']}")
        print(f"Strikes: {len(coi['strikes'])}")