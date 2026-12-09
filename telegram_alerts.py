# ════════════════════════════════════════════════════════════════
# FILE 8: telegram_alerts.py
# Nifty Options Expiry Day BUYING Bot
#
# Responsibilities:
#   - Send all 5 Telegram alert types
#   - Send "No Trade Today" alert with gate failure reason
#   - Format all messages cleanly for mobile display
#   - Retry on send failure (network issues)
#   - Never block the main loop — async-safe send
#
# Alert Types:
#   Alert 1 → Bot started (session open)
#   Alert 2 → Trade taken (full entry details)
#   Alert 3 → Trade in profit ₹1,000+ (once per trade)
#   Alert 4 → Trade exited (SL/T1/T2/Trail/Hard — full details)
#   Alert 5 → EOD summary (all trades, session P&L)
#   Alert 0 → No Trade Today (gate failure reason)
#
# Design rules:
#   - No API calls except Telegram Bot API
#   - No business logic — only formatting + sending
#   - All functions receive pre-computed data dicts
#   - Silent on failure (logs error, does not crash bot)
#   - Every message has timestamp and trade mode label
# ════════════════════════════════════════════════════════════════

import requests
import logging
import time
from datetime import datetime
from typing import Optional, List, Dict, Any

from config import (
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    TRADE_MODE,
    CAPITAL,
    LOT_SIZE,
    SL_PCT,
    T1_PCT,
    T2_PCT,
    TRAIL_PCT,
    MAX_TRADES_PER_DAY,
    TELEGRAM_RETRY_ATTEMPTS,
    TELEGRAM_RETRY_DELAY_SEC,
    TELEGRAM_PARSE_MODE,
)

logger = logging.getLogger("telegram_alerts")


# ════════════════════════════════════════════════════════════════
# SECTION 1: TELEGRAM SENDER (Core)
# ════════════════════════════════════════════════════════════════

class TelegramSender:
    """
    Low-level Telegram Bot API sender.
    Handles retries, errors, and rate limiting.
    """

    API_URL = "https://api.telegram.org/bot{token}/sendMessage"

    def __init__(
        self,
        bot_token: str = TELEGRAM_BOT_TOKEN,
        chat_id: str = TELEGRAM_CHAT_ID,
        parse_mode: str = TELEGRAM_PARSE_MODE,
    ):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.parse_mode = parse_mode
        self.url = self.API_URL.format(token=bot_token)
        self._last_send_time = 0.0

    def send(self, message: str) -> bool:
        """
        Send a message to the configured Telegram chat.
        Retries up to TELEGRAM_RETRY_ATTEMPTS on failure.
        Returns True if sent successfully.
        
        Rate limit: Telegram allows ~30 messages/second.
        We enforce a minimum 0.5s gap between sends.
        """
        if not self.bot_token or not self.chat_id:
            logger.error(
                "Telegram credentials missing. "
                "Check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID secrets."
            )
            return False

        # Rate limit guard
        elapsed = time.time() - self._last_send_time
        if elapsed < 0.5:
            time.sleep(0.5 - elapsed)

        payload = {
            "chat_id": self.chat_id,
            "text": message,
            "parse_mode": self.parse_mode,
            "disable_web_page_preview": True,
        }

        for attempt in range(1, TELEGRAM_RETRY_ATTEMPTS + 1):
            try:
                resp = requests.post(
                    self.url,
                    json=payload,
                    timeout=10,
                )
                self._last_send_time = time.time()

                if resp.status_code == 200:
                    result = resp.json()
                    if result.get("ok"):
                        logger.info(
                            f"Telegram sent (attempt {attempt}): "
                            f"{message[:60].strip()}..."
                        )
                        return True
                    else:
                        logger.warning(
                            f"Telegram API error: {result.get('description')}"
                        )

                elif resp.status_code == 429:
                    # Rate limited — wait longer
                    retry_after = resp.json().get("parameters", {}).get(
                        "retry_after", 5
                    )
                    logger.warning(
                        f"Telegram rate limited. Waiting {retry_after}s..."
                    )
                    time.sleep(retry_after)

                else:
                    logger.warning(
                        f"Telegram HTTP {resp.status_code}: {resp.text[:200]}"
                    )

            except requests.exceptions.RequestException as e:
                logger.error(f"Telegram send error (attempt {attempt}): {e}")

            if attempt < TELEGRAM_RETRY_ATTEMPTS:
                time.sleep(TELEGRAM_RETRY_DELAY_SEC)

        logger.error(
            f"Telegram send FAILED after {TELEGRAM_RETRY_ATTEMPTS} attempts. "
            f"Message lost: {message[:80]}..."
        )
        return False


# ════════════════════════════════════════════════════════════════
# SECTION 2: FORMATTING HELPERS
# ════════════════════════════════════════════════════════════════

def _now_str() -> str:
    """Current time as HH:MM:SS IST string."""
    return datetime.now().strftime("%H:%M:%S")


def _date_str() -> str:
    """Current date as DD Mon YYYY string."""
    return datetime.now().strftime("%d %b %Y")


def _mode_badge() -> str:
    """Trade mode badge for every message."""
    return "📄 PAPER MODE" if TRADE_MODE.lower() == "paper" else "🔴 LIVE MODE"


def _pnl_emoji(pnl: float) -> str:
    """Return emoji based on P&L sign."""
    if pnl > 0:
        return "🟢"
    elif pnl < 0:
        return "🔴"
    return "⚪"


def _direction_emoji(direction: str) -> str:
    """Return emoji for CE/PE."""
    return "📈" if direction == "CE" else "📉"


def _exit_reason_emoji(reason: str) -> str:
    """Return emoji for exit reason."""
    mapping = {
        "SL Hit":           "🛑",
        "T1 Hit (50% exit)":"✅",
        "T2 Hit (full exit)":"🎯",
        "Hard Exit 1:30 PM":"⏰",
        "Trailing SL Hit":  "📉",
        "Manual Exit":      "🤚",
    }
    for key, emoji in mapping.items():
        if key.lower() in reason.lower():
            return emoji
    return "🔔"


def _divider() -> str:
    return "─" * 30


def _safe(value: Any, fmt: str = ".2f", fallback: str = "N/A") -> str:
    """Safely format a value, return fallback if None or error."""
    try:
        if value is None:
            return fallback
        if fmt:
            return f"{value:{fmt}}"
        return str(value)
    except (ValueError, TypeError):
        return fallback


# ════════════════════════════════════════════════════════════════
# SECTION 3: ALERT 1 — BOT STARTED
# ════════════════════════════════════════════════════════════════

def format_alert_1_bot_started(
    capital: float = CAPITAL,
    max_trades: int = MAX_TRADES_PER_DAY,
    nifty_ltp: Optional[float] = None,
    vix: Optional[float] = None,
    expiry_date: Optional[str] = None,
) -> str:
    """
    Alert 1: Sent at 9:00 AM when bot starts.
    Confirms bot is live, shows session config.
    """
    nifty_str = f"₹{nifty_ltp:,.2f}" if nifty_ltp else "Fetching..."
    vix_str = f"{vix:.2f}" if vix else "Fetching..."
    expiry_str = expiry_date or datetime.now().strftime("%d %b %Y")

    return (
        f"🤖 *Nifty Options Bot — STARTED*\n"
        f"{_divider()}\n"
        f"📅 Date: {_date_str()} (Expiry Day)\n"
        f"⏰ Time: {_now_str()} IST\n"
        f"{_mode_badge()}\n"
        f"{_divider()}\n"
        f"💰 Capital: ₹{capital:,.0f}\n"
        f"📊 Max Trades Today: {max_trades}\n"
        f"🎯 Expiry: {expiry_str}\n"
        f"📈 Nifty LTP: {nifty_str}\n"
        f"⚡ India VIX: {vix_str}\n"
        f"{_divider()}\n"
        f"⚙️ Config:\n"
        f"  SL: {SL_PCT*100:.0f}% | T1: {T1_PCT*100:.0f}% | "
        f"T2: {T2_PCT*100:.0f}% | Trail: {TRAIL_PCT*100:.0f}%\n"
        f"  Lot Size: {LOT_SIZE} | 12 Gates Active\n"
        f"{_divider()}\n"
        f"⏳ Observation: 9:15–9:45 AM\n"
        f"🟢 Trade Window: 9:45 AM – 1:30 PM\n"
        f"🔴 Hard Exit: 1:30 PM sharp"
    )


def send_alert_1(
    sender: TelegramSender,
    capital: float = CAPITAL,
    max_trades: int = MAX_TRADES_PER_DAY,
    nifty_ltp: Optional[float] = None,
    vix: Optional[float] = None,
    expiry_date: Optional[str] = None,
) -> bool:
    msg = format_alert_1_bot_started(capital, max_trades, nifty_ltp, vix, expiry_date)
    return sender.send(msg)


# ════════════════════════════════════════════════════════════════
# SECTION 4: ALERT 2 — TRADE TAKEN
# ════════════════════════════════════════════════════════════════

def format_alert_2_trade_taken(
    trade_id: str,
    direction: str,
    strike: int,
    expiry: str,
    entry_premium: float,
    lots: int,
    quantity: int,
    sl_premium: float,
    t1_premium: float,
    t2_premium: float,
    max_loss: float,
    t1_profit_gross: float,
    t2_profit_gross: float,
    rr_ratio_t1: float,
    rr_ratio_t2: float,
    nifty_ltp: float,
    breakeven_premium: float,
    nifty_move_needed: float,
    breakeven_nifty: float,
    entry_costs: float,
    trades_today: int,
    session_pnl_so_far: float,
    order_id: str,
    is_paper: bool,
    gates_passed: int = 12,
    vix: Optional[float] = None,
    pcr: Optional[float] = None,
    max_pain: Optional[float] = None,
    atm_strike: Optional[int] = None,
) -> str:
    """
    Alert 2: Sent immediately when trade entry order is FILLED.
    Shows all entry details, risk/reward, market context.
    """
    dir_emoji = _direction_emoji(direction)
    mode_str = "📄 PAPER" if is_paper else "🔴 LIVE"

    # Net profit estimates (approximate — gross - costs)
    t1_net_approx = round(t1_profit_gross - entry_costs, 2)
    t2_net_approx = round(t2_profit_gross - entry_costs, 2)

    # Market context lines
    context_lines = []
    if vix is not None:
        context_lines.append(f"  ⚡ VIX: {vix:.2f}")
    if pcr is not None:
        context_lines.append(f"  📊 PCR: {pcr:.3f}")
    if max_pain is not None:
        pain_dist = abs(nifty_ltp - max_pain)
        context_lines.append(
            f"  📌 Max Pain: {max_pain:.0f} ({pain_dist:.0f} pts away)"
        )
    if atm_strike is not None:
        context_lines.append(f"  🎯 ATM: {atm_strike}")
    context_str = "\n".join(context_lines) if context_lines else "  N/A"

    return (
        f"{dir_emoji} *TRADE TAKEN — {direction} {strike}*\n"
        f"{_divider()}\n"
        f"🆔 ID: `{trade_id}`\n"
        f"📋 Order: `{order_id}`\n"
        f"⏰ Time: {_now_str()} IST\n"
        f"{mode_str} | Gate {gates_passed}/12 ✅\n"
        f"{_divider()}\n"
        f"*ENTRY DETAILS*\n"
        f"  Option: NIFTY {expiry} {strike} {direction}\n"
        f"  Premium: ₹{entry_premium:.2f}\n"
        f"  Lots: {lots} ({quantity} units)\n"
        f"  Capital Used: ₹{entry_premium * quantity:,.2f}\n"
        f"  Entry Costs: ₹{entry_costs:.2f}\n"
        f"{_divider()}\n"
        f"*LEVELS*\n"
        f"  🛑 SL: ₹{sl_premium:.2f} "
        f"(-{SL_PCT*100:.0f}% = -₹{entry_premium - sl_premium:.2f})\n"
        f"  ✅ T1: ₹{t1_premium:.2f} "
        f"(+{T1_PCT*100:.0f}% → exit 50%)\n"
        f"  🎯 T2: ₹{t2_premium:.2f} "
        f"(+{T2_PCT*100:.0f}% → exit 100%)\n"
        f"{_divider()}\n"
        f"*RISK / REWARD*\n"
        f"  Max Loss (SL): ₹{max_loss:.2f}\n"
        f"  T1 Profit (gross): ₹{t1_profit_gross:.2f}\n"
        f"  T2 Profit (gross): ₹{t2_profit_gross:.2f}\n"
        f"  T1 Profit (net≈): ₹{t1_net_approx:.2f}\n"
        f"  T2 Profit (net≈): ₹{t2_net_approx:.2f}\n"
        f"  R:R at T1: {rr_ratio_t1:.2f}x\n"
        f"  R:R at T2: {rr_ratio_t2:.2f}x\n"
        f"{_divider()}\n"
        f"*BREAKEVEN*\n"
        f"  Breakeven Premium: ₹{breakeven_premium:.2f}\n"
        f"  Nifty Move Needed: {nifty_move_needed:.1f} pts\n"
        f"  Breakeven Nifty: {breakeven_nifty:.1f}\n"
        f"{_divider()}\n"
        f"*MARKET CONTEXT*\n"
        f"  📈 Nifty: {nifty_ltp:.1f}\n"
        f"{context_str}\n"
        f"{_divider()}\n"
        f"Trade #{trades_today}/{MAX_TRADES_PER_DAY} today | "
        f"Session P&L so far: {_pnl_emoji(session_pnl_so_far)} "
        f"₹{session_pnl_so_far:.2f}"
    )


def send_alert_2(
    sender: TelegramSender,
    trade_data: dict,
    order_data: dict,
    risk_data: dict,
    market_data: dict,
) -> bool:
    """
    Send Alert 2.
    
    Args:
        trade_data: From strategy.TradeEntry / evaluate_entry signal.data
        order_data: From orders.build_order_summary()
        risk_data: From risk.build_pre_trade_risk_report()
        market_data: {'vix', 'pcr', 'max_pain', 'atm_strike'}
    """
    msg = format_alert_2_trade_taken(
        trade_id=trade_data.get("trade_id", ""),
        direction=trade_data.get("direction", ""),
        strike=trade_data.get("strike", 0),
        expiry=trade_data.get("expiry", ""),
        entry_premium=order_data.get("fill_price", 0.0),
        lots=trade_data.get("lots", 1),
        quantity=trade_data.get("quantity", LOT_SIZE),
        sl_premium=risk_data.get("sl_premium", 0.0),
        t1_premium=risk_data.get("t1_premium", 0.0),
        t2_premium=risk_data.get("t2_premium", 0.0),
        max_loss=risk_data.get("max_loss", 0.0),
        t1_profit_gross=risk_data.get("t1_profit_gross", 0.0),
        t2_profit_gross=risk_data.get("t2_profit_gross", 0.0),
        rr_ratio_t1=risk_data.get("rr_ratio_t1", 0.0),
        rr_ratio_t2=risk_data.get("rr_ratio_t2", 0.0),
        nifty_ltp=risk_data.get("nifty_ltp", 0.0),
        breakeven_premium=risk_data.get("breakeven_premium", 0.0),
        nifty_move_needed=risk_data.get("nifty_move_needed", 0.0),
        breakeven_nifty=risk_data.get("breakeven_nifty", 0.0),
        entry_costs=risk_data.get("entry_costs", 0.0),
        trades_today=risk_data.get("trades_today", 1),
        session_pnl_so_far=risk_data.get("session_pnl_so_far", 0.0),
        order_id=order_data.get("order_id", ""),
        is_paper=order_data.get("mode", "PAPER") == "PAPER",
        gates_passed=trade_data.get("gates_passed", 12),
        vix=market_data.get("vix"),
        pcr=market_data.get("pcr"),
        max_pain=market_data.get("max_pain"),
        atm_strike=market_data.get("atm_strike"),
    )
    return sender.send(msg)


# ════════════════════════════════════════════════════════════════
# SECTION 5: ALERT 3 — TRADE IN PROFIT ₹1,000+
# ════════════════════════════════════════════════════════════════

def format_alert_3_profit_milestone(
    trade_id: str,
    direction: str,
    strike: int,
    entry_premium: float,
    current_premium: float,
    unrealised_pnl_net: float,
    unrealised_pnl_gross: float,
    quantity: int,
    lots: int,
    sl_premium: float,
    t1_premium: float,
    t2_premium: float,
    peak_premium: float,
    nifty_ltp: float,
    is_paper: bool,
) -> str:
    """
    Alert 3: Sent ONCE per trade when net unrealised P&L
    crosses ₹1,000+. After this, silence until exit.
    
    Shows current position status and remaining upside.
    """
    pct_move = round((current_premium - entry_premium) / entry_premium * 100, 1)
    t1_distance = round(t1_premium - current_premium, 2)
    t2_distance = round(t2_premium - current_premium, 2)
    mode_str = "📄 PAPER" if is_paper else "🔴 LIVE"
    dir_emoji = _direction_emoji(direction)

    return (
        f"💰 *PROFIT MILESTONE — ₹1,000+ NET*\n"
        f"{_divider()}\n"
        f"🆔 `{trade_id}` | {mode_str}\n"
        f"⏰ {_now_str()} IST\n"
        f"{_divider()}\n"
        f"{dir_emoji} NIFTY {strike} {direction}\n"
        f"  Entry:   ₹{entry_premium:.2f}\n"
        f"  Current: ₹{current_premium:.2f} (+{pct_move:.1f}%)\n"
        f"  Peak:    ₹{peak_premium:.2f}\n"
        f"{_divider()}\n"
        f"*UNREALISED P&L*\n"
        f"  Gross: ₹{unrealised_pnl_gross:.2f}\n"
        f"  Net:   ₹{unrealised_pnl_net:.2f} 🟢\n"
        f"{_divider()}\n"
        f"*REMAINING UPSIDE*\n"
        f"  T1 at ₹{t1_premium:.2f} "
        f"({'+' if t1_distance > 0 else ''}{t1_distance:.2f} pts)\n"
        f"  T2 at ₹{t2_premium:.2f} "
        f"({'+' if t2_distance > 0 else ''}{t2_distance:.2f} pts)\n"
        f"  SL at ₹{sl_premium:.2f} (protected)\n"
        f"{_divider()}\n"
        f"📈 Nifty: {nifty_ltp:.1f} | "
        f"Qty: {quantity} units ({lots} lot)"
    )


def send_alert_3(
    sender: TelegramSender,
    position_data: dict,
    is_paper: bool,
) -> bool:
    """
    Send Alert 3 — profit milestone.
    
    Args:
        position_data: From strategy.TradePosition live state
        is_paper: Paper mode flag
    """
    msg = format_alert_3_profit_milestone(
        trade_id=position_data.get("trade_id", ""),
        direction=position_data.get("direction", ""),
        strike=position_data.get("strike", 0),
        entry_premium=position_data.get("entry_premium", 0.0),
        current_premium=position_data.get("current_premium", 0.0),
        unrealised_pnl_net=position_data.get("unrealised_pnl_net", 0.0),
        unrealised_pnl_gross=position_data.get("unrealised_pnl_gross", 0.0),
        quantity=position_data.get("quantity", LOT_SIZE),
        lots=position_data.get("lots", 1),
        sl_premium=position_data.get("sl_premium", 0.0),
        t1_premium=position_data.get("t1_premium", 0.0),
        t2_premium=position_data.get("t2_premium", 0.0),
        peak_premium=position_data.get("peak_premium", 0.0),
        nifty_ltp=position_data.get("nifty_ltp", 0.0),
        is_paper=is_paper,
    )
    return sender.send(msg)


# ════════════════════════════════════════════════════════════════
# SECTION 6: ALERT 4 — TRADE EXITED
# ════════════════════════════════════════════════════════════════

def format_alert_4_trade_exited(
    trade_id: str,
    direction: str,
    strike: int,
    expiry: str,
    entry_premium: float,
    exit_premium: float,
    exit_premium_avg: float,
    exit_reason: str,
    lots: int,
    quantity: int,
    entry_time: str,
    exit_time: str,
    duration_minutes: float,
    pnl_gross: float,
    pnl_net: float,
    brokerage_total: float,
    taxes_total: float,
    slippage_cost: float,
    t1_hit: bool,
    t2_hit: bool,
    sl_hit: bool,
    nifty_at_entry: float,
    nifty_at_exit: float,
    session_pnl_net: float,
    trades_done: int,
    is_paper: bool,
    t1_exit_premium: float = 0.0,
    t1_exit_qty: int = 0,
    final_exit_qty: int = 0,
) -> str:
    """
    Alert 4: Sent when any trade exit is FULLY confirmed.
    (SL hit / T1+T2 / T1+Trail / Hard exit at 1:30 PM)
    Shows complete trade breakdown: entry to exit.
    """
    exit_emoji = _exit_reason_emoji(exit_reason)
    dir_emoji = _direction_emoji(direction)
    pnl_emoji = _pnl_emoji(pnl_net)
    mode_str = "📄 PAPER" if is_paper else "🔴 LIVE"

    pnl_pct = round(
        (exit_premium_avg - entry_premium) / entry_premium * 100, 1
    )
    nifty_move = round(nifty_at_exit - nifty_at_entry, 1)
    nifty_move_str = f"+{nifty_move}" if nifty_move >= 0 else str(nifty_move)

    # T1 partial exit line (if T1 was hit before final exit)
    t1_line = ""
    if t1_hit and t1_exit_qty > 0:
        t1_pnl = round((t1_exit_premium - entry_premium) * t1_exit_qty, 2)
        t1_line = (
            f"  T1 Exit: {t1_exit_qty} units @ ₹{t1_exit_premium:.2f} "
            f"(+₹{t1_pnl:.2f} gross)\n"
        )

    final_exit_line = ""
    if final_exit_qty > 0:
        final_pnl = round((exit_premium - entry_premium) * final_exit_qty, 2)
        final_exit_line = (
            f"  Final Exit: {final_exit_qty} units @ ₹{exit_premium:.2f} "
            f"({'+' if final_pnl >= 0 else ''}₹{final_pnl:.2f} gross)\n"
        )

    return (
        f"{exit_emoji} *TRADE EXITED — {exit_reason.upper()}*\n"
        f"{_divider()}\n"
        f"🆔 `{trade_id}` | {mode_str}\n"
        f"⏰ Exit: {exit_time} IST\n"
        f"{_divider()}\n"
        f"{dir_emoji} NIFTY {expiry} {strike} {direction}\n"
        f"  Entry: ₹{entry_premium:.2f} @ {entry_time}\n"
        f"  Exit:  ₹{exit_premium_avg:.2f} avg\n"
        f"  Move: {pnl_pct:+.1f}%\n"
        f"  Duration: {duration_minutes:.0f} min\n"
        f"{_divider()}\n"
        f"*EXIT BREAKDOWN*\n"
        f"{t1_line}"
        f"{final_exit_line}"
        f"{_divider()}\n"
        f"*P&L*\n"
        f"  Gross P&L:   {'+' if pnl_gross >= 0 else ''}₹{pnl_gross:.2f}\n"
        f"  Brokerage:  -₹{brokerage_total:.2f}\n"
        f"  Taxes:      -₹{taxes_total:.2f}\n"
        f"  Slippage:   -₹{slippage_cost:.2f}\n"
        f"  ──────────────────\n"
        f"  *Net P&L: {pnl_emoji} "
        f"{'+' if pnl_net >= 0 else ''}₹{pnl_net:.2f}*\n"
        f"{_divider()}\n"
        f"*NIFTY*\n"
        f"  At Entry: {nifty_at_entry:.1f}\n"
        f"  At Exit:  {nifty_at_exit:.1f} ({nifty_move_str} pts)\n"
        f"{_divider()}\n"
        f"Trade #{trades_done}/{MAX_TRADES_PER_DAY} | "
        f"Session P&L: {_pnl_emoji(session_pnl_net)} "
        f"₹{session_pnl_net:.2f}"
    )


def send_alert_4(
    sender: TelegramSender,
    trade_record,
    session_pnl_net: float,
    trades_done: int,
    is_paper: bool,
    position_state: Optional[dict] = None,
) -> bool:
    """
    Send Alert 4.
    
    Args:
        trade_record: strategy.TradeRecord dataclass instance
        session_pnl_net: Running session net P&L
        trades_done: Total trades completed today
        is_paper: Paper mode flag
        position_state: Optional extra state from TradePosition
    """
    t1_exit_premium = 0.0
    t1_exit_qty = 0
    if position_state:
        t1_exit_premium = position_state.get("t1_exit_premium", 0.0)
        t1_exit_qty = position_state.get("t1_exit_qty", 0)
    final_exit_qty = trade_record.quantity - t1_exit_qty

    msg = format_alert_4_trade_exited(
        trade_id=trade_record.trade_id,
        direction=trade_record.direction,
        strike=trade_record.strike,
        expiry=trade_record.expiry,
        entry_premium=trade_record.entry_premium,
        exit_premium=trade_record.exit_premium_avg,
        exit_premium_avg=trade_record.exit_premium_avg,
        exit_reason=trade_record.exit_reason,
        lots=trade_record.lots,
        quantity=trade_record.quantity,
        entry_time=trade_record.entry_time.strftime("%H:%M:%S"),
        exit_time=trade_record.exit_time.strftime("%H:%M:%S")
              if trade_record.exit_time else _now_str(),
        duration_minutes=trade_record.duration_minutes,
        pnl_gross=trade_record.pnl_gross,
        pnl_net=trade_record.pnl_net,
        brokerage_total=trade_record.brokerage_total,
        taxes_total=trade_record.taxes_total,
        slippage_cost=trade_record.slippage_cost,
        t1_hit=trade_record.t1_hit,
        t2_hit=trade_record.t2_hit,
        sl_hit=trade_record.sl_hit,
        nifty_at_entry=trade_record.nifty_at_entry,
        nifty_at_exit=trade_record.nifty_at_exit,
        session_pnl_net=session_pnl_net,
        trades_done=trades_done,
        is_paper=is_paper,
        t1_exit_premium=t1_exit_premium,
        t1_exit_qty=t1_exit_qty,
        final_exit_qty=final_exit_qty,
    )
    return sender.send(msg)


# ════════════════════════════════════════════════════════════════
# SECTION 7: ALERT 5 — EOD SUMMARY
# ════════════════════════════════════════════════════════════════

def format_alert_5_eod_summary(
    session_summary: dict,
    risk_report: dict,
    order_book_summary: dict,
    is_paper: bool,
) -> str:
    """
    Alert 5: Sent at 1:40 PM after hard exit and all trades closed.
    Complete session breakdown — every trade listed.
    
    Args:
        session_summary: From strategy.TradingSession.get_eod_summary()
        risk_report: From risk.build_session_risk_report()
        order_book_summary: {'total_orders', 'filled', 'failed'}
        is_paper: Paper mode flag
    """
    mode_str = "📄 PAPER" if is_paper else "🔴 LIVE"
    pnl_net = session_summary.get("session_pnl_net", 0.0)
    pnl_gross = session_summary.get("session_pnl_gross", 0.0)
    total_trades = session_summary.get("total_trades", 0)
    wins = session_summary.get("wins", 0)
    losses = session_summary.get("losses", 0)
    win_rate = session_summary.get("win_rate", 0.0)
    t1_hits = session_summary.get("t1_hits", 0)
    t2_hits = session_summary.get("t2_hits", 0)
    sl_hits = session_summary.get("sl_hits", 0)
    best = session_summary.get("best_trade", 0.0)
    worst = session_summary.get("worst_trade", 0.0)
    total_brokerage = session_summary.get("total_brokerage", 0.0)
    total_taxes = session_summary.get("total_taxes", 0.0)

    # Risk metrics
    starting_cap = risk_report.get("starting_capital", CAPITAL)
    current_cap = risk_report.get("current_capital", CAPITAL)
    max_dd_abs = risk_report.get("max_drawdown_abs", 0.0)
    max_dd_pct = risk_report.get("max_drawdown_pct", 0.0)
    consec_losses = risk_report.get("consecutive_losses", 0)
    cb_active = risk_report.get("circuit_breaker_active", False)

    # Individual trade lines
    trade_records = session_summary.get("trade_records", [])
    trade_lines = []
    for i, r in enumerate(trade_records, 1):
        exit_emoji = _exit_reason_emoji(r.exit_reason)
        pnl_e = _pnl_emoji(r.pnl_net)
        trade_lines.append(
            f"  #{i} {_direction_emoji(r.direction)} "
            f"{r.direction} {r.strike} | "
            f"₹{r.entry_premium:.0f}→₹{r.exit_premium_avg:.0f} | "
            f"{exit_emoji} {r.exit_reason} | "
            f"{pnl_e} ₹{r.pnl_net:.2f} | "
            f"{r.duration_minutes:.0f}m"
        )

    trades_str = (
        "\n".join(trade_lines)
        if trade_lines else "  No trades taken today."
    )

    # Overall outcome header
    if total_trades == 0:
        outcome_line = "⚪ NO TRADES TODAY"
    elif pnl_net > 0:
        outcome_line = f"🟢 NET PROFIT: ₹{pnl_net:.2f}"
    elif pnl_net < 0:
        outcome_line = f"🔴 NET LOSS: ₹{abs(pnl_net):.2f}"
    else:
        outcome_line = "⚪ BREAKEVEN"

    # Return on capital
    roc = round(pnl_net / starting_cap * 100, 2) if starting_cap > 0 else 0.0

    return (
        f"📊 *EOD SUMMARY — {_date_str()}*\n"
        f"{_divider()}\n"
        f"{mode_str} | Expiry Day\n"
        f"⏰ Sent: {_now_str()} IST\n"
        f"{_divider()}\n"
        f"*{outcome_line}*\n"
        f"Return on Capital: {roc:+.2f}%\n"
        f"Gross P&L: ₹{pnl_gross:.2f}\n"
        f"{_divider()}\n"
        f"*SESSION STATS*\n"
        f"  Total Trades: {total_trades}/{MAX_TRADES_PER_DAY}\n"
        f"  Wins: {wins} | Losses: {losses}\n"
        f"  Win Rate: {win_rate:.1f}%\n"
        f"  T1 Hits: {t1_hits} | T2 Hits: {t2_hits} | SL Hits: {sl_hits}\n"
        f"  Best Trade: ₹{best:.2f}\n"
        f"  Worst Trade: ₹{worst:.2f}\n"
        f"{_divider()}\n"
        f"*COSTS*\n"
        f"  Brokerage: ₹{total_brokerage:.2f}\n"
        f"  Taxes & Levies: ₹{total_taxes:.2f}\n"
        f"  Total Cost Drag: "
        f"₹{(total_brokerage + total_taxes):.2f}\n"
        f"{_divider()}\n"
        f"*CAPITAL*\n"
        f"  Start: ₹{starting_cap:,.2f}\n"
        f"  End:   ₹{current_cap:,.2f}\n"
        f"  Max Drawdown: ₹{max_dd_abs:.2f} ({max_dd_pct:.1f}%)\n"
        f"  Consec. Losses: {consec_losses}\n"
        f"  Circuit Breaker: {'🔴 TRIGGERED' if cb_active else '🟢 OK'}\n"
        f"{_divider()}\n"
        f"*TRADE LOG*\n"
        f"{trades_str}\n"
        f"{_divider()}\n"
        f"*ORDERS*\n"
        f"  Total Placed: {order_book_summary.get('total_orders', 0)}\n"
        f"  Filled: {order_book_summary.get('filled', 0)}\n"
        f"  Failed: {order_book_summary.get('failed', 0)}\n"
        f"{_divider()}\n"
        f"Bot shutting down. See you next Tuesday 🙏"
    )


def send_alert_5(
    sender: TelegramSender,
    session_summary: dict,
    risk_report: dict,
    order_book_summary: dict,
    is_paper: bool,
) -> bool:
    """Send Alert 5 — EOD summary."""
    msg = format_alert_5_eod_summary(
        session_summary, risk_report, order_book_summary, is_paper
    )
    return sender.send(msg)


# ════════════════════════════════════════════════════════════════
# SECTION 8: ALERT 0 — NO TRADE TODAY
# ════════════════════════════════════════════════════════════════

def format_alert_0_no_trade(
    gate_check_result,
    nifty_ltp: float,
    vix: Optional[float],
    pcr: Optional[float],
    max_pain: Optional[float],
    is_paper: bool,
    reason_override: Optional[str] = None,
) -> str:
    """
    Alert 0: Sent when session ends with no trade taken,
    or when circuit breaker / risk check blocks all trades.
    
    Shows gate-by-gate breakdown so user can understand
    exactly why no trade was taken.
    
    Args:
        gate_check_result: GateCheckResult from gates.py
            (can be None if gates were never run)
        reason_override: Custom reason string if gates not run
        (all others: live market data at session end)
    """
    mode_str = "📄 PAPER" if is_paper else "🔴 LIVE"
    vix_str = f"{vix:.2f}" if vix else "N/A"
    pcr_str = f"{pcr:.3f}" if pcr else "N/A"
    pain_str = f"{max_pain:.0f}" if max_pain else "N/A"

    if reason_override:
        gate_lines = f"  ℹ️ {reason_override}"
        failed_gate_line = ""
    elif gate_check_result is None:
        gate_lines = "  ℹ️ Gates were never evaluated (no signal opportunity)"
        failed_gate_line = ""
    else:
        # Build gate-by-gate status
        rows = []
        for g in gate_check_result.gate_results:
            icon = "✅" if g.passed else "❌"
            rows.append(f"  {icon} G{g.gate_number} {g.gate_name}: {g.reason}")
        gate_lines = "\n".join(rows)

        failed_gate = gate_check_result.failed_gate
        if failed_gate:
            failed_gate_line = (
                f"\n{_divider()}\n"
                f"*BLOCKING GATE: #{failed_gate.gate_number} — "
                f"{failed_gate.gate_name}*\n"
                f"  {failed_gate.reason}"
            )
        else:
            failed_gate_line = ""

    return (
        f"🚫 *NO TRADE TODAY*\n"
        f"{_divider()}\n"
        f"📅 {_date_str()} (Expiry Day)\n"
        f"⏰ {_now_str()} IST | {mode_str}\n"
        f"{_divider()}\n"
        f"*MARKET SNAPSHOT*\n"
        f"  📈 Nifty: {nifty_ltp:.1f}\n"
        f"  ⚡ VIX: {vix_str}\n"
        f"  📊 PCR: {pcr_str}\n"
        f"  📌 Max Pain: {pain_str}\n"
        f"{_divider()}\n"
        f"*GATE STATUS*\n"
        f"{gate_lines}"
        f"{failed_gate_line}\n"
        f"{_divider()}\n"
        f"No trade placed. Capital preserved. "
        f"See you next Tuesday 🙏"
    )


def send_alert_0_no_trade(
    sender: TelegramSender,
    gate_check_result,
    market_snapshot: dict,
    is_paper: bool,
    reason_override: Optional[str] = None,
) -> bool:
    """
    Send Alert 0 — No Trade Today.
    
    Args:
        gate_check_result: GateCheckResult or None
        market_snapshot: {'nifty_ltp', 'vix', 'pcr', 'max_pain'}
        is_paper: Paper mode flag
        reason_override: Custom message if gates not evaluated
    """
    msg = format_alert_0_no_trade(
        gate_check_result=gate_check_result,
        nifty_ltp=market_snapshot.get("nifty_ltp", 0.0),
        vix=market_snapshot.get("vix"),
        pcr=market_snapshot.get("pcr"),
        max_pain=market_snapshot.get("max_pain"),
        is_paper=is_paper,
        reason_override=reason_override,
    )
    return sender.send(msg)


# ════════════════════════════════════════════════════════════════
# SECTION 9: UTILITY ALERTS (Errors, Warnings, Status)
# ════════════════════════════════════════════════════════════════

def send_error_alert(
    sender: TelegramSender,
    error_message: str,
    context: str = "",
) -> bool:
    """
    Send a critical error alert.
    Used when bot encounters an unhandled exception
    or critical failure mid-session.
    """
    mode_str = "📄 PAPER" if TRADE_MODE.lower() == "paper" else "🔴 LIVE"
    msg = (
        f"🚨 *BOT ERROR*\n"
        f"{_divider()}\n"
        f"📅 {_date_str()} | ⏰ {_now_str()} IST\n"
        f"{mode_str}\n"
        f"{_divider()}\n"
        f"*Error:*\n"
        f"  {error_message}\n"
    )
    if context:
        msg += f"\n*Context:*\n  {context}\n"
    msg += (
        f"{_divider()}\n"
        f"⚠️ Check GitHub Actions logs immediately.\n"
        f"If in LIVE mode: verify positions manually on Upstox app."
    )
    return sender.send(msg)


def send_circuit_breaker_alert(
    sender: TelegramSender,
    reason: str,
    session_pnl: float,
    trades_done: int,
    is_paper: bool,
) -> bool:
    """
    Send alert when circuit breaker triggers (daily loss limit hit).
    """
    mode_str = "📄 PAPER" if is_paper else "🔴 LIVE"
    msg = (
        f"🔴 *CIRCUIT BREAKER TRIGGERED*\n"
        f"{_divider()}\n"
        f"📅 {_date_str()} | ⏰ {_now_str()} IST\n"
        f"{mode_str}\n"
        f"{_divider()}\n"
        f"*Reason:* {reason}\n"
        f"{_divider()}\n"
        f"Session P&L: {_pnl_emoji(session_pnl)} ₹{session_pnl:.2f}\n"
        f"Trades done: {trades_done}/{MAX_TRADES_PER_DAY}\n"
        f"{_divider()}\n"
        f"⛔ No more trades today. Capital protected.\n"
        f"EOD summary will follow at session end."
    )
    return sender.send(msg)


def send_hard_exit_warning(
    sender: TelegramSender,
    minutes_to_close: int,
    has_open_position: bool,
    current_premium: Optional[float],
    is_paper: bool,
) -> bool:
    """
    Send 5-minute warning before 1:30 PM hard exit.
    Gives user awareness that forced exit is imminent.
    """
    mode_str = "📄 PAPER" if is_paper else "🔴 LIVE"
    position_str = (
        f"⚠️ OPEN POSITION: premium ₹{current_premium:.2f}"
        if has_open_position and current_premium
        else "No open position."
    )
    msg = (
        f"⏰ *{minutes_to_close} MIN TO HARD EXIT*\n"
        f"{_divider()}\n"
        f"{_now_str()} IST | {mode_str}\n"
        f"Hard exit at 1:30 PM sharp.\n"
        f"{position_str}\n"
        f"All positions will be squared off automatically."
    )
    return sender.send(msg)


def send_t1_notification(
    sender: TelegramSender,
    trade_id: str,
    direction: str,
    strike: int,
    t1_premium: float,
    t1_qty: int,
    t1_pnl_gross: float,
    new_sl: float,
    remaining_qty: int,
    t2_premium: float,
    is_paper: bool,
) -> bool:
    """
    Send T1 partial exit notification.
    Separate from Alert 4 (which is for FULL close).
    Keeps user informed of partial exits in real-time.
    """
    mode_str = "📄 PAPER" if is_paper else "🔴 LIVE"
    msg = (
        f"✅ *T1 HIT — PARTIAL EXIT*\n"
        f"{_divider()}\n"
        f"🆔 `{trade_id}` | {mode_str}\n"
        f"⏰ {_now_str()} IST\n"
        f"{_divider()}\n"
        f"{_direction_emoji(direction)} NIFTY {strike} {direction}\n"
        f"  Exited: {t1_qty} units @ ₹{t1_premium:.2f}\n"
        f"  Gross P&L on T1 leg: +₹{t1_pnl_gross:.2f}\n"
        f"{_divider()}\n"
        f"*POSITION UPDATE*\n"
        f"  Remaining: {remaining_qty} units\n"
        f"  SL moved to: ₹{new_sl:.2f} (entry — locked)\n"
        f"  Trailing: ACTIVE\n"
        f"  Next target: T2 ₹{t2_premium:.2f}\n"
        f"{_divider()}\n"
        f"Position now risk-free ✅"
    )
    return sender.send(msg)


# ════════════════════════════════════════════════════════════════
# SECTION 10: ALERT MANAGER (Convenience Class)
# ════════════════════════════════════════════════════════════════

class AlertManager:
    """
    Convenience wrapper around TelegramSender.
    Tracks which alerts have been sent to prevent duplicates.
    
    Usage in main.py:
        alerts = AlertManager()
        alerts.bot_started(nifty_ltp=24500, vix=14.2)
        alerts.trade_taken(trade_data, order_data, risk_data, market_data)
        alerts.trade_exited(trade_record, session_pnl, trades_done)
    """

    def __init__(self):
        self.sender = TelegramSender()
        self.is_paper = TRADE_MODE.lower() != "live"
        # Track sent alerts to prevent duplicates
        self._profit_alert_sent: Dict[str, bool] = {}  # trade_id → sent
        self._t1_alert_sent: Dict[str, bool] = {}       # trade_id → sent
        logger.info(
            f"AlertManager initialised: "
            f"{'PAPER' if self.is_paper else 'LIVE'} mode"
        )

    def bot_started(
        self,
        nifty_ltp: Optional[float] = None,
        vix: Optional[float] = None,
        expiry_date: Optional[str] = None,
    ) -> bool:
        return send_alert_1(
            self.sender, CAPITAL, MAX_TRADES_PER_DAY,
            nifty_ltp, vix, expiry_date
        )

    def trade_taken(
        self,
        trade_data: dict,
        order_data: dict,
        risk_data: dict,
        market_data: dict,
    ) -> bool:
        return send_alert_2(
            self.sender, trade_data, order_data, risk_data, market_data
        )

    def check_profit_milestone(
        self,
        trade_id: str,
        position_data: dict,
        profit_threshold: float = 1000.0,
    ) -> bool:
        """
        Check if profit milestone reached and send Alert 3 if so.
        Only sends ONCE per trade (tracked by trade_id).
        
        Args:
            trade_id: Unique trade identifier
            position_data: Live position state dict
            profit_threshold: Net profit threshold (default ₹1,000)
        
        Returns:
            True if alert was sent, False if not (threshold not met or already sent)
        """
        if self._profit_alert_sent.get(trade_id):
            return False  # Already sent for this trade

        pnl = position_data.get("unrealised_pnl_net", 0.0)
        if pnl >= profit_threshold:
            sent = send_alert_3(self.sender, position_data, self.is_paper)
            if sent:
                self._profit_alert_sent[trade_id] = True
                logger.info(
                    f"Alert 3 (profit milestone) sent for {trade_id}: "
                    f"₹{pnl:.2f}"
                )
            return sent
        return False

    def t1_hit(
        self,
        trade_id: str,
        direction: str,
        strike: int,
        t1_premium: float,
        t1_qty: int,
        t1_pnl_gross: float,
        new_sl: float,
        remaining_qty: int,
        t2_premium: float,
    ) -> bool:
        """Send T1 partial exit notification. Only once per trade."""
        if self._t1_alert_sent.get(trade_id):
            return False
        sent = send_t1_notification(
            self.sender, trade_id, direction, strike,
            t1_premium, t1_qty, t1_pnl_gross,
            new_sl, remaining_qty, t2_premium, self.is_paper,
        )
        if sent:
            self._t1_alert_sent[trade_id] = True
        return sent

    def trade_exited(
        self,
        trade_record,
        session_pnl_net: float,
        trades_done: int,
        position_state: Optional[dict] = None,
    ) -> bool:
        return send_alert_4(
            self.sender, trade_record, session_pnl_net,
            trades_done, self.is_paper, position_state
        )

    def eod_summary(
        self,
        session_summary: dict,
        risk_report: dict,
        order_book_summary: dict,
    ) -> bool:
        return send_alert_5(
            self.sender, session_summary, risk_report,
            order_book_summary, self.is_paper
        )

    def no_trade(
        self,
        gate_check_result,
        market_snapshot: dict,
        reason_override: Optional[str] = None,
    ) -> bool:
        return send_alert_0_no_trade(
            self.sender, gate_check_result,
            market_snapshot, self.is_paper, reason_override
        )

    def error(self, error_message: str, context: str = "") -> bool:
        return send_error_alert(self.sender, error_message, context)

    def circuit_breaker(
        self,
        reason: str,
        session_pnl: float,
        trades_done: int,
    ) -> bool:
        return send_circuit_breaker_alert(
            self.sender, reason, session_pnl, trades_done, self.is_paper
        )

    def hard_exit_warning(
        self,
        minutes_to_close: int,
        has_open_position: bool,
        current_premium: Optional[float] = None,
    ) -> bool:
        return send_hard_exit_warning(
            self.sender, minutes_to_close,
            has_open_position, current_premium, self.is_paper
        )


# ════════════════════════════════════════════════════════════════
# TEST BLOCK
# ════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    print("=== Telegram Alerts Self-Test (FORMAT ONLY) ===\n")
    print("NOTE: Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to test live send.\n")

    # ── Alert 1 ──────────────────────────────────────────────
    print("=" * 50)
    print("ALERT 1 — BOT STARTED")
    print("=" * 50)
    print(format_alert_1_bot_started(
        capital=10000, nifty_ltp=24543.5, vix=13.8,
        expiry_date="19 Nov 2024"
    ))

    # ── Alert 2 ──────────────────────────────────────────────
    print("\n" + "=" * 50)
    print("ALERT 2 — TRADE TAKEN")
    print("=" * 50)
    print(format_alert_2_trade_taken(
        trade_id="T20241119_103512",
        direction="CE",
        strike=24500,
        expiry="19NOV24",
        entry_premium=95.0,
        lots=1,
        quantity=65,
        sl_premium=66.5,
        t1_premium=142.5,
        t2_premium=190.0,
        max_loss=1853.5,
        t1_profit_gross=3062.5,
        t2_profit_gross=6175.0,
        rr_ratio_t1=1.65,
        rr_ratio_t2=3.33,
        nifty_ltp=24543.5,
        breakeven_premium=98.3,
        nifty_move_needed=6.0,
        breakeven_nifty=24549.5,
        entry_costs=214.5,
        trades_today=1,
        session_pnl_so_far=0.0,
        order_id="241119000123456",
        is_paper=True,
        vix=13.8,
        pcr=1.23,
        max_pain=24300.0,
        atm_strike=24550,
    ))

    # ── Alert 3 ──────────────────────────────────────────────
    print("\n" + "=" * 50)
    print("ALERT 3 — PROFIT MILESTONE")
    print("=" * 50)
    print(format_alert_3_profit_milestone(
        trade_id="T20241119_103512",
        direction="CE",
        strike=24500,
        entry_premium=95.0,
        current_premium=131.0,
        unrealised_pnl_net=1850.0,
        unrealised_pnl_gross=2340.0,
        quantity=65,
        lots=1,
        sl_premium=66.5,
        t1_premium=142.5,
        t2_premium=190.0,
        peak_premium=132.0,
        nifty_ltp=24620.0,
        is_paper=True,
    ))

    # ── Alert 4 (SL Hit) ─────────────────────────────────────
    print("\n" + "=" * 50)
    print("ALERT 4 — TRADE EXITED (SL HIT)")
    print("=" * 50)
    print(format_alert_4_trade_exited(
        trade_id="T20241119_103512",
        direction="CE",
        strike=24500,
        expiry="19NOV24",
        entry_premium=95.0,
        exit_premium=66.5,
        exit_premium_avg=66.5,
        exit_reason="SL Hit",
        lots=1,
        quantity=65,
        entry_time="10:35:12",
        exit_time="10:52:44",
        duration_minutes=17.5,
        pnl_gross=-1852.5,
        pnl_net=-2015.3,
        brokerage_total=40.0,
        taxes_total=52.8,
        slippage_cost=130.0,
        t1_hit=False,
        t2_hit=False,
        sl_hit=True,
        nifty_at_entry=24543.5,
        nifty_at_exit=24478.0,
        session_pnl_net=-2015.3,
        trades_done=1,
        is_paper=True,
    ))

    # ── Alert 4 (T1+T2 Hit) ──────────────────────────────────
    print("\n" + "=" * 50)
    print("ALERT 4 — TRADE EXITED (T1 + T2)")
    print("=" * 50)
    print(format_alert_4_trade_exited(
        trade_id="T20241119_111030",
        direction="CE",
        strike=24500,
        expiry="19NOV24",
        entry_premium=95.0,
        exit_premium=191.0,
        exit_premium_avg=166.75,
        exit_reason="T2 Hit (full exit)",
        lots=1,
        quantity=65,
        entry_time="11:10:30",
        exit_time="12:04:15",
        duration_minutes=53.75,
        pnl_gross=4663.75,
        pnl_net=4231.5,
        brokerage_total=60.0,
        taxes_total=142.25,
        slippage_cost=130.0,
        t1_hit=True,
        t2_hit=True,
        sl_hit=False,
        nifty_at_entry=24543.5,
        nifty_at_exit=24712.0,
        session_pnl_net=4231.5,
        trades_done=2,
        is_paper=True,
        t1_exit_premium=142.5,
        t1_exit_qty=32,
        final_exit_qty=33,
    ))

    # ── Alert 5 (EOD) ────────────────────────────────────────
    print("\n" + "=" * 50)
    print("ALERT 5 — EOD SUMMARY")
    print("=" * 50)

    from dataclasses import dataclass
    from datetime import datetime

    @dataclass
    class MockRecord:
        trade_id: str
        exit_reason: str
        pnl_net: float
        pnl_gross: float
        direction: str
        strike: int
        entry_premium: float
        exit_premium_avg: float
        duration_minutes: float
        t1_hit: bool
        t2_hit: bool
        sl_hit: bool
        brokerage_total: float
        taxes_total: float

    mock_records = [
        MockRecord("T001", "SL Hit", -2015.3, -1852.5,
                   "CE", 24500, 95.0, 66.5, 17.5,
                   False, False, True, 40.0, 52.8),
        MockRecord("T002", "T2 Hit (full exit)", 4231.5, 4663.75,
                   "CE", 24550, 90.0, 180.0, 53.75,
                   True, True, False, 60.0, 142.25),
    ]

    mock_session = {
        "total_trades": 2,
        "wins": 1,
        "losses": 1,
        "win_rate": 50.0,
        "t1_hits": 1,
        "t2_hits": 1,
        "sl_hits": 1,
        "session_pnl_net": 2216.2,
        "session_pnl_gross": 2811.25,
        "best_trade": 4231.5,
        "worst_trade": -2015.3,
        "total_brokerage": 100.0,
        "total_taxes": 195.05,
        "trade_records": mock_records,
    }
    mock_risk = {
        "starting_capital": 10000.0,
        "current_capital": 12216.2,
        "max_drawdown_abs": 2015.3,
        "max_drawdown_pct": 20.15,
        "consecutive_losses": 0,
        "circuit_breaker_active": False,
    }
    mock_orders = {"total_orders": 5, "filled": 5, "failed": 0}

    print(format_alert_5_eod_summary(mock_session, mock_risk, mock_orders, True))

    # ── Alert 0 (No Trade) ───────────────────────────────────
    print("\n" + "=" * 50)
    print("ALERT 0 — NO TRADE TODAY")
    print("=" * 50)
    print(format_alert_0_no_trade(
        gate_check_result=None,
        nifty_ltp=24543.5,
        vix=18.5,
        pcr=1.05,
        max_pain=24400.0,
        is_paper=True,
        reason_override="VIX 18.5 > 17.0 — too volatile all session",
    ))

    print("\n=== Self-Test Complete ===")
    print("All formats rendered. Set credentials to test live send.")