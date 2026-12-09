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
# Standard Wilder's RSI with 14-period default.
# Used in Gate 11:
#   - 15-min RSI for trend confirmation
#   - 5-min RSI for entry trigger (cross above 55 for CE,
#     cross below 45 for PE)
# ════════════════════════════════════════════════════════════════

def compute_rsi(candles: List[dict], period: int = 14) -> Optional[List[float]]:
    """
    Compute RSI for a list of candles using Wilder's smoothing method.
    
    Args:
        candles: List of dicts with 'close' key, sorted oldest first.
        period: RSI period (default 14).
    
    Returns:
        List of RSI values aligned with candles.
        First `period` values will be None (insufficient data).
        Returns None if not enough candles.
    """
    if not candles or len(candles) < period + 1:
        logger.warning(f"RSI: insufficient candles ({len(candles) if candles else 0} < {period + 1})")
        return None

    closes = [c["close"] for c in candles]
    rsi_values: List[Optional[float]] = [None] * len(closes)

    # Calculate price changes
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]

    # First average gain/loss (SMA over first `period` changes)
    gains = [max(0, d) for d in deltas[:period]]
    losses = [abs(min(0, d)) for d in deltas[:period]]

    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period

    # First RSI value
    if avg_loss == 0:
        rsi_values[period] = 100.0
    else:
        rs = avg_gain / avg_loss
        rsi_values[period] = round(100 - (100 / (1 + rs)), 2)

    # Wilder's smoothing for subsequent values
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
    
    Args:
        candles: Candle list, oldest first.
        threshold: RSI level to check (e.g., 55 for CE, 45 for PE).
        direction: 'above' (CE signal) or 'below' (PE signal).
        period: RSI period.
    
    Returns:
        True if crossover detected on the most recent candle.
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
# Cumulative VWAP from market open (9:15 AM).
# Computed on 15-min candles.
# Used in Gate 2: Nifty must be 10+ pts above/below VWAP
# for directional confirmation.
# ════════════════════════════════════════════════════════════════

def compute_vwap(candles: List[dict]) -> Optional[List[float]]:
    """
    Compute cumulative intraday VWAP.
    
    VWAP = Cumulative(Typical Price × Volume) / Cumulative(Volume)
    Typical Price = (High + Low + Close) / 3
    
    Args:
        candles: List of dicts with 'high', 'low', 'close', 'volume'.
                 Must be from same trading day, sorted oldest first.
    
    Returns:
        List of VWAP values aligned with candles.
        Returns None if no valid candles.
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
            vwap = typical_price  # Edge case: zero volume

        vwap_values.append(vwap)

    return vwap_values


def get_latest_vwap(candles: List[dict]) -> Optional[float]:
    """Get the most recent VWAP value."""
    vwap_list = compute_vwap(candles)
    if vwap_list:
        return vwap_list[-1]
    return None


def get_vwap_distance(candles: List[dict], current_price: float) -> Optional[dict]:
    """
    Get distance of current price from VWAP.
    
    Returns:
        {
            'vwap': float,
            'distance': float,       # positive = above, negative = below
            'abs_distance': float,
            'side': str,             # 'ABOVE' or 'BELOW'
        }
    """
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
# Computed from 15-min candles using swing highs/lows.
# Used in Gate 8: S&R Breakout detection.
#
# Method: Identify recent swing highs (resistance) and
#         swing lows (support) using a lookback window.
# A swing high = candle where high > high of N candles on each side.
# A swing low  = candle where low < low of N candles on each side.
# ════════════════════════════════════════════════════════════════

def find_support_resistance(
    candles: List[dict],
    swing_lookback: int = 2,
) -> Optional[dict]:
    """
    Find Support and Resistance levels from swing points.
    
    Args:
        candles: 15-min candles, sorted oldest first.
        swing_lookback: Number of candles on each side to confirm swing.
                        Default 2 = candle must be highest/lowest
                        among 5 candles (2 left + itself + 2 right).
    
    Returns:
        {
            'resistances': [float, ...],  # Swing highs, sorted descending
            'supports': [float, ...],     # Swing lows, sorted ascending
            'nearest_resistance': float or None,
            'nearest_support': float or None,
        }
    """
    if not candles or len(candles) < (2 * swing_lookback + 1):
        logger.warning("S&R: insufficient candles for swing detection")
        return None

    resistances = []
    supports = []

    for i in range(swing_lookback, len(candles) - swing_lookback):
        # Check swing high
        is_swing_high = True
        for j in range(1, swing_lookback + 1):
            if (candles[i]["high"] <= candles[i - j]["high"] or
                candles[i]["high"] <= candles[i + j]["high"]):
                is_swing_high = False
                break
        if is_swing_high:
            resistances.append(candles[i]["high"])

        # Check swing low
        is_swing_low = True
        for j in range(1, swing_lookback + 1):
            if (candles[i]["low"] >= candles[i - j]["low"] or
                candles[i]["low"] >= candles[i + j]["low"]):
                is_swing_low = False
                break
        if is_swing_low:
            supports.append(candles[i]["low"])

    # Also add day's high/low as levels
    day_high = max(c["high"] for c in candles)
    day_low = min(c["low"] for c in candles)

    # Sort: resistances descending, supports ascending
    resistances = sorted(set(resistances), reverse=True)
    supports = sorted(set(supports))

    # Nearest to current price (last candle close)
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
    Detect S&R breakout.
    - S&R levels from 15-min candles.
    - Breakout confirmation from latest 5-min candle.
    
    Args:
        candles_15m: 15-min candles for level identification.
        candles_5m: 5-min candles for breakout trigger.
        min_breakout_pts: Minimum points beyond level (default 15).
    
    Returns:
        {
            'breakout': bool,
            'direction': 'ABOVE_RESISTANCE' or 'BELOW_SUPPORT' or None,
            'level': float,       # The level being broken
            'close': float,       # 5-min candle close
            'margin': float,      # Points beyond the level
        }
    """
    sr = find_support_resistance(candles_15m)
    if not sr:
        return {"breakout": False, "direction": None, "level": None,
                "close": None, "margin": 0.0}

    if not candles_5m or len(candles_5m) < 2:
        return {"breakout": False, "direction": None, "level": None,
                "close": None, "margin": 0.0}

    latest_5m = candles_5m[-1]
    prev_5m = candles_5m[-2]
    close = latest_5m["close"]
    prev_close = prev_5m["close"]

    # Check resistance breakout (bullish)
    if sr["nearest_resistance"]:
        r = sr["nearest_resistance"]
        margin = close - r
        if margin >= min_breakout_pts and prev_close <= r:
            logger.info(
                f"BREAKOUT ↑ above resistance {r}: "
                f"close={close}, margin={margin:.1f} pts"
            )
            return {
                "breakout": True,
                "direction": "ABOVE_RESISTANCE",
                "level": r,
                "close": close,
                "margin": round(margin, 2),
            }

    # Check support breakdown (bearish)
    if sr["nearest_support"]:
        s = sr["nearest_support"]
        margin = s - close
        if margin >= min_breakout_pts and prev_close >= s:
            logger.info(
                f"BREAKOUT ↓ below support {s}: "
                f"close={close}, margin={margin:.1f} pts"
            )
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
# Used in Gate 10: 5-min candle volume must be ≥ 1.5× avg
# of last 10 candles.
# ════════════════════════════════════════════════════════════════

def detect_volume_spike(
    candles: List[dict],
    lookback: int = 10,
    threshold: float = 1.5,
) -> Optional[dict]:
    """
    Detect if the latest candle has a volume spike.
    
    Args:
        candles: 5-min candles, sorted oldest first.
        lookback: Number of past candles for average (default 10).
        threshold: Multiplier (default 1.5 = 50% above average).
    
    Returns:
        {
            'spike': bool,
            'current_volume': int,
            'avg_volume': float,
            'ratio': float,          # current / average
            'threshold': float,
        }
    """
    if not candles or len(candles) < lookback + 1:
        logger.warning(
            f"Volume spike: insufficient candles "
            f"({len(candles) if candles else 0} < {lookback + 1})"
        )
        return None

    current_vol = candles[-1]["volume"]
    past_vols = [c["volume"] for c in candles[-(lookback + 1):-1]]
    avg_vol = sum(past_vols) / len(past_vols)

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
# Used for trailing stop-loss after T1 hit.
# EMA-21 on 5-min candles — trail SL below EMA21.
# ════════════════════════════════════════════════════════════════

def compute_ema(candles: List[dict], period: int = 21) -> Optional[List[float]]:
    """
    Compute EMA for candle closes.
    
    Args:
        candles: List of dicts with 'close' key, oldest first.
        period: EMA period (default 21).
    
    Returns:
        List of EMA values aligned with candles.
        First `period-1` values will be None.
    """
    if not candles or len(candles) < period:
        return None

    closes = [c["close"] for c in candles]
    ema_values: List[Optional[float]] = [None] * len(closes)
    multiplier = 2 / (period + 1)

    # First EMA = SMA of first `period` closes
    sma = sum(closes[:period]) / period
    ema_values[period - 1] = round(sma, 2)

    # Subsequent EMA values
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
# Used for:
#   - Supertrend calculation
#   - Volatility context
#   - Dynamic SL adjustment (future enhancement)
# ════════════════════════════════════════════════════════════════

def compute_atr(candles: List[dict], period: int = 14) -> Optional[List[float]]:
    """
    Compute ATR using Wilder's smoothing.
    
    True Range = max(
        high - low,
        abs(high - prev_close),
        abs(low - prev_close)
    )
    
    Args:
        candles: List of dicts with 'high', 'low', 'close', oldest first.
        period: ATR period (default 14).
    
    Returns:
        List of ATR values aligned with candles.
        First `period` values will be None.
    """
    if not candles or len(candles) < period + 1:
        return None

    atr_values: List[Optional[float]] = [None] * len(candles)

    # Calculate True Range for each candle
    true_ranges = [candles[0]["high"] - candles[0]["low"]]  # First TR = H-L
    for i in range(1, len(candles)):
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        tr = max(h - l, abs(h - pc), abs(l - pc))
        true_ranges.append(tr)

    # First ATR = SMA of first `period` TRs
    first_atr = sum(true_ranges[1:period + 1]) / period
    atr_values[period] = round(first_atr, 2)

    # Wilder's smoothing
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
# Supertrend(10, 3) — period=10, multiplier=3.
# Used for trailing stop-loss after T1 hit.
# Trail = tighter of Supertrend and EMA-21.
#
# Supertrend logic:
#   Upper Band = HL2 + (multiplier × ATR)
#   Lower Band = HL2 - (multiplier × ATR)
#   If close > prev Upper Band → trend = UP → SL at Lower Band
#   If close < prev Lower Band → trend = DOWN → SL at Upper Band
# ════════════════════════════════════════════════════════════════

def compute_supertrend(
    candles: List[dict],
    atr_period: int = 10,
    multiplier: float = 3.0,
) -> Optional[List[dict]]:
    """
    Compute Supertrend indicator.
    
    Args:
        candles: Candle list, oldest first.
        atr_period: ATR period for Supertrend (default 10).
        multiplier: Band multiplier (default 3.0).
    
    Returns:
        List of dicts aligned with candles:
        [
            {
                'supertrend': float,   # Current Supertrend value (SL level)
                'direction': int,      # 1 = UP trend, -1 = DOWN trend
            },
            ...
        ]
        First `atr_period` entries will have None values.
    """
    if not candles or len(candles) < atr_period + 1:
        return None

    atr_list = compute_atr(candles, atr_period)
    if not atr_list:
        return None

    n = len(candles)
    st_values: List[Optional[dict]] = [None] * n

    # Initialize arrays
    upper_band = [0.0] * n
    lower_band = [0.0] * n
    supertrend = [0.0] * n
    direction = [1] * n  # 1 = UP, -1 = DOWN

    for i in range(atr_period, n):
        atr = atr_list[i]
        if atr is None:
            continue

        hl2 = (candles[i]["high"] + candles[i]["low"]) / 2
        basic_upper = hl2 + (multiplier * atr)
        basic_lower = hl2 - (multiplier * atr)

        # Final upper band
        if i == atr_period:
            upper_band[i] = basic_upper
            lower_band[i] = basic_lower
        else:
            # Upper band: take min of basic upper and prev upper
            # (only if prev close was above prev upper)
            if basic_upper < upper_band[i - 1] or candles[i - 1]["close"] > upper_band[i - 1]:
                upper_band[i] = basic_upper
            else:
                upper_band[i] = upper_band[i - 1]

            # Lower band: take max of basic lower and prev lower
            # (only if prev close was below prev lower)
            if basic_lower > lower_band[i - 1] or candles[i - 1]["close"] < lower_band[i - 1]:
                lower_band[i] = basic_lower
            else:
                lower_band[i] = lower_band[i - 1]

        # Determine trend direction
        if i == atr_period:
            if candles[i]["close"] > upper_band[i]:
                direction[i] = 1
            else:
                direction[i] = -1
        else:
            if direction[i - 1] == 1:  # Previous was UP
                if candles[i]["close"] < lower_band[i]:
                    direction[i] = -1  # Switch to DOWN
                else:
                    direction[i] = 1
            else:  # Previous was DOWN
                if candles[i]["close"] > upper_band[i]:
                    direction[i] = 1  # Switch to UP
                else:
                    direction[i] = -1

        # Supertrend value = SL level
        if direction[i] == 1:
            supertrend[i] = lower_band[i]  # UP trend → SL at lower band
        else:
            supertrend[i] = upper_band[i]  # DOWN trend → SL at upper band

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
# After T1 hit, trail uses tighter of:
#   - Supertrend(10, 3) on 5-min candles
#   - EMA-21 on 5-min candles
#   - Percentage trail (20% below peak premium)
# This function computes all three and returns the tightest.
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
    
    Args:
        candles_5m: 5-min Nifty candles for Supertrend/EMA.
        peak_premium: Highest premium reached since entry.
        entry_premium: Entry price of the option.
        trail_pct: Percentage trail below peak (default 0.20 = 20%).
        direction: 'CE' or 'PE'.
    
    Returns:
        {
            'trailing_sl_pct': float,         # Percentage-based SL price
            'trailing_sl_ema': float or None,  # EMA-based (Nifty level)
            'trailing_sl_st': float or None,   # Supertrend-based (Nifty level)
            'recommended_premium_sl': float,   # Tightest premium-based SL
            'method': str,                     # Which method was chosen
        }
    """
    # Method 1: Percentage trail
    pct_sl = round(peak_premium * (1 - trail_pct), 2)

    # Method 2: EMA-21
    ema_val = get_latest_ema(candles_5m, period=21)

    # Method 3: Supertrend
    st = get_latest_supertrend(candles_5m, atr_period=10, multiplier=3.0)
    st_val = st["supertrend"] if st else None

    # For premium SL, the percentage method is most direct.
    # EMA and Supertrend are Nifty-level indicators — they help
    # determine if the TREND is intact. If Nifty drops below EMA21
    # or Supertrend flips, we should exit regardless of premium.
    # The actual premium SL remains the percentage trail.

    # Ensure SL never goes below entry (lock profit after T1)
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
# Takes raw change_oi data from data_feed.py and classifies:
#   - Wall building (resistance/support)
#   - Unwinding
#   - Divergence detection
# Used by Gate 5.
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
    
    Args:
        change_oi_data: Dict from data_feed.get_change_in_oi()
            Must have 'strikes' list with 'strike_price',
            'call_change_oi', 'put_change_oi'.
        atm_strike: Current ATM strike price.
        direction: 'CE' (bullish) or 'PE' (bearish) — proposed trade.
        strikes_to_check: How many OTM strikes to scan (default 3).
        wall_threshold: Min ΔOI in lots to flag as wall (default 500).
        step: Strike interval (default 50 for Nifty).
    
    Returns:
        {
            'wall_building': bool,    # True = wall in trade direction (BAD)
            'support_adding': bool,   # True = support on opposite side (GOOD)
            'divergence': bool,       # True = opposing ΔOI > directional (BAD)
            'pass': bool,             # All checks pass → safe to trade
            'otm_call_delta_oi': int, # Sum of OTM call ΔOI
            'otm_put_delta_oi': int,  # Sum of OTM put ΔOI
            'wall_strikes': list,     # Strikes where walls detected
            'details': str,           # Human-readable summary
        }
    """
    if not change_oi_data or not change_oi_data.get("strikes"):
        logger.warning("Change OI analysis: no data")
        return None

    # Build strike lookup
    oi_lookup = {}
    for s in change_oi_data["strikes"]:
        sp = int(s.get("strike_price", 0))
        oi_lookup[sp] = {
            "call": s.get("call_change_oi", 0),
            "put": s.get("put_change_oi", 0),
        }

    # Identify OTM strikes to check
    if direction == "CE":
        # For CE trade: OTM calls = above ATM, OTM puts = below ATM
        otm_call_strikes = [atm_strike + (i * step) for i in range(1, strikes_to_check + 1)]
        otm_put_strikes = [atm_strike - (i * step) for i in range(1, strikes_to_check + 1)]
    else:
        # For PE trade: OTM puts = below ATM, OTM calls = above ATM
        otm_put_strikes = [atm_strike - (i * step) for i in range(1, strikes_to_check + 1)]
        otm_call_strikes = [atm_strike + (i * step) for i in range(1, strikes_to_check + 1)]

    # Sum ΔOI for OTM calls and puts
    otm_call_doi = sum(
        oi_lookup.get(s, {}).get("call", 0) for s in otm_call_strikes
    )
    otm_put_doi = sum(
        oi_lookup.get(s, {}).get("put", 0) for s in otm_put_strikes
    )

    # Detect walls
    wall_strikes = []
    if direction == "CE":
        # For CE: wall = OTM calls being aggressively written (resistance)
        for s in otm_call_strikes:
            doi = oi_lookup.get(s, {}).get("call", 0)
            if doi > wall_threshold:
                wall_strikes.append({"strike": s, "call_change_oi": doi})

        wall_building = len(wall_strikes) > 0
        # Support = OTM puts adding (put writers adding floor below)
        support_adding = otm_put_doi > 0
        # Divergence = more call writing (resistance) than put writing (support)
        divergence = otm_call_doi > otm_put_doi and otm_call_doi > 0

    else:  # PE
        # For PE: wall = OTM puts being aggressively written (support floor blocking downside)
        for s in otm_put_strikes:
            doi = oi_lookup.get(s, {}).get("put", 0)
            if doi > wall_threshold:
                wall_strikes.append({"strike": s, "put_change_oi": doi})

        wall_building = len(wall_strikes) > 0
        # Support for PE = OTM calls adding (call writers adding ceiling above)
        support_adding = otm_call_doi > 0
        # Divergence = more put writing (support) than call writing (resistance)
        divergence = otm_put_doi > otm_call_doi and otm_put_doi > 0

    # Overall pass: no wall + support adding + no divergence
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
# Takes 5-level depth data from data_feed.py WebSocket cache
# and determines if order flow confirms the proposed direction.
# Used by Gate 12.
# ════════════════════════════════════════════════════════════════

def analyze_order_book(
    depth_data: dict,
    proposed_direction: str,
    imbalance_ce_min: float = 1.3,
    imbalance_pe_max: float = 0.7,
) -> Optional[dict]:
    """
    Analyze 5-level order book depth for directional confirmation.
    
    Args:
        depth_data: Dict from data_feed.get_ws_depth() with
            'bids', 'asks', 'total_bid_qty', 'total_ask_qty',
            'imbalance_ratio'.
        proposed_direction: 'CE' or 'PE'.
        imbalance_ce_min: Min bid/ask ratio for CE (default 1.3).
        imbalance_pe_max: Max bid/ask ratio for PE (default 0.7).
    
    Returns:
        {
            'confirms_direction': bool,
            'imbalance_ratio': float,
            'required_range': str,
            'signal': str,            # 'BULLISH' / 'BEARISH' / 'NEUTRAL'
            'details': str,
        }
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
# Convenience function that computes all indicators at once.
# Called by gates.py for each evaluation cycle.
# ════════════════════════════════════════════════════════════════

def compute_all_indicators(
    candles_15m: List[dict],
    candles_5m: List[dict],
    nifty_ltp: float,
) -> dict:
    """
    Compute all technical indicators in one call.
    
    Args:
        candles_15m: 15-min Nifty candles (trend, VWAP, S&R, RSI).
        candles_5m: 5-min Nifty candles (entry trigger, volume, RSI).
        nifty_ltp: Current Nifty price.
    
    Returns:
        Dict with all indicator results. Any field can be None
        if insufficient data.
    """
    # 15-min indicators
    rsi_15m = get_latest_rsi(candles_15m) if candles_15m else None
    vwap_info = get_vwap_distance(candles_15m, nifty_ltp) if candles_15m else None
    sr_levels = find_support_resistance(candles_15m) if candles_15m else None

    # 5-min indicators
    rsi_5m = get_latest_rsi(candles_5m) if candles_5m else None
    vol_spike = detect_volume_spike(candles_5m) if candles_5m else None
    ema21 = get_latest_ema(candles_5m, 21) if candles_5m else None
    st = get_latest_supertrend(candles_5m) if candles_5m else None

    # Breakout (uses both timeframes)
    breakout = None
    if candles_15m and candles_5m:
        breakout = detect_breakout(candles_15m, candles_5m)

    # RSI crossovers (5-min)
    rsi_cross_above_55 = False
    rsi_cross_below_45 = False
    if candles_5m:
        rsi_cross_above_55 = detect_rsi_crossover(candles_5m, 55.0, "above")
        rsi_cross_below_45 = detect_rsi_crossover(candles_5m, 45.0, "below")

    snapshot = {
        # 15-min
        "rsi_15m": rsi_15m,
        "vwap": vwap_info,
        "support_resistance": sr_levels,
        # 5-min
        "rsi_5m": rsi_5m,
        "rsi_cross_above_55": rsi_cross_above_55,
        "rsi_cross_below_45": rsi_cross_below_45,
        "volume_spike": vol_spike,
        "ema21": ema21,
        "supertrend": st,
        # Multi-timeframe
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
# TEST BLOCK
# ════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    # Test with synthetic candle data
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
    # Add a spike to last candle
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