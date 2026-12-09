# ════════════════════════════════════════════════════════════════
# FILE 4: gates.py
# Nifty Options Expiry Day BUYING Bot
#
# All 12 gates implemented as individual functions.
# Each gate returns a GateResult (pass/fail + reason + data).
# run_all_gates() runs all 12 in sequence, short-circuits on
# first failure, returns final verdict + detailed gate log.
#
# Design rules:
#   - Gates receive PRE-FETCHED data — no API calls here.
#   - All indicator computations done via indicators.py.
#   - Each gate is independently testable.
#   - Failure reason is Telegram-ready (human readable).
# ════════════════════════════════════════════════════════════════

import logging
from datetime import datetime, time as dtime
from dataclasses import dataclass, field
from typing import Optional, List, Dict, Any

from indicators import (
    get_latest_rsi,
    get_vwap_distance,
    detect_rsi_crossover,
    detect_volume_spike,
    detect_breakout,
    analyze_change_oi,
    analyze_order_book,
    compute_all_indicators,
)
from config import (
    # Time gates
    TRADE_START_TIME,
    TRADE_END_TIME,

    # Gate thresholds
    VWAP_MIN_DISTANCE,
    MAX_PAIN_MIN_DISTANCE,
    PCR_BULLISH_MIN,
    PCR_BEARISH_MAX,
    VIX_MIN,
    VIX_MAX,
    PREMIUM_MIN,
    PREMIUM_MAX,
    SR_BREAKOUT_MIN_PTS,
    DELTA_MIN,
    THETA_MIN,
    VOLUME_SPIKE_LOOKBACK,
    VOLUME_SPIKE_THRESHOLD,
    RSI_CE_THRESHOLD,
    RSI_PE_THRESHOLD,
    RSI_OVERBOUGHT,
    RSI_OVERSOLD,
    BID_ASK_IMBALANCE_CE_MIN,
    BID_ASK_IMBALANCE_PE_MAX,
    MAX_BID_ASK_SPREAD,
    MAX_IMPACT_COST,
    MIN_BID_DEPTH_MULTIPLIER,
    OI_WALL_THRESHOLD_LOTS,
    OI_STRIKES_TO_CHECK,
    LOT_SIZE,
)

logger = logging.getLogger("gates")


# ════════════════════════════════════════════════════════════════
# SECTION 1: DATA STRUCTURES
# ════════════════════════════════════════════════════════════════

@dataclass
class GateResult:
    """
    Result of a single gate evaluation.
    
    Attributes:
        gate_number: Gate number (1–12)
        gate_name: Short descriptive name
        passed: True if gate passed
        reason: Human-readable pass/fail explanation (Telegram-ready)
        value: The actual measured value (for logging/debugging)
        threshold: The threshold it was compared against
        data: Optional extra data dict for detailed analysis
    """
    gate_number: int
    gate_name: str
    passed: bool
    reason: str
    value: Any = None
    threshold: Any = None
    data: Dict = field(default_factory=dict)

    def __str__(self):
        status = "✅ PASS" if self.passed else "❌ FAIL"
        return f"Gate {self.gate_number} [{self.gate_name}]: {status} — {self.reason}"


@dataclass
class GateCheckResult:
    """
    Result of running ALL 12 gates.
    
    Attributes:
        all_passed: True only if all 12 gates passed
        direction: 'CE' or 'PE' — determined during gate checks
        gate_results: List of all GateResult objects
        failed_gate: First gate that failed (None if all passed)
        failure_reason: Telegram-ready failure message
        trade_allowed: Alias for all_passed (clarity)
        summary: One-line summary string
    """
    all_passed: bool
    direction: Optional[str]
    gate_results: List[GateResult]
    failed_gate: Optional[GateResult]
    failure_reason: Optional[str]
    trade_allowed: bool

    @property
    def summary(self) -> str:
        passed_count = sum(1 for g in self.gate_results if g.passed)
        total = len(self.gate_results)
        if self.all_passed:
            return (
                f"✅ ALL {total} GATES PASSED — "
                f"Direction: {self.direction} — TRADE ALLOWED"
            )
        else:
            return (
                f"❌ GATE {self.failed_gate.gate_number} FAILED "
                f"({self.failed_gate.gate_name}) — "
                f"{self.failure_reason} — "
                f"({passed_count}/{total} gates passed)"
            )

    def telegram_summary(self) -> str:
        """Format for Telegram 'No Trade Today' alert."""
        lines = ["🚫 *No Trade Today*\n"]
        for g in self.gate_results:
            icon = "✅" if g.passed else "❌"
            lines.append(f"{icon} Gate {g.gate_number} | {g.gate_name}: {g.reason}")
        return "\n".join(lines)

    def passed_gates_log(self) -> str:
        """Compact log of all gate results."""
        return " | ".join(
            f"G{g.gate_number}:{'✅' if g.passed else '❌'}"
            for g in self.gate_results
        )


# ════════════════════════════════════════════════════════════════
# SECTION 2: DIRECTION RESOLVER
# ════════════════════════════════════════════════════════════════

def resolve_direction(
    rsi_15m: Optional[float],
    vwap_info: Optional[dict],
    nifty_ltp: float,
) -> Optional[str]:
    """
    Determine trade direction (CE/PE) from VWAP + RSI.
    Called before gate checks to set context.
    
    Logic:
        CE: price above VWAP AND RSI indicates bullish territory (40–70)
        PE: price below VWAP AND RSI indicates bearish territory (30–60)
        None: conflicting signals → no trade
    
    Returns: 'CE', 'PE', or None
    """
    if not vwap_info or rsi_15m is None:
        return None

    above_vwap = vwap_info["side"] == "ABOVE"
    below_vwap = vwap_info["side"] == "BELOW"
    dist = vwap_info["abs_distance"]

    # Direction requires BOTH VWAP side AND RSI agreement
    if above_vwap and dist >= VWAP_MIN_DISTANCE and 40 <= rsi_15m <= 75:
        direction = "CE"
    elif below_vwap and dist >= VWAP_MIN_DISTANCE and 25 <= rsi_15m <= 60:
        direction = "PE"
    else:
        direction = None

    logger.info(
        f"Direction resolved: {direction} "
        f"(LTP={nifty_ltp}, VWAP={vwap_info['vwap']}, "
        f"dist={dist:.1f}, RSI_15m={rsi_15m:.1f})"
    )
    return direction


# ════════════════════════════════════════════════════════════════
# SECTION 3: INDIVIDUAL GATE FUNCTIONS
# ════════════════════════════════════════════════════════════════

# ── Gate 1: Time Window ─────────────────────────────────────────

def gate_1_time_window(current_time: datetime = None) -> GateResult:
    """
    Gate 1: Check if current time is within trade window.
    Trade window: 9:45 AM – 1:30 PM IST.
    Bot does NOT trade before 9:45 AM (ORB building period).
    Hard exit at 1:30 PM enforced in main.py regardless.
    """
    if current_time is None:
        current_time = datetime.now()

    current_t = current_time.time()
    start = TRADE_START_TIME   # 09:45:00
    end = TRADE_END_TIME       # 13:30:00

    in_window = start <= current_t <= end

    if in_window:
        reason = (
            f"Time {current_t.strftime('%H:%M:%S')} is within "
            f"trade window ({start.strftime('%H:%M')}–{end.strftime('%H:%M')})"
        )
    elif current_t < start:
        mins_left = int(
            (datetime.combine(current_time.date(), start) - current_time).total_seconds() / 60
        )
        reason = (
            f"Too early: {current_t.strftime('%H:%M:%S')} "
            f"(trade window opens in {mins_left} min at {start.strftime('%H:%M')})"
        )
    else:
        reason = (
            f"Trade window CLOSED at {end.strftime('%H:%M')}. "
            f"Current: {current_t.strftime('%H:%M:%S')}"
        )

    return GateResult(
        gate_number=1,
        gate_name="Time Window",
        passed=in_window,
        reason=reason,
        value=current_t.strftime("%H:%M:%S"),
        threshold=f"{start.strftime('%H:%M')}–{end.strftime('%H:%M')}",
    )


# ── Gate 2: Direction + VWAP ────────────────────────────────────

def gate_2_vwap_direction(
    candles_15m: List[dict],
    nifty_ltp: float,
    direction: str,
) -> GateResult:
    """
    Gate 2: Nifty must be clearly on ONE side of VWAP.
    Minimum 10 pts (VWAP_MIN_DISTANCE) away.
    Direction must match the proposed CE/PE trade.
    
    15-min candles → VWAP is cumulative from 9:15 AM.
    """
    if not candles_15m:
        return GateResult(
            gate_number=2,
            gate_name="Direction + VWAP",
            passed=False,
            reason="No 15-min candle data available",
        )

    vwap_info = get_vwap_distance(candles_15m, nifty_ltp)
    if not vwap_info:
        return GateResult(
            gate_number=2,
            gate_name="Direction + VWAP",
            passed=False,
            reason="VWAP computation failed",
        )

    dist = vwap_info["abs_distance"]
    side = vwap_info["side"]
    vwap = vwap_info["vwap"]

    # Check direction alignment
    direction_match = (
        (direction == "CE" and side == "ABOVE") or
        (direction == "PE" and side == "BELOW")
    )

    # Check minimum distance
    dist_ok = dist >= VWAP_MIN_DISTANCE

    passed = direction_match and dist_ok

    if passed:
        reason = (
            f"Nifty {nifty_ltp:.1f} is {dist:.1f} pts "
            f"{'above' if side == 'ABOVE' else 'below'} "
            f"VWAP {vwap:.1f} → confirms {direction}"
        )
    elif not direction_match:
        reason = (
            f"VWAP direction mismatch: price is {side} VWAP "
            f"but trade is {direction}. "
            f"(LTP={nifty_ltp:.1f}, VWAP={vwap:.1f})"
        )
    else:
        reason = (
            f"Price too close to VWAP: {dist:.1f} pts "
            f"(need ≥ {VWAP_MIN_DISTANCE} pts). "
            f"(LTP={nifty_ltp:.1f}, VWAP={vwap:.1f})"
        )

    return GateResult(
        gate_number=2,
        gate_name="Direction + VWAP",
        passed=passed,
        reason=reason,
        value={"distance": dist, "side": side, "vwap": vwap},
        threshold=VWAP_MIN_DISTANCE,
        data=vwap_info,
    )


# ── Gate 3: Max Pain Distance ───────────────────────────────────

def gate_3_max_pain(
    nifty_ltp: float,
    max_pain: Optional[float],
    direction: str,
) -> GateResult:
    """
    Gate 3: Nifty must be 150+ pts away from Max Pain.
    If price is near Max Pain, it means option writers are
    successfully pinning the price → premium decay trap.
    
    Also checks directional alignment:
    CE: price must be ABOVE max pain (not being pinned down)
    PE: price must be BELOW max pain (not being pinned up)
    """
    if max_pain is None:
        return GateResult(
            gate_number=3,
            gate_name="Max Pain Distance",
            passed=False,
            reason="Max Pain data unavailable",
        )

    distance = abs(nifty_ltp - max_pain)
    dist_ok = distance >= MAX_PAIN_MIN_DISTANCE

    # Directional alignment
    direction_ok = (
        (direction == "CE" and nifty_ltp > max_pain) or
        (direction == "PE" and nifty_ltp < max_pain)
    )

    passed = dist_ok and direction_ok

    if passed:
        side_str = "above" if nifty_ltp > max_pain else "below"
        reason = (
            f"Nifty {nifty_ltp:.1f} is {distance:.1f} pts "
            f"{side_str} Max Pain {max_pain:.1f} → "
            f"safe distance for {direction}"
        )
    elif not dist_ok:
        reason = (
            f"Too close to Max Pain: {distance:.1f} pts "
            f"(need ≥ {MAX_PAIN_MIN_DISTANCE} pts). "
            f"Price={nifty_ltp:.1f}, Max Pain={max_pain:.1f}. "
            f"Risk of pin."
        )
    else:
        side_str = "above" if nifty_ltp > max_pain else "below"
        reason = (
            f"Direction conflict: price {side_str} Max Pain "
            f"but trade is {direction}. "
            f"Price={nifty_ltp:.1f}, Max Pain={max_pain:.1f}"
        )

    return GateResult(
        gate_number=3,
        gate_name="Max Pain Distance",
        passed=passed,
        reason=reason,
        value=distance,
        threshold=MAX_PAIN_MIN_DISTANCE,
        data={"nifty_ltp": nifty_ltp, "max_pain": max_pain, "distance": distance},
    )


# ── Gate 4: PCR ─────────────────────────────────────────────────

def gate_4_pcr(
    pcr: Optional[float],
    direction: str,
) -> GateResult:
    """
    Gate 4: Put-Call Ratio must confirm direction.
    CE: PCR > 1.1 (more put OI → market bearish hedging → bullish for price)
    PE: PCR < 0.9 (more call OI → market bullish exposure → bearish for price)
    PCR 0.9–1.1 = neutral zone → no trade
    """
    if pcr is None:
        return GateResult(
            gate_number=4,
            gate_name="PCR",
            passed=False,
            reason="PCR data unavailable",
        )

    if direction == "CE":
        passed = pcr > PCR_BULLISH_MIN
        if passed:
            reason = (
                f"PCR {pcr:.3f} > {PCR_BULLISH_MIN} → "
                f"put-heavy (bullish confirmation for CE)"
            )
        else:
            reason = (
                f"PCR {pcr:.3f} ≤ {PCR_BULLISH_MIN} → "
                f"not enough put OI to confirm bullish bias. "
                f"(Need PCR > {PCR_BULLISH_MIN} for CE)"
            )
    elif direction == "PE":
        passed = pcr < PCR_BEARISH_MAX
        if passed:
            reason = (
                f"PCR {pcr:.3f} < {PCR_BEARISH_MAX} → "
                f"call-heavy (bearish confirmation for PE)"
            )
        else:
            reason = (
                f"PCR {pcr:.3f} ≥ {PCR_BEARISH_MAX} → "
                f"not enough call OI to confirm bearish bias. "
                f"(Need PCR < {PCR_BEARISH_MAX} for PE)"
            )
    else:
        passed = False
        reason = f"Unknown direction: {direction}"

    return GateResult(
        gate_number=4,
        gate_name="PCR",
        passed=passed,
        reason=reason,
        value=pcr,
        threshold=(
            f"> {PCR_BULLISH_MIN}" if direction == "CE"
            else f"< {PCR_BEARISH_MAX}"
        ),
    )


# ── Gate 5: Change in OI ────────────────────────────────────────

def gate_5_change_oi(
    change_oi_data: Optional[dict],
    option_chain: Optional[List[dict]],
    atm_strike: int,
    direction: str,
) -> GateResult:
    """
    Gate 5: Change in OI must confirm direction.
    - No wall being aggressively built in trade direction
    - Support/resistance being added on opposite side
    - No divergence (opposing ΔOI overpowering directional ΔOI)
    
    Uses dedicated Change OI API (primary) or falls back to
    computing from option chain prev_oi vs oi fields.
    """
    # Prefer dedicated Change OI API data
    coi_data = change_oi_data

    # Fallback: build from option chain if dedicated API data missing
    if not coi_data and option_chain:
        logger.warning("Gate 5: Using option chain fallback for Change OI")
        strikes_list = []
        for s in option_chain:
            call_doi = s.get("call", {}).get("change_oi", 0)
            put_doi = s.get("put", {}).get("change_oi", 0)
            strikes_list.append({
                "strike_price": s["strike_price"],
                "call_change_oi": call_doi,
                "put_change_oi": put_doi,
            })
        total_call_doi = sum(
            s["call_change_oi"] for s in strikes_list
        )
        total_put_doi = sum(
            s["put_change_oi"] for s in strikes_list
        )
        coi_data = {
            "total_call_change_oi": total_call_doi,
            "total_put_change_oi": total_put_doi,
            "strikes": strikes_list,
        }

    if not coi_data:
        return GateResult(
            gate_number=5,
            gate_name="Change in OI",
            passed=False,
            reason="Change in OI data unavailable (API and fallback both failed)",
        )

    analysis = analyze_change_oi(
        change_oi_data=coi_data,
        atm_strike=atm_strike,
        direction=direction,
        strikes_to_check=OI_STRIKES_TO_CHECK,
        wall_threshold=OI_WALL_THRESHOLD_LOTS,
        step=50,
    )

    if not analysis:
        return GateResult(
            gate_number=5,
            gate_name="Change in OI",
            passed=False,
            reason="Change in OI analysis failed — insufficient strike data",
        )

    passed = analysis["pass"]

    if passed:
        reason = (
            f"ΔOI clear: no wall building, support adding, no divergence. "
            f"OTM_call_ΔOI={analysis['otm_call_delta_oi']}, "
            f"OTM_put_ΔOI={analysis['otm_put_delta_oi']}"
        )
    elif analysis["wall_building"]:
        walls = ", ".join(
            str(w.get("strike")) for w in analysis["wall_strikes"]
        )
        reason = (
            f"{'Call' if direction == 'CE' else 'Put'} wall building at "
            f"strike(s) {walls} → resistance ahead, do not trade {direction}. "
            f"ΔOI={analysis['otm_call_delta_oi'] if direction == 'CE' else analysis['otm_put_delta_oi']}"
        )
    elif not analysis["support_adding"]:
        reason = (
            f"No {'put' if direction == 'CE' else 'call'} writing on opposite side → "
            f"no floor support. Market makers not defending. "
            f"OTM_{'put' if direction == 'CE' else 'call'}_ΔOI="
            f"{analysis['otm_put_delta_oi'] if direction == 'CE' else analysis['otm_call_delta_oi']}"
        )
    elif analysis["divergence"]:
        reason = (
            f"ΔOI divergence: opposing side OI > directional OI → "
            f"smart money fading the move. "
            f"OTM_call_ΔOI={analysis['otm_call_delta_oi']}, "
            f"OTM_put_ΔOI={analysis['otm_put_delta_oi']}"
        )
    else:
        reason = f"Change OI check failed: {analysis['details']}"

    return GateResult(
        gate_number=5,
        gate_name="Change in OI",
        passed=passed,
        reason=reason,
        value={
            "otm_call_doi": analysis["otm_call_delta_oi"],
            "otm_put_doi": analysis["otm_put_delta_oi"],
        },
        threshold=f"No wall > {OI_WALL_THRESHOLD_LOTS} lots",
        data=analysis,
    )


# ── Gate 6: India VIX ───────────────────────────────────────────

def gate_6_india_vix(vix: Optional[float]) -> GateResult:
    """
    Gate 6: India VIX must be between 11–17.
    
    - VIX < 11: Too low → complacency → options too cheap,
      premiums will not move enough to cover costs.
    - VIX > 17: Too high → excessive volatility → premiums
      overpriced, SLs hit too easily, gamma risk extreme.
    - VIX 11–17: Sweet spot for option buying on expiry day.
    """
    if vix is None:
        return GateResult(
            gate_number=6,
            gate_name="India VIX",
            passed=False,
            reason="India VIX data unavailable",
        )

    passed = VIX_MIN <= vix <= VIX_MAX

    if passed:
        reason = (
            f"VIX {vix:.2f} is in sweet spot "
            f"({VIX_MIN}–{VIX_MAX}) → option buying viable"
        )
    elif vix < VIX_MIN:
        reason = (
            f"VIX {vix:.2f} < {VIX_MIN} → too low, market too calm, "
            f"premiums will not move enough to cover costs"
        )
    else:
        reason = (
            f"VIX {vix:.2f} > {VIX_MAX} → too high, extreme volatility, "
            f"SL will be hit by noise. Avoid buying options."
        )

    return GateResult(
        gate_number=6,
        gate_name="India VIX",
        passed=passed,
        reason=reason,
        value=vix,
        threshold=f"{VIX_MIN}–{VIX_MAX}",
    )


# ── Gate 7: Premium Filter ──────────────────────────────────────

def gate_7_premium(
    option_chain: Optional[List[dict]],
    strike: int,
    direction: str,
) -> GateResult:
    """
    Gate 7: Option premium must be between ₹40–₹400.
    
    - Premium < ₹40: Too cheap → delta too low, gamma risk,
      bid-ask spread is a huge % of premium.
    - Premium > ₹400: Too expensive → needs large move to profit,
      capital at risk is too high for ₹10k account.
    
    Checks the LTP of the specific strike being targeted.
    """
    if not option_chain:
        return GateResult(
            gate_number=7,
            gate_name="Premium Filter",
            passed=False,
            reason="Option chain data unavailable",
        )

    # Find the specific strike in the chain
    side = "call" if direction == "CE" else "put"
    premium = None
    for s in option_chain:
        if s["strike_price"] == strike:
            premium = s.get(side, {}).get("ltp", 0.0)
            break

    if premium is None:
        return GateResult(
            gate_number=7,
            gate_name="Premium Filter",
            passed=False,
            reason=f"Strike {strike} {direction} not found in option chain",
        )

    if premium == 0:
        return GateResult(
            gate_number=7,
            gate_name="Premium Filter",
            passed=False,
            reason=f"Strike {strike} {direction} LTP is 0 — illiquid or no data",
        )

    passed = PREMIUM_MIN <= premium <= PREMIUM_MAX

    if passed:
        reason = (
            f"{direction} {strike} premium ₹{premium:.2f} is within "
            f"₹{PREMIUM_MIN}–₹{PREMIUM_MAX} → valid for buying"
        )
    elif premium < PREMIUM_MIN:
        reason = (
            f"{direction} {strike} premium ₹{premium:.2f} < ₹{PREMIUM_MIN} → "
            f"too cheap, high gamma risk, wide spread %"
        )
    else:
        reason = (
            f"{direction} {strike} premium ₹{premium:.2f} > ₹{PREMIUM_MAX} → "
            f"too expensive for ₹10k capital base"
        )

    return GateResult(
        gate_number=7,
        gate_name="Premium Filter",
        passed=passed,
        reason=reason,
        value=premium,
        threshold=f"₹{PREMIUM_MIN}–₹{PREMIUM_MAX}",
        data={"strike": strike, "direction": direction, "premium": premium},
    )


# ── Gate 8: S&R Breakout ────────────────────────────────────────

def gate_8_sr_breakout(
    candles_15m: List[dict],
    candles_5m: List[dict],
    direction: str,
) -> GateResult:
    """
    Gate 8: Price must be breaking through a confirmed S&R level.
    
    - S&R levels from 15-min candles (swing highs/lows)
    - Breakout confirmation from 5-min candle close
    - Minimum 15 pts beyond the level (SR_BREAKOUT_MIN_PTS)
    - Direction must match: CE needs ABOVE_RESISTANCE, PE needs BELOW_SUPPORT
    
    This prevents buying into the middle of a range.
    """
    if not candles_15m or not candles_5m:
        return GateResult(
            gate_number=8,
            gate_name="S&R Breakout",
            passed=False,
            reason="Candle data unavailable (15m or 5m)",
        )

    breakout = detect_breakout(candles_15m, candles_5m, SR_BREAKOUT_MIN_PTS)

    if not breakout:
        return GateResult(
            gate_number=8,
            gate_name="S&R Breakout",
            passed=False,
            reason="Breakout detection failed",
        )

    if not breakout["breakout"]:
        reason = (
            f"No breakout detected — price is ranging. "
            f"Waiting for ≥ {SR_BREAKOUT_MIN_PTS} pt break of S&R level."
        )
        return GateResult(
            gate_number=8,
            gate_name="S&R Breakout",
            passed=False,
            reason=reason,
            data=breakout,
        )

    # Check direction alignment
    breakout_dir = breakout["direction"]
    direction_match = (
        (direction == "CE" and breakout_dir == "ABOVE_RESISTANCE") or
        (direction == "PE" and breakout_dir == "BELOW_SUPPORT")
    )

    if direction_match:
        reason = (
            f"{'Resistance' if direction == 'CE' else 'Support'} breakout confirmed: "
            f"close {breakout['close']:.1f} broke "
            f"{'above' if direction == 'CE' else 'below'} "
            f"level {breakout['level']:.1f} by {breakout['margin']:.1f} pts "
            f"(≥ {SR_BREAKOUT_MIN_PTS} pts required)"
        )
        passed = True
    else:
        reason = (
            f"Breakout direction mismatch: got {breakout_dir} "
            f"but trade is {direction}. "
            f"Level={breakout['level']:.1f}, close={breakout['close']:.1f}"
        )
        passed = False

    return GateResult(
        gate_number=8,
        gate_name="S&R Breakout",
        passed=passed,
        reason=reason,
        value=breakout["margin"],
        threshold=SR_BREAKOUT_MIN_PTS,
        data=breakout,
    )


# ── Gate 9: Option Greeks ───────────────────────────────────────

def gate_9_greeks(
    option_chain: Optional[List[dict]],
    strike: int,
    direction: str,
) -> GateResult:
    """
    Gate 9: Option greeks must confirm viability.
    
    Delta ≥ 0.35 (DELTA_MIN):
        - Ensures option moves meaningfully with Nifty
        - ITM + 1 strike on expiry day should have delta 0.5–0.7
        - Below 0.35 = option barely moves, Theta kills it faster
    
    Theta > -0.05 (THETA_MIN) per rupee of premium:
        - Theta must not be eating too much per hour
        - On expiry day, Theta is highest — accept only if still manageable
        - Theta -0.05 means -₹0.05/minute decay = ₹3/hour on ₹1 premium
    
    Note: Theta from Upstox is daily value. We check: abs(theta) ≤ 0.05.
    """
    if not option_chain:
        return GateResult(
            gate_number=9,
            gate_name="Greeks",
            passed=False,
            reason="Option chain data unavailable",
        )

    side = "call" if direction == "CE" else "put"
    strike_data = None
    for s in option_chain:
        if s["strike_price"] == strike:
            strike_data = s.get(side, {})
            break

    if not strike_data:
        return GateResult(
            gate_number=9,
            gate_name="Greeks",
            passed=False,
            reason=f"Strike {strike} {direction} not found in option chain",
        )

    delta = strike_data.get("delta", 0.0) or 0.0
    theta = strike_data.get("theta", 0.0) or 0.0

    # For puts, delta is negative — take abs for comparison
    effective_delta = abs(delta)
    # Theta is typically negative — check abs doesn't exceed threshold
    theta_ok = abs(theta) <= abs(THETA_MIN)
    delta_ok = effective_delta >= DELTA_MIN

    passed = delta_ok and theta_ok

    if passed:
        reason = (
            f"Greeks OK: Δ={delta:.3f} (≥{DELTA_MIN}), "
            f"Θ={theta:.4f} (abs ≤ {abs(THETA_MIN)})"
        )
    elif not delta_ok:
        reason = (
            f"Delta too low: Δ={delta:.3f} < {DELTA_MIN} → "
            f"option won't move enough with Nifty"
        )
    else:
        reason = (
            f"Theta too high: Θ={theta:.4f}, abs={abs(theta):.4f} > {abs(THETA_MIN)} → "
            f"time decay too aggressive on expiry day"
        )

    return GateResult(
        gate_number=9,
        gate_name="Greeks",
        passed=passed,
        reason=reason,
        value={"delta": delta, "theta": theta},
        threshold={"delta_min": DELTA_MIN, "theta_min": THETA_MIN},
        data={"strike": strike, "direction": direction,
              "delta": delta, "theta": theta,
              "iv": strike_data.get("iv", 0.0)},
    )


# ── Gate 10: Volume Spike ───────────────────────────────────────

def gate_10_volume_spike(candles_5m: List[dict]) -> GateResult:
    """
    Gate 10: Latest 5-min candle must show volume spike.
    Volume ≥ 1.5× average of last 10 candles.
    
    Confirms that the breakout (Gate 8) has real participation.
    Low volume breakout = likely fake, will reverse.
    """
    if not candles_5m:
        return GateResult(
            gate_number=10,
            gate_name="Volume Spike",
            passed=False,
            reason="5-min candle data unavailable",
        )

    result = detect_volume_spike(
        candles_5m,
        lookback=VOLUME_SPIKE_LOOKBACK,
        threshold=VOLUME_SPIKE_THRESHOLD,
    )

    if not result:
        return GateResult(
            gate_number=10,
            gate_name="Volume Spike",
            passed=False,
            reason=(
                f"Insufficient candles for volume spike check "
                f"(need ≥ {VOLUME_SPIKE_LOOKBACK + 1} candles)"
            ),
        )

    if result["spike"]:
        reason = (
            f"Volume spike confirmed: {result['current_volume']:,} vs "
            f"avg {result['avg_volume']:,.0f} "
            f"(ratio {result['ratio']:.2f}x ≥ {VOLUME_SPIKE_THRESHOLD}x)"
        )
    else:
        reason = (
            f"No volume spike: {result['current_volume']:,} vs "
            f"avg {result['avg_volume']:,.0f} "
            f"(ratio {result['ratio']:.2f}x < {VOLUME_SPIKE_THRESHOLD}x) → "
            f"breakout has no volume support"
        )

    return GateResult(
        gate_number=10,
        gate_name="Volume Spike",
        passed=result["spike"],
        reason=reason,
        value=result["ratio"],
        threshold=VOLUME_SPIKE_THRESHOLD,
        data=result,
    )


# ── Gate 11: RSI ────────────────────────────────────────────────

def gate_11_rsi(
    candles_15m: List[dict],
    candles_5m: List[dict],
    direction: str,
) -> GateResult:
    """
    Gate 11: RSI must confirm direction on BOTH timeframes.
    
    15-min RSI: Trend confirmation
        CE: 48–70 (rising momentum, not overbought)
        PE: 30–52 (falling momentum, not oversold)
    
    5-min RSI: Entry trigger — crossing the threshold
        CE: RSI crossing ABOVE 55 (momentum building)
        PE: RSI crossing BELOW 45 (momentum falling)
    
    Avoid extremes:
        CE: RSI > 75 = overbought → reversal risk
        PE: RSI < 25 = oversold → bounce risk
    """
    if not candles_15m or not candles_5m:
        return GateResult(
            gate_number=11,
            gate_name="RSI",
            passed=False,
            reason="Candle data unavailable (15m or 5m)",
        )

    rsi_15m = get_latest_rsi(candles_15m)
    rsi_5m = get_latest_rsi(candles_5m)

    if rsi_15m is None or rsi_5m is None:
        return GateResult(
            gate_number=11,
            gate_name="RSI",
            passed=False,
            reason=(
                f"RSI computation failed: "
                f"RSI_15m={'N/A' if rsi_15m is None else rsi_15m:.1f}, "
                f"RSI_5m={'N/A' if rsi_5m is None else rsi_5m:.1f}"
            ),
        )

    if direction == "CE":
        # 15-min trend: bullish zone, not overbought
        trend_ok = 48 <= rsi_15m <= RSI_OVERBOUGHT
        # 5-min trigger: crossing above 55 or already above, not extreme
        trigger_ok = rsi_5m >= RSI_CE_THRESHOLD and rsi_5m <= RSI_OVERBOUGHT
        # Check actual crossover for stronger signal
        crossover = detect_rsi_crossover(candles_5m, RSI_CE_THRESHOLD, "above")

        passed = trend_ok and trigger_ok

        if passed:
            reason = (
                f"RSI confirmed CE: 15m={rsi_15m:.1f} (trend zone 48–75), "
                f"5m={rsi_5m:.1f} (above {RSI_CE_THRESHOLD})"
                f"{', crossover detected ✓' if crossover else ''}"
            )
        elif not trend_ok:
            if rsi_15m > RSI_OVERBOUGHT:
                reason = (
                    f"15m RSI {rsi_15m:.1f} > {RSI_OVERBOUGHT} → overbought, "
                    f"reversal risk. Do not buy CE."
                )
            else:
                reason = (
                    f"15m RSI {rsi_15m:.1f} not in bullish zone (48–{RSI_OVERBOUGHT}) → "
                    f"no upward momentum confirmed"
                )
        else:
            reason = (
                f"5m RSI {rsi_5m:.1f} < {RSI_CE_THRESHOLD} → "
                f"entry trigger not activated. Wait for RSI to cross {RSI_CE_THRESHOLD}."
            )

    else:  # PE
        # 15-min trend: bearish zone, not oversold
        trend_ok = RSI_OVERSOLD <= rsi_15m <= 52
        # 5-min trigger: at or below 45, not extreme
        trigger_ok = rsi_5m <= RSI_PE_THRESHOLD and rsi_5m >= RSI_OVERSOLD
        # Check actual crossover
        crossover = detect_rsi_crossover(candles_5m, RSI_PE_THRESHOLD, "below")

        passed = trend_ok and trigger_ok

        if passed:
            reason = (
                f"RSI confirmed PE: 15m={rsi_15m:.1f} (trend zone 25–52), "
                f"5m={rsi_5m:.1f} (below {RSI_PE_THRESHOLD})"
                f"{', crossover detected ✓' if crossover else ''}"
            )
        elif not trend_ok:
            if rsi_15m < RSI_OVERSOLD:
                reason = (
                    f"15m RSI {rsi_15m:.1f} < {RSI_OVERSOLD} → oversold, "
                    f"bounce risk. Do not buy PE."
                )
            else:
                reason = (
                    f"15m RSI {rsi_15m:.1f} not in bearish zone ({RSI_OVERSOLD}–52) → "
                    f"no downward momentum confirmed"
                )
        else:
            reason = (
                f"5m RSI {rsi_5m:.1f} > {RSI_PE_THRESHOLD} → "
                f"entry trigger not activated. Wait for RSI to cross below {RSI_PE_THRESHOLD}."
            )

    return GateResult(
        gate_number=11,
        gate_name="RSI",
        passed=passed,
        reason=reason,
        value={"rsi_15m": rsi_15m, "rsi_5m": rsi_5m},
        threshold={
            "ce": f"15m 48–75, 5m ≥ {RSI_CE_THRESHOLD}",
            "pe": f"15m 25–52, 5m ≤ {RSI_PE_THRESHOLD}",
        },
        data={
            "rsi_15m": rsi_15m,
            "rsi_5m": rsi_5m,
            "crossover": crossover if direction in ("CE", "PE") else False,
        },
    )


# ── Gate 12: Order Book Depth ───────────────────────────────────

def gate_12_order_book(
    futures_depth: Optional[dict],
    option_depth: Optional[dict],
    direction: str,
) -> GateResult:
    """
    Gate 12: 5-level order book confirms direction + execution is clean.
    LAST gate — most real-time, final GO/NO-GO.
    
    Two components:
    
    A. Directional Imbalance (Nifty Futures depth):
       CE: Total bid qty / ask qty ≥ 1.3
       PE: Total bid qty / ask qty ≤ 0.7
    
    B. Execution Quality (Option Strike depth):
       - Bid-ask spread ≤ ₹5
       - Impact cost ≤ ₹3 (simulated fill for 1 lot = 65 units)
       - Exit liquidity ≥ 2× order qty
    
    Both A and B must pass.
    """
    sub_results = []
    all_pass = True

    # ── Component A: Directional Imbalance ──────────────────
    if not futures_depth:
        a_pass = False
        a_reason = "Futures order book data unavailable (WebSocket not ready?)"
    else:
        imbalance = analyze_order_book(
            futures_depth,
            direction,
            BID_ASK_IMBALANCE_CE_MIN,
            BID_ASK_IMBALANCE_PE_MAX,
        )
        if not imbalance:
            a_pass = False
            a_reason = "Order book analysis failed"
        elif imbalance["confirms_direction"]:
            a_pass = True
            a_reason = (
                f"Futures book imbalance {imbalance['imbalance_ratio']:.2f} "
                f"confirms {direction} "
                f"(bid={futures_depth.get('total_bid_qty', 0):,}, "
                f"ask={futures_depth.get('total_ask_qty', 0):,})"
            )
        else:
            a_pass = False
            a_reason = (
                f"Futures book imbalance {imbalance['imbalance_ratio']:.2f} "
                f"does NOT confirm {direction} "
                f"(need {'≥' if direction == 'CE' else '≤'} "
                f"{BID_ASK_IMBALANCE_CE_MIN if direction == 'CE' else BID_ASK_IMBALANCE_PE_MAX}). "
                f"Order flow contradicts trade direction."
            )

    sub_results.append(("Directional Imbalance", a_pass, a_reason))
    if not a_pass:
        all_pass = False

    # ── Component B: Execution Quality ──────────────────────
    if not option_depth:
        b_pass = False
        b_reason = "Option order book data unavailable"
        sub_results.append(("Execution Quality", b_pass, b_reason))
        all_pass = False
    else:
        bids = option_depth.get("bids", [])
        asks = option_depth.get("asks", [])

        if not bids or not asks:
            b_pass = False
            b_reason = "Empty bids or asks in option book"
        else:
            best_bid = bids[0]["price"]
            best_ask = asks[0]["price"]
            spread = round(best_ask - best_bid, 2)
            spread_ok = spread <= MAX_BID_ASK_SPREAD

            # Impact cost: simulate filling LOT_SIZE from ask side
            remaining = LOT_SIZE
            total_cost = 0.0
            for ask in asks:
                fill = min(remaining, ask["qty"])
                total_cost += fill * ask["price"]
                remaining -= fill
                if remaining <= 0:
                    break

            if remaining > 0:
                impact_cost = 999.0
                impact_ok = False
            else:
                weighted_avg = total_cost / LOT_SIZE
                impact_cost = round(weighted_avg - best_ask, 2)
                impact_ok = impact_cost <= MAX_IMPACT_COST

            # Exit liquidity
            exit_liq = option_depth.get("total_bid_qty", 0)
            exit_ok = exit_liq >= LOT_SIZE * MIN_BID_DEPTH_MULTIPLIER

            b_pass = spread_ok and impact_ok and exit_ok

            if b_pass:
                b_reason = (
                    f"Execution clean: spread=₹{spread} "
                    f"(≤₹{MAX_BID_ASK_SPREAD}), "
                    f"impact=₹{impact_cost:.2f} "
                    f"(≤₹{MAX_IMPACT_COST}), "
                    f"exit_liq={exit_liq} lots (≥{LOT_SIZE * MIN_BID_DEPTH_MULTIPLIER:.0f})"
                )
            else:
                issues = []
                if not spread_ok:
                    issues.append(
                        f"spread ₹{spread} > ₹{MAX_BID_ASK_SPREAD}"
                    )
                if not impact_ok:
                    issues.append(
                        f"impact ₹{impact_cost:.2f} > ₹{MAX_IMPACT_COST}"
                    )
                if not exit_ok:
                    issues.append(
                        f"exit_liq {exit_liq} < {LOT_SIZE * MIN_BID_DEPTH_MULTIPLIER:.0f}"
                    )
                b_reason = f"Execution issues: {'; '.join(issues)}"

        sub_results.append(("Execution Quality", b_pass, b_reason))
        if not b_pass:
            all_pass = False

    # Build combined reason
    reason_parts = []
    for name, ok, msg in sub_results:
        status = "✅" if ok else "❌"
        reason_parts.append(f"{status} {name}: {msg}")
    combined_reason = " | ".join(reason_parts)

    return GateResult(
        gate_number=12,
        gate_name="Order Book (5L)",
        passed=all_pass,
        reason=combined_reason,
        threshold={
            "imbalance_ce": f"≥ {BID_ASK_IMBALANCE_CE_MIN}",
            "imbalance_pe": f"≤ {BID_ASK_IMBALANCE_PE_MAX}",
            "spread": f"≤ ₹{MAX_BID_ASK_SPREAD}",
            "impact": f"≤ ₹{MAX_IMPACT_COST}",
        },
        data={"sub_results": sub_results},
    )


# ════════════════════════════════════════════════════════════════
# SECTION 4: RUN ALL GATES (Main Entry Point)
# ════════════════════════════════════════════════════════════════

def run_all_gates(
    # Time
    current_time: datetime = None,
    # Market data
    nifty_ltp: float = 0.0,
    vix: Optional[float] = None,
    pcr: Optional[float] = None,
    max_pain: Optional[float] = None,
    # Option chain
    option_chain: Optional[List[dict]] = None,
    change_oi_data: Optional[dict] = None,
    # Candles
    candles_15m: Optional[List[dict]] = None,
    candles_5m: Optional[List[dict]] = None,
    # Order book (from WebSocket)
    futures_depth: Optional[dict] = None,
    option_depth: Optional[dict] = None,
) -> GateCheckResult:
    """
    Run all 12 gates in sequence. Short-circuit on first failure.
    
    CALL ORDER is intentional:
      1  → Time (cheapest, most likely to fail early morning)
      2  → VWAP Direction (also sets direction context)
      3  → Max Pain (option chain data)
      4  → PCR (option chain data, same call)
      5  → Change in OI (deeper option chain check)
      6  → VIX (single LTP call)
      7  → Premium (option chain, already fetched)
      8  → S&R Breakout (candle computation)
      9  → Greeks (option chain, already fetched)
      10 → Volume Spike (5-min candle computation)
      11 → RSI (candle computation, most complex)
      12 → Order Book (live WebSocket, most real-time — LAST)
    
    Args:
        (all data pre-fetched by main.py loop, passed in here)
    
    Returns:
        GateCheckResult with full detail on all gates.
    """
    if current_time is None:
        current_time = datetime.now()

    gate_results = []
    direction = None
    atm_strike = None

    # ── Helper: compute ATM strike ───────────────────────────
    if nifty_ltp > 0:
        atm_strike = int(round(nifty_ltp / 50) * 50)
        # ITM strike for the trade
        # (determined after direction is confirmed in Gate 2)

    logger.info(
        f"=== GATE CHECK START === "
        f"LTP={nifty_ltp}, ATM={atm_strike}, "
        f"VIX={vix}, PCR={pcr}, MaxPain={max_pain}, "
        f"Time={current_time.strftime('%H:%M:%S')}"
    )

    # ────────────────────────────────────────────────────────
    # GATE 1: Time Window
    # ────────────────────────────────────────────────────────
    g1 = gate_1_time_window(current_time)
    gate_results.append(g1)
    logger.info(str(g1))

    if not g1.passed:
        return _build_result(False, None, gate_results, g1)

    # ────────────────────────────────────────────────────────
    # GATE 2: Direction + VWAP
    # (also resolves direction for all subsequent gates)
    # ────────────────────────────────────────────────────────
    # Resolve direction first
    rsi_15m_val = get_latest_rsi(candles_15m) if candles_15m else None
    vwap_info_val = get_vwap_distance(candles_15m, nifty_ltp) if candles_15m else None
    direction = resolve_direction(rsi_15m_val, vwap_info_val, nifty_ltp)

    if direction is None:
        g2 = GateResult(
            gate_number=2,
            gate_name="Direction + VWAP",
            passed=False,
            reason=(
                f"Direction unresolved: VWAP and RSI signals conflict. "
                f"RSI_15m={rsi_15m_val:.1f if rsi_15m_val else 'N/A'}, "
                f"VWAP_side={vwap_info_val['side'] if vwap_info_val else 'N/A'}, "
                f"dist={vwap_info_val['abs_distance']:.1f if vwap_info_val else 'N/A'} pts. "
                f"Market is directionless — no trade."
            ),
        )
        gate_results.append(g2)
        logger.info(str(g2))
        return _build_result(False, None, gate_results, g2)

    g2 = gate_2_vwap_direction(candles_15m, nifty_ltp, direction)
    gate_results.append(g2)
    logger.info(str(g2))

    if not g2.passed:
        return _build_result(False, direction, gate_results, g2)

    # Determine ITM strike based on confirmed direction
    if atm_strike is not None:
        itm_strike = atm_strike - 50 if direction == "CE" else atm_strike + 50
    else:
        itm_strike = None

    logger.info(
        f"Direction confirmed: {direction}, "
        f"ATM={atm_strike}, ITM_strike={itm_strike}"
    )

    # ────────────────────────────────────────────────────────
    # GATE 3: Max Pain
    # ────────────────────────────────────────────────────────
    g3 = gate_3_max_pain(nifty_ltp, max_pain, direction)
    gate_results.append(g3)
    logger.info(str(g3))

    if not g3.passed:
        return _build_result(False, direction, gate_results, g3)

    # ────────────────────────────────────────────────────────
    # GATE 4: PCR
    # ────────────────────────────────────────────────────────
    g4 = gate_4_pcr(pcr, direction)
    gate_results.append(g4)
    logger.info(str(g4))

    if not g4.passed:
        return _build_result(False, direction, gate_results, g4)

    # ────────────────────────────────────────────────────────
    # GATE 5: Change in OI
    # ────────────────────────────────────────────────────────
    if atm_strike is None:
        g5 = GateResult(
            gate_number=5,
            gate_name="Change in OI",
            passed=False,
            reason="ATM strike could not be determined (LTP missing)",
        )
    else:
        g5 = gate_5_change_oi(change_oi_data, option_chain, atm_strike, direction)

    gate_results.append(g5)
    logger.info(str(g5))

    if not g5.passed:
        return _build_result(False, direction, gate_results, g5)

    # ────────────────────────────────────────────────────────
    # GATE 6: India VIX
    # ────────────────────────────────────────────────────────
    g6 = gate_6_india_vix(vix)
    gate_results.append(g6)
    logger.info(str(g6))

    if not g6.passed:
        return _build_result(False, direction, gate_results, g6)

    # ────────────────────────────────────────────────────────
    # GATE 7: Premium Filter
    # (requires ITM strike determined from direction)
    # ────────────────────────────────────────────────────────
    if itm_strike is None:
        g7 = GateResult(
            gate_number=7,
            gate_name="Premium Filter",
            passed=False,
            reason="ITM strike could not be determined",
        )
    else:
        g7 = gate_7_premium(option_chain, itm_strike, direction)

    gate_results.append(g7)
    logger.info(str(g7))

    if not g7.passed:
        return _build_result(False, direction, gate_results, g7)

    # ────────────────────────────────────────────────────────
    # GATE 8: S&R Breakout
    # ────────────────────────────────────────────────────────
    g8 = gate_8_sr_breakout(candles_15m, candles_5m, direction)
    gate_results.append(g8)
    logger.info(str(g8))

    if not g8.passed:
        return _build_result(False, direction, gate_results, g8)

    # ────────────────────────────────────────────────────────
    # GATE 9: Greeks
    # ────────────────────────────────────────────────────────
    if itm_strike is None:
        g9 = GateResult(
            gate_number=9,
            gate_name="Greeks",
            passed=False,
            reason="ITM strike could not be determined",
        )
    else:
        g9 = gate_9_greeks(option_chain, itm_strike, direction)

    gate_results.append(g9)
    logger.info(str(g9))

    if not g9.passed:
        return _build_result(False, direction, gate_results, g9)

    # ────────────────────────────────────────────────────────
    # GATE 10: Volume Spike
    # ────────────────────────────────────────────────────────
    g10 = gate_10_volume_spike(candles_5m)
    gate_results.append(g10)
    logger.info(str(g10))

    if not g10.passed:
        return _build_result(False, direction, gate_results, g10)

    # ────────────────────────────────────────────────────────
    # GATE 11: RSI
    # ────────────────────────────────────────────────────────
    g11 = gate_11_rsi(candles_15m, candles_5m, direction)
    gate_results.append(g11)
    logger.info(str(g11))

    if not g11.passed:
        return _build_result(False, direction, gate_results, g11)

    # ────────────────────────────────────────────────────────
    # GATE 12: Order Book Depth (FINAL GO/NO-GO)
    # ────────────────────────────────────────────────────────
    g12 = gate_12_order_book(futures_depth, option_depth, direction)
    gate_results.append(g12)
    logger.info(str(g12))

    if not g12.passed:
        return _build_result(False, direction, gate_results, g12)

    # ────────────────────────────────────────────────────────
    # ALL 12 GATES PASSED
    # ────────────────────────────────────────────────────────
    logger.info(
        f"=== ALL 12 GATES PASSED === "
        f"Direction={direction}, Strike={itm_strike} {direction} → TRADE ALLOWED"
    )
    return _build_result(True, direction, gate_results, None)


# ════════════════════════════════════════════════════════════════
# SECTION 5: HELPERS
# ════════════════════════════════════════════════════════════════

def _build_result(
    passed: bool,
    direction: Optional[str],
    gate_results: List[GateResult],
    failed_gate: Optional[GateResult],
) -> GateCheckResult:
    """Build a GateCheckResult from evaluated gates."""
    return GateCheckResult(
        all_passed=passed,
        direction=direction,
        gate_results=gate_results,
        failed_gate=failed_gate,
        failure_reason=failed_gate.reason if failed_gate else None,
        trade_allowed=passed,
    )


def get_itm_strike_from_result(
    gate_result: GateCheckResult,
    nifty_ltp: float,
) -> Optional[int]:
    """
    Extract ITM strike from gate check result.
    Convenience function for main.py and strategy.py.
    """
    if not gate_result.direction or nifty_ltp <= 0:
        return None
    atm = int(round(nifty_ltp / 50) * 50)
    return atm - 50 if gate_result.direction == "CE" else atm + 50


def gates_passed_count(gate_result: GateCheckResult) -> int:
    """Return count of gates that passed."""
    return sum(1 for g in gate_result.gate_results if g.passed)


# ════════════════════════════════════════════════════════════════
# TEST BLOCK
# ════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    from datetime import datetime, time as dtime

    print("=== Gates.py Self-Test ===\n")

    # ── Test Gate 1: Time ────────────────────────────────────
    print("--- Gate 1: Time ---")
    g = gate_1_time_window(datetime.now().replace(hour=10, minute=30))
    print(g)
    g = gate_1_time_window(datetime.now().replace(hour=9, minute=30))
    print(g)
    g = gate_1_time_window(datetime.now().replace(hour=14, minute=0))
    print(g)

    # ── Test Gate 6: VIX ────────────────────────────────────
    print("\n--- Gate 6: VIX ---")
    for vix_val in [9.5, 13.5, 18.0, None]:
        g = gate_6_india_vix(vix_val)
        print(g)

    # ── Test Gate 4: PCR ────────────────────────────────────
    print("\n--- Gate 4: PCR ---")
    for pcr_val, dirn in [(1.2, "CE"), (0.85, "PE"), (1.0, "CE"), (None, "CE")]:
        g = gate_4_pcr(pcr_val, dirn)
        print(g)

    # ── Test Gate 7: Premium ─────────────────────────────────
    print("\n--- Gate 7: Premium ---")
    mock_chain = [
        {"strike_price": 24500,
         "call": {"ltp": 85.0, "oi": 1000, "prev_oi": 900,
                  "change_oi": 100, "delta": 0.55, "theta": -0.03,
                  "gamma": 0.001, "vega": 0.5, "iv": 14.0,
                  "bid_price": 84.0, "ask_price": 86.0,
                  "volume": 5000, "instrument_key": "NSE_FO|TEST"},
         "put": {"ltp": 25.0, "oi": 800, "prev_oi": 750,
                 "change_oi": 50, "delta": -0.45, "theta": -0.02,
                 "gamma": 0.001, "vega": 0.4, "iv": 14.5,
                 "bid_price": 24.0, "ask_price": 26.0,
                 "volume": 3000, "instrument_key": "NSE_FO|TEST2"}},
    ]
    g = gate_7_premium(mock_chain, 24500, "CE")
    print(g)
    g = gate_7_premium(mock_chain, 24500, "PE")
    print(g)

    # ── Test Gate 9: Greeks ──────────────────────────────────
    print("\n--- Gate 9: Greeks ---")
    g = gate_9_greeks(mock_chain, 24500, "CE")
    print(g)

    # ── Test Gate 10: Volume ─────────────────────────────────
    print("\n--- Gate 10: Volume ---")
    test_candles = [
        {"timestamp": f"T{i}", "open": 100, "high": 102,
         "low": 99, "close": 101, "volume": 100000, "oi": 0}
        for i in range(12)
    ]
    test_candles[-1]["volume"] = 180000  # Spike
    g = gate_10_volume_spike(test_candles)
    print(g)

    print("\n=== Self-Test Complete ===")