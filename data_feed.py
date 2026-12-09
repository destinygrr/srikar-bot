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
            "Accept":        "application/json",
            "Authorization": f"Bearer {access_token}",
        }
        # SDK configuration (used for WebSocket + SDK calls)
        self.config = upstox_client.Configuration()
        self.config.access_token = access_token
        self.api_client = upstox_client.ApiClient(self.config)
        # WebSocket state
        self._ws_streamer  = None
        self._ws_connected = False
        self._market_data_cache: Dict[str, dict] = {}
        self._depth_cache:       Dict[str, dict] = {}
        self._ws_lock = threading.Lock()
        # Candle cache — populated by get_historical_data()
        # Key: (instrument_key, interval) → List[dict]
        self._candle_cache: Dict[tuple, List[dict]] = {}
        logger.info("UpstoxDataFeed initialized")

    # ════════════════════════════════════════════════════════════
    # LOGIN / TOKEN VALIDATION
    # ════════════════════════════════════════════════════════════
    def login(self) -> bool:
        """
        Validate the Upstox access token via GET /v2/user/profile.
        Called by main.py at startup before anything else runs.
        Returns True if valid, False if expired/invalid.
        """
        if not self.access_token or self.access_token.strip() == "":
            logger.error(
                "UPSTOX_ACCESS_TOKEN is empty. "
                "Update the GitHub Secret with today's token and re-run."
            )
            return False
        url = f"{self.BASE_URL_V2}/user/profile"
        try:
            resp = requests.get(url, headers=self.headers, timeout=15)
            if resp.status_code == 200:
                data = resp.json()
                if data.get("status") == "success":
                    profile = data.get("data", {})
                    name    = profile.get("user_name", "Unknown")
                    user_id = profile.get("user_id",   "Unknown")
                    logger.info(f"✅ Login SUCCESS — user: {name} ({user_id})")
                    return True
                else:
                    logger.error(f"Login: API returned non-success: {data}")
                    return False
            elif resp.status_code in (401, 403):
                logger.error(
                    f"Login FAILED: HTTP {resp.status_code} — token expired "
                    f"or invalid. Generate a fresh token on Upstox and update "
                    f"the UPSTOX_ACCESS_TOKEN GitHub Secret."
                )
                return False
            else:
                logger.error(
                    f"Login FAILED: HTTP {resp.status_code} — {resp.text[:200]}"
                )
                return False
        except requests.exceptions.ConnectionError:
            logger.error("Login FAILED: Cannot reach Upstox API.")
            return False
        except requests.exceptions.Timeout:
            logger.error("Login FAILED: Request timed out (15s).")
            return False
        except Exception as e:
            logger.error(f"Login FAILED: Unexpected error — {e}")
            return False

    # ════════════════════════════════════════════════════════════
    # INTERNAL HELPERS
    # ════════════════════════════════════════════════════════════
    def _rate_limit(self):
        """Respect Upstox API rate limits."""
        time.sleep(API_RATE_LIMIT_DELAY)

    def _get(self, url: str, params: dict = None) -> Optional[dict]:
        """Generic GET request with error handling."""
        try:
            resp = requests.get(
                url, headers=self.headers, params=params, timeout=15
            )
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
                return self._get(url, params)
            else:
                logger.error(
                    f"API error {resp.status_code}: {url} → {resp.text[:200]}"
                )
                return None
        except requests.exceptions.RequestException as e:
            logger.error(f"Request failed: {url} → {e}")
            return None

    # ════════════════════════════════════════════════════════════
    # SECTION 2: NIFTY SPOT PRICE (LTP)
    # ════════════════════════════════════════════════════════════
    def get_nifty_ltp(self) -> Optional[float]:
        """
        Fetch Nifty 50 LTP via REST.
        Used at startup before WebSocket is live.
        Falls back to first key in response if exact key not found
        (Upstox returns key as 'NSE_INDEX:Nifty 50' not 'NSE_INDEX|Nifty 50').
        """
        url    = f"{self.BASE_URL_V2}/market-quote/ltp"
        params = {"instrument_key": NIFTY_INDEX_KEY}
        data   = self._get(url, params)
        if data:
            # Try exact key first
            if NIFTY_INDEX_KEY in data:
                ltp = data[NIFTY_INDEX_KEY].get("last_price")
                if ltp:
                    logger.info(f"Nifty LTP (REST): {ltp}")
                    return float(ltp)
            # Fallback: first key in response
            first_key = next(iter(data), None)
            if first_key:
                ltp = data[first_key].get("last_price")
                if ltp:
                    logger.info(
                        f"Nifty LTP (REST, key='{first_key}'): {ltp}"
                    )
                    return float(ltp)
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
        1-strike ITM:
          CE → ATM - 50  (lower strike = in-the-money for calls)
          PE → ATM + 50  (higher strike = in-the-money for puts)
        """
        atm = self.get_atm_strike(nifty_price)
        if direction == "CE":
            return atm - 50
        elif direction == "PE":
            return atm + 50
        else:
            raise ValueError(f"Invalid direction: {direction}. Must be CE or PE.")

    # ════════════════════════════════════════════════════════════
    # SECTION 4: EXPIRY DATE + OPTION INSTRUMENT KEY
    # ════════════════════════════════════════════════════════════
    def get_current_expiry(self) -> str:
        """
        Return the next Nifty weekly expiry date as YYYY-MM-DD.

        *** FIX: Old code returned date.today() — WRONG on non-expiry
        days. Upstox option chain rejects dates that are not actual
        expiry dates and returns empty data. ***

        Nifty weekly expiry = every TUESDAY.
        If today IS Tuesday  → return today (it's expiry day).
        If today is any other day → return the coming Tuesday.

        weekday(): Mon=0, Tue=1, Wed=2, Thu=3, Fri=4, Sat=5, Sun=6
        days_map = how many days to ADD to reach next Tuesday.
        """
        today    = date.today()
        days_map = {
            0: 1,   # Mon  → +1 day  → Tue
            1: 0,   # Tue  → +0 days → today (expiry day)
            2: 6,   # Wed  → +6 days → next Tue
            3: 5,   # Thu  → +5 days → next Tue
            4: 4,   # Fri  → +4 days → next Tue
            5: 3,   # Sat  → +3 days → next Tue
            6: 2,   # Sun  → +2 days → next Tue
        }
        days_ahead = days_map[today.weekday()]
        next_tue   = today + timedelta(days=days_ahead)
        expiry_str = next_tue.strftime("%Y-%m-%d")
        logger.debug(
            f"get_current_expiry: today={today} "
            f"(weekday={today.weekday()}), next_expiry={expiry_str}"
        )
        return expiry_str

    def get_option_instrument_key(
        self, strike: int, option_type: str, expiry: str
    ) -> Optional[str]:
        """Find the exact instrument key for a Nifty option."""
        url    = f"{self.BASE_URL_V2}/option/contract"
        params = {
            "instrument_key": NIFTY_INDEX_KEY,
            "expiry_date":    expiry,
        }
        data = self._get(url, params)
        self._rate_limit()
        if not data:
            logger.error("Failed to fetch option contracts")
            return None
        for contract in data:
            if (contract.get("strike_price") == strike and
                    contract.get("option_type") == option_type):
                inst_key = contract.get("instrument_key")
                logger.info(
                    f"Option key found: {inst_key} "
                    f"(strike={strike}, type={option_type})"
                )
                return inst_key
        logger.warning(
            f"No contract found: strike={strike}, "
            f"type={option_type}, expiry={expiry}"
        )
        return None

    # ════════════════════════════════════════════════════════════
    # SECTION 5: INDIA VIX
    # ════════════════════════════════════════════════════════════
    def get_india_vix(self) -> Optional[float]:
        """
        Fetch India VIX current value.
        Falls back to first key in response (same pipe-char issue as LTP).
        """
        vix_key = "NSE_INDEX|India VIX"
        url     = f"{self.BASE_URL_V2}/market-quote/ltp"
        params  = {"instrument_key": vix_key}
        data    = self._get(url, params)
        self._rate_limit()
        if data:
            # Try exact key first
            if vix_key in data:
                vix = data[vix_key].get("last_price")
                if vix:
                    logger.info(f"India VIX: {vix}")
                    return float(vix)
            # Fallback: first key in response
            first_key = next(iter(data), None)
            if first_key:
                vix = data[first_key].get("last_price")
                if vix:
                    logger.info(f"India VIX (key='{first_key}'): {vix}")
                    return float(vix)
        logger.error("Failed to fetch India VIX")
        return None

    # ════════════════════════════════════════════════════════════
    # SECTION 6: CANDLE DATA (5-MIN + 15-MIN) — V3 API
    # ════════════════════════════════════════════════════════════
    def get_intraday_candles_v3(
        self,
        instrument_key:   str,
        interval_minutes: int,
    ) -> Optional[List[dict]]:
        """
        Fetch intraday candles using Upstox V3 API.
        interval_minutes must be an integer (5, 15, etc.)
        API: GET /v3/historical-candle/intraday/{key}/minutes/{interval}
        """
        encoded_key = requests.utils.quote(instrument_key, safe="")
        url = (
            f"{self.BASE_URL_V3}/historical-candle/intraday/"
            f"{encoded_key}/minutes/{interval_minutes}"
        )
        try:
            resp = requests.get(
                url,
                headers={
                    "Accept":        "application/json",
                    "Authorization": f"Bearer {self.access_token}",
                },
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
            # Raw: [[timestamp, O, H, L, C, volume, oi], ...] newest first
            candles = []
            for c in reversed(raw_candles):
                candles.append({
                    "timestamp": c[0],
                    "open":      float(c[1]),
                    "high":      float(c[2]),
                    "low":       float(c[3]),
                    "close":     float(c[4]),
                    "volume":    int(c[5]),
                    "oi":        int(c[6]) if c[6] else 0,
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
        """5-min candles for Nifty Index."""
        self._rate_limit()
        return self.get_intraday_candles_v3(NIFTY_INDEX_KEY, 5)

    def get_nifty_15min_candles(self) -> Optional[List[dict]]:
        """15-min candles for Nifty Index."""
        self._rate_limit()
        return self.get_intraday_candles_v3(NIFTY_INDEX_KEY, 15)

    # ════════════════════════════════════════════════════════════
    # SECTION 7: OPTION CHAIN
    # ════════════════════════════════════════════════════════════
    def get_option_chain(self, expiry: str = None) -> Optional[List[dict]]:
        """
        Fetch full Nifty option chain.
        API: GET /v2/option/chain
        Uses next Tuesday expiry (from get_current_expiry) so this
        works on ALL trading days, not just expiry Tuesday.
        """
        if expiry is None:
            expiry = self.get_current_expiry()
        url    = f"{self.BASE_URL_V2}/option/chain"
        params = {
            "instrument_key": NIFTY_INDEX_KEY,
            "expiry_date":    expiry,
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
                side_key  = "call" if "call" in side else "put"
                side_data = item.get(side, {})
                md        = side_data.get("market_data",   {})
                greeks    = side_data.get("option_greeks", {})
                oi        = md.get("oi",      0) or 0
                prev_oi   = md.get("prev_oi", 0) or 0
                parsed[side_key] = {
                    "instrument_key": side_data.get("instrument_key", ""),
                    "ltp":            md.get("ltp",       0.0),
                    "oi":             oi,
                    "prev_oi":        prev_oi,
                    "change_oi":      oi - prev_oi,
                    "volume":         md.get("volume",    0),
                    "bid_price":      md.get("bid_price", 0.0),
                    "ask_price":      md.get("ask_price", 0.0),
                    "delta":          greeks.get("delta", 0.0),
                    "theta":          greeks.get("theta", 0.0),
                    "gamma":          greeks.get("gamma", 0.0),
                    "vega":           greeks.get("vega",  0.0),
                    "iv":             greeks.get("iv",    0.0),
                }
            chain.append(parsed)
        logger.info(
            f"Option chain fetched: {len(chain)} strikes for expiry {expiry}"
        )
        return chain

    # ════════════════════════════════════════════════════════════
    # SECTION 8: CHANGE IN OPEN INTEREST
    # ════════════════════════════════════════════════════════════
    def get_change_in_oi(
        self, expiry: str = None, interval: int = 1
    ) -> Optional[dict]:
        """
        Fetch change in OI per strike.
        API: GET /v2/market/change-oi
        """
        if expiry is None:
            expiry = self.get_current_expiry()
        today_str = date.today().strftime("%Y-%m-%d")
        url    = f"{self.BASE_URL_V2}/market/change-oi"
        params = {
            "instrument_key": NIFTY_INDEX_KEY,
            "expiry":         expiry,
            "date":           today_str,
            "interval":       interval,
        }
        data = self._get(url, params)
        self._rate_limit()
        if not data:
            logger.error("Failed to fetch Change in OI")
            return None
        result = {
            "total_put_change_oi":  data.get("total_put_change_oi",  0),
            "total_call_change_oi": data.get("total_call_change_oi", 0),
            "expiry":               data.get("expiry", expiry),
            "strikes":              [],
        }
        for item in data.get("call_put_oi_data_list", []):
            result["strikes"].append({
                "strike_price":   item.get("strike_price",   0),
                "call_change_oi": item.get("call_change_oi", 0),
                "put_change_oi":  item.get("put_change_oi",  0),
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
    def get_pcr(self, expiry: str = None) -> Optional[float]:
        """
        Fetch PCR. API: GET /v2/market/pcr
        Falls back to computing from option chain.

        FIX 1: Added required 'date' param (was missing → HTTP 400).
        FIX 2: Added required 'bucket_interval' param (was missing → HTTP 400).
        """
        if expiry is None:
            expiry = self.get_current_expiry()
        today_str = date.today().strftime("%Y-%m-%d")
        url    = f"{self.BASE_URL_V2}/market/pcr"
        params = {
            "instrument_key":  NIFTY_INDEX_KEY,
            "expiry":          expiry,
            "date":            today_str,
            "bucket_interval": 1,              # ← REQUIRED by Upstox API
        }
        data = self._get(url, params)
        self._rate_limit()
        if data and "pcr" in data:
            pcr_val = float(data["pcr"])
            logger.info(f"PCR (API): {pcr_val}")
            return pcr_val
        logger.warning("PCR API failed, computing from option chain")
        chain = self.get_option_chain(expiry)
        if not chain:
            return None
        total_put_oi  = sum(s["put"]["oi"]  for s in chain if "put"  in s)
        total_call_oi = sum(s["call"]["oi"] for s in chain if "call" in s)
        if total_call_oi == 0:
            logger.error("Total call OI is 0, cannot compute PCR")
            return None
        pcr_val = round(total_put_oi / total_call_oi, 4)
        logger.info(
            f"PCR (computed): {pcr_val} "
            f"(put_oi={total_put_oi}, call_oi={total_call_oi})"
        )
        return pcr_val

    # ════════════════════════════════════════════════════════════
    # SECTION 10: MAX PAIN
    # ════════════════════════════════════════════════════════════
    def get_max_pain(self, expiry: str = None) -> Optional[float]:
        """
        Fetch Max Pain. API: GET /v2/market/max-pain
        Falls back to computing from option chain.

        FIX 1: Added required 'date' param (was missing → HTTP 400).
        FIX 2: Added required 'bucket_interval' param (was missing → HTTP 400).
        """
        if expiry is None:
            expiry = self.get_current_expiry()
        today_str = date.today().strftime("%Y-%m-%d")
        url    = f"{self.BASE_URL_V2}/market/max-pain"
        params = {
            "instrument_key":  NIFTY_INDEX_KEY,
            "expiry":          expiry,
            "date":            today_str,
            "bucket_interval": 1,              # ← REQUIRED by Upstox API
        }
        data = self._get(url, params)
        self._rate_limit()
        if data and "max_pain" in data:
            mp = float(data["max_pain"])
            logger.info(f"Max Pain: {mp}")
            return mp
        logger.warning("Max Pain API failed, computing from option chain")
        return self._compute_max_pain_from_chain(expiry)

    def _compute_max_pain_from_chain(self, expiry: str) -> Optional[float]:
        """Compute Max Pain manually from option chain."""
        chain = self.get_option_chain(expiry)
        if not chain:
            return None
        strikes_data = [
            (s["strike_price"],
             s.get("call", {}).get("oi", 0),
             s.get("put",  {}).get("oi", 0))
            for s in chain
        ]
        if not strikes_data:
            return None
        min_pain        = float("inf")
        max_pain_strike = None
        for expiry_price, _, _ in strikes_data:
            total_pain = 0
            for strike, call_oi, put_oi in strikes_data:
                total_pain += max(0, expiry_price - strike) * call_oi
                total_pain += max(0, strike - expiry_price) * put_oi
            if total_pain < min_pain:
                min_pain        = total_pain
                max_pain_strike = expiry_price
        logger.info(f"Max Pain (computed): {max_pain_strike}")
        return float(max_pain_strike) if max_pain_strike else None

    # ════════════════════════════════════════════════════════════
    # SECTION 11: OPTION GREEKS (single strike)
    # ════════════════════════════════════════════════════════════
    def get_option_greeks(self, instrument_key: str) -> Optional[dict]:
        """
        Fetch live greeks for a specific option.
        API: GET /v2/market-quote/option-greek
        """
        url    = f"{self.BASE_URL_V2}/market-quote/option-greek"
        params = {"instrument_key": instrument_key}
        data   = self._get(url, params)
        self._rate_limit()
        if not data or instrument_key not in data:
            logger.error(f"Failed to fetch greeks for {instrument_key}")
            return None
        gd = data[instrument_key]
        greeks = {
            "delta":  gd.get("delta",      0.0),
            "theta":  gd.get("theta",      0.0),
            "gamma":  gd.get("gamma",      0.0),
            "vega":   gd.get("vega",       0.0),
            "iv":     gd.get("iv",         0.0),
            "ltp":    gd.get("last_price", 0.0),
            "volume": gd.get("volume",     0),
            "oi":     gd.get("oi",         0),
        }
        logger.info(
            f"Greeks for {instrument_key}: δ={greeks['delta']}, "
            f"θ={greeks['theta']}, IV={greeks['iv']}"
        )
        return greeks

    # ════════════════════════════════════════════════════════════
    # SECTION 12: WEBSOCKET — MARKET DATA FEED V3
    # ════════════════════════════════════════════════════════════
    def start_websocket(self, instrument_keys: List[str] = None):
        """
        Start WebSocket V3 connection in background thread.
        instrument_keys defaults to [Nifty Index, Nifty Futures]
        if not provided (main.py calls with no args).
        """
        if instrument_keys is None:
            instrument_keys = [NIFTY_INDEX_KEY, NIFTY_FUT_KEY]
            logger.info(
                f"start_websocket: no keys provided — "
                f"defaulting to [{NIFTY_INDEX_KEY}, {NIFTY_FUT_KEY}]"
            )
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

            # FIX: Upstox SDK passes (code, message) to on_close.
            # Old `def on_close():` crashed with "takes 0 args but 2 were given".
            def on_close(code, message):
                self._ws_connected = False
                logger.info("WebSocket V3 disconnected")

            self._ws_streamer.on("open",    on_open)
            self._ws_streamer.on("message", on_message)
            self._ws_streamer.on("error",   on_error)
            self._ws_streamer.on("close",   on_close)
            self._ws_streamer.connect()
            logger.info("WebSocket V3 connection initiated")
        except Exception as e:
            logger.error(f"WebSocket start failed: {e}")

    def _process_ws_message(self, message):
        """Process decoded protobuf WebSocket message."""
        try:
            if not hasattr(message, "feeds"):
                return
            for inst_key, feed in message.feeds.items():
                with self._ws_lock:
                    ff = None
                    if hasattr(feed, "ff") and feed.ff:
                        ff = feed.ff
                    elif (hasattr(feed, "firstLevelWithGreeks")
                          and feed.firstLevelWithGreeks):
                        ff = feed.firstLevelWithGreeks
                    if not ff:
                        continue
                    ltp_data = {}
                    if hasattr(ff, "ltpc") and ff.ltpc:
                        ltp_data = {
                            "ltp": ff.ltpc.ltp,
                            "ltt": ff.ltpc.ltt,
                            "ltq": getattr(ff.ltpc, "ltq", 0),
                            "cp":  getattr(ff.ltpc, "cp",  0),
                        }
                    ext_data = {}
                    if hasattr(ff, "eFeedDetails") and ff.eFeedDetails:
                        ef = ff.eFeedDetails
                        ext_data = {
                            "oi":             getattr(ef, "oi",           0),
                            "poi":            getattr(ef, "poi",          0),
                            "total_buy_qty":  getattr(ef, "totalBuyQty",  0),
                            "total_sell_qty": getattr(ef, "totalSellQty", 0),
                            "volume":         getattr(ef, "vol",          0),
                        }
                    self._market_data_cache[inst_key] = {
                        **ltp_data,
                        **ext_data,
                        "updated_at": datetime.now().isoformat(),
                    }
                    if hasattr(ff, "marketLevel") and ff.marketLevel:
                        self._depth_cache[inst_key] = self._parse_depth(
                            ff.marketLevel
                        )
        except Exception as e:
            logger.error(f"WS message processing error: {e}")

    def _parse_depth(self, market_level) -> dict:
        """Parse 5-level bid-ask from WebSocket market level data."""
        bids   = []
        asks   = []
        quotes = []
        if hasattr(market_level, "bidAskQuote"):
            quotes = market_level.bidAskQuote
        elif isinstance(market_level, dict):
            quotes = market_level.get("bidAskQuote", [])
        for q in quotes[:ORDER_BOOK_LEVELS]:
            if hasattr(q, "bp"):
                bids.append({
                    "price":  float(q.bp), "qty": int(q.bq),
                    "orders": int(getattr(q, "bno", 0)),
                })
                asks.append({
                    "price":  float(q.ap), "qty": int(q.aq),
                    "orders": int(getattr(q, "ano", 0)),
                })
            elif isinstance(q, dict):
                bids.append({
                    "price":  float(q.get("bp", 0)),
                    "qty":    int(q.get("bq", 0)),
                    "orders": int(q.get("bno", 0)),
                })
                asks.append({
                    "price":  float(q.get("ap", 0)),
                    "qty":    int(q.get("aq", 0)),
                    "orders": int(q.get("ano", 0)),
                })
        total_bid = sum(b["qty"] for b in bids)
        total_ask = sum(a["qty"] for a in asks)
        imbalance = round(total_bid / total_ask, 4) if total_ask > 0 else 999.0
        return {
            "bids":            bids,
            "asks":            asks,
            "total_bid_qty":   total_bid,
            "total_ask_qty":   total_ask,
            "imbalance_ratio": imbalance,
        }

    def ws_subscribe(self, instrument_keys: List[str], mode: str = "full"):
        """Subscribe additional instrument keys to WebSocket."""
        if self._ws_streamer and self._ws_connected:
            self._ws_streamer.subscribe(instrument_keys, mode)
            logger.info(f"WS subscribed: {instrument_keys} (mode={mode})")
        else:
            logger.debug("subscribe() called before WebSocket ready — already subscribed in start_websocket()")
            #logger.warning("Cannot subscribe — WebSocket not connected")

    def subscribe(self, instrument_keys: List[str], mode: str = "full"):
        """Alias for ws_subscribe() — called by main.py."""
        self.ws_subscribe(instrument_keys, mode)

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
        """Get cached 5-level depth from WebSocket."""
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
    def get_directional_imbalance(
        self, futures_key: str = None
    ) -> Optional[dict]:
        """Compute bid-ask imbalance from Nifty Futures depth."""
        key   = futures_key or NIFTY_FUT_KEY
        depth = self.get_ws_depth(key)
        if not depth:
            logger.warning(f"No depth data for {key}")
            return None
        result = {
            "imbalance_ratio": depth["imbalance_ratio"],
            "total_bid_qty":   depth["total_bid_qty"],
            "total_ask_qty":   depth["total_ask_qty"],
            "signal":          "NEUTRAL",
            "bid_wall":        None,
            "ask_wall":        None,
        }
        ratio = depth["imbalance_ratio"]
        if ratio >= 1.3:
            result["signal"] = "BULLISH"
        elif ratio <= 0.7:
            result["signal"] = "BEARISH"
        for bid in depth["bids"]:
            if depth["total_bid_qty"] > 0:
                pct = bid["qty"] / depth["total_bid_qty"]
                if pct > 0.40:
                    result["bid_wall"] = {
                        "price": bid["price"], "qty": bid["qty"],
                        "pct_of_total": round(pct * 100, 1),
                    }
                    break
        for ask in depth["asks"]:
            if depth["total_ask_qty"] > 0:
                pct = ask["qty"] / depth["total_ask_qty"]
                if pct > 0.40:
                    result["ask_wall"] = {
                        "price": ask["price"], "qty": ask["qty"],
                        "pct_of_total": round(pct * 100, 1),
                    }
                    break
        logger.info(
            f"Directional imbalance: ratio={ratio}, signal={result['signal']}"
        )
        return result

    def get_option_execution_quality(
        self, option_key: str
    ) -> Optional[dict]:
        """Check execution quality for the target option strike."""
        depth = self.get_ws_depth(option_key)
        if not depth or not depth["bids"] or not depth["asks"]:
            logger.warning(f"No depth data for option {option_key}")
            return None
        best_bid  = depth["bids"][0]["price"]
        best_ask  = depth["asks"][0]["price"]
        spread    = round(best_ask - best_bid, 2)
        spread_ok = spread <= MAX_BID_ASK_SPREAD
        remaining  = LOT_SIZE
        total_cost = 0.0
        for ask in depth["asks"]:
            fill_qty    = min(remaining, ask["qty"])
            total_cost += fill_qty * ask["price"]
            remaining  -= fill_qty
            if remaining <= 0:
                break
        impact_cost = 999.0 if remaining > 0 else round(
            total_cost / LOT_SIZE - best_ask, 2
        )
        impact_ok      = impact_cost <= MAX_IMPACT_COST
        exit_liquidity = depth["total_bid_qty"]
        exit_ok        = exit_liquidity >= LOT_SIZE * MIN_BID_DEPTH_MULTIPLIER
        all_ok         = spread_ok and impact_ok and exit_ok
        result = {
            "spread":         spread,         "spread_ok":   spread_ok,
            "impact_cost":    impact_cost,    "impact_ok":   impact_ok,
            "exit_liquidity": exit_liquidity, "exit_ok":     exit_ok,
            "all_ok":         all_ok,
            "best_bid":       best_bid,       "best_ask":    best_ask,
        }
        logger.info(
            f"Execution quality {option_key}: "
            f"spread=₹{spread} ({'OK' if spread_ok else 'FAIL'}), "
            f"impact=₹{impact_cost} ({'OK' if impact_ok else 'FAIL'}), "
            f"exit_liq={exit_liquidity} ({'OK' if exit_ok else 'FAIL'})"
        )
        return result

    # ════════════════════════════════════════════════════════════
    # SECTION 15: FULL MARKET SNAPSHOT
    # ════════════════════════════════════════════════════════════
    def get_full_snapshot(self) -> dict:
        """Single call to gather ALL REST data for gate checks."""
        expiry   = self.get_current_expiry()
        snapshot = {
            "timestamp":    datetime.now().isoformat(),
            "expiry":       expiry,
            "nifty_ltp":    self.get_ws_ltp(NIFTY_INDEX_KEY) or self.get_nifty_ltp(),
            "vix":          self.get_india_vix(),
            "pcr":          self.get_pcr(expiry),
            "max_pain":     self.get_max_pain(expiry),
            "option_chain": self.get_option_chain(expiry),
            "change_oi":    self.get_change_in_oi(expiry),
        }
        logger.info(
            f"Full snapshot: ltp={snapshot['nifty_ltp']}, "
            f"vix={snapshot['vix']}, pcr={snapshot['pcr']}, "
            f"max_pain={snapshot['max_pain']}"
        )
        return snapshot

    def get_candle_snapshot(self) -> dict:
        """Fetch 5-min and 15-min candles."""
        return {
            "candles_5m":  self.get_nifty_5min_candles(),
            "candles_15m": self.get_nifty_15min_candles(),
            "fetched_at":  datetime.now().isoformat(),
        }

    # ════════════════════════════════════════════════════════════
    # SECTION 16: main.py BRIDGE METHODS
    # These are the exact method names main.py calls.
    # They delegate to the real implementations above.
    # ════════════════════════════════════════════════════════════
    def get_historical_data(
        self,
        instrument_key:   str,
        interval_minutes: int,
        count:            int = 50,
    ) -> Optional[List[dict]]:
        """
        Called by main.py as:
            self.feed.get_historical_data(key, interval, count)
        """
        self._rate_limit()
        candles = self.get_intraday_candles_v3(instrument_key, interval_minutes)
        if candles:
            if len(candles) > count:
                candles = candles[-count:]
            cache_key = (instrument_key, interval_minutes)
            self._candle_cache[cache_key] = candles
            logger.info(
                f"get_historical_data: cached {len(candles)} candles "
                f"for {instrument_key} @ {interval_minutes}m"
            )
        return candles

    def get_cached_candles(
        self,
        instrument_key:   str,
        interval_minutes: int,
    ) -> Optional[List[dict]]:
        """Return candles from cache (populated by get_historical_data)."""
        return self._candle_cache.get((instrument_key, interval_minutes))

    def get_last_price(self, instrument_key: str) -> Optional[float]:
        """
        Called by main.py as:
            ltp = self.feed.get_last_price(pos.instrument_key)
        WebSocket first, REST fallback.
        """
        ltp = self.get_ws_ltp(instrument_key)
        if ltp:
            return ltp
        url    = f"{self.BASE_URL_V2}/market-quote/ltp"
        params = {"instrument_key": instrument_key}
        data   = self._get(url, params)
        if data:
            if instrument_key in data:
                return data[instrument_key].get("last_price")
            first_key = next(iter(data), None)
            if first_key:
                return data[first_key].get("last_price")
        return None

    def get_market_snapshot(self) -> Optional[dict]:
        """
        Called by main.py as:
            snapshot = self.feed.get_market_snapshot()
        Returns None if Nifty LTP unavailable.
        """
        snapshot = self.get_full_snapshot()
        if not snapshot.get("nifty_ltp"):
            logger.warning(
                "get_market_snapshot: Nifty LTP unavailable — "
                "market may be closed or WebSocket not yet populated."
            )
            return None
        return snapshot

    def search_option_symbol(
        self,
        symbol:      str,
        strike:      int,
        option_type: str,
    ) -> Optional[str]:
        """
        Called by main.py as:
            opt_key = self.feed.search_option_symbol(
                config.NIFTY_SYMBOL, strike_price, side
            )
        """
        expiry = self.get_current_expiry()
        logger.info(
            f"search_option_symbol: {symbol} {strike} {option_type} "
            f"expiry={expiry}"
        )
        return self.get_option_instrument_key(strike, option_type, expiry)


# ════════════════════════════════════════════════════════════════
# MODULE-LEVEL CONVENIENCE
# ════════════════════════════════════════════════════════════════
_feed_instance: Optional[UpstoxDataFeed] = None

def get_feed() -> UpstoxDataFeed:
    """Get or create the singleton data feed instance."""
    global _feed_instance
    if _feed_instance is None:
        _feed_instance = UpstoxDataFeed()
    return _feed_instance


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    feed = get_feed()
    print("=== Login Test ===")
    ok = feed.login()
    print(f"Login: {'✅ OK' if ok else '❌ FAILED'}")
    if ok:
        print(f"\nNifty LTP: {feed.get_nifty_ltp()}")
        print(f"India VIX: {feed.get_india_vix()}")
        print(f"PCR:       {feed.get_pcr()}")
        print(f"Max Pain:  {feed.get_max_pain()}")
