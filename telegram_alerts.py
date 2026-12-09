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
from datetime import datetime, date, timedelta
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
        bot_token:  str = TELEGRAM_BOT_TOKEN,
        chat_id:    str = TELEGRAM_CHAT_ID,
        parse_mode: str = TELEGRAM_PARSE_MODE,
    ):
        self.bot_token  = str(bot_token).strip() if bot_token else TELEGRAM_BOT_TOKEN
        self.chat_id    = str(chat_id).strip()   if chat_id   else TELEGRAM_CHAT_ID
        self.parse_mode = parse_mode
        self.url        = self.API_URL.format(token=self.bot_token)
        self._last_send_time = 0.0
    def _send_with_mode(self, message: str, parse_mode: str) -> bool:
        """
        Internal sender. Accepts explicit parse_mode so both
        send() and send_plain() share one retry block.
        """
        if not self.bot_token or not self.chat_id:
            logger.error(
                "Telegram credentials missing. "
                "Check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID secrets."
            )
            return False
        elapsed = time.time() - self._last_send_time
        if elapsed < 0.5:
            time.sleep(0.5 - elapsed)
        payload = {
            "chat_id":    self.chat_id,
            "text":       message,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        for attempt in range(1, TELEGRAM_RETRY_ATTEMPTS + 1):
            try:
                resp = requests.post(self.url, json=payload, timeout=10)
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
    def send(self, message: str) -> bool:
        """Send with Markdown parse mode (normal alerts)."""
        return self._send_with_mode(message, self.parse_mode)
    def send_plain(self, message: str) -> bool:
        """
        FIX: Send as PLAIN TEXT — no parse_mode.
        Used for error alerts where traceback text contains
        special Markdown chars that cause HTTP 400 parse errors.
        """
        return self._send_with_mode(message, "")
# ════════════════════════════════════════════════════════════════
# SECTION 2: FORMATTING HELPERS
# ════════════════════════════════════════════════════════════════
def _now_ist() -> datetime:
    """
    FIX: Return current datetime in IST (UTC + 5:30).
    GitHub Actions runs in UTC. datetime.now() returns UTC there,
    showing wrong time (e.g. 13:51 instead of 19:21 IST).
    This fix works correctly on both GitHub Actions and local machine.
    timedelta is already imported at the top of this file.
    """
    return datetime.utcnow() + timedelta(hours=5, minutes=30)
def _now_str() -> str:
    """Return current time as HH:MM:SS in IST."""
    return _now_ist().strftime("%H:%M:%S")
def _date_str() -> str:
    """Return current date as DD Mon YYYY in IST."""
    return _now_ist().strftime("%d %b %Y")
def _mode_badge() -> str:
    return "📄 PAPER MODE" if TRADE_MODE.lower() == "paper" else "🔴 LIVE MODE"
def _pnl_emoji(pnl: float) -> str:
    if pnl > 0:   return "🟢"
    elif pnl < 0: return "🔴"
    return "⚪"
def _direction_emoji(direction: str) -> str:
    return "📈" if direction == "CE" else "📉"
def _exit_reason_emoji(reason: str) -> str:
    mapping = {
        "SL Hit":            "🛑",
        "T1 Hit (50% exit)": "✅",
        "T2 Hit (full exit)":"🎯",
        "Hard Exit":         "⏰",
        "Trailing SL Hit":   "📉",
        "Manual Exit":       "🤚",
    }
    for key, emoji in mapping.items():
        if key.lower() in reason.lower():
            return emoji
    return "🔔"
def _divider() -> str:
    return "─" * 30
def _safe(value: Any, fmt: str = ".2f", fallback: str = "N/A") -> str:
    try:
        if value is None:
            return fallback
        if fmt:
            return f"{value:{fmt}}"
        return str(value)
    except (ValueError, TypeError):
        return fallback
def _next_nifty_expiry_str() -> str:
    """
    FIX: Compute next Nifty weekly expiry dynamically.
    Nifty weekly expiry moved to TUESDAY (from Thursday).
    Returns formatted string e.g. 'Tue 15 Dec 2026'.
    If today is Tuesday, returns today (same-day expiry).
    """
    today = date.today()
    # Tuesday = weekday index 1  (Mon=0 … Sun=6)
    days_ahead = (1 - today.weekday()) % 7
    # days_ahead == 0 means today IS Tuesday — use today
    next_expiry = today + timedelta(days=days_ahead)
    return next_expiry.strftime("%a %d %b %Y")
# ════════════════════════════════════════════════════════════════
# SECTION 3: ALERT 1 — BOT STARTED
# ════════════════════════════════════════════════════════════════
def format_alert_1_bot_started(
    capital:     float           = CAPITAL,
    max_trades:  int             = MAX_TRADES_PER_DAY,
    nifty_ltp:   Optional[float] = None,
    vix:         Optional[float] = None,
    expiry_date: Optional[str]   = None,
) -> str:
    nifty_str  = f"₹{float(nifty_ltp):,.2f}" if nifty_ltp else "Fetching..."
    vix_str    = f"{float(vix):.2f}"          if vix       else "Fetching..."
    # FIX: was hardcoded "Thu 11 Dec 2026" — now computed dynamically
    expiry_str = expiry_date or _next_nifty_expiry_str()
    return (
        f"🤖 *SRIKAR — BOT STARTED*\n"
        f"{_divider()}\n"
        f"📅 Date: {_date_str()}\n"
        f"⏰ Time: {_now_str()} IST\n"
        f"{_mode_badge()}\n"
        f"{_divider()}\n"
        f"💰 Capital: ₹{capital:,.0f}\n"
        f"📊 Max Trades Today: {max_trades}\n"
        f"🎯 Next Expiry: {expiry_str}\n"
        f"📈 Nifty LTP: {nifty_str}\n"
        f"⚡ India VIX: {vix_str}\n"
        f"{_divider()}\n"
        f"⚙️ Config:\n"
        f"  SL: {SL_PCT*100:.0f}% | T1: {T1_PCT*100:.0f}% | "
        f"T2: {T2_PCT*100:.0f}% | Trail: {TRAIL_PCT*100:.0f}%\n"
        f"  Lot Size: {LOT_SIZE} | 12 Gates Active\n"
        f"{_divider()}\n"
        f"⏳ Observation: 9:15–9:45 AM\n"
        f"🟢 Trade Window: 9:45 AM – 3:10 PM\n"
        f"🔴 Hard Exit: 3:10 PM sharp"
    )
def send_alert_1(
    sender:      TelegramSender,
    capital:     float           = CAPITAL,
    max_trades:  int             = MAX_TRADES_PER_DAY,
    nifty_ltp:   Optional[float] = None,
    vix:         Optional[float] = None,
    expiry_date: Optional[str]   = None,
) -> bool:
    msg = format_alert_1_bot_started(capital, max_trades, nifty_ltp, vix, expiry_date)
    return sender.send(msg)
# ════════════════════════════════════════════════════════════════
# SECTION 4: ALERT 2 — TRADE TAKEN
# ════════════════════════════════════════════════════════════════
def format_alert_2_trade_taken(
    trade_id:           str,
    direction:          str,
    strike:             int,
    expiry:             str,
    entry_premium:      float,
    lots:               int,
    quantity:           int,
    sl_premium:         float,
    t1_premium:         float,
    t2_premium:         float,
    max_loss:           float,
    t1_profit_gross:    float,
    t2_profit_gross:    float,
    rr_ratio_t1:        float,
    rr_ratio_t2:        float,
    nifty_ltp:          float,
    breakeven_premium:  float,
    nifty_move_needed:  float,
    breakeven_nifty:    float,
    entry_costs:        float,
    trades_today:       int,
    session_pnl_so_far: float,
    order_id:           str,
    is_paper:           bool,
    gates_passed:       int             = 12,
    vix:                Optional[float] = None,
    pcr:                Optional[float] = None,
    max_pain:           Optional[float] = None,
    atm_strike:         Optional[int]   = None,
) -> str:
    dir_emoji     = _direction_emoji(direction)
    mode_str      = "📄 PAPER" if is_paper else "🔴 LIVE"
    t1_net_approx = round(t1_profit_gross - entry_costs, 2)
    t2_net_approx = round(t2_profit_gross - entry_costs, 2)
    context_lines = []
    if vix      is not None: context_lines.append(f"  ⚡ VIX: {vix:.2f}")
    if pcr      is not None: context_lines.append(f"  📊 PCR: {pcr:.3f}")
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
        f"  🛑 SL: ₹{sl_premium:.2f} (-{SL_PCT*100:.0f}% = "
        f"-₹{entry_premium - sl_premium:.2f})\n"
        f"  ✅ T1: ₹{t1_premium:.2f} (+{T1_PCT*100:.0f}% → exit 50%)\n"
        f"  🎯 T2: ₹{t2_premium:.2f} (+{T2_PCT*100:.0f}% → exit 100%)\n"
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
    sender:      TelegramSender,
    trade_data:  dict,
    order_data:  dict,
    risk_data:   dict,
    market_data: dict,
) -> bool:
    msg = format_alert_2_trade_taken(
        trade_id            = trade_data.get("trade_id", ""),
        direction           = trade_data.get("direction", ""),
        strike              = trade_data.get("strike", 0),
        expiry              = trade_data.get("expiry", ""),
        entry_premium       = order_data.get("fill_price", 0.0),
        lots                = trade_data.get("lots", 1),
        quantity            = trade_data.get("quantity", LOT_SIZE),
        sl_premium          = risk_data.get("sl_premium", 0.0),
        t1_premium          = risk_data.get("t1_premium", 0.0),
        t2_premium          = risk_data.get("t2_premium", 0.0),
        max_loss            = risk_data.get("max_loss", 0.0),
        t1_profit_gross     = risk_data.get("t1_profit_gross", 0.0),
        t2_profit_gross     = risk_data.get("t2_profit_gross", 0.0),
        rr_ratio_t1         = risk_data.get("rr_ratio_t1", 0.0),
        rr_ratio_t2         = risk_data.get("rr_ratio_t2", 0.0),
        nifty_ltp           = risk_data.get("nifty_ltp", 0.0),
        breakeven_premium   = risk_data.get("breakeven_premium", 0.0),
        nifty_move_needed   = risk_data.get("nifty_move_needed", 0.0),
        breakeven_nifty     = risk_data.get("breakeven_nifty", 0.0),
        entry_costs         = risk_data.get("entry_costs", 0.0),
        trades_today        = risk_data.get("trades_today", 1),
        session_pnl_so_far  = risk_data.get("session_pnl_so_far", 0.0),
        order_id            = order_data.get("order_id", ""),
        is_paper            = order_data.get("mode", "PAPER") == "PAPER",
        gates_passed        = trade_data.get("gates_passed", 12),
        vix                 = market_data.get("vix"),
        pcr                 = market_data.get("pcr"),
        max_pain            = market_data.get("max_pain"),
        atm_strike          = market_data.get("atm_strike"),
    )
    return sender.send(msg)
# ════════════════════════════════════════════════════════════════
# SECTION 5: ALERT 3 — TRADE IN PROFIT ₹1,000+
# ════════════════════════════════════════════════════════════════
def format_alert_3_profit_milestone(
    trade_id:             str,
    direction:            str,
    strike:               int,
    entry_premium:        float,
    current_premium:      float,
    unrealised_pnl_net:   float,
    unrealised_pnl_gross: float,
    quantity:             int,
    lots:                 int,
    sl_premium:           float,
    t1_premium:           float,
    t2_premium:           float,
    peak_premium:         float,
    nifty_ltp:            float,
    is_paper:             bool,
) -> str:
    pct_move    = (
        round((current_premium - entry_premium) / entry_premium * 100, 1)
        if entry_premium else 0
    )
    t1_distance = round(t1_premium - current_premium, 2)
    t2_distance = round(t2_premium - current_premium, 2)
    mode_str    = "📄 PAPER" if is_paper else "🔴 LIVE"
    dir_emoji   = _direction_emoji(direction)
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
        f"📈 Nifty: {nifty_ltp:.1f} | Qty: {quantity} units ({lots} lot)"
    )
def send_alert_3(
    sender:        TelegramSender,
    position_data: dict,
    is_paper:      bool,
) -> bool:
    msg = format_alert_3_profit_milestone(
        trade_id             = position_data.get("trade_id", ""),
        direction            = position_data.get("direction", ""),
        strike               = position_data.get("strike", 0),
        entry_premium        = position_data.get("entry_premium", 0.0),
        current_premium      = position_data.get("current_premium", 0.0),
        unrealised_pnl_net   = position_data.get("unrealised_pnl_net", 0.0),
        unrealised_pnl_gross = position_data.get("unrealised_pnl_gross", 0.0),
        quantity             = position_data.get("quantity", LOT_SIZE),
        lots                 = position_data.get("lots", 1),
        sl_premium           = position_data.get("sl_premium", 0.0),
        t1_premium           = position_data.get("t1_premium", 0.0),
        t2_premium           = position_data.get("t2_premium", 0.0),
        peak_premium         = position_data.get("peak_premium", 0.0),
        nifty_ltp            = position_data.get("nifty_ltp", 0.0),
        is_paper             = is_paper,
    )
    return sender.send(msg)
# ════════════════════════════════════════════════════════════════
# SECTION 6: ALERT 4 — TRADE EXITED
# ════════════════════════════════════════════════════════════════
def format_alert_4_trade_exited(
    trade_id:          str,
    direction:         str,
    strike:            int,
    expiry:            str,
    entry_premium:     float,
    exit_premium:      float,
    exit_premium_avg:  float,
    exit_reason:       str,
    lots:              int,
    quantity:          int,
    entry_time:        str,
    exit_time:         str,
    duration_minutes:  float,
    pnl_gross:         float,
    pnl_net:           float,
    brokerage_total:   float,
    taxes_total:       float,
    slippage_cost:     float,
    t1_hit:            bool,
    t2_hit:            bool,
    sl_hit:            bool,
    nifty_at_entry:    float,
    nifty_at_exit:     float,
    session_pnl_net:   float,
    trades_done:       int,
    is_paper:          bool,
    t1_exit_premium:   float = 0.0,
    t1_exit_qty:       int   = 0,
    final_exit_qty:    int   = 0,
) -> str:
    exit_emoji = _exit_reason_emoji(exit_reason)
    dir_emoji  = _direction_emoji(direction)
    pnl_emoji  = _pnl_emoji(pnl_net)
    mode_str   = "📄 PAPER" if is_paper else "🔴 LIVE"
    pnl_pct    = (
        round((exit_premium_avg - entry_premium) / entry_premium * 100, 1)
        if entry_premium else 0
    )
    nifty_move     = round(nifty_at_exit - nifty_at_entry, 1)
    nifty_move_str = f"+{nifty_move}" if nifty_move >= 0 else str(nifty_move)
    t1_line = ""
    if t1_hit and t1_exit_qty > 0:
        t1_pnl  = round((t1_exit_premium - entry_premium) * t1_exit_qty, 2)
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
        f"  *Net P&L: {pnl_emoji} {'+' if pnl_net >= 0 else ''}₹{pnl_net:.2f}*\n"
        f"{_divider()}\n"
        f"*NIFTY*\n"
        f"  At Entry: {nifty_at_entry:.1f}\n"
        f"  At Exit:  {nifty_at_exit:.1f} ({nifty_move_str} pts)\n"
        f"{_divider()}\n"
        f"Trade #{trades_done}/{MAX_TRADES_PER_DAY} | "
        f"Session P&L: {_pnl_emoji(session_pnl_net)} ₹{session_pnl_net:.2f}"
    )
def send_alert_4(
    sender:          TelegramSender,
    trade_record,
    session_pnl_net: float,
    trades_done:     int,
    is_paper:        bool,
    position_state:  Optional[dict] = None,
) -> bool:
    t1_exit_premium = 0.0
    t1_exit_qty     = 0
    if position_state:
        t1_exit_premium = position_state.get("t1_exit_premium", 0.0)
        t1_exit_qty     = position_state.get("t1_exit_qty", 0)
    final_exit_qty = getattr(trade_record, "quantity", LOT_SIZE) - t1_exit_qty
    msg = format_alert_4_trade_exited(
        trade_id         = getattr(trade_record, "trade_id", ""),
        direction        = getattr(trade_record, "direction", ""),
        strike           = getattr(trade_record, "strike", 0),
        expiry           = getattr(trade_record, "expiry", ""),
        entry_premium    = getattr(trade_record, "entry_premium", 0.0),
        exit_premium     = getattr(trade_record, "exit_premium_avg", 0.0),
        exit_premium_avg = getattr(trade_record, "exit_premium_avg", 0.0),
        exit_reason      = getattr(trade_record, "exit_reason", ""),
        lots             = getattr(trade_record, "lots", 1),
        quantity         = getattr(trade_record, "quantity", LOT_SIZE),
        entry_time       = getattr(
            trade_record, "entry_time", datetime.utcnow() + timedelta(hours=5, minutes=30)
        ).strftime("%H:%M:%S"),
        exit_time        = (
            getattr(trade_record, "exit_time", None)
            or (datetime.utcnow() + timedelta(hours=5, minutes=30))
        ).strftime("%H:%M:%S"),
        duration_minutes = getattr(trade_record, "duration_minutes", 0.0),
        pnl_gross        = getattr(trade_record, "pnl_gross", 0.0),
        pnl_net          = getattr(trade_record, "pnl_net", 0.0),
        brokerage_total  = getattr(trade_record, "brokerage_total", 0.0),
        taxes_total      = getattr(trade_record, "taxes_total", 0.0),
        slippage_cost    = getattr(trade_record, "slippage_cost", 0.0),
        t1_hit           = getattr(trade_record, "t1_hit", False),
        t2_hit           = getattr(trade_record, "t2_hit", False),
        sl_hit           = getattr(trade_record, "sl_hit", False),
        nifty_at_entry   = getattr(trade_record, "nifty_at_entry", 0.0),
        nifty_at_exit    = getattr(trade_record, "nifty_at_exit", 0.0),
        session_pnl_net  = session_pnl_net,
        trades_done      = trades_done,
        is_paper         = is_paper,
        t1_exit_premium  = t1_exit_premium,
        t1_exit_qty      = t1_exit_qty,
        final_exit_qty   = final_exit_qty,
    )
    return sender.send(msg)
# ════════════════════════════════════════════════════════════════
# SECTION 7: ALERT 5 — EOD SUMMARY
# ════════════════════════════════════════════════════════════════
def format_alert_5_eod_summary(
    session_summary:    dict,
    risk_report:        dict,
    order_book_summary: dict,
    is_paper:           bool,
) -> str:
    mode_str     = "📄 PAPER" if is_paper else "🔴 LIVE"
    pnl_net      = session_summary.get("session_pnl_net", 0.0)
    pnl_gross    = session_summary.get("session_pnl_gross", 0.0)
    total_trades = session_summary.get("total_trades", 0)
    wins         = session_summary.get("wins", 0)
    losses       = session_summary.get("losses", 0)
    win_rate     = session_summary.get("win_rate", 0.0)
    t1_hits      = session_summary.get("t1_hits", 0)
    t2_hits      = session_summary.get("t2_hits", 0)
    sl_hits      = session_summary.get("sl_hits", 0)
    best         = session_summary.get("best_trade", 0.0)
    worst        = session_summary.get("worst_trade", 0.0)
    total_brokerage = session_summary.get("total_brokerage", 0.0)
    total_taxes     = session_summary.get("total_taxes", 0.0)
    starting_cap  = risk_report.get("starting_capital",       CAPITAL)
    current_cap   = risk_report.get("current_capital",        CAPITAL)
    max_dd_abs    = risk_report.get("max_drawdown_abs",        0.0)
    max_dd_pct    = risk_report.get("max_drawdown_pct",        0.0)
    consec_losses = risk_report.get("consecutive_losses",      0)
    cb_active     = risk_report.get("circuit_breaker_active",  False)
    trade_records = session_summary.get("trade_records", [])
    trade_lines   = []
    for i, r in enumerate(trade_records, 1):
        exit_emoji = _exit_reason_emoji(getattr(r, "exit_reason", ""))
        pnl_e      = _pnl_emoji(getattr(r, "pnl_net", 0.0))
        trade_lines.append(
            f"  #{i} {_direction_emoji(getattr(r, 'direction', ''))} "
            f"{getattr(r, 'direction', '')} {getattr(r, 'strike', 0)} | "
            f"₹{getattr(r, 'entry_premium', 0):.0f}→"
            f"₹{getattr(r, 'exit_premium_avg', 0):.0f} | "
            f"{exit_emoji} {getattr(r, 'exit_reason', '')} | "
            f"{pnl_e} ₹{getattr(r, 'pnl_net', 0):.2f} | "
            f"{getattr(r, 'duration_minutes', 0):.0f}m"
        )
    trades_str = (
        "\n".join(trade_lines) if trade_lines
        else "  No trades taken today."
    )
    if total_trades == 0:
        outcome_line = "⚪ NO TRADES TODAY"
    elif pnl_net > 0:
        outcome_line = f"🟢 NET PROFIT: ₹{pnl_net:.2f}"
    elif pnl_net < 0:
        outcome_line = f"🔴 NET LOSS: ₹{abs(pnl_net):.2f}"
    else:
        outcome_line = "⚪ BREAKEVEN"
    roc = round(pnl_net / starting_cap * 100, 2) if starting_cap > 0 else 0.0
    return (
        f"📊 *EOD SUMMARY — {_date_str()}*\n"
        f"{_divider()}\n"
        f"{mode_str}\n"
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
        f"  Best Trade:  ₹{best:.2f}\n"
        f"  Worst Trade: ₹{worst:.2f}\n"
        f"{_divider()}\n"
        f"*COSTS*\n"
        f"  Brokerage: ₹{total_brokerage:.2f}\n"
        f"  Taxes & Levies: ₹{total_taxes:.2f}\n"
        f"  Total Cost Drag: ₹{(total_brokerage + total_taxes):.2f}\n"
        f"{_divider()}\n"
        f"*CAPITAL*\n"
        f"  Start: ₹{starting_cap:,.2f}\n"
        f"  End:   ₹{current_cap:,.2f}\n"
        f"  Max Drawdown: ₹{max_dd_abs:.2f} ({max_dd_pct:.1f}%)\n"
        f"  Consec. Losses: {consec_losses}\n"
        f"  Circuit Breaker: "
        f"{'🔴 TRIGGERED' if cb_active else '🟢 OK'}\n"
        f"{_divider()}\n"
        f"*TRADE LOG*\n"
        f"{trades_str}\n"
        f"{_divider()}\n"
        f"*ORDERS*\n"
        f"  Total Placed: {order_book_summary.get('total_orders', 0)}\n"
        f"  Filled: {order_book_summary.get('filled', 0)}\n"
        f"  Failed: {order_book_summary.get('failed', 0)}\n"
        f"{_divider()}\n"
        f"Bot shutting down. See you tomorrow 🙏"
    )
def send_alert_5(
    sender:             TelegramSender,
    session_summary:    dict,
    risk_report:        dict,
    order_book_summary: dict,
    is_paper:           bool,
) -> bool:
    msg = format_alert_5_eod_summary(
        session_summary, risk_report, order_book_summary, is_paper
    )
    return sender.send(msg)
# ════════════════════════════════════════════════════════════════
# SECTION 8: ALERT 0 — NO TRADE TODAY
# ════════════════════════════════════════════════════════════════
def format_alert_0_no_trade(
    gate_check_result,
    nifty_ltp:       float,
    vix:             Optional[float],
    pcr:             Optional[float],
    max_pain:        Optional[float],
    is_paper:        bool,
    reason_override: Optional[str] = None,
) -> str:
    mode_str = "📄 PAPER" if is_paper else "🔴 LIVE"
    vix_str  = f"{vix:.2f}"      if vix      else "N/A"
    pcr_str  = f"{pcr:.3f}"      if pcr      else "N/A"
    pain_str = f"{max_pain:.0f}" if max_pain  else "N/A"
    if reason_override:
        gate_lines       = f"  ℹ️ {reason_override}"
        failed_gate_line = ""
    elif gate_check_result is None:
        gate_lines       = (
            "  ℹ️ Gates were never evaluated (no signal opportunity)"
        )
        failed_gate_line = ""
    else:
        rows = []
        for g in gate_check_result.gate_results:
            icon = "✅" if g.passed else "❌"
            rows.append(
                f"  {icon} G{g.gate_number} {g.gate_name}: {g.reason}"
            )
        gate_lines  = "\n".join(rows)
        failed_gate = gate_check_result.failed_gate
        if failed_gate:
            failed_gate_line = (
                f"\n{_divider()}\n"
                f"*BLOCKING GATE: #{failed_gate.gate_number} "
                f"— {failed_gate.gate_name}*\n"
                f"  {failed_gate.reason}"
            )
        else:
            failed_gate_line = ""
    return (
        f"🚫 *NO TRADE TODAY*\n"
        f"{_divider()}\n"
        f"📅 {_date_str()}\n"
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
        f"No trade placed. Capital preserved. See you tomorrow 🙏"
    )
def send_alert_0_no_trade(
    sender:          TelegramSender,
    gate_check_result,
    market_snapshot: dict,
    is_paper:        bool,
    reason_override: Optional[str] = None,
) -> bool:
    msg = format_alert_0_no_trade(
        gate_check_result = gate_check_result,
        nifty_ltp         = market_snapshot.get("nifty_ltp", 0.0),
        vix               = market_snapshot.get("vix"),
        pcr               = market_snapshot.get("pcr"),
        max_pain          = market_snapshot.get("max_pain"),
        is_paper          = is_paper,
        reason_override   = reason_override,
    )
    return sender.send(msg)
# ════════════════════════════════════════════════════════════════
# SECTION 9: UTILITY ALERTS
# ════════════════════════════════════════════════════════════════
def send_error_alert(
    sender:        TelegramSender,
    error_message: str,
    context:       str = "",
) -> bool:
    """
    FIX: Send as PLAIN TEXT using send_plain().
    Error messages may contain Python traceback text with
    special characters like * _ ` ' that break Telegram
    Markdown parsing and cause HTTP 400 errors.
    Plain text has no parse_mode — always safe.
    """
    mode_str = "PAPER MODE" if TRADE_MODE.lower() == "paper" else "LIVE MODE"
    # Build plain-text message — NO * _ ` markdown at all
    msg = (
        f"SRIKAR - BOT ERROR\n"
        f"{'─' * 30}\n"
        f"Date: {_date_str()} | Time: {_now_str()} IST\n"
        f"Mode: {mode_str}\n"
        f"{'─' * 30}\n"
        f"Error:\n"
        f"  {str(error_message)[:300]}\n"
    )
    if context:
        msg += (
            f"\nContext:\n"
            f"  {str(context)[:200]}\n"
        )
    msg += (
        f"{'─' * 30}\n"
        f"Check GitHub Actions logs immediately.\n"
        f"If in LIVE mode: verify positions on Upstox app."
    )
    # FIX: use send_plain() — no Markdown — prevents HTTP 400
    return sender.send_plain(msg)
def send_circuit_breaker_alert(
    sender:       TelegramSender,
    reason:       str,
    session_pnl:  float,
    trades_done:  int,
    is_paper:     bool,
) -> bool:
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
    sender:            TelegramSender,
    minutes_to_close:  int,
    has_open_position: bool,
    current_premium:   Optional[float],
    is_paper:          bool,
) -> bool:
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
        f"Hard exit at 3:10 PM sharp.\n"
        f"{position_str}\n"
        f"All positions will be squared off automatically."
    )
    return sender.send(msg)
def send_t1_notification(
    sender:        TelegramSender,
    trade_id:      str,
    direction:     str,
    strike:        int,
    t1_premium:    float,
    t1_qty:        int,
    t1_pnl_gross:  float,
    new_sl:        float,
    remaining_qty: int,
    t2_premium:    float,
    is_paper:      bool,
) -> bool:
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
# SECTION 10: ALERT MANAGER
# ════════════════════════════════════════════════════════════════
class AlertManager:
    """
    Convenience wrapper. Exposes BOTH the clean names (eod_summary,
    no_trade, etc.) AND the send_* aliases that main.py calls.
    All 7 mismatched names are covered — no more AttributeErrors.
    """
    def __init__(
        self,
        bot_token:   str = TELEGRAM_BOT_TOKEN,
        chat_id:     str = TELEGRAM_CHAT_ID,
        sender_name: str = "SRIKAR",
    ):
        self.sender      = TelegramSender(bot_token=bot_token, chat_id=chat_id)
        self.sender_name = str(sender_name).strip() if sender_name else "SRIKAR"
        self.is_paper    = TRADE_MODE.lower() != "live"
        self._profit_alert_sent: Dict[str, bool] = {}
        self._t1_alert_sent:     Dict[str, bool] = {}
        logger.info(
            f"AlertManager initialised: sender_name={self.sender_name} | "
            f"{'PAPER' if self.is_paper else 'LIVE'} mode"
        )
    # ── Internal sender ──────────────────────────────────────────────────────
    def _send(self, message: str) -> bool:
        prefixed = f"[{self.sender_name}]\n{message}"
        return self.sender.send(prefixed)
    def _send_plain(self, message: str) -> bool:
        """Plain text — no Markdown — for error alerts."""
        prefixed = f"[{self.sender_name}]\n{message}"
        return self.sender.send_plain(prefixed)
    # ════════════════════════════════════════════════════════════════════════
    # CLEAN API  (used internally and by future callers)
    # ════════════════════════════════════════════════════════════════════════
    def bot_started(
        self,
        trade_mode:  Optional[str]   = None,
        capital:     Optional[float]  = None,
        nifty_ltp:   Optional[float]  = None,
        vix:         Optional[float]  = None,
        expiry_date: Optional[str]    = None,
    ) -> bool:
        msg = format_alert_1_bot_started(
            CAPITAL, MAX_TRADES_PER_DAY, nifty_ltp, vix, expiry_date
        )
        return self._send(msg)
    def trade_taken(
        self,
        trade_data:  dict,
        order_data:  dict,
        risk_data:   dict,
        market_data: dict,
    ) -> bool:
        msg = format_alert_2_trade_taken(
            trade_id            = trade_data.get("trade_id", ""),
            direction           = trade_data.get("direction", ""),
            strike              = trade_data.get("strike", 0),
            expiry              = trade_data.get("expiry", ""),
            entry_premium       = order_data.get("fill_price", 0.0),
            lots                = trade_data.get("lots", 1),
            quantity            = trade_data.get("quantity", LOT_SIZE),
            sl_premium          = risk_data.get("sl_premium", 0.0),
            t1_premium          = risk_data.get("t1_premium", 0.0),
            t2_premium          = risk_data.get("t2_premium", 0.0),
            max_loss            = risk_data.get("max_loss", 0.0),
            t1_profit_gross     = risk_data.get("t1_profit_gross", 0.0),
            t2_profit_gross     = risk_data.get("t2_profit_gross", 0.0),
            rr_ratio_t1         = risk_data.get("rr_ratio_t1", 0.0),
            rr_ratio_t2         = risk_data.get("rr_ratio_t2", 0.0),
            nifty_ltp           = risk_data.get("nifty_ltp", 0.0),
            breakeven_premium   = risk_data.get("breakeven_premium", 0.0),
            nifty_move_needed   = risk_data.get("nifty_move_needed", 0.0),
            breakeven_nifty     = risk_data.get("breakeven_nifty", 0.0),
            entry_costs         = risk_data.get("entry_costs", 0.0),
            trades_today        = risk_data.get("trades_today", 1),
            session_pnl_so_far  = risk_data.get("session_pnl_so_far", 0.0),
            order_id            = order_data.get("order_id", ""),
            is_paper            = order_data.get("mode", "PAPER") == "PAPER",
            gates_passed        = trade_data.get("gates_passed", 12),
            vix                 = market_data.get("vix"),
            pcr                 = market_data.get("pcr"),
            max_pain            = market_data.get("max_pain"),
            atm_strike          = market_data.get("atm_strike"),
        )
        return self._send(msg)
    def check_profit_milestone(
        self,
        trade_id_or_pnl,
        position_data:    Optional[dict] = None,
        profit_threshold: float          = 1000.0,
    ) -> bool:
        """
        Accepts TWO calling styles:
          Style A (main.py): check_profit_milestone(unrealized_pnl_float)
          Style B (full):    check_profit_milestone(trade_id, position_data)
        """
        # Style A — called as check_profit_milestone(123.45)
        if position_data is None:
            pnl = float(trade_id_or_pnl)
            if pnl >= profit_threshold:
                msg = (
                    f"💰 *PROFIT MILESTONE — ₹1,000+ NET*\n"
                    f"{_divider()}\n"
                    f"⏰ {_now_str()} IST | "
                    f"{'📄 PAPER' if self.is_paper else '🔴 LIVE'}\n"
                    f"{_divider()}\n"
                    f"Unrealised P&L: 🟢 ₹{pnl:.2f}\n"
                    f"{_divider()}\n"
                    f"Position running well. Let it ride! 🚀"
                )
                return self._send(msg)
            return False
        # Style B — full position_data dict
        trade_id = str(trade_id_or_pnl)
        if self._profit_alert_sent.get(trade_id):
            return False
        pnl = position_data.get("unrealised_pnl_net", 0.0)
        if pnl >= profit_threshold:
            msg = format_alert_3_profit_milestone(
                trade_id             = position_data.get("trade_id", trade_id),
                direction            = position_data.get("direction", ""),
                strike               = position_data.get("strike", 0),
                entry_premium        = position_data.get("entry_premium", 0.0),
                current_premium      = position_data.get("current_premium", 0.0),
                unrealised_pnl_net   = position_data.get("unrealised_pnl_net", 0.0),
                unrealised_pnl_gross = position_data.get("unrealised_pnl_gross", 0.0),
                quantity             = position_data.get("quantity", LOT_SIZE),
                lots                 = position_data.get("lots", 1),
                sl_premium           = position_data.get("sl_premium", 0.0),
                t1_premium           = position_data.get("t1_premium", 0.0),
                t2_premium           = position_data.get("t2_premium", 0.0),
                peak_premium         = position_data.get("peak_premium", 0.0),
                nifty_ltp            = position_data.get("nifty_ltp", 0.0),
                is_paper             = self.is_paper,
            )
            sent = self._send(msg)
            if sent:
                self._profit_alert_sent[trade_id] = True
            return sent
        return False
    def t1_hit(
        self,
        trade_id:      str,
        direction:     str,
        strike:        int,
        t1_premium:    float,
        t1_qty:        int,
        t1_pnl_gross:  float,
        new_sl:        float,
        remaining_qty: int,
        t2_premium:    float,
    ) -> bool:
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
        session_pnl_net: float          = 0.0,
        trades_done:     int             = 0,
        position_state:  Optional[dict]  = None,
    ) -> bool:
        return send_alert_4(
            self.sender, trade_record, session_pnl_net,
            trades_done, self.is_paper, position_state,
        )
    def eod_summary(
        self,
        session_summary:    dict,
        risk_report:        dict,
        order_book_summary: dict,
    ) -> bool:
        return send_alert_5(
            self.sender, session_summary, risk_report,
            order_book_summary, self.is_paper,
        )
    def no_trade(
        self,
        gate_check_result,
        market_snapshot:  dict,
        reason_override:  Optional[str] = None,
    ) -> bool:
        return send_alert_0_no_trade(
            self.sender, gate_check_result,
            market_snapshot, self.is_paper, reason_override,
        )
    def error(self, error_message: str, context: str = "") -> bool:
        return send_error_alert(self.sender, error_message, context)
    def circuit_breaker(
        self,
        reason:      str,
        session_pnl: float = 0.0,
        trades_done: int   = 0,
    ) -> bool:
        return send_circuit_breaker_alert(
            self.sender, reason, session_pnl, trades_done, self.is_paper,
        )
    def hard_exit_warning(
        self,
        minutes_to_close:  int            = 5,
        has_open_position: bool            = False,
        current_premium:   Optional[float] = None,
    ) -> bool:
        return send_hard_exit_warning(
            self.sender, minutes_to_close,
            has_open_position, current_premium, self.is_paper,
        )
    # ════════════════════════════════════════════════════════════════════════
    # send_* ALIASES — match main.py call signatures EXACTLY
    # Every AttributeError from main.py is solved here.
    # ════════════════════════════════════════════════════════════════════════
    def send_eod_summary(self, trade_history, risk_state) -> bool:
        """main.py: self.alerts.send_eod_summary(session.trade_history, risk)"""
        trade_history = trade_history or []
        total  = len(trade_history)
        wins   = sum(1 for t in trade_history if getattr(t, "pnl_net", 0) > 0)
        losses = sum(1 for t in trade_history if getattr(t, "pnl_net", 0) < 0)
        session_summary = {
            "session_pnl_net":   getattr(risk_state, "total_pnl",        0.0),
            "session_pnl_gross": getattr(risk_state, "total_pnl_gross",  0.0),
            "total_trades":      total,
            "wins":              wins,
            "losses":            losses,
            "win_rate":          round(wins / total * 100, 1) if total else 0.0,
            "t1_hits":           sum(
                1 for t in trade_history if getattr(t, "t1_hit", False)
            ),
            "t2_hits":           sum(
                1 for t in trade_history if getattr(t, "t2_hit", False)
            ),
            "sl_hits":           sum(
                1 for t in trade_history if getattr(t, "sl_hit", False)
            ),
            "best_trade":        max(
                (getattr(t, "pnl_net", 0) for t in trade_history), default=0.0
            ),
            "worst_trade":       min(
                (getattr(t, "pnl_net", 0) for t in trade_history), default=0.0
            ),
            "total_brokerage":   sum(
                getattr(t, "brokerage_total", 0) for t in trade_history
            ),
            "total_taxes":       sum(
                getattr(t, "taxes_total", 0) for t in trade_history
            ),
            "trade_records":     trade_history,
        }
        risk_report = {
            "starting_capital":       getattr(
                risk_state, "starting_capital",       CAPITAL
            ),
            "current_capital":        getattr(
                risk_state, "current_capital",        CAPITAL
            ),
            "max_drawdown_abs":       getattr(
                risk_state, "max_drawdown_abs",       0.0
            ),
            "max_drawdown_pct":       getattr(
                risk_state, "max_drawdown_pct",       0.0
            ),
            "consecutive_losses":     getattr(
                risk_state, "consecutive_losses",     0
            ),
            "circuit_breaker_active": getattr(
                risk_state, "circuit_breaker_active", False
            ),
        }
        order_book = {
            "total_orders": total * 2,
            "filled":       total * 2,
            "failed":       0,
        }
        return self.eod_summary(session_summary, risk_report, order_book)
    def send_no_trade_alert(self, reason: str = "") -> bool:
        """main.py: self.alerts.send_no_trade_alert(self.last_gate_fail_reason)"""
        return self.no_trade(
            None,
            {"nifty_ltp": 0.0},
            reason_override=reason or "No valid trade signal today",
        )
    def send_pre_exit_warning(self) -> bool:
        """main.py: self.alerts.send_pre_exit_warning()  — called at 3:05 PM"""
        return self.hard_exit_warning(5, False)
    def send_trade_exited(
        self,
        trade_record,
        reason: str = "",
    ) -> bool:
        """main.py: self.alerts.send_trade_exited(exit_rec, signal)"""
        return self.trade_exited(trade_record, 0.0, 0)
    def send_circuit_breaker_alert(self, reason: str) -> bool:
        """main.py: self.alerts.send_circuit_breaker_alert(risk_msg)"""
        return self.circuit_breaker(reason, 0.0, 0)
    def send_trade_taken(self, entry_rec, gate_results) -> bool:
        """main.py: self.alerts.send_trade_taken(entry_rec, gate_results)"""
        trade_data = {
            "trade_id":     getattr(entry_rec, "trade_id",    ""),
            "direction":    getattr(entry_rec, "direction",   ""),
            "strike":       getattr(entry_rec, "strike",      0),
            "expiry":       getattr(entry_rec, "expiry",      ""),
            "lots":         getattr(entry_rec, "lots",        1),
            "quantity":     getattr(entry_rec, "quantity",    LOT_SIZE),
            "gates_passed": 12,
        }
        order_data = {
            "fill_price": getattr(entry_rec, "entry_price", 0.0),
            "order_id":   getattr(entry_rec, "order_id",   ""),
            "mode":       "PAPER" if self.is_paper else "LIVE",
        }
        ep  = getattr(entry_rec, "entry_price", 0.0)
        sl  = getattr(entry_rec, "sl_price",  ep * (1 - SL_PCT) if ep else 0.0)
        t1  = getattr(entry_rec, "t1_price",  ep * (1 + T1_PCT) if ep else 0.0)
        t2  = getattr(entry_rec, "t2_price",  ep * (1 + T2_PCT) if ep else 0.0)
        qty = getattr(entry_rec, "quantity",  LOT_SIZE)
        risk_data = {
            "sl_premium":         sl,
            "t1_premium":         t1,
            "t2_premium":         t2,
            "max_loss":           round((ep - sl) * qty, 2),
            "t1_profit_gross":    round((t1 - ep) * (qty // 2), 2),
            "t2_profit_gross":    round((t2 - ep) * (qty // 2), 2),
            "rr_ratio_t1":        round((t1 - ep) / (ep - sl), 2)
                                  if (ep - sl) > 0 else 0,
            "rr_ratio_t2":        round((t2 - ep) / (ep - sl), 2)
                                  if (ep - sl) > 0 else 0,
            "nifty_ltp":          0.0,
            "breakeven_premium":  ep,
            "nifty_move_needed":  0.0,
            "breakeven_nifty":    0.0,
            "entry_costs":        40.0,
            "trades_today":       1,
            "session_pnl_so_far": 0.0,
        }
        market_data = {}
        return self.trade_taken(trade_data, order_data, risk_data, market_data)
    def send_error_alert(self, error_message: str, context: str = "") -> bool:
        """
        main.py: self.alerts.send_error_alert(str(e))
        FIX: routes through error() → send_error_alert() → send_plain()
        No more HTTP 400 from traceback special characters.
        """
        return self.error(error_message, context)
