# ════════════════════════════════════════════════════════════════
# FILE 5: strategy.py
# Nifty Options Expiry Day BUYING Bot
#
# Responsibilities:
#   - Entry decision after all 12 gates pass
#   - Position state machine (IDLE → OPEN → PARTIAL → CLOSED)
#   - SL / T1 / T2 / Trailing SL management
#   - P&L calculation (net of brokerage, taxes, slippage)
#   - Trade record keeping (all trades this session)
#   - Hard exit at 1:30 PM
#   - Max trade count enforcement
#
# Design rules:
#   - strategy.py NEVER calls the API directly
#   - strategy.py NEVER sends Telegram alerts directly
#   - It returns structured TradeSignal / TradeEvent objects
#   - main.py acts on those objects (place orders, send alerts)
# ════════════════════════════════════════════════════════════════
import logging
from datetime import datetime, time as dtime
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional, List, Dict, Any
from indicators import compute_trailing_sl
from config import (
    LOT_SIZE,
    MAX_TRADES_PER_DAY,
    TRADE_END_TIME,
    SL_PCT,
    T1_PCT,
    T2_PCT,
    TRAIL_PCT,
    BROKERAGE_PER_ORDER,
    STT_PCT,
    SEBI_CHARGES_PCT,
    NSE_TXN_CHARGE_PCT,
    GST_PCT,
    STAMP_DUTY_PCT,
    SLIPPAGE_PTS,
    CAPITAL,
    RISK_PCT_PER_TRADE,
    PREMIUM_MIN,
    PREMIUM_MAX,
)

logger = logging.getLogger("strategy")


# ════════════════════════════════════════════════════════════════
# SECTION 1: ENUMS AND DATA STRUCTURES
# ════════════════════════════════════════════════════════════════

class PositionState(Enum):
    """State machine for open position lifecycle."""
    IDLE        = "IDLE"        # No open position
    OPEN        = "OPEN"        # Full position open, monitoring SL/T1
    PARTIAL     = "PARTIAL"     # T1 hit, 50% exited, trailing remaining
    CLOSED      = "CLOSED"      # Position fully closed (SL/T2/hard exit)


class ExitReason(Enum):
    """Reason for exiting a position."""
    SL_HIT          = "SL Hit"
    T1_HIT          = "T1 Hit (50% exit)"
    T2_HIT          = "T2 Hit (full exit)"
    HARD_EXIT       = "Hard Exit 1:30 PM"
    MANUAL          = "Manual Exit"
    TRAIL_HIT       = "Trailing SL Hit"


class SignalType(Enum):
    """Type of trading signal generated."""
    ENTRY           = "ENTRY"
    EXIT_PARTIAL    = "EXIT_PARTIAL"    # T1 — exit 50%
    EXIT_FULL       = "EXIT_FULL"       # T2, SL, Hard exit — exit 100%
    NO_ACTION       = "NO_ACTION"
    HARD_EXIT       = "HARD_EXIT"


@dataclass
class TradeEntry:
    """
    All details of a trade at entry.
    Immutable once set — never modified.
    """
    trade_id: str                    # Unique ID: YYYYMMDD_HH:MM:SS
    entry_time: datetime
    direction: str                   # 'CE' or 'PE'
    strike: int                      # e.g., 24500
    expiry: str                      # 'YYYY-MM-DD'
    instrument_key: str              # Upstox option key
    entry_premium: float             # Actual fill price (after slippage)
    lots: int                        # Total lots entered (default 1)
    quantity: int                    # lots × LOT_SIZE
    sl_price: float                  # Initial stop-loss premium
    t1_price: float                  # T1 target premium
    t2_price: float                  # T2 target premium
    nifty_at_entry: float            # Nifty spot at entry
    atm_at_entry: int                # ATM strike at entry
    gates_passed: int = 12           # All gates must pass


@dataclass
class TradePosition:
    """
    Live state of an open position.
    Mutable — updated every 1-min loop iteration.
    """
    entry: TradeEntry

    # Position state
    state: PositionState = PositionState.OPEN
    lots_remaining: int = 0          # Updated after partial exit
    qty_remaining: int = 0

    # Live tracking
    current_premium: float = 0.0
    peak_premium: float = 0.0        # Highest premium seen since entry
    current_sl: float = 0.0         # Active SL (may change with trail)
    trail_active: bool = False       # True after T1 hit

    # T1 partial exit record
    t1_exit_time: Optional[datetime] = None
    t1_exit_premium: float = 0.0
    t1_exit_qty: int = 0
    t1_pnl_net: float = 0.0

    # Exit record (final)
    exit_time: Optional[datetime] = None
    exit_premium: float = 0.0
    exit_reason: Optional[ExitReason] = None
    exit_qty: int = 0

    # P&L (net)
    total_pnl_net: float = 0.0
    total_pnl_gross: float = 0.0

    def __post_init__(self):
        self.lots_remaining = self.entry.lots
        self.qty_remaining = self.entry.quantity
        self.current_premium = self.entry.entry_premium
        self.peak_premium = self.entry.entry_premium
        self.current_sl = self.entry.sl_price


@dataclass
class TradeSignal:
    """
    Signal output from strategy evaluation.
    main.py reads this and acts on it.
    """
    signal_type: SignalType
    position: Optional['TradePosition'] = None
    exit_reason: Optional[ExitReason] = None
    exit_qty: int = 0
    exit_premium: float = 0.0
    message: str = ""
    data: Dict = field(default_factory=dict)


@dataclass
class TradeRecord:
    """
    Completed trade record for EOD summary.
    Logged to trades list in TradingSession.
    """
    trade_id: str
    entry_time: datetime
    exit_time: Optional[datetime]
    direction: str
    strike: int
    expiry: str
    entry_premium: float
    exit_premium_avg: float          # Weighted average of all exits
    lots: int
    quantity: int
    sl_price: float
    t1_price: float
    t2_price: float
    exit_reason: str
    pnl_gross: float
    pnl_net: float
    brokerage_total: float
    taxes_total: float
    slippage_cost: float
    t1_hit: bool
    t2_hit: bool
    sl_hit: bool
    duration_minutes: float
    nifty_at_entry: float
    nifty_at_exit: float


# ════════════════════════════════════════════════════════════════
# SECTION 2: BROKERAGE & TAX CALCULATOR
# ════════════════════════════════════════════════════════════════

def calculate_brokerage_and_taxes(
    premium: float,
    quantity: int,
    side: str,     # 'buy' or 'sell'
) -> dict:
    """
    Calculate all transaction costs for one leg (buy OR sell).

    Components:
      - Brokerage: ₹20 flat per order (Upstox Basic)
      - STT: 0.0625% on sell side only (on premium × qty)
      - SEBI: 0.0001% on turnover
      - NSE Transaction: 0.053% on turnover
      - GST: 18% on (brokerage + SEBI + NSE)
      - Stamp Duty: 0.003% on buy side only
      - Slippage: 2 pts × qty (assumed)

    Args:
        premium: Option premium (LTP)
        quantity: Total units (lots × LOT_SIZE)
        side: 'buy' or 'sell'

    Returns:
        Dict with all cost components and total.
    """
    turnover    = premium * quantity
    brokerage   = BROKERAGE_PER_ORDER
    stt         = turnover * STT_PCT if side == "sell" else 0.0
    sebi        = turnover * SEBI_CHARGES_PCT
    nse_txn     = turnover * NSE_TXN_CHARGE_PCT
    gst         = (brokerage + sebi + nse_txn) * GST_PCT
    stamp       = turnover * STAMP_DUTY_PCT if side == "buy" else 0.0
    slippage    = SLIPPAGE_PTS * quantity
    total       = brokerage + stt + sebi + nse_txn + gst + stamp + slippage

    return {
        "brokerage":    round(brokerage, 2),
        "stt":          round(stt, 2),
        "sebi":         round(sebi, 2),
        "nse_txn":      round(nse_txn, 2),
        "gst":          round(gst, 2),
        "stamp_duty":   round(stamp, 2),
        "slippage":     round(slippage, 2),
        "total":        round(total, 2),
        "turnover":     round(turnover, 2),
    }


def calculate_net_pnl(
    entry_premium: float,
    exit_premium: float,
    quantity: int,
) -> dict:
    """
    Calculate net P&L for a completed trade leg (entry + exit costs).

    Args:
        entry_premium: Buy price per unit
        exit_premium:  Sell price per unit
        quantity:      Number of units (lots × LOT_SIZE)

    Returns:
        {
            'gross_pnl':          float,
            'entry_costs':        dict,
            'exit_costs':         dict,
            'total_costs':        float,
            'net_pnl':            float,
            'net_pnl_per_lot':    float,
            'breakeven_premium':  float,
        }
    """
    gross_pnl    = (exit_premium - entry_premium) * quantity
    entry_costs  = calculate_brokerage_and_taxes(entry_premium, quantity, "buy")
    exit_costs   = calculate_brokerage_and_taxes(exit_premium, quantity, "sell")
    total_costs  = entry_costs["total"] + exit_costs["total"]
    net_pnl      = gross_pnl - total_costs

    cost_per_unit = total_costs / quantity if quantity > 0 else 0
    breakeven     = entry_premium + cost_per_unit
    lots          = quantity // LOT_SIZE

    return {
        "gross_pnl":            round(gross_pnl, 2),
        "entry_costs":          entry_costs,
        "exit_costs":           exit_costs,
        "total_costs":          round(total_costs, 2),
        "net_pnl":              round(net_pnl, 2),
        "net_pnl_per_lot":      round(net_pnl / lots, 2) if lots > 0 else 0,
        "breakeven_premium":    round(breakeven, 2),
    }


# ════════════════════════════════════════════════════════════════
# SECTION 3: ENTRY BUILDER
# ════════════════════════════════════════════════════════════════

def build_entry(
    direction: str,
    strike: int,
    expiry: str,
    instrument_key: str,
    entry_premium: float,
    nifty_ltp: float,
    lots: int = 1,
) -> Optional[TradeEntry]:
    """
    Build a TradeEntry object for a new trade.
    Computes SL, T1, T2 from premium and config.

    Args:
        direction:      'CE' or 'PE'
        strike:         ITM strike price
        expiry:         'YYYY-MM-DD'
        instrument_key: Upstox option instrument key
        entry_premium:  Actual entry price (after slippage adjustment)
        nifty_ltp:      Nifty spot at entry time
        lots:           Number of lots (default 1)

    Returns:
        TradeEntry object, or None if premium is out of range.
    """
    if not (PREMIUM_MIN <= entry_premium <= PREMIUM_MAX):
        logger.error(
            f"Entry rejected: premium ₹{entry_premium} outside "
            f"₹{PREMIUM_MIN}–₹{PREMIUM_MAX} range"
        )
        return None

    quantity = lots * LOT_SIZE
    atm      = int(round(nifty_ltp / 50) * 50)

    sl_price = round(entry_premium * (1 - SL_PCT), 2)
    t1_price = round(entry_premium * (1 + T1_PCT), 2)
    t2_price = round(entry_premium * (1 + T2_PCT), 2)

    trade_id = datetime.now().strftime("T%Y%m%d_%H%M%S")

    entry = TradeEntry(
        trade_id        = trade_id,
        entry_time      = datetime.now(),
        direction       = direction,
        strike          = strike,
        expiry          = expiry,
        instrument_key  = instrument_key,
        entry_premium   = entry_premium,
        lots            = lots,
        quantity        = quantity,
        sl_price        = sl_price,
        t1_price        = t1_price,
        t2_price        = t2_price,
        nifty_at_entry  = nifty_ltp,
        atm_at_entry    = atm,
    )

    logger.info(
        f"Trade entry built: {trade_id} | {direction} {strike} | "
        f"Premium=₹{entry_premium} | SL=₹{sl_price} | "
        f"T1=₹{t1_price} | T2=₹{t2_price} | "
        f"Qty={quantity} | Nifty={nifty_ltp}"
    )
    return entry


def calculate_position_size(
    capital: float = CAPITAL,
    premium: float = 0.0,
    risk_pct: float = RISK_PCT_PER_TRADE,
) -> int:
    """
    Calculate number of lots based on risk management.

    Risk per trade = risk_pct × capital
    Max loss per lot = SL_PCT × premium × LOT_SIZE
    Lots = floor(risk_amount / max_loss_per_lot)

    For ₹10,000 capital at 2% risk:
      Risk = ₹200
      At premium ₹100: max loss = 30% × 100 × 65 = ₹1,950 per lot
      ₹200 / ₹1,950 = 0.1 → rounds to 0 → minimum 1 lot enforced

    Given small capital (₹10k), always returns 1 lot.

    Args:
        capital:    Total capital
        premium:    Entry premium
        risk_pct:   Risk % of capital per trade

    Returns:
        Number of lots (minimum 1)
    """
    if premium <= 0:
        return 1

    risk_amount      = capital * risk_pct
    max_loss_per_lot = SL_PCT * premium * LOT_SIZE

    if max_loss_per_lot <= 0:
        return 1

    lots = int(risk_amount / max_loss_per_lot)
    lots = max(1, lots)

    # Enforce capital constraint: total premium exposure ≤ 65% of capital
    max_capital_lots = int((capital * 0.65) / (premium * LOT_SIZE))
    max_capital_lots = max(1, max_capital_lots)
    final_lots       = min(lots, max_capital_lots)

    logger.info(
        f"Position sizing: capital=₹{capital}, premium=₹{premium}, "
        f"risk%={risk_pct*100:.1f}%, risk_amt=₹{risk_amount:.0f}, "
        f"loss/lot=₹{max_loss_per_lot:.0f}, lots={final_lots}"
    )
    return final_lots


# ════════════════════════════════════════════════════════════════
# SECTION 4: POSITION MONITOR
# ════════════════════════════════════════════════════════════════

def monitor_position(
    position: TradePosition,
    current_premium: float,
    current_time: datetime,
    candles_5m: Optional[List] = None,
    nifty_ltp: float = 0.0,
) -> TradeSignal:
    """
    Core position monitoring function.
    Called every 1-minute loop iteration.
    Checks: SL hit, T1 hit, T2 hit, Trail hit, Hard exit.

    State Machine:
        OPEN    → SL hit     → signal EXIT_FULL (SL_HIT)
        OPEN    → T1 hit     → signal EXIT_PARTIAL (T1_HIT), state → PARTIAL
        OPEN    → T2 hit     → signal EXIT_FULL (T2_HIT)
        OPEN    → 1:30 PM    → signal HARD_EXIT
        PARTIAL → Trail hit  → signal EXIT_FULL (TRAIL_HIT)
        PARTIAL → T2 hit     → signal EXIT_FULL (T2_HIT)
        PARTIAL → 1:30 PM    → signal HARD_EXIT

    Args:
        position:        Current TradePosition object
        current_premium: Latest LTP of the option
        current_time:    Current datetime
        candles_5m:      Latest 5-min candles (for trail SL computation)
        nifty_ltp:       Current Nifty spot (for context in exit record)

    Returns:
        TradeSignal — main.py acts on this.
    """
    if position.state in (PositionState.CLOSED, PositionState.IDLE):
        return TradeSignal(signal_type=SignalType.NO_ACTION)

    # Update live tracking
    position.current_premium = current_premium

    # Update peak premium
    if current_premium > position.peak_premium:
        position.peak_premium = current_premium
        logger.debug(f"New peak premium: ₹{position.peak_premium:.2f}")

    # Update trailing SL if T1 already hit
    if position.trail_active and candles_5m:
        trail = compute_trailing_sl(
            candles_5m,
            peak_premium    = position.peak_premium,
            entry_premium   = position.entry.entry_premium,
            trail_pct       = TRAIL_PCT,
            direction       = position.entry.direction,
        )
        if trail:
            new_trail_sl = trail["recommended_premium_sl"]
            # Only move SL UP — ratchet, never down
            if new_trail_sl > position.current_sl:
                old_sl = position.current_sl
                position.current_sl = round(new_trail_sl, 2)
                logger.info(
                    f"Trailing SL updated: ₹{old_sl:.2f} → "
                    f"₹{position.current_sl:.2f} "
                    f"(peak=₹{position.peak_premium:.2f}, "
                    f"trail_pct={TRAIL_PCT*100:.0f}%)"
                )

    entry     = position.entry
    current_t = current_time.time()

    # ── HARD EXIT: 1:30 PM ───────────────────────────────────────────────────
    if current_t >= TRADE_END_TIME:
        logger.info(
            f"HARD EXIT triggered at {current_t}: "
            f"Trade window closed. Premium=₹{current_premium:.2f}"
        )
        return TradeSignal(
            signal_type  = SignalType.HARD_EXIT,
            position     = position,
            exit_reason  = ExitReason.HARD_EXIT,
            exit_qty     = position.qty_remaining,
            exit_premium = current_premium,
            message      = (
                f"⏰ Hard exit at {current_t.strftime('%H:%M')} — "
                f"trade window closed. "
                f"Premium=₹{current_premium:.2f}"
            ),
        )

    # ── State: OPEN (Full position) ──────────────────────────────────────────
    if position.state == PositionState.OPEN:

        # SL hit
        if current_premium <= position.current_sl:
            logger.info(
                f"SL HIT: premium ₹{current_premium:.2f} ≤ "
                f"SL ₹{position.current_sl:.2f}"
            )
            return TradeSignal(
                signal_type  = SignalType.EXIT_FULL,
                position     = position,
                exit_reason  = ExitReason.SL_HIT,
                exit_qty     = position.qty_remaining,
                exit_premium = current_premium,
                message      = (
                    f"🛑 SL Hit: ₹{current_premium:.2f} ≤ "
                    f"SL ₹{position.current_sl:.2f} "
                    f"(entry ₹{entry.entry_premium:.2f})"
                ),
            )

        # T2 hit (before T1 — fast move)
        if current_premium >= entry.t2_price:
            logger.info(
                f"T2 HIT: premium ₹{current_premium:.2f} ≥ "
                f"T2 ₹{entry.t2_price:.2f}"
            )
            return TradeSignal(
                signal_type  = SignalType.EXIT_FULL,
                position     = position,
                exit_reason  = ExitReason.T2_HIT,
                exit_qty     = position.qty_remaining,
                exit_premium = current_premium,
                message      = (
                    f"🎯 T2 Hit: ₹{current_premium:.2f} ≥ "
                    f"T2 ₹{entry.t2_price:.2f} "
                    f"(+{T2_PCT*100:.0f}% from entry "
                    f"₹{entry.entry_premium:.2f})"
                ),
            )

        # T1 hit — partial exit (50%)
        if current_premium >= entry.t1_price:
            t1_qty  = position.entry.quantity // 2
            t1_lots = t1_qty // LOT_SIZE
            t1_qty  = t1_lots * LOT_SIZE

            if t1_qty == 0:
                # 1-lot edge case — treat as full exit at T1
                t1_qty = position.qty_remaining

            logger.info(
                f"T1 HIT: premium ₹{current_premium:.2f} ≥ "
                f"T1 ₹{entry.t1_price:.2f} → partial exit {t1_qty} units"
            )
            return TradeSignal(
                signal_type  = SignalType.EXIT_PARTIAL,
                position     = position,
                exit_reason  = ExitReason.T1_HIT,
                exit_qty     = t1_qty,
                exit_premium = current_premium,
                message      = (
                    f"✅ T1 Hit: ₹{current_premium:.2f} ≥ "
                    f"T1 ₹{entry.t1_price:.2f} "
                    f"(+{T1_PCT*100:.0f}%). Exiting {t1_qty} units (50%). "
                    f"Moving SL to entry ₹{entry.entry_premium:.2f}."
                ),
            )

    # ── State: PARTIAL (50% remaining, trailing) ─────────────────────────────
    elif position.state == PositionState.PARTIAL:

        # Trailing SL hit
        if current_premium <= position.current_sl:
            logger.info(
                f"TRAIL SL HIT: premium ₹{current_premium:.2f} ≤ "
                f"trail SL ₹{position.current_sl:.2f}"
            )
            return TradeSignal(
                signal_type  = SignalType.EXIT_FULL,
                position     = position,
                exit_reason  = ExitReason.TRAIL_HIT,
                exit_qty     = position.qty_remaining,
                exit_premium = current_premium,
                message      = (
                    f"📉 Trail SL Hit: ₹{current_premium:.2f} ≤ "
                    f"trail SL ₹{position.current_sl:.2f} "
                    f"(peak ₹{position.peak_premium:.2f})"
                ),
            )

        # T2 hit on remaining position
        if current_premium >= entry.t2_price:
            logger.info(
                f"T2 HIT (partial): premium ₹{current_premium:.2f} ≥ "
                f"T2 ₹{entry.t2_price:.2f}"
            )
            return TradeSignal(
                signal_type  = SignalType.EXIT_FULL,
                position     = position,
                exit_reason  = ExitReason.T2_HIT,
                exit_qty     = position.qty_remaining,
                exit_premium = current_premium,
                message      = (
                    f"🎯 T2 Hit (remaining {position.qty_remaining} units): "
                    f"₹{current_premium:.2f} ≥ T2 ₹{entry.t2_price:.2f}"
                ),
            )

    # No action — log status and return
    pnl = calculate_net_pnl(
        entry.entry_premium,
        current_premium,
        position.qty_remaining,
    )
    logger.debug(
        f"Position monitoring: state={position.state.value}, "
        f"premium=₹{current_premium:.2f}, "
        f"SL=₹{position.current_sl:.2f}, "
        f"T1=₹{entry.t1_price:.2f}, "
        f"T2=₹{entry.t2_price:.2f}, "
        f"unrealised_net=₹{pnl['net_pnl']:.2f}"
    )
    return TradeSignal(signal_type=SignalType.NO_ACTION)


# ════════════════════════════════════════════════════════════════
# SECTION 5: POSITION STATE UPDATER
# ════════════════════════════════════════════════════════════════

def apply_t1_exit(
    position: TradePosition,
    exit_premium: float,
    exit_time: datetime,
    exit_qty: int,
) -> TradePosition:
    """
    Apply T1 partial exit to position state.
    - Records T1 exit details
    - Moves SL to entry price (locked)
    - Activates trailing SL
    - Transitions state to PARTIAL
    """
    pnl = calculate_net_pnl(
        position.entry.entry_premium,
        exit_premium,
        exit_qty,
    )

    position.t1_exit_time    = exit_time
    position.t1_exit_premium = exit_premium
    position.t1_exit_qty     = exit_qty
    position.t1_pnl_net      = pnl["net_pnl"]

    position.qty_remaining  -= exit_qty
    position.lots_remaining  = position.qty_remaining // LOT_SIZE

    old_sl              = position.current_sl
    position.current_sl = position.entry.entry_premium
    position.trail_active = True
    position.state      = PositionState.PARTIAL

    logger.info(
        f"T1 applied: exited {exit_qty} units @ ₹{exit_premium:.2f}, "
        f"net P&L on T1 leg = ₹{pnl['net_pnl']:.2f}, "
        f"SL moved: ₹{old_sl:.2f} → ₹{position.current_sl:.2f} (entry), "
        f"remaining: {position.qty_remaining} units, "
        f"trail activated"
    )
    return position


def apply_full_exit(
    position: TradePosition,
    exit_premium: float,
    exit_time: datetime,
    exit_qty: int,
    exit_reason: ExitReason,
    nifty_ltp: float = 0.0,
) -> tuple:
    """
    Apply full exit to position and calculate final P&L.
    Transitions state to CLOSED.

    Returns:
        (updated_position, trade_record)
    """
    pnl_final_leg = calculate_net_pnl(
        position.entry.entry_premium,
        exit_premium,
        exit_qty,
    )

    position.exit_time   = exit_time
    position.exit_premium = exit_premium
    position.exit_reason = exit_reason
    position.exit_qty    = exit_qty
    position.state       = PositionState.CLOSED

    total_net = position.t1_pnl_net + pnl_final_leg["net_pnl"]

    if position.t1_exit_qty > 0:
        total_gross = (
            (position.t1_exit_premium - position.entry.entry_premium)
            * position.t1_exit_qty
            + (exit_premium - position.entry.entry_premium) * exit_qty
        )
    else:
        total_gross = (exit_premium - position.entry.entry_premium) * exit_qty

    position.total_pnl_net   = round(total_net, 2)
    position.total_pnl_gross = round(total_gross, 2)

    total_exit_qty = position.t1_exit_qty + exit_qty
    if total_exit_qty > 0 and position.t1_exit_qty > 0:
        avg_exit = (
            (position.t1_exit_premium * position.t1_exit_qty +
             exit_premium * exit_qty) / total_exit_qty
        )
    else:
        avg_exit = exit_premium

    entry    = position.entry
    duration = (exit_time - entry.entry_time).total_seconds() / 60

    num_orders  = 3 if position.t1_exit_qty > 0 else 2
    all_costs   = (
        calculate_brokerage_and_taxes(
            entry.entry_premium, entry.quantity, "buy"
        )["total"]
        + calculate_brokerage_and_taxes(exit_premium, exit_qty, "sell")["total"]
        + (
            calculate_brokerage_and_taxes(
                position.t1_exit_premium, position.t1_exit_qty, "sell"
            )["total"]
            if position.t1_exit_qty > 0 else 0
        )
    )

    record = TradeRecord(
        trade_id          = entry.trade_id,
        entry_time        = entry.entry_time,
        exit_time         = exit_time,
        direction         = entry.direction,
        strike            = entry.strike,
        expiry            = entry.expiry,
        entry_premium     = entry.entry_premium,
        exit_premium_avg  = round(avg_exit, 2),
        lots              = entry.lots,
        quantity          = entry.quantity,
        sl_price          = entry.sl_price,
        t1_price          = entry.t1_price,
        t2_price          = entry.t2_price,
        exit_reason       = exit_reason.value,
        pnl_gross         = round(total_gross, 2),
        pnl_net           = round(total_net, 2),
        brokerage_total   = round(BROKERAGE_PER_ORDER * num_orders, 2),
        taxes_total       = round(
            all_costs - BROKERAGE_PER_ORDER * num_orders, 2
        ),
        slippage_cost     = round(SLIPPAGE_PTS * entry.quantity * num_orders, 2),
        t1_hit            = position.t1_exit_qty > 0,
        t2_hit            = exit_reason == ExitReason.T2_HIT,
        sl_hit            = exit_reason == ExitReason.SL_HIT,
        duration_minutes  = round(duration, 1),
        nifty_at_entry    = entry.nifty_at_entry,
        nifty_at_exit     = nifty_ltp,
    )

    logger.info(
        f"Trade CLOSED: {entry.trade_id} | {exit_reason.value} | "
        f"exit @ ₹{exit_premium:.2f} | "
        f"net P&L = ₹{total_net:.2f} | "
        f"duration = {duration:.1f} min"
    )
    return position, record


# ════════════════════════════════════════════════════════════════
# SECTION 6: TRADING SESSION MANAGER
# ════════════════════════════════════════════════════════════════

class TradingSession:
    """
    Manages the entire trading session for one expiry day.

    Tracks:
      - Number of trades taken today
      - Current open position
      - All completed trade records
      - Session-level P&L

    Enforces:
      - Max 3 trades per day
      - 1 open position at a time
      - No entry after hard exit time
    """

    def __init__(self):
        self.session_date = datetime.now().date()
        self.trades_taken = 0
        self.current_position: Optional[TradePosition] = None
        self.trade_records: List[TradeRecord] = []

        # ── FIX: main.py calls self.session.trade_history ────────────────────
        # trade_history is an alias for trade_records so both names work.
        # They point to the SAME list — updating one updates the other.
        self.trade_history = self.trade_records

        self.blocked_until: Optional[datetime] = None

        logger.info(
            f"TradingSession started: {self.session_date}, "
            f"max_trades={MAX_TRADES_PER_DAY}"
        )

    @property
    def can_trade(self) -> bool:
        """True if we can open a new position."""
        time_ok     = datetime.now().time() < TRADE_END_TIME
        trades_ok   = self.trades_taken < MAX_TRADES_PER_DAY
        position_ok = (
            self.current_position is None or
            self.current_position.state == PositionState.CLOSED
        )
        return time_ok and trades_ok and position_ok

    @property
    def trades_remaining(self) -> int:
        return max(0, MAX_TRADES_PER_DAY - self.trades_taken)

    @property
    def has_open_position(self) -> bool:
        return (
            self.current_position is not None and
            self.current_position.state in (
                PositionState.OPEN, PositionState.PARTIAL
            )
        )

    @property
    def session_pnl_net(self) -> float:
        """Total net P&L across all completed trades today."""
        return round(sum(r.pnl_net for r in self.trade_records), 2)

    @property
    def session_pnl_gross(self) -> float:
        return round(sum(r.pnl_gross for r in self.trade_records), 2)

    def open_position(
        self,
        direction: str,
        strike: int,
        expiry: str,
        instrument_key: str,
        fill_premium: float,
        nifty_ltp: float,
    ) -> Optional[TradePosition]:
        """
        Open a new position after all gates pass and order is filled.

        Args:
            fill_premium:   Actual fill price from broker (not LTP)

        Returns:
            New TradePosition, or None if session limits exceeded.
        """
        if not self.can_trade:
            reason = []
            if self.trades_taken >= MAX_TRADES_PER_DAY:
                reason.append(f"max {MAX_TRADES_PER_DAY} trades reached")
            if self.has_open_position:
                reason.append("position already open")
            if datetime.now().time() >= TRADE_END_TIME:
                reason.append("trade window closed")
            logger.warning(f"Cannot open position: {', '.join(reason)}")
            return None

        lots = calculate_position_size(
            capital  = CAPITAL,
            premium  = fill_premium,
        )

        entry = build_entry(
            direction       = direction,
            strike          = strike,
            expiry          = expiry,
            instrument_key  = instrument_key,
            entry_premium   = fill_premium,
            nifty_ltp       = nifty_ltp,
            lots            = lots,
        )
        if not entry:
            logger.error("Failed to build entry — premium out of range")
            return None

        position = TradePosition(entry=entry)
        self.current_position = position
        self.trades_taken    += 1

        logger.info(
            f"Position OPENED: #{self.trades_taken} of {MAX_TRADES_PER_DAY} | "
            f"{entry.trade_id} | {direction} {strike} | "
            f"₹{fill_premium:.2f} × {entry.quantity} units | "
            f"SL=₹{entry.sl_price:.2f} T1=₹{entry.t1_price:.2f} "
            f"T2=₹{entry.t2_price:.2f}"
        )
        return position

    def handle_signal(
        self,
        signal: TradeSignal,
        fill_premium: float,
        fill_time: datetime,
        nifty_ltp: float = 0.0,
    ) -> Optional[TradeRecord]:
        """
        Process a TradeSignal and update position state.
        Called by main.py AFTER the order has been filled.

        Returns:
            TradeRecord if trade is fully closed, else None
        """
        if not self.current_position:
            logger.warning("handle_signal called with no open position")
            return None

        pos = self.current_position

        if signal.signal_type == SignalType.EXIT_PARTIAL:
            pos = apply_t1_exit(
                pos, fill_premium, fill_time, signal.exit_qty
            )
            self.current_position = pos
            logger.info(
                f"T1 partial exit processed: "
                f"{signal.exit_qty} units @ ₹{fill_premium:.2f}, "
                f"remaining: {pos.qty_remaining} units, "
                f"new SL: ₹{pos.current_sl:.2f}"
            )
            return None   # Position still open

        elif signal.signal_type in (
            SignalType.EXIT_FULL,
            SignalType.HARD_EXIT,
        ):
            pos, record = apply_full_exit(
                pos, fill_premium, fill_time,
                signal.exit_qty, signal.exit_reason, nifty_ltp,
            )
            self.current_position = pos   # state = CLOSED
            self.trade_records.append(record)
            # trade_history is the same list — no extra step needed

            logger.info(
                f"Position fully closed: {record.trade_id} | "
                f"{record.exit_reason} | "
                f"net P&L = ₹{record.pnl_net:.2f} | "
                f"session total = ₹{self.session_pnl_net:.2f}"
            )
            return record

        return None

    def get_eod_summary(self) -> dict:
        """Generate end-of-day summary for Telegram Alert 5."""
        wins    = [r for r in self.trade_records if r.pnl_net > 0]
        losses  = [r for r in self.trade_records if r.pnl_net <= 0]
        t1_hits = [r for r in self.trade_records if r.t1_hit]
        t2_hits = [r for r in self.trade_records if r.t2_hit]
        sl_hits = [r for r in self.trade_records if r.sl_hit]

        return {
            "date":               self.session_date.strftime("%d %b %Y (%A)"),
            "total_trades":       len(self.trade_records),
            "wins":               len(wins),
            "losses":             len(losses),
            "win_rate":           round(
                                    len(wins) / len(self.trade_records) * 100, 1
                                  ) if self.trade_records else 0,
            "t1_hits":            len(t1_hits),
            "t2_hits":            len(t2_hits),
            "sl_hits":            len(sl_hits),
            "session_pnl_gross":  self.session_pnl_gross,
            "session_pnl_net":    self.session_pnl_net,
            "best_trade":         max(
                                    (r.pnl_net for r in self.trade_records),
                                    default=0
                                  ),
            "worst_trade":        min(
                                    (r.pnl_net for r in self.trade_records),
                                    default=0
                                  ),
            "total_brokerage":    round(
                                    sum(r.brokerage_total
                                        for r in self.trade_records), 2
                                  ),
            "total_taxes":        round(
                                    sum(r.taxes_total
                                        for r in self.trade_records), 2
                                  ),
            "trade_records":      self.trade_records,
        }

    def reset_position(self):
        """Clear closed position to allow next trade."""
        if (self.current_position and
                self.current_position.state == PositionState.CLOSED):
            self.current_position = None
            logger.info("Position slot cleared — ready for next trade")


# ════════════════════════════════════════════════════════════════
# SECTION 7: ENTRY SIGNAL EVALUATOR
# ════════════════════════════════════════════════════════════════

def evaluate_entry(
    session: TradingSession,
    gate_check_passed: bool,
    direction: str,
    strike: int,
    expiry: str,
    instrument_key: str,
    current_premium: float,
    nifty_ltp: float,
) -> TradeSignal:
    """
    Evaluate whether to generate an entry signal.
    Called by main.py after gate checks pass.

    Does NOT place the order — returns a signal.
    main.py sends the order, then calls session.open_position()
    with the actual fill price.
    """
    if not gate_check_passed:
        return TradeSignal(
            signal_type = SignalType.NO_ACTION,
            message     = "Gates not all passed",
        )

    if not session.can_trade:
        reasons = []
        if session.trades_taken >= MAX_TRADES_PER_DAY:
            reasons.append(
                f"Max {MAX_TRADES_PER_DAY} trades already taken today"
            )
        if session.has_open_position:
            reasons.append("Position already open")
        if datetime.now().time() >= TRADE_END_TIME:
            reasons.append("Trade window closed (past hard exit time)")
        return TradeSignal(
            signal_type = SignalType.NO_ACTION,
            message     = " | ".join(reasons),
        )

    if not (PREMIUM_MIN <= current_premium <= PREMIUM_MAX):
        return TradeSignal(
            signal_type = SignalType.NO_ACTION,
            message     = (
                f"Premium ₹{current_premium:.2f} out of range "
                f"₹{PREMIUM_MIN}–₹{PREMIUM_MAX}"
            ),
        )

    lots        = calculate_position_size(CAPITAL, current_premium)
    qty         = lots * LOT_SIZE
    buy_costs   = calculate_brokerage_and_taxes(current_premium, qty, "buy")
    sl_premium  = round(current_premium * (1 - SL_PCT), 2)
    t1_premium  = round(current_premium * (1 + T1_PCT), 2)
    t2_premium  = round(current_premium * (1 + T2_PCT), 2)
    max_loss    = round(
        (current_premium - sl_premium) * qty + buy_costs["total"], 2
    )
    t1_gross    = round((t1_premium - current_premium) * qty, 2)
    t2_gross    = round((t2_premium - current_premium) * qty, 2)

    logger.info(
        f"ENTRY SIGNAL: {direction} {strike} | "
        f"Premium=₹{current_premium:.2f} | Lots={lots} | Qty={qty} | "
        f"SL=₹{sl_premium:.2f} T1=₹{t1_premium:.2f} T2=₹{t2_premium:.2f} | "
        f"Max loss=₹{max_loss:.2f} | T1 gross=₹{t1_gross:.2f}"
    )

    return TradeSignal(
        signal_type = SignalType.ENTRY,
        message     = (
            f"🟢 ENTRY: {direction} {strike} | "
            f"Premium ₹{current_premium:.2f} | {lots} lot(s) | "
            f"SL ₹{sl_premium:.2f} | T1 ₹{t1_premium:.2f} | "
            f"T2 ₹{t2_premium:.2f} | Max loss ₹{max_loss:.2f}"
        ),
        data = {
            "direction":        direction,
            "strike":           strike,
            "expiry":           expiry,
            "instrument_key":   instrument_key,
            "current_premium":  current_premium,
            "lots":             lots,
            "qty":              qty,
            "sl_premium":       sl_premium,
            "t1_premium":       t1_premium,
            "t2_premium":       t2_premium,
            "max_loss":         max_loss,
            "t1_gross":         t1_gross,
            "t2_gross":         t2_gross,
            "entry_costs":      buy_costs,
            "nifty_ltp":        nifty_ltp,
        },
    )


# ════════════════════════════════════════════════════════════════
# TEST BLOCK
# ════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    from datetime import datetime

    print("=== Strategy Self-Test ===\n")

    # ── Test 1: Brokerage & Tax ──────────────────────────────────────────────
    print("--- Brokerage & Tax (buy ₹100 × 65 units) ---")
    costs = calculate_brokerage_and_taxes(100.0, 65, "buy")
    for k, v in costs.items():
        print(f"  {k}: ₹{v}")

    print("\n--- Net P&L (entry ₹100, exit ₹150, 65 units) ---")
    pnl = calculate_net_pnl(100.0, 150.0, 65)
    for k, v in pnl.items():
        if not isinstance(v, dict):
            print(f"  {k}: ₹{v}")

    # ── Test 2: Position Sizing ──────────────────────────────────────────────
    print("\n--- Position Sizing ---")
    for premium in [60, 100, 200, 350]:
        lots = calculate_position_size(10000, premium)
        print(f"  Premium ₹{premium} → {lots} lot(s)")

    # ── Test 3: Session lifecycle ────────────────────────────────────────────
    print("\n--- Session Lifecycle ---")
    session = TradingSession()
    print(f"  Can trade:          {session.can_trade}")
    print(f"  Trades remaining:   {session.trades_remaining}")
    print(f"  trade_history is trade_records: "
          f"{session.trade_history is session.trade_records}")

    pos = session.open_position(
        direction      = "CE",
        strike         = 24500,
        expiry         = "2024-11-19",
        instrument_key = "NSE_FO|TEST",
        fill_premium   = 95.0,
        nifty_ltp      = 24550.0,
    )

    if pos:
        print(f"\n  Position opened: {pos.entry.trade_id}")
        print(f"  State: {pos.state.value}")
        print(f"  SL:    ₹{pos.entry.sl_price}")
        print(f"  T1:    ₹{pos.entry.t1_price}")
        print(f"  T2:    ₹{pos.entry.t2_price}")

        # Simulate T1 hit
        t1_signal = monitor_position(
            pos,
            current_premium = 143.0,
            current_time    = datetime.now().replace(hour=11, minute=0),
        )
        print(f"\n  T1 signal: {t1_signal.signal_type.value}")
        print(f"  Message:   {t1_signal.message}")

        record = session.handle_signal(
            t1_signal,
            fill_premium = 142.5,
            fill_time    = datetime.now().replace(hour=11, minute=0),
            nifty_ltp    = 24600.0,
        )
        print(f"  After T1: state={session.current_position.state.value}")
        print(f"  Remaining qty: {session.current_position.qty_remaining}")

        # Simulate T2 hit
        t2_signal = monitor_position(
            session.current_position,
            current_premium = 191.0,
            current_time    = datetime.now().replace(hour=11, minute=30),
        )
        print(f"\n  T2 signal: {t2_signal.signal_type.value}")

        record = session.handle_signal(
            t2_signal,
            fill_premium = 190.0,
            fill_time    = datetime.now().replace(hour=11, minute=30),
            nifty_ltp    = 24680.0,
        )
        if record:
            print(f"\n  Trade closed:  {record.trade_id}")
            print(f"  Exit reason:   {record.exit_reason}")
            print(f"  Gross P&L:     ₹{record.pnl_gross:.2f}")
            print(f"  Net P&L:       ₹{record.pnl_net:.2f}")
            print(f"  T1 hit: {record.t1_hit} | T2 hit: {record.t2_hit}")
            print(f"  Duration:      {record.duration_minutes} min")

    # EOD summary
    print("\n--- EOD Summary ---")
    summary = session.get_eod_summary()
    for k, v in summary.items():
        if k != "trade_records":
            print(f"  {k}: {v}")

    print("\n=== Self-Test Complete ===")
