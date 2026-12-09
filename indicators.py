# ════════════════════════════════════════════════════════════════
# FILE 3: indicators.py
# Nifty Options Expiry Day BUYING Bot
# Pure calculation functions — NO API calls.
# Takes candle data (from data_feed.py) and returns indicator values.
#
# Indicators computed:
#   - RSI (14-period, on 15-min and 5-min)
#   - VWAP (cumulative, on 15-min)
#   - Support & Resistance (pivot-based, on 15-min)
#   - Volume Spike detection (on 5-min)
#   - EMA (21-period, for trailing SL)
#   - Supertrend (10, 3) (for trailing SL)
#   - ATR (14-period, for volatility context)
#
# Design:
#   - All functions are PURE — input candles, output numbers.
#   - No state, no side effects, no API calls.
#   - gates.py calls these functions with candle data.
# ════════════════════════════════════════════════════════════════
import math
import logging
from typing import List, Optional, Tuple, Dict

logger = logging.getLogger("indicators")

# ════════════════════════════════════════════════════════════════
# SECTION 1: RSI (Relative Strength Index)
# ════════════════════════════════════════════════════════════════
def compute_rsi(candles: List[dict], period: int = 14) -> Optional[List[float]]:
    """
    Compute RSI for a list of candles using Wilder's smoothing method.
    """
    if not candles or len(candles) < period + 1:
        logger.warning(f"RSI: insufficient candles ({len(candles) if candles else 0} < {period + 1})")
        return None

    closes = [c["close"] for c in candles]
    rsi_values: List[Optional[float]] = [None] * len(closes)

    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]

    gains = [max(0, d) for d in deltas[:period]]
    losses = [abs(min(0, d)) for d in deltas[:period]]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period

    if avg_loss == 0:
        rsi_values[period] = 100.0
    else:
        rs = avg_gain / avg_loss
        rsi_values[period] = round(100 - (100 / (1 + rs)), 2)

    for i in range(period, len(deltas)):
        gain = max(0, deltas[i])
        loss = abs(min(0, deltas[i]))
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        if avg_loss == 0:
            rsi_values[i + 1] = 100.0
        else:
            rs = avg_gain / avg_loss
            rsi_values[i + 1] = round(100 - (100 / (1 + rs)), 2)

    return rsi_values


def get_latest_rsi(candles: List[dict], period: int = 14) -> Optional[float]:
    """Get the most recent RSI value."""
    rsi_list = compute_rsi(candles, period)
    if rsi_list:
        return rsi_list[-1]
    return None


def detect_rsi_crossover(
    candles: List[dict],
    threshold: float,
    direction: str,
    period: int = 14,
) -> bool:
    """
    Detect if RSI just crossed a threshold.
    direction: 'above' (CE signal) or 'below' (PE signal).
    """
    rsi_list = compute_rsi(candles, period)
    if not rsi_list or len(rsi_list) < 2:
        return False

    current = rsi_list[-1]
    previous = rsi_list[-2]

    if current is None or previous is None:
        return False

    if direction == "above":
        crossed = previous < threshold and current >= threshold
    elif direction == "below":
        crossed = previous > threshold and current <= threshold
    else:
        return False

    if crossed:
        logger.info(
            f"RSI crossover detected: {previous:.2f} → {current:.2f} "
            f"({'above' if direction == 'above' else 'below'} {threshold})"
        )
    return crossed


# ════════════════════════════════════════════════════════════════
# SECTION 2: VWAP (Volume Weighted Average Price)
# ════════════════════════════════════════════════════════════════
def compute_vwap(candles: List[dict]) -> Optional[List[float]]:
    """
    Compute cumulative intraday VWAP.
    VWAP = Cumulative(Typical Price × Volume) / Cumulative(Volume)
    """
    if not candles:
        return None

    vwap_values = []
    cum_tp_vol = 0.0
    cum_vol = 0

    for c in candles:
        typical_price = (c["high"] + c["low"] + c["close"]) / 3
        volume = c["volume"]
        cum_tp_vol += typical_price * volume
        cum_vol += volume
        if cum_vol > 0:
            vwap = round(cum_tp_vol / cum_vol, 2)
        else:
            vwap = typical_price
        vwap_values.append(vwap)

    return vwap_values


def get_latest_vwap(candles: List[dict]) -> Optional[float]:
    """Get the most recent VWAP value."""
    vwap_list = compute_vwap(candles)
    if vwap_list:
        return vwap_list[-1]
    return None


def get_vwap_distance(candles: List[dict], current_price: float) -> Optional[dict]:
    """Get distance of current price from VWAP."""
    vwap = get_latest_vwap(candles)
    if vwap is None:
        return None

    distance = round(current_price - vwap, 2)
    return {
        "vwap": vwap,
        "distance": distance,
        "abs_distance": abs(distance),
        "side": "ABOVE" if distance > 0 else "BELOW",
    }


# ════════════════════════════════════════════════════════════════
# SECTION 3: SUPPORT & RESISTANCE
# ════════════════════════════════════════════════════════════════
def find_support_resistance(
    candles: List[dict],
    swing_lookback: int = 2,
) -> Optional[dict]:
    """
    Find Support and Resistance levels from swing points.
    """
    if not candles or len(candles) < (2 * swing_lookback + 1):
        logger.warning("S&R: insufficient candles for swing detection")
        return None

    resistances = []
    supports = []

    for i in range(swing_lookback, len(candles) - swing_lookback):
        is_swing_high = True
        for j in range(1, swing_lookback + 1):
            if (candles[i]["high"] <= candles[i - j]["high"] or
                    candles[i]["high"] <= candles[i + j]["high"]):
                is_swing_high = False
                break
        if is_swing_high:
            resistances.append(candles[i]["high"])

        is_swing_low = True
        for j in range(1, swing_lookback + 1):
            if (candles[i]["low"] >= candles[i - j]["low"] or
                    candles[i]["low"] >= candles[i + j]["low"]):
                is_swing_low = False
                break
        if is_swing_low:
            supports.append(candles[i]["low"])

    day_high = max(c["high"] for c in candles)
    day_low = min(c["low"] for c in candles)

    resistances = sorted(set(resistances), reverse=True)
    supports = sorted(set(supports))

    current = candles[-1]["close"]

    nearest_r = None
    for r in sorted(resistances):
        if r > current:
            nearest_r = r
            break

    nearest_s = None
    for s in sorted(supports, reverse=True):
        if s < current:
            nearest_s = s
            break

    result = {
        "resistances": resistances,
        "supports": supports,
        "nearest_resistance": nearest_r,
        "nearest_support": nearest_s,
        "day_high": day_high,
        "day_low": day_low,
    }

    logger.info(
        f"S&R: {len(resistances)} resistances, {len(supports)} supports, "
        f"nearest_R={nearest_r}, nearest_S={nearest_s}"
    )
    return result


def detect_breakout(
    candles_15m: List[dict],
    candles_5m: List[dict],
    min_breakout_pts: float = 15.0,
) -> Optional[dict]:
    """
    Detect S&R breakout using 15-min levels and 5-min trigger.
    """
    sr = find_support_resistance(candles_15m)
    if not sr:
        return {"breakout": False, "direction": None, "level": None,
                "close": None, "margin": 0.0}

    if not candles_5m or len(candles_5m) < 2:
        return {"breakout": False, "direction": None, "level": None,
                "close": None, "margin": 0.0}

    latest_5m = candles_5m[-1]
    prev_5m   = candles_5m[-2]
    close     = latest_5m["close"]
    prev_close = prev_5m["close"]

    if sr["nearest_resistance"]:
        r = sr["nearest_resistance"]
        margin = close - r
        if margin >= min_breakout_pts and prev_close <= r:
            logger.info(f"BREAKOUT ↑ above resistance {r}: close={close}, margin={margin:.1f} pts")
            return {
                "breakout": True,
                "direction": "ABOVE_RESISTANCE",
                "level": r,
                "close": close,
                "margin": round(margin, 2),
            }

    if sr["nearest_support"]:
        s = sr["nearest_support"]
        margin = s - close
        if margin >= min_breakout_pts and prev_close >= s:
            logger.info(f"BREAKOUT ↓ below support {s}: close={close}, margin={margin:.1f} pts")
            return {
                "breakout": True,
                "direction": "BELOW_SUPPORT",
                "level": s,
                "close": close,
                "margin": round(margin, 2),
            }

    return {"breakout": False, "direction": None, "level": None,
            "close": close, "margin": 0.0}


# ════════════════════════════════════════════════════════════════
# SECTION 4: VOLUME SPIKE DETECTION
# ════════════════════════════════════════════════════════════════
def detect_volume_spike(
    candles: List[dict],
    lookback: int = 10,
    threshold: float = 1.5,
) -> Optional[dict]:
    """
    Detect if the latest candle has a volume spike.
    """
    if not candles or len(candles) < lookback + 1:
        logger.warning(
            f"Volume spike: insufficient candles "
            f"({len(candles) if candles else 0} < {lookback + 1})"
        )
        return None

    current_vol = candles[-1]["volume"]
    past_vols   = [c["volume"] for c in candles[-(lookback + 1):-1]]
    avg_vol     = sum(past_vols) / len(past_vols)

    if avg_vol == 0:
        ratio = 0.0
        spike = False
    else:
        ratio = round(current_vol / avg_vol, 2)
        spike = ratio >= threshold

    result = {
        "spike": spike,
        "current_volume": current_vol,
        "avg_volume": round(avg_vol, 0),
        "ratio": ratio,
        "threshold": threshold,
    }

    if spike:
        logger.info(
            f"VOLUME SPIKE: {current_vol} vs avg {avg_vol:.0f} "
            f"(ratio {ratio:.2f}x ≥ {threshold}x)"
        )
    return result


# ════════════════════════════════════════════════════════════════
# SECTION 5: EMA (Exponential Moving Average)
# ════════════════════════════════════════════════════════════════
def compute_ema(candles: List[dict], period: int = 21) -> Optional[List[float]]:
    """Compute EMA for candle closes."""
    if not candles or len(candles) < period:
        return None

    closes = [c["close"] for c in candles]
    ema_values: List[Optional[float]] = [None] * len(closes)
    multiplier = 2 / (period + 1)

    sma = sum(closes[:period]) / period
    ema_values[period - 1] = round(sma, 2)

    for i in range(period, len(closes)):
        ema = (closes[i] - ema_values[i - 1]) * multiplier + ema_values[i - 1]
        ema_values[i] = round(ema, 2)

    return ema_values


def get_latest_ema(candles: List[dict], period: int = 21) -> Optional[float]:
    """Get the most recent EMA value."""
    ema_list = compute_ema(candles, period)
    if ema_list:
        return ema_list[-1]
    return None


# ════════════════════════════════════════════════════════════════
# SECTION 6: ATR (Average True Range)
# ════════════════════════════════════════════════════════════════
def compute_atr(candles: List[dict], period: int = 14) -> Optional[List[float]]:
    """Compute ATR using Wilder's smoothing."""
    if not candles or len(candles) < period + 1:
        return None

    atr_values: List[Optional[float]] = [None] * len(candles)

    true_ranges = [candles[0]["high"] - candles[0]["low"]]
    for i in range(1, len(candles)):
        h  = candles[i]["high"]
        l  = candles[i]["low"]
        pc = candles[i - 1]["close"]
        tr = max(h - l, abs(h - pc), abs(l - pc))
        true_ranges.append(tr)

    first_atr = sum(true_ranges[1:period + 1]) / period
    atr_values[period] = round(first_atr, 2)

    for i in range(period + 1, len(candles)):
        atr = (atr_values[i - 1] * (period - 1) + true_ranges[i]) / period
        atr_values[i] = round(atr, 2)

    return atr_values


def get_latest_atr(candles: List[dict], period: int = 14) -> Optional[float]:
    """Get the most recent ATR value."""
    atr_list = compute_atr(candles, period)
    if atr_list:
        return atr_list[-1]
    return None


# ════════════════════════════════════════════════════════════════
# SECTION 7: SUPERTREND
# ════════════════════════════════════════════════════════════════
def compute_supertrend(
    candles: List[dict],
    atr_period: int = 10,
    multiplier: float = 3.0,
) -> Optional[List[dict]]:
    """Compute Supertrend indicator."""
    if not candles or len(candles) < atr_period + 1:
        return None

    atr_list = compute_atr(candles, atr_period)
    if not atr_list:
        return None

    n = len(candles)
    st_values: List[Optional[dict]] = [None] * n
    upper_band = [0.0] * n
    lower_band = [0.0] * n
    supertrend  = [0.0] * n
    direction   = [1] * n

    for i in range(atr_period, n):
        atr = atr_list[i]
        if atr is None:
            continue

        hl2         = (candles[i]["high"] + candles[i]["low"]) / 2
        basic_upper = hl2 + (multiplier * atr)
        basic_lower = hl2 - (multiplier * atr)

        if i == atr_period:
            upper_band[i] = basic_upper
            lower_band[i] = basic_lower
        else:
            if basic_upper < upper_band[i - 1] or candles[i - 1]["close"] > upper_band[i - 1]:
                upper_band[i] = basic_upper
            else:
                upper_band[i] = upper_band[i - 1]

            if basic_lower > lower_band[i - 1] or candles[i - 1]["close"] < lower_band[i - 1]:
                lower_band[i] = basic_lower
            else:
                lower_band[i] = lower_band[i - 1]

        if i == atr_period:
            direction[i] = 1 if candles[i]["close"] > upper_band[i] else -1
        else:
            if direction[i - 1] == 1:
                direction[i] = -1 if candles[i]["close"] < lower_band[i] else 1
            else:
                direction[i] = 1 if candles[i]["close"] > upper_band[i] else -1

        supertrend[i] = lower_band[i] if direction[i] == 1 else upper_band[i]

        st_values[i] = {
            "supertrend": round(supertrend[i], 2),
            "direction": direction[i],
        }

    return st_values


def get_latest_supertrend(
    candles: List[dict],
    atr_period: int = 10,
    multiplier: float = 3.0,
) -> Optional[dict]:
    """Get the most recent Supertrend value and direction."""
    st_list = compute_supertrend(candles, atr_period, multiplier)
    if st_list:
        return st_list[-1]
    return None


# ════════════════════════════════════════════════════════════════
# SECTION 8: TRAILING STOP-LOSS CALCULATOR
# ════════════════════════════════════════════════════════════════
def compute_trailing_sl(
    candles_5m: List[dict],
    peak_premium: float,
    entry_premium: float,
    trail_pct: float = 0.20,
    direction: str = "CE",
) -> Optional[dict]:
    """
    Compute trailing stop-loss using multiple methods.
    Returns the tightest (most protective) SL.
    """
    pct_sl  = round(peak_premium * (1 - trail_pct), 2)
    ema_val = get_latest_ema(candles_5m, period=21)
    st      = get_latest_supertrend(candles_5m, atr_period=10, multiplier=3.0)
    st_val  = st["supertrend"] if st else None

    recommended_sl = max(pct_sl, entry_premium)

    result = {
        "trailing_sl_pct": pct_sl,
        "trailing_sl_ema": ema_val,
        "trailing_sl_st": st_val,
        "recommended_premium_sl": recommended_sl,
        "method": "pct_trail",
    }

    logger.info(
        f"Trailing SL: pct={pct_sl}, ema21={ema_val}, "
        f"ST={st_val}, recommended={recommended_sl}"
    )
    return result


# ════════════════════════════════════════════════════════════════
# SECTION 9: CHANGE IN OI ANALYSIS
# ════════════════════════════════════════════════════════════════
def analyze_change_oi(
    change_oi_data: dict,
    atm_strike: int,
    direction: str,
    strikes_to_check: int = 3,
    wall_threshold: int = 500,
    step: int = 50,
) -> Optional[dict]:
    """
    Analyze Change in OI for wall building, unwinding, and divergence.
    """
    if not change_oi_data or not change_oi_data.get("strikes"):
        logger.warning("Change OI analysis: no data")
        return None

    oi_lookup = {}
    for s in change_oi_data["strikes"]:
        sp = int(s.get("strike_price", 0))
        oi_lookup[sp] = {
            "call": s.get("call_change_oi", 0),
            "put": s.get("put_change_oi", 0),
        }

    if direction == "CE":
        otm_call_strikes = [atm_strike + (i * step) for i in range(1, strikes_to_check + 1)]
        otm_put_strikes  = [atm_strike - (i * step) for i in range(1, strikes_to_check + 1)]
    else:
        otm_put_strikes  = [atm_strike - (i * step) for i in range(1, strikes_to_check + 1)]
        otm_call_strikes = [atm_strike + (i * step) for i in range(1, strikes_to_check + 1)]

    otm_call_doi = sum(oi_lookup.get(s, {}).get("call", 0) for s in otm_call_strikes)
    otm_put_doi  = sum(oi_lookup.get(s, {}).get("put", 0) for s in otm_put_strikes)

    wall_strikes = []
    if direction == "CE":
        for s in otm_call_strikes:
            doi = oi_lookup.get(s, {}).get("call", 0)
            if doi > wall_threshold:
                wall_strikes.append({"strike": s, "call_change_oi": doi})
        wall_building  = len(wall_strikes) > 0
        support_adding = otm_put_doi > 0
        divergence     = otm_call_doi > otm_put_doi and otm_call_doi > 0
    else:
        for s in otm_put_strikes:
            doi = oi_lookup.get(s, {}).get("put", 0)
            if doi > wall_threshold:
                wall_strikes.append({"strike": s, "put_change_oi": doi})
        wall_building  = len(wall_strikes) > 0
        support_adding = otm_call_doi > 0
        divergence     = otm_put_doi > otm_call_doi and otm_put_doi > 0

    passed = (not wall_building) and support_adding and (not divergence)

    details = (
        f"{'CE' if direction == 'CE' else 'PE'} check: "
        f"wall={'YES' if wall_building else 'NO'}, "
        f"support={'YES' if support_adding else 'NO'}, "
        f"divergence={'YES' if divergence else 'NO'}, "
        f"OTM_call_ΔOI={otm_call_doi}, OTM_put_ΔOI={otm_put_doi}"
    )

    result = {
        "wall_building": wall_building,
        "support_adding": support_adding,
        "divergence": divergence,
        "pass": passed,
        "otm_call_delta_oi": otm_call_doi,
        "otm_put_delta_oi": otm_put_doi,
        "wall_strikes": wall_strikes,
        "details": details,
    }

    logger.info(f"Change OI analysis: {details} → {'PASS' if passed else 'FAIL'}")
    return result


# ════════════════════════════════════════════════════════════════
# SECTION 10: ORDER BOOK IMBALANCE ANALYSIS
# ════════════════════════════════════════════════════════════════
def analyze_order_book(
    depth_data: dict,
    proposed_direction: str,
    imbalance_ce_min: float = 1.3,
    imbalance_pe_max: float = 0.7,
) -> Optional[dict]:
    """
    Analyze 5-level order book depth for directional confirmation.
    """
    if not depth_data:
        return None

    ratio = depth_data.get("imbalance_ratio", 1.0)

    if proposed_direction == "CE":
        confirms = ratio >= imbalance_ce_min
        required = f"≥ {imbalance_ce_min}"
    elif proposed_direction == "PE":
        confirms = ratio <= imbalance_pe_max
        required = f"≤ {imbalance_pe_max}"
    else:
        confirms = False
        required = "N/A"

    if ratio >= imbalance_ce_min:
        signal = "BULLISH"
    elif ratio <= imbalance_pe_max:
        signal = "BEARISH"
    else:
        signal = "NEUTRAL"

    details = (
        f"Order book: ratio={ratio:.2f} (required {required}), "
        f"signal={signal}, confirms={confirms}"
    )

    result = {
        "confirms_direction": confirms,
        "imbalance_ratio": ratio,
        "required_range": required,
        "signal": signal,
        "details": details,
    }

    logger.info(details)
    return result


# ════════════════════════════════════════════════════════════════
# SECTION 11: ALL-IN-ONE INDICATOR SNAPSHOT
# ════════════════════════════════════════════════════════════════
def compute_all_indicators(
    candles_15m: List[dict],
    candles_5m: List[dict],
    nifty_ltp: float,
) -> dict:
    """
    Compute all technical indicators in one call.
    """
    rsi_15m  = get_latest_rsi(candles_15m) if candles_15m else None
    vwap_info = get_vwap_distance(candles_15m, nifty_ltp) if candles_15m else None
    sr_levels = find_support_resistance(candles_15m) if candles_15m else None

    rsi_5m    = get_latest_rsi(candles_5m) if candles_5m else None
    vol_spike = detect_volume_spike(candles_5m) if candles_5m else None
    ema21     = get_latest_ema(candles_5m, 21) if candles_5m else None
    st        = get_latest_supertrend(candles_5m) if candles_5m else None

    breakout = None
    if candles_15m and candles_5m:
        breakout = detect_breakout(candles_15m, candles_5m)

    rsi_cross_above_55 = False
    rsi_cross_below_45 = False
    if candles_5m:
        rsi_cross_above_55 = detect_rsi_crossover(candles_5m, 55.0, "above")
        rsi_cross_below_45 = detect_rsi_crossover(candles_5m, 45.0, "below")

    snapshot = {
        "rsi_15m": rsi_15m,
        "vwap": vwap_info,
        "support_resistance": sr_levels,
        "rsi_5m": rsi_5m,
        "rsi_cross_above_55": rsi_cross_above_55,
        "rsi_cross_below_45": rsi_cross_below_45,
        "volume_spike": vol_spike,
        "ema21": ema21,
        "supertrend": st,
        "breakout": breakout,
    }

    logger.info(
        f"Indicators: RSI_15m={rsi_15m}, RSI_5m={rsi_5m}, "
        f"VWAP={'ABOVE' if vwap_info and vwap_info['side'] == 'ABOVE' else 'BELOW'}, "
        f"Vol_spike={'YES' if vol_spike and vol_spike['spike'] else 'NO'}, "
        f"Breakout={'YES' if breakout and breakout['breakout'] else 'NO'}"
    )
    return snapshot


# ════════════════════════════════════════════════════════════════
# SECTION 12: INDICATOR SUITE CLASS
# ════════════════════════════════════════════════════════════════
# Wraps all indicator functions into a single class.
# Instantiated once in main.py and passed to gates.py.
# ════════════════════════════════════════════════════════════════
class IndicatorSuite:
    """
    Single object that exposes all indicator functions.
    Instantiated once at bot startup and reused every loop.
    """

    def get_rsi(self, candles: List[dict], period: int = 14) -> Optional[float]:
        return get_latest_rsi(candles, period)

    def get_rsi_crossover(
        self, candles: List[dict], threshold: float, direction: str, period: int = 14
    ) -> bool:
        return detect_rsi_crossover(candles, threshold, direction, period)

    def get_vwap(self, candles: List[dict]) -> Optional[float]:
        return get_latest_vwap(candles)

    def get_vwap_distance(self, candles: List[dict], price: float) -> Optional[dict]:
        return get_vwap_distance(candles, price)

    def get_support_resistance(self, candles: List[dict]) -> Optional[dict]:
        return find_support_resistance(candles)

    def get_breakout(
        self,
        candles_15m: List[dict],
        candles_5m: List[dict],
        min_pts: float = 15.0,
    ) -> Optional[dict]:
        return detect_breakout(candles_15m, candles_5m, min_pts)

    def get_volume_spike(
        self, candles: List[dict], lookback: int = 10, threshold: float = 1.5
    ) -> Optional[dict]:
        return detect_volume_spike(candles, lookback, threshold)

    def get_ema(self, candles: List[dict], period: int = 21) -> Optional[float]:
        return get_latest_ema(candles, period)

    def get_atr(self, candles: List[dict], period: int = 14) -> Optional[float]:
        return get_latest_atr(candles, period)

    def get_supertrend(
        self, candles: List[dict], atr_period: int = 10, multiplier: float = 3.0
    ) -> Optional[dict]:
        return get_latest_supertrend(candles, atr_period, multiplier)

    def get_trailing_sl(
        self,
        candles_5m: List[dict],
        peak_premium: float,
        entry_premium: float,
        trail_pct: float = 0.20,
        direction: str = "CE",
    ) -> Optional[dict]:
        return compute_trailing_sl(
            candles_5m, peak_premium, entry_premium, trail_pct, direction
        )

    def get_change_oi_analysis(
        self,
        change_oi_data: dict,
        atm_strike: int,
        direction: str,
        strikes_to_check: int = 3,
        wall_threshold: int = 500,
    ) -> Optional[dict]:
        return analyze_change_oi(
            change_oi_data, atm_strike, direction, strikes_to_check, wall_threshold
        )

    def get_order_book_analysis(
        self,
        depth_data: dict,
        proposed_direction: str,
        imbalance_ce_min: float = 1.3,
        imbalance_pe_max: float = 0.7,
    ) -> Optional[dict]:
        return analyze_order_book(
            depth_data, proposed_direction, imbalance_ce_min, imbalance_pe_max
        )

    def get_all(
        self,
        candles_15m: List[dict],
        candles_5m: List[dict],
        nifty_ltp: float,
    ) -> dict:
        return compute_all_indicators(candles_15m, candles_5m, nifty_ltp)


# ════════════════════════════════════════════════════════════════
# TEST BLOCK
# ════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    test_candles = [
        {"timestamp": f"2024-01-01T09:{15+i*5}:00",
         "open": 24000 + i * 10, "high": 24005 + i * 10,
         "low": 23995 + i * 10, "close": 24002 + i * 10,
         "volume": 100000 + i * 5000, "oi": 0}
        for i in range(20)
    ]

    print("=== RSI Test ===")
    rsi = get_latest_rsi(test_candles)
    print(f"Latest RSI: {rsi}")

    print("\n=== VWAP Test ===")
    vwap = get_latest_vwap(test_candles)
    print(f"Latest VWAP: {vwap}")

    print("\n=== Volume Spike Test ===")
    test_candles[-1]["volume"] = 500000
    vs = detect_volume_spike(test_candles)
    print(f"Spike: {vs}")

    print("\n=== EMA-21 Test ===")
    ema = get_latest_ema(test_candles, 21)
    print(f"EMA-21: {ema}")

    print("\n=== ATR Test ===")
    atr = get_latest_atr(test_candles)
    print(f"ATR-14: {atr}")

    print("\n=== Supertrend Test ===")
    st = get_latest_supertrend(test_candles)
    print(f"Supertrend: {st}")

    print("\n=== S&R Test ===")
    sr = find_support_resistance(test_candles)
    print(f"S&R: {sr}")

    print("\n=== Full Snapshot Test ===")
    snap = compute_all_indicators(test_candles, test_candles, 24100.0)
    for k, v in snap.items():
        print(f"  {k}: {v}")

    print("\n=== IndicatorSuite Class Test ===")
    suite = IndicatorSuite()
    print(f"Suite RSI: {suite.get_rsi(test_candles)}")
    print(f"Suite VWAP: {suite.get_vwap(test_candles)}")
