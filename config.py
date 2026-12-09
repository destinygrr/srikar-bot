# ════════════════════════════════════════════════════════════════
#  config.py — SRIKAR Expiry Day Bot
#  Single source of truth for ALL configuration constants.
#  Do NOT hardcode any of these values in other files.
#  All secrets come from GitHub Secrets via environment variables.
# ════════════════════════════════════════════════════════════════
import os
from datetime import time as dtime

# ─────────────────────────────────────────────────────────────────
# BOT IDENTITY
# ─────────────────────────────────────────────────────────────────
BOT_NAME = "SRIKAR"                     # Shown in all Telegram alerts

# ─────────────────────────────────────────────────────────────────
# CREDENTIALS — All from GitHub Secrets, never hardcoded
# ─────────────────────────────────────────────────────────────────
UPSTOX_API_KEY          = os.environ.get("UPSTOX_API_KEY", "")
UPSTOX_API_SECRET       = os.environ.get("UPSTOX_API_SECRET", "")
UPSTOX_ACCESS_TOKEN     = os.environ.get("UPSTOX_ACCESS_TOKEN", "")
TELEGRAM_BOT_TOKEN      = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID        = os.environ.get("TELEGRAM_CHAT_ID", "")
TRADE_MODE              = os.environ.get("TRADE_MODE", "paper").lower()   # "paper" or "live" only
CAPITAL                 = float(os.environ.get("CAPITAL", 10000))

# ─────────────────────────────────────────────────────────────────
# NIFTY INSTRUMENT KEYS (Upstox format)
# ─────────────────────────────────────────────────────────────────
NIFTY_INDEX_KEY         = "NSE_INDEX|Nifty 50"
NIFTY_FUT_KEY           = "NSE_FO|NIFTY_FUT"
NIFTY_SYMBOL            = "NIFTY"
LOT_SIZE                = 65            # Nifty weekly options lot size
STRIKE_INTERVAL         = 50            # Nifty strikes are in multiples of 50
ITM_OFFSET              = 50            # 1 strike ITM: CE = ATM-50, PE = ATM+50

# ─────────────────────────────────────────────────────────────────
# UPSTOX API ENDPOINTS
# ─────────────────────────────────────────────────────────────────
API_BASE_URL_V2         = "https://api.upstox.com/v2"
API_BASE_URL_V3         = "https://api.upstox.com/v3"
API_RATE_LIMIT_DELAY    = 0.35          # seconds between API calls (rate limit safety)

# ─────────────────────────────────────────────────────────────────
# TELEGRAM CONFIG
# ─────────────────────────────────────────────────────────────────
TELEGRAM_PARSE_MODE      = "Markdown"
TELEGRAM_RETRY_ATTEMPTS  = 3
TELEGRAM_RETRY_DELAY_SEC = 2.0

# ─────────────────────────────────────────────────────────────────
# TRADING TIME WINDOWS (IST)
# ─────────────────────────────────────────────────────────────────
BOT_START_TIME          = dtime(9, 0, 0)    # Bot wakes up, Alert 1 sent
OBSERVATION_START_TIME  = dtime(9, 15, 0)   # Data collection begins
OBSERVATION_END_TIME    = dtime(9, 45, 0)   # Observation ends, gates start
TRADE_START_TIME        = dtime(9, 45, 0)   # First trade allowed from here
PRE_EXIT_WARNING_TIME   = dtime(15, 5, 0)   # Hard exit warning sent        ← CHANGED
TRADE_END_TIME          = dtime(15, 10, 0)  # Last entry allowed before this ← CHANGED
HARD_EXIT_TIME          = dtime(15, 10, 0)  # All positions force-closed     ← CHANGED
BOT_STOP_TIME           = dtime(15, 20, 0)  # EOD summary sent, bot exits    ← CHANGED

# ─────────────────────────────────────────────────────────────────
# LOOP TIMING
# ─────────────────────────────────────────────────────────────────
MAIN_LOOP_SLEEP_SEC         = 60        # 1-minute position monitoring loop
OBSERVATION_LOOP_SLEEP_SEC  = 30        # 30-second check during 9:15–9:45

# ─────────────────────────────────────────────────────────────────
# CANDLE TIMEFRAMES
# ─────────────────────────────────────────────────────────────────
CANDLE_TREND_INTERVAL   = 15            # 15-min candles: trend, RSI, S&R, VWAP
CANDLE_ENTRY_INTERVAL   = 5             # 5-min candles: entry trigger, breakout, volume
CANDLE_MONITOR_INTERVAL = 1             # 1-min loop: SL/T1/T2/Trail monitoring only
CANDLE_HISTORY_COUNT    = 50            # Candles fetched on startup for each timeframe

# ─────────────────────────────────────────────────────────────────
# TRADE LIMITS
# ─────────────────────────────────────────────────────────────────
MAX_TRADES_PER_DAY      = 3             # Maximum trades in one session
MAX_OPEN_POSITIONS      = 1             # Only 1 position at a time

# ─────────────────────────────────────────────────────────────────
# GATE 1 — Time Window
# (Uses TRADE_START_TIME and HARD_EXIT_TIME above)
# ─────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────
# GATE 2 — Direction + VWAP (15-min candles)
# ─────────────────────────────────────────────────────────────────
VWAP_MIN_DISTANCE       = 10.0          # Nifty must be 10+ pts above/below VWAP

# ─────────────────────────────────────────────────────────────────
# GATE 3 — Max Pain
# ─────────────────────────────────────────────────────────────────
MAX_PAIN_MIN_DISTANCE   = 150.0         # Spot must be 150+ pts away from max pain

# ─────────────────────────────────────────────────────────────────
# GATE 4 — PCR (Put Call Ratio)
# ─────────────────────────────────────────────────────────────────
PCR_BULLISH_MIN         = 1.1           # PCR > 1.1 → bullish confirmation (CE trade)
PCR_BEARISH_MAX         = 0.9           # PCR < 0.9 → bearish confirmation (PE trade)

# ─────────────────────────────────────────────────────────────────
# GATE 5 — Change in OI
# ─────────────────────────────────────────────────────────────────
OI_WALL_THRESHOLD_LOTS      = 500       # OI change ≥ 500 lots = significant wall
OI_STRIKES_TO_CHECK         = 3         # Check 3 strikes each side of ATM
OI_UNWIND_CONFIRMATION      = True      # Require OI unwind on opposite side

# ─────────────────────────────────────────────────────────────────
# GATE 6 — India VIX
# ─────────────────────────────────────────────────────────────────
VIX_MIN                 = 11.0          # VIX below this = too calm, skip
VIX_MAX                 = 17.0          # VIX above this = too risky, skip

# ─────────────────────────────────────────────────────────────────
# GATE 7 — Premium Filter
# ─────────────────────────────────────────────────────────────────
PREMIUM_MIN             = 40.0          # Option premium minimum ₹40
PREMIUM_MAX             = 400.0         # Option premium maximum ₹400

# ─────────────────────────────────────────────────────────────────
# GATE 8 — S&R Breakout (15-min levels, 5-min trigger)
# ─────────────────────────────────────────────────────────────────
SR_BREAKOUT_MIN_PTS     = 15.0          # Must break S&R by 15+ points

# ─────────────────────────────────────────────────────────────────
# GATE 9 — Option Greeks
# ─────────────────────────────────────────────────────────────────
DELTA_MIN               = 0.35          # Delta must be ≥ 0.35 (ITM confirmation)
THETA_MIN               = -0.05         # abs(Theta) must be ≤ 0.05 (decay control)

# ─────────────────────────────────────────────────────────────────
# GATE 10 — Volume Spike (5-min candles)
# ─────────────────────────────────────────────────────────────────
VOLUME_SPIKE_LOOKBACK   = 10            # Compare current vol vs last 10 candles avg
VOLUME_SPIKE_THRESHOLD  = 1.5           # Current vol must be ≥ 1.5× average

# ─────────────────────────────────────────────────────────────────
# GATE 11 — RSI (15-min trend + 5-min trigger)
# ─────────────────────────────────────────────────────────────────
RSI_CE_THRESHOLD        = 55.0          # CE trade: RSI must cross above 55
RSI_PE_THRESHOLD        = 45.0          # PE trade: RSI must cross below 45
RSI_OVERBOUGHT          = 75.0          # Avoid trades if RSI > 75 (overbought)
RSI_OVERSOLD            = 25.0          # Avoid trades if RSI < 25 (oversold)

# ─────────────────────────────────────────────────────────────────
# GATE 12 — Order Book Depth (Upstox Basic Plan — 5-Level "full" mode)
# ─────────────────────────────────────────────────────────────────
ORDER_BOOK_LEVELS           = 5         # D5 = free Basic plan, 5-level depth
WEBSOCKET_MODE              = "full"    # "full" = 5-level depth (NOT "full_d30")
BID_ASK_IMBALANCE_CE_MIN    = 1.3       # Nifty Fut bid/ask ratio ≥ 1.3 for CE trade
BID_ASK_IMBALANCE_PE_MAX    = 0.7       # Nifty Fut bid/ask ratio ≤ 0.7 for PE trade
MAX_BID_ASK_SPREAD          = 5.0       # Option spread must be ≤ ₹5
IDEAL_BID_ASK_SPREAD        = 2.0       # Ideal spread target ₹2
MIN_BID_DEPTH_MULTIPLIER    = 2.0       # Exit liquidity ≥ 2× order qty
MAX_IMPACT_COST             = 3.0       # Impact cost ≤ ₹3 per unit

# ─────────────────────────────────────────────────────────────────
# POSITION SIZING — SL / TARGETS / TRAILING
# ─────────────────────────────────────────────────────────────────
SL_PCT                  = 0.30          # Stop Loss: 30% of entry premium
T1_PCT                  = 0.50          # Target 1: 50% profit → exit 50% of position
T2_PCT                  = 1.00          # Target 2: 100% profit → exit remaining 50%
TRAIL_PCT               = 0.20          # Trailing SL: 20% below peak after T1 hit
RISK_PCT_PER_TRADE      = 0.02          # Max 2% of capital risked per trade

# ─────────────────────────────────────────────────────────────────
# BROKERAGE & TRANSACTION COSTS (Upstox Basic Plan)
# ─────────────────────────────────────────────────────────────────
BROKERAGE_PER_ORDER     = 20.0          # ₹20 flat per order (buy & sell separately)
STT_PCT                 = 0.000625      # STT: 0.0625% on sell side only
SEBI_CHARGES_PCT        = 0.000001      # SEBI charges: 0.0001%
NSE_TXN_CHARGE_PCT      = 0.00053       # NSE transaction charge: 0.053%
GST_PCT                 = 0.18          # GST: 18% on (brokerage + SEBI + NSE txn)
STAMP_DUTY_PCT          = 0.00003       # Stamp duty: 0.003% on buy side only
SLIPPAGE_PTS            = 2.0           # Assumed slippage for live mode (points)
PAPER_SLIPPAGE_BUY_PTS  = 1.0           # Paper mode: simulated buy slippage
PAPER_SLIPPAGE_SELL_PTS = 1.0           # Paper mode: simulated sell slippage

# ─────────────────────────────────────────────────────────────────
# RISK MANAGEMENT
# ─────────────────────────────────────────────────────────────────
DAILY_LOSS_LIMIT_PCT                = 0.20      # 20% of capital = ₹2000 max daily loss
DAILY_LOSS_LIMIT_ABS                = 2000.0    # Hard ₹2000 absolute daily loss limit
MAX_CAPITAL_PER_TRADE_PCT           = 0.75      # Max 75% of capital in one trade
MIN_CAPITAL_TO_TRADE                = 5000.0    # Don't trade if capital drops below ₹5000
MAX_OPEN_EXPOSURE_PCT               = 0.70      # Max 70% of capital exposed at any time
CIRCUIT_BREAKER_CONSECUTIVE_LOSSES  = 2         # Stop trading after 2 consecutive losses

# ─────────────────────────────────────────────────────────────────
# ORDER EXECUTION CONFIG
# ─────────────────────────────────────────────────────────────────
ORDER_RETRY_ATTEMPTS    = 3             # Retry rejected orders up to 3 times
ORDER_RETRY_DELAY_SEC   = 1.0           # Wait 1 second between retries
ORDER_POLL_INTERVAL_SEC = 2.0           # Poll order status every 2 seconds
ORDER_POLL_MAX_ATTEMPTS = 10            # Max 10 polls before timeout
ORDER_TIMEOUT_SEC       = 25.0          # Cancel order if not filled in 25 seconds
ORDER_TYPE              = "MARKET"      # MARKET orders only — no LIMIT orders
ORDER_PRODUCT           = "MIS"         # MIS (intraday) only — no CNC

# ─────────────────────────────────────────────────────────────────
# ALERT THRESHOLDS
# ─────────────────────────────────────────────────────────────────
PROFIT_MILESTONE_THRESHOLD  = 1000.0   # Alert 3: fire when unrealised P&L ≥ ₹1000