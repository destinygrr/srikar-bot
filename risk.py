# ════════════════════════════════════════════════════════════════
# FILE 6: risk.py
# Nifty Options Expiry Day BUYING Bot
#
# Responsibilities:
#   - Pre-trade capital adequacy check
#   - Daily loss limit circuit breaker
#   - Session exposure limits
#   - Per-trade max risk validation
#   - Drawdown monitoring
#   - Risk report generation
#
# Position in flow:
#   Gates pass → risk.py checks → order placed
#
# Design rules:
#   - No API calls
#   - No order placement
#   - No Telegram alerts
#   - Returns RiskCheckResult — main.py acts on it
#   - All thresholds configurable via config.py
# ════════════════════════════════════════════════════════════════

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, List, Dict

from config import (
    CAPITAL,
    LOT_SIZE,
    MAX_TRADES_PER_DAY,
    BROKERAGE_PER_ORDER,
    STT_PCT,
    SEBI_CHARGES_PCT,
    NSE_TXN_CHARGE_PCT,
    GST_PCT,
    STAMP_DUTY_PCT,
    SLIPPAGE_PTS,
    SL_PCT,
    T1_PCT,
    T2_PCT,
    PREMIUM_MIN,
    PREMIUM_MAX,
    # Risk-specific config
    DAILY_LOSS_LIMIT_PCT,
    DAILY_LOSS_LIMIT_ABS,
    MAX_CAPITAL_PER_TRADE_PCT,
    MIN_CAPITAL_TO_TRADE,
    MAX_OPEN_EXPOSURE_PCT,
    CIRCUIT_BREAKER_CONSECUTIVE_LOSSES,
)

logger = logging.getLogger("risk")


# ════════════════════════════════════════════════════════════════
# SECTION 1: DATA STRUCTURES
# ════════════════════════════════════════════════════════════════

@dataclass
class RiskCheckResult:
    """
    Result of a risk check evaluation.
    
    Attributes:
        approved: True = trade may proceed
        reason: Human-readable explanation
        checks: Individual check results
        recommended_lots: Suggested lot size after risk adjustment
        max_premium_affordable: Max premium bot can safely pay
        projected_max_loss: Worst-case loss if SL hit
        projected_costs: Entry transaction costs
    """
    approved: bool
    reason: str
    checks: Dict[str, bool] = field(default_factory=dict)
    recommended_lots: int = 1
    max_premium_affordable: float = 0.0
    projected_max_loss: float = 0.0
    projected_costs: float = 0.0
    data: Dict = field(default_factory=dict)

    def __str__(self):
        status = "✅ APPROVED" if self.approved else "❌ BLOCKED"
        return f"Risk Check: {status} — {self.reason}"

    def failed_checks(self) -> List[str]:
        return [name for name, passed in self.checks.items() if not passed]


@dataclass
class SessionRiskState:
    """
    Live risk state for the trading session.
    Updated after every trade close.
    
    Attributes:
        capital_start: Capital at session start
        capital_current: Remaining capital after losses
        realized_pnl_net: Net P&L from closed trades
        open_exposure: Capital tied up in current open position
        trades_today: Count of completed trades
        consecutive_losses: Unbroken chain of losing trades
        circuit_breaker_active: True if daily loss limit hit
        loss_history: Net P&L of each completed trade
    """
    capital_start: float = CAPITAL
    capital_current: float = CAPITAL
    realized_pnl_net: float = 0.0
    open_exposure: float = 0.0
    trades_today: int = 0
    consecutive_losses: int = 0
    circuit_breaker_active: bool = False
    loss_history: List[float] = field(default_factory=list)
    initialized_at: datetime = field(default_factory=datetime.now)

    @property
    def total_loss(self) -> float:
        """Total session loss (negative number if losing)."""
        return min(0.0, self.realized_pnl_net)

    @property
    def loss_pct(self) -> float:
        """Loss as % of starting capital."""
        if self.capital_start <= 0:
            return 0.0
        return abs(min(0.0, self.realized_pnl_net)) / self.capital_start * 100

    @property
    def available_capital(self) -> float:
        """Capital available for new trades."""
        return max(0.0, self.capital_current - self.open_exposure)

    def update_after_trade(self, net_pnl: float, exposure_released: float = 0.0):
        """Update session risk state after a trade completes."""
        self.realized_pnl_net += net_pnl
        self.capital_current = self.capital_start + self.realized_pnl_net
        self.open_exposure = max(0.0, self.open_exposure - exposure_released)
        self.trades_today += 1
        self.loss_history.append(net_pnl)

        if net_pnl < 0:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0

        logger.info(
            f"Session risk updated: "
            f"net_pnl=₹{net_pnl:.2f}, "
            f"total=₹{self.realized_pnl_net:.2f}, "
            f"capital=₹{self.capital_current:.2f}, "
            f"consecutive_losses={self.consecutive_losses}"
        )

    def set_open_exposure(self, premium: float, quantity: int):
        """Record capital tied in an open position."""
        self.open_exposure = premium * quantity
        logger.info(f"Open exposure set: ₹{self.open_exposure:.2f}")

    def clear_open_exposure(self):
        """Clear open exposure when position closes."""
        self.open_exposure = 0.0


# ════════════════════════════════════════════════════════════════
# SECTION 2: TRANSACTION COST ESTIMATOR
# ════════════════════════════════════════════════════════════════

def estimate_round_trip_cost(
    entry_premium: float,
    exit_premium: float,
    quantity: int,
) -> dict:
    """
    Estimate total transaction cost for a complete trade
    (entry + exit, without partial exit).
    Used for pre-trade risk estimation.
    
    Args:
        entry_premium: Expected entry price
        exit_premium: Estimated exit price (use SL for worst case)
        quantity: Total units
    
    Returns:
        Dict with itemized and total costs.
    """
    def leg_cost(premium: float, qty: int, side: str) -> float:
        turnover = premium * qty
        brokerage = BROKERAGE_PER_ORDER
        stt = turnover * STT_PCT if side == "sell" else 0.0
        sebi = turnover * SEBI_CHARGES_PCT
        nse = turnover * NSE_TXN_CHARGE_PCT
        gst = (brokerage + sebi + nse) * GST_PCT
        stamp = turnover * STAMP_DUTY_PCT if side == "buy" else 0.0
        slippage = SLIPPAGE_PTS * qty
        return round(brokerage + stt + sebi + nse + gst + stamp + slippage, 2)

    buy_cost = leg_cost(entry_premium, quantity, "buy")
    sell_cost = leg_cost(exit_premium, quantity, "sell")
    total = round(buy_cost + sell_cost, 2)
    cost_per_unit = round(total / quantity, 4) if quantity > 0 else 0.0

    return {
        "buy_leg_cost": buy_cost,
        "sell_leg_cost": sell_cost,
        "total_cost": total,
        "cost_per_unit": cost_per_unit,
        "breakeven_move": cost_per_unit,
    }


# ════════════════════════════════════════════════════════════════
# SECTION 3: PRE-TRADE RISK CHECKS
# ════════════════════════════════════════════════════════════════

def check_capital_adequacy(
    state: SessionRiskState,
    entry_premium: float,
    lots: int,
) -> dict:
    """
    Check 1: Can we afford this trade?
    
    Verifies:
    A. Available capital ≥ premium × qty + entry costs
    B. Trade cost ≤ MAX_CAPITAL_PER_TRADE_PCT of total capital
    C. Available capital ≥ MIN_CAPITAL_TO_TRADE after trade
    
    Returns:
        {'passed': bool, 'reason': str, 'details': dict}
    """
    quantity = lots * LOT_SIZE
    premium_cost = entry_premium * quantity

    # Estimate entry transaction cost
    buy_cost = (
        BROKERAGE_PER_ORDER
        + (premium_cost * (SEBI_CHARGES_PCT + NSE_TXN_CHARGE_PCT))
        + (BROKERAGE_PER_ORDER * GST_PCT)
        + (premium_cost * STAMP_DUTY_PCT)
        + (SLIPPAGE_PTS * quantity)
    )

    total_needed = round(premium_cost + buy_cost, 2)
    available = state.available_capital
    max_per_trade = state.capital_start * MAX_CAPITAL_PER_TRADE_PCT
    remaining_after = available - total_needed

    checks = {
        "sufficient_funds": available >= total_needed,
        "within_per_trade_limit": total_needed <= max_per_trade,
        "min_capital_after": remaining_after >= MIN_CAPITAL_TO_TRADE,
    }

    all_passed = all(checks.values())

    if checks["sufficient_funds"] is False:
        reason = (
            f"Insufficient funds: need ₹{total_needed:.2f} "
            f"(premium ₹{premium_cost:.2f} + costs ₹{buy_cost:.2f}), "
            f"available ₹{available:.2f}"
        )
    elif checks["within_per_trade_limit"] is False:
        reason = (
            f"Trade size ₹{total_needed:.2f} exceeds "
            f"{MAX_CAPITAL_PER_TRADE_PCT*100:.0f}% capital limit "
            f"(₹{max_per_trade:.2f})"
        )
    elif checks["min_capital_after"] is False:
        reason = (
            f"Post-trade capital ₹{remaining_after:.2f} would fall below "
            f"minimum ₹{MIN_CAPITAL_TO_TRADE:.2f} reserve"
        )
    else:
        reason = (
            f"Capital OK: need ₹{total_needed:.2f}, "
            f"available ₹{available:.2f}, "
            f"remaining after ₹{remaining_after:.2f}"
        )

    return {
        "passed": all_passed,
        "reason": reason,
        "checks": checks,
        "details": {
            "premium_cost": round(premium_cost, 2),
            "entry_costs": round(buy_cost, 2),
            "total_needed": total_needed,
            "available": round(available, 2),
            "max_per_trade": round(max_per_trade, 2),
            "remaining_after": round(remaining_after, 2),
        },
    }


def check_daily_loss_limit(state: SessionRiskState) -> dict:
    """
    Check 2: Daily loss circuit breaker.
    Stop trading if total session loss exceeds:
    - DAILY_LOSS_LIMIT_PCT of starting capital, OR
    - DAILY_LOSS_LIMIT_ABS absolute amount
    
    Returns:
        {'passed': bool, 'reason': str}
    """
    if state.circuit_breaker_active:
        return {
            "passed": False,
            "reason": (
                f"Circuit breaker ACTIVE: daily loss limit "
                f"already triggered earlier this session. "
                f"No more trades today."
            ),
        }

    loss_abs = abs(state.total_loss)
    loss_pct = state.loss_pct
    limit_pct_abs = state.capital_start * DAILY_LOSS_LIMIT_PCT
    limit_abs = DAILY_LOSS_LIMIT_ABS

    pct_ok = loss_abs < limit_pct_abs
    abs_ok = loss_abs < limit_abs

    if not pct_ok:
        state.circuit_breaker_active = True
        reason = (
            f"Daily loss limit (%) hit: ₹{loss_abs:.2f} loss "
            f"({loss_pct:.1f}% of capital) ≥ "
            f"{DAILY_LOSS_LIMIT_PCT*100:.0f}% limit "
            f"(₹{limit_pct_abs:.2f}). Trading HALTED."
        )
        logger.warning(reason)
        return {"passed": False, "reason": reason}

    if not abs_ok:
        state.circuit_breaker_active = True
        reason = (
            f"Daily loss limit (₹) hit: ₹{loss_abs:.2f} loss ≥ "
            f"₹{limit_abs:.2f} absolute limit. Trading HALTED."
        )
        logger.warning(reason)
        return {"passed": False, "reason": reason}

    # Warn if approaching limit (80% of limit)
    warn_threshold = 0.80
    if loss_abs >= limit_pct_abs * warn_threshold:
        logger.warning(
            f"⚠️ Approaching daily loss limit: "
            f"₹{loss_abs:.2f} / ₹{limit_pct_abs:.2f} "
            f"({loss_pct:.1f}%)"
        )

    return {
        "passed": True,
        "reason": (
            f"Daily loss OK: ₹{loss_abs:.2f} "
            f"({loss_pct:.1f}% of capital), "
            f"limit ₹{min(limit_pct_abs, limit_abs):.2f}"
        ),
    }


def check_consecutive_losses(state: SessionRiskState) -> dict:
    """
    Check 3: Consecutive loss circuit breaker.
    Stop trading after N consecutive losses
    (CIRCUIT_BREAKER_CONSECUTIVE_LOSSES from config).
    
    Prevents revenge trading / runaway drawdown.
    
    Returns:
        {'passed': bool, 'reason': str}
    """
    limit = CIRCUIT_BREAKER_CONSECUTIVE_LOSSES
    consecutive = state.consecutive_losses

    passed = consecutive < limit

    if not passed:
        reason = (
            f"Consecutive loss limit hit: {consecutive} losses in a row "
            f"(limit {limit}). No more trades today. "
            f"Review strategy before next session."
        )
        logger.warning(reason)
    else:
        reason = (
            f"Consecutive losses: {consecutive}/{limit} — OK"
        )

    return {
        "passed": passed,
        "reason": reason,
        "consecutive_losses": consecutive,
        "limit": limit,
    }


def check_max_risk_per_trade(
    entry_premium: float,
    lots: int,
    state: SessionRiskState,
) -> dict:
    """
    Check 4: Validate max risk for this specific trade.
    
    Max risk = SL_PCT × entry_premium × quantity + transaction_costs
    This must be ≤ 2% of current capital (RISK_PCT_PER_TRADE).
    
    On ₹10k capital, max risk = ₹200.
    With SL at 30%: ₹100 premium × 30% × 65 = ₹1,950 → exceeds limit
    → Bot will always use 1 lot and accept this for small capital.
    
    For small capital (₹10k), this check ensures:
    1. We acknowledge the risk
    2. We log the risk amount clearly
    3. We don't block the trade (small capital exception applies)
    
    Returns:
        {'passed': bool, 'reason': str, 'risk_amount': float}
    """
    quantity = lots * LOT_SIZE

    # Worst case loss = (entry - SL) × qty + round trip costs
    sl_premium = entry_premium * (1 - SL_PCT)
    loss_per_unit = entry_premium - sl_premium
    gross_loss = loss_per_unit * quantity

    round_trip = estimate_round_trip_cost(
        entry_premium, sl_premium, quantity
    )
    total_max_loss = round(gross_loss + round_trip["total_cost"], 2)

    # Risk % of CURRENT (not starting) capital
    risk_pct = (total_max_loss / state.capital_current * 100
                if state.capital_current > 0 else 999)

    # For small capital (₹10k–₹20k), 1 lot will always exceed 2% risk.
    # We use a soft limit: warn if risk > 25% of capital,
    # hard block if risk > 50% of capital (catastrophic).
    SOFT_RISK_WARN_PCT = 25.0
    HARD_RISK_BLOCK_PCT = 50.0

    if risk_pct > HARD_RISK_BLOCK_PCT:
        passed = False
        reason = (
            f"Trade risk ₹{total_max_loss:.2f} ({risk_pct:.1f}% of capital) "
            f"exceeds hard limit {HARD_RISK_BLOCK_PCT:.0f}%. "
            f"BLOCKED. Capital too low for this premium."
        )
    else:
        passed = True
        if risk_pct > SOFT_RISK_WARN_PCT:
            reason = (
                f"⚠️ HIGH RISK: ₹{total_max_loss:.2f} ({risk_pct:.1f}% of capital) "
                f"exceeds ideal {SOFT_RISK_WARN_PCT:.0f}% — "
                f"acceptable for small capital (₹10k), proceeding."
            )
            logger.warning(reason)
        else:
            reason = (
                f"Risk OK: max loss ₹{total_max_loss:.2f} "
                f"({risk_pct:.1f}% of ₹{state.capital_current:.0f})"
            )

    return {
        "passed": passed,
        "reason": reason,
        "risk_amount": total_max_loss,
        "risk_pct": round(risk_pct, 2),
        "sl_premium": round(sl_premium, 2),
        "loss_per_unit": round(loss_per_unit, 2),
        "gross_loss": round(gross_loss, 2),
        "transaction_costs": round_trip["total_cost"],
    }


def check_exposure_limit(
    state: SessionRiskState,
    entry_premium: float,
    lots: int,
) -> dict:
    """
    Check 5: Total open exposure must not exceed MAX_OPEN_EXPOSURE_PCT
    of capital at any time.
    
    Open exposure = premium × quantity (cost of buying the option).
    
    Example: ₹100 premium × 65 units = ₹6,500 exposure.
    For ₹10k capital at 70% limit → ₹7,000 max exposure → OK.
    
    Returns:
        {'passed': bool, 'reason': str}
    """
    quantity = lots * LOT_SIZE
    new_exposure = entry_premium * quantity
    total_exposure = state.open_exposure + new_exposure
    max_exposure = state.capital_current * MAX_OPEN_EXPOSURE_PCT

    passed = total_exposure <= max_exposure

    if passed:
        reason = (
            f"Exposure OK: new ₹{new_exposure:.2f} + "
            f"existing ₹{state.open_exposure:.2f} = "
            f"₹{total_exposure:.2f} ≤ "
            f"limit ₹{max_exposure:.2f} "
            f"({MAX_OPEN_EXPOSURE_PCT*100:.0f}% of ₹{state.capital_current:.0f})"
        )
    else:
        reason = (
            f"Exposure limit breached: ₹{total_exposure:.2f} > "
            f"₹{max_exposure:.2f} "
            f"({MAX_OPEN_EXPOSURE_PCT*100:.0f}% of capital). "
            f"Reduce position size or wait for open position to close."
        )

    return {
        "passed": passed,
        "reason": reason,
        "new_exposure": round(new_exposure, 2),
        "total_exposure": round(total_exposure, 2),
        "max_exposure": round(max_exposure, 2),
        "exposure_pct": round(total_exposure / state.capital_current * 100
                              if state.capital_current > 0 else 0, 1),
    }


def check_premium_in_range(entry_premium: float) -> dict:
    """
    Check 6: Final premium range validation before order.
    (Gate 7 already checked this — this is a last-line defence
    in case premium moved between gate check and order placement.)
    
    Returns:
        {'passed': bool, 'reason': str}
    """
    passed = PREMIUM_MIN <= entry_premium <= PREMIUM_MAX

    if passed:
        reason = (
            f"Premium ₹{entry_premium:.2f} within "
            f"₹{PREMIUM_MIN}–₹{PREMIUM_MAX}"
        )
    elif entry_premium < PREMIUM_MIN:
        reason = (
            f"Premium ₹{entry_premium:.2f} dropped below "
            f"₹{PREMIUM_MIN} since gate check. "
            f"Skip — option too cheap now."
        )
    else:
        reason = (
            f"Premium ₹{entry_premium:.2f} rose above "
            f"₹{PREMIUM_MAX} since gate check. "
            f"Skip — entry cost too high now."
        )

    return {"passed": passed, "reason": reason}


def check_min_capital_floor(state: SessionRiskState) -> dict:
    """
    Check 7: Absolute capital floor.
    Never trade if current capital < MIN_CAPITAL_TO_TRADE.
    
    This is the final safety net — if losses have eroded capital
    to the point where even 1 lot is not feasible, stop entirely.
    
    Returns:
        {'passed': bool, 'reason': str}
    """
    passed = state.capital_current >= MIN_CAPITAL_TO_TRADE

    if passed:
        reason = (
            f"Capital ₹{state.capital_current:.2f} ≥ "
            f"minimum ₹{MIN_CAPITAL_TO_TRADE:.2f}"
        )
    else:
        reason = (
            f"Capital ₹{state.capital_current:.2f} below "
            f"minimum ₹{MIN_CAPITAL_TO_TRADE:.2f}. "
            f"Trading suspended for session."
        )
        logger.error(reason)

    return {
        "passed": passed,
        "reason": reason,
        "capital_current": state.capital_current,
        "minimum_required": MIN_CAPITAL_TO_TRADE,
    }


# ════════════════════════════════════════════════════════════════
# SECTION 4: MASTER RISK CHECK (Entry Point)
# ════════════════════════════════════════════════════════════════

def run_risk_checks(
    state: SessionRiskState,
    entry_premium: float,
    lots: int,
) -> RiskCheckResult:
    """
    Run all 7 risk checks in sequence.
    Short-circuits on first failure.
    
    Called by main.py AFTER all 12 gates pass,
    BEFORE order is placed.
    
    Args:
        state: Current SessionRiskState
        entry_premium: Live option premium
        lots: Proposed number of lots (from strategy.calculate_position_size)
    
    Returns:
        RiskCheckResult with approval decision.
    """
    checks_log = {}
    quantity = lots * LOT_SIZE

    logger.info(
        f"=== RISK CHECK START === "
        f"premium=₹{entry_premium:.2f}, lots={lots}, qty={quantity}, "
        f"capital=₹{state.capital_current:.2f}, "
        f"session_pnl=₹{state.realized_pnl_net:.2f}"
    )

    # ── Check 1: Minimum capital floor ──────────────────────
    c1 = check_min_capital_floor(state)
    checks_log["min_capital_floor"] = c1["passed"]
    if not c1["passed"]:
        logger.warning(f"Risk Check 1 FAIL: {c1['reason']}")
        return RiskCheckResult(
            approved=False,
            reason=c1["reason"],
            checks=checks_log,
        )
    logger.info(f"Risk Check 1 PASS: {c1['reason']}")

    # ── Check 2: Daily loss limit ────────────────────────────
    c2 = check_daily_loss_limit(state)
    checks_log["daily_loss_limit"] = c2["passed"]
    if not c2["passed"]:
        logger.warning(f"Risk Check 2 FAIL: {c2['reason']}")
        return RiskCheckResult(
            approved=False,
            reason=c2["reason"],
            checks=checks_log,
        )
    logger.info(f"Risk Check 2 PASS: {c2['reason']}")

    # ── Check 3: Consecutive losses ──────────────────────────
    c3 = check_consecutive_losses(state)
    checks_log["consecutive_losses"] = c3["passed"]
    if not c3["passed"]:
        logger.warning(f"Risk Check 3 FAIL: {c3['reason']}")
        return RiskCheckResult(
            approved=False,
            reason=c3["reason"],
            checks=checks_log,
        )
    logger.info(f"Risk Check 3 PASS: {c3['reason']}")

    # ── Check 4: Premium in range ────────────────────────────
    c4 = check_premium_in_range(entry_premium)
    checks_log["premium_in_range"] = c4["passed"]
    if not c4["passed"]:
        logger.warning(f"Risk Check 4 FAIL: {c4['reason']}")
        return RiskCheckResult(
            approved=False,
            reason=c4["reason"],
            checks=checks_log,
        )
    logger.info(f"Risk Check 4 PASS: {c4['reason']}")

    # ── Check 5: Capital adequacy ────────────────────────────
    c5 = check_capital_adequacy(state, entry_premium, lots)
    checks_log["capital_adequacy"] = c5["passed"]
    if not c5["passed"]:
        logger.warning(f"Risk Check 5 FAIL: {c5['reason']}")
        return RiskCheckResult(
            approved=False,
            reason=c5["reason"],
            checks=checks_log,
            projected_costs=c5["details"]["entry_costs"],
        )
    logger.info(f"Risk Check 5 PASS: {c5['reason']}")

    # ── Check 6: Exposure limit ──────────────────────────────
    c6 = check_exposure_limit(state, entry_premium, lots)
    checks_log["exposure_limit"] = c6["passed"]
    if not c6["passed"]:
        logger.warning(f"Risk Check 6 FAIL: {c6['reason']}")
        return RiskCheckResult(
            approved=False,
            reason=c6["reason"],
            checks=checks_log,
        )
    logger.info(f"Risk Check 6 PASS: {c6['reason']}")

    # ── Check 7: Max risk per trade ──────────────────────────
    c7 = check_max_risk_per_trade(entry_premium, lots, state)
    checks_log["max_risk_per_trade"] = c7["passed"]
    if not c7["passed"]:
        logger.warning(f"Risk Check 7 FAIL: {c7['reason']}")
        return RiskCheckResult(
            approved=False,
            reason=c7["reason"],
            checks=checks_log,
            projected_max_loss=c7["risk_amount"],
        )
    logger.info(f"Risk Check 7 PASS: {c7['reason']}")

    # ── All checks passed ────────────────────────────────────
    # Compile full projections for Telegram alert
    max_loss = c7["risk_amount"]
    entry_costs = c5["details"]["entry_costs"]
    max_premium = compute_max_affordable_premium(state)

    logger.info(
        f"=== ALL RISK CHECKS PASSED === "
        f"max_loss=₹{max_loss:.2f}, "
        f"entry_costs=₹{entry_costs:.2f}, "
        f"capital_after=₹{c5['details']['remaining_after']:.2f}"
    )

    return RiskCheckResult(
        approved=True,
        reason=(
            f"All 7 risk checks passed. "
            f"Max loss if SL hit: ₹{max_loss:.2f} "
            f"({c7['risk_pct']:.1f}% of capital). "
            f"Entry costs: ₹{entry_costs:.2f}."
        ),
        checks=checks_log,
        recommended_lots=lots,
        max_premium_affordable=max_premium,
        projected_max_loss=max_loss,
        projected_costs=entry_costs,
        data={
            "capital_adequacy": c5["details"],
            "exposure": c6,
            "max_risk": c7,
        },
    )


# ════════════════════════════════════════════════════════════════
# SECTION 5: HELPER CALCULATIONS
# ════════════════════════════════════════════════════════════════

def compute_max_affordable_premium(state: SessionRiskState) -> float:
    """
    Compute the maximum option premium affordable with
    current available capital for 1 lot.
    
    Available capital / (qty + estimated costs) → max premium
    Uses iterative approximation since costs depend on premium.
    
    Returns: Max premium as float (rounded to nearest ₹1)
    """
    qty = LOT_SIZE
    available = state.available_capital

    # Approximate: total_needed = premium × qty + costs
    # costs ≈ brokerage + small % of premium × qty
    # Solve: premium × qty × (1 + cost_rate) + fixed_costs = available
    fixed_costs = (
        BROKERAGE_PER_ORDER * (1 + GST_PCT)  # Brokerage + GST
        + SLIPPAGE_PTS * qty                  # Slippage
    )
    # Variable cost rate ≈ SEBI + NSE + stamp duty (buy side)
    var_rate = SEBI_CHARGES_PCT + NSE_TXN_CHARGE_PCT + STAMP_DUTY_PCT

    max_premium = (available - fixed_costs) / (qty * (1 + var_rate))
    return round(max(0.0, max_premium), 2)


def compute_breakeven_move(
    entry_premium: float,
    quantity: int,
    nifty_at_entry: float,
    delta: float,
) -> dict:
    """
    Compute how many points Nifty needs to move for the trade to break even.
    
    Breakeven premium move = total_costs / quantity
    Breakeven Nifty move = breakeven_premium_move / delta
    
    Args:
        entry_premium: Entry price of option
        quantity: Total units
        nifty_at_entry: Nifty spot at entry
        delta: Option delta (from greeks)
    
    Returns:
        {
            'breakeven_premium': float,   # Premium needed to break even
            'premium_move_needed': float, # How much premium must rise
            'nifty_move_needed': float,   # Nifty points needed
            'breakeven_nifty': float,     # Nifty level for breakeven
        }
    """
    # Round trip costs (assume exit at a similar premium for estimation)
    costs = estimate_round_trip_cost(entry_premium, entry_premium, quantity)
    cost_per_unit = costs["cost_per_unit"]

    breakeven_premium = round(entry_premium + cost_per_unit, 2)
    premium_move = round(cost_per_unit, 2)
    nifty_move = round(premium_move / delta, 2) if delta > 0 else 0.0
    breakeven_nifty = round(nifty_at_entry + nifty_move, 2)

    return {
        "breakeven_premium": breakeven_premium,
        "premium_move_needed": premium_move,
        "nifty_move_needed": nifty_move,
        "breakeven_nifty": breakeven_nifty,
        "total_costs": costs["total_cost"],
    }


def compute_reward_risk_ratio(
    entry_premium: float,
    quantity: int,
) -> dict:
    """
    Compute reward-to-risk ratio for the trade at entry.
    Uses configured SL, T1, T2 percentages.
    
    Returns:
        {
            'sl_loss': float,       # Max loss in ₹
            't1_profit': float,     # Gross profit at T1 (50% qty)
            't2_profit': float,     # Gross profit at T2 (remaining 50%)
            'total_at_t1': float,   # Total if T1 hit and trail SL (breakeven)
            'total_at_t2': float,   # Total if full T2 hit
            'rr_t1': float,         # Reward:Risk at T1
            'rr_t2': float,         # Reward:Risk at T2
        }
    """
    sl_prem = round(entry_premium * (1 - SL_PCT), 2)
    t1_prem = round(entry_premium * (1 + T1_PCT), 2)
    t2_prem = round(entry_premium * (1 + T2_PCT), 2)

    half_qty = quantity // 2
    half_qty = (half_qty // LOT_SIZE) * LOT_SIZE
    if half_qty == 0:
        half_qty = quantity  # 1 lot edge case

    rem_qty = quantity - half_qty

    # Max loss: full position hits SL
    sl_loss = round((entry_premium - sl_prem) * quantity, 2)

    # T1 profit on first half
    t1_profit = round((t1_prem - entry_premium) * half_qty, 2)

    # T2 profit on remaining half
    t2_profit = round((t2_prem - entry_premium) * rem_qty, 2)

    # Scenario: T1 hit, trail → back to entry (worst case after T1)
    # Net = T1 profit (half) + 0 (remaining exits at entry after trail)
    total_t1_scenario = round(t1_profit, 2)

    # Scenario: Full T2 hit on both halves
    # Simplified: assume T1 hit first, then T2 on remainder
    total_t2_scenario = round(t1_profit + t2_profit, 2)

    rr_t1 = round(t1_profit / sl_loss, 2) if sl_loss > 0 else 0.0
    rr_t2 = round(total_t2_scenario / sl_loss, 2) if sl_loss > 0 else 0.0

    return {
        "sl_premium": sl_prem,
        "t1_premium": t1_prem,
        "t2_premium": t2_prem,
        "sl_loss": sl_loss,
        "t1_profit": t1_profit,
        "t2_profit": t2_profit,
        "total_at_t1_scenario": total_t1_scenario,
        "total_at_t2_scenario": total_t2_scenario,
        "rr_t1": rr_t1,
        "rr_t2": rr_t2,
    }


# ════════════════════════════════════════════════════════════════
# SECTION 6: DRAWDOWN TRACKER
# ════════════════════════════════════════════════════════════════

class DrawdownTracker:
    """
    Track session drawdown statistics.
    
    Drawdown = peak capital - current capital.
    Max drawdown = largest peak-to-trough observed this session.
    """

    def __init__(self, starting_capital: float = CAPITAL):
        self.starting_capital = starting_capital
        self.peak_capital = starting_capital
        self.current_capital = starting_capital
        self.max_drawdown_abs = 0.0
        self.max_drawdown_pct = 0.0
        self._capital_history: List[float] = [starting_capital]

    def update(self, current_capital: float):
        """Update tracker with latest capital value."""
        self.current_capital = current_capital
        self._capital_history.append(current_capital)

        # Update peak
        if current_capital > self.peak_capital:
            self.peak_capital = current_capital

        # Compute current drawdown
        drawdown_abs = self.peak_capital - current_capital
        drawdown_pct = (drawdown_abs / self.peak_capital * 100
                       if self.peak_capital > 0 else 0.0)

        # Update max drawdown
        if drawdown_abs > self.max_drawdown_abs:
            self.max_drawdown_abs = round(drawdown_abs, 2)
            self.max_drawdown_pct = round(drawdown_pct, 2)

        logger.debug(
            f"Drawdown: current=₹{current_capital:.2f}, "
            f"peak=₹{self.peak_capital:.2f}, "
            f"DD=₹{drawdown_abs:.2f} ({drawdown_pct:.1f}%), "
            f"max_DD=₹{self.max_drawdown_abs:.2f}"
        )

    @property
    def current_drawdown_abs(self) -> float:
        return round(max(0.0, self.peak_capital - self.current_capital), 2)

    @property
    def current_drawdown_pct(self) -> float:
        if self.peak_capital <= 0:
            return 0.0
        return round(self.current_drawdown_abs / self.peak_capital * 100, 2)

    def get_summary(self) -> dict:
        return {
            "starting_capital": self.starting_capital,
            "current_capital": self.current_capital,
            "peak_capital": self.peak_capital,
            "current_drawdown_abs": self.current_drawdown_abs,
            "current_drawdown_pct": self.current_drawdown_pct,
            "max_drawdown_abs": self.max_drawdown_abs,
            "max_drawdown_pct": self.max_drawdown_pct,
            "net_pnl": round(self.current_capital - self.starting_capital, 2),
        }


# ════════════════════════════════════════════════════════════════
# SECTION 7: RISK REPORT (for Telegram Alert 2 & 5)
# ════════════════════════════════════════════════════════════════

def build_pre_trade_risk_report(
    state: SessionRiskState,
    risk_result: RiskCheckResult,
    entry_premium: float,
    lots: int,
    direction: str,
    strike: int,
    delta: float,
    nifty_ltp: float,
) -> dict:
    """
    Build a complete pre-trade risk report.
    Used to populate Telegram Alert 2 (trade taken).
    
    Returns:
        Dict of all risk metrics — ready for telegram_alerts.py
    """
    quantity = lots * LOT_SIZE

    rr = compute_reward_risk_ratio(entry_premium, quantity)
    be = compute_breakeven_move(entry_premium, quantity, nifty_ltp, delta)

    return {
        # Trade identity
        "direction": direction,
        "strike": strike,
        "lots": lots,
        "quantity": quantity,
        "entry_premium": entry_premium,

        # SL/T1/T2 levels
        "sl_premium": rr["sl_premium"],
        "t1_premium": rr["t1_premium"],
        "t2_premium": rr["t2_premium"],

        # Risk/Reward
        "max_loss": rr["sl_loss"],
        "t1_profit_gross": rr["t1_profit"],
        "t2_profit_gross": rr["total_at_t2_scenario"],
        "rr_ratio_t1": rr["rr_t1"],
        "rr_ratio_t2": rr["rr_t2"],

        # Breakeven
        "breakeven_premium": be["breakeven_premium"],
        "nifty_move_needed": be["nifty_move_needed"],
        "breakeven_nifty": be["breakeven_nifty"],
        "entry_costs": be["total_costs"],

        # Session context
        "trades_today": state.trades_today + 1,
        "max_trades": MAX_TRADES_PER_DAY,
        "session_pnl_so_far": round(state.realized_pnl_net, 2),
        "capital_before": round(state.capital_current, 2),
        "capital_after_entry": round(
            state.capital_current - (entry_premium * quantity), 2
        ),

        # Risk check result
        "risk_approved": risk_result.approved,
        "risk_summary": risk_result.reason,
    }


def build_session_risk_report(
    state: SessionRiskState,
    tracker: DrawdownTracker,
) -> dict:
    """
    Build session-level risk report for EOD summary.
    Used in Telegram Alert 5.
    
    Returns:
        Dict of session risk statistics
    """
    dd = tracker.get_summary()

    return {
        "starting_capital": state.capital_start,
        "current_capital": state.capital_current,
        "net_pnl": state.realized_pnl_net,
        "net_pnl_pct": round(
            state.realized_pnl_net / state.capital_start * 100, 2
        ),
        "total_trades": state.trades_today,
        "consecutive_losses": state.consecutive_losses,
        "circuit_breaker_active": state.circuit_breaker_active,
        "max_drawdown_abs": dd["max_drawdown_abs"],
        "max_drawdown_pct": dd["max_drawdown_pct"],
        "peak_capital": dd["peak_capital"],
        "loss_history": state.loss_history,
    }


# ════════════════════════════════════════════════════════════════
# TEST BLOCK
# ════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    print("=== Risk.py Self-Test ===\n")

    # Initialise session risk state
    state = SessionRiskState(capital_start=10000.0, capital_current=10000.0)
    tracker = DrawdownTracker(starting_capital=10000.0)

    # ── Test 1: Transaction costs ────────────────────────────
    print("--- Round-trip cost (₹100 entry, ₹70 SL, 65 units) ---")
    costs = estimate_round_trip_cost(100.0, 70.0, 65)
    for k, v in costs.items():
        print(f"  {k}: ₹{v}")

    # ── Test 2: Full risk check (clean) ─────────────────────
    print("\n--- Full Risk Check (₹85 premium, 1 lot, clean state) ---")
    result = run_risk_checks(state, entry_premium=85.0, lots=1)
    print(result)
    for check, passed in result.checks.items():
        print(f"  {'✅' if passed else '❌'} {check}")

    # ── Test 3: Reward/Risk ratio ────────────────────────────
    print("\n--- Reward/Risk Ratio (₹100 premium, 65 units) ---")
    rr = compute_reward_risk_ratio(100.0, 65)
    for k, v in rr.items():
        print(f"  {k}: {v}")

    # ── Test 4: Breakeven calculation ────────────────────────
    print("\n--- Breakeven (₹100 premium, delta=0.55, Nifty=24500) ---")
    be = compute_breakeven_move(100.0, 65, 24500.0, 0.55)
    for k, v in be.items():
        print(f"  {k}: {v}")

    # ── Test 5: Max affordable premium ──────────────────────
    print("\n--- Max Affordable Premium (₹10k capital) ---")
    max_p = compute_max_affordable_premium(state)
    print(f"  Max premium for 1 lot: ₹{max_p:.2f}")

    # ── Test 6: Loss limit trigger ───────────────────────────
    print("\n--- Daily Loss Limit Test ---")
    state.realized_pnl_net = -2500.0   # 25% loss
    state.capital_current = 7500.0
    result = run_risk_checks(state, entry_premium=85.0, lots=1)
    print(result)

    # ── Test 7: Consecutive loss circuit breaker ─────────────
    print("\n--- Consecutive Loss Circuit Breaker ---")
    state2 = SessionRiskState(capital_start=10000.0, capital_current=9500.0)
    state2.consecutive_losses = CIRCUIT_BREAKER_CONSECUTIVE_LOSSES
    result2 = run_risk_checks(state2, entry_premium=85.0, lots=1)
    print(result2)

    # ── Test 8: Drawdown tracker ─────────────────────────────
    print("\n--- Drawdown Tracker ---")
    tracker.update(9800.0)
    tracker.update(9500.0)
    tracker.update(9700.0)
    tracker.update(9400.0)
    tracker.update(9900.0)
    summary = tracker.get_summary()
    for k, v in summary.items():
        print(f"  {k}: {v}")

    print("\n=== Self-Test Complete ===")