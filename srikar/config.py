"""All settings come from environment variables (GitHub Actions secrets/vars) with documented defaults.

IMPORTANT: every strategy / risk number below is an UNTUNED PLACEHOLDER. None of them has been validated by a
backtest or by forward testing. Treat the first weeks of paper trading as the test, and change them via env vars.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import time as dtime
from typing import Dict, Optional

from .clock import parse_hhmm

LIVE_CONFIRM_PHRASE = "I_ACCEPT_REAL_MONEY_RISK"


def _s(name: str, default: str = "") -> str:
    """Unset OR empty (GitHub Actions turns an undefined variable into "") -> default."""
    v = os.environ.get(name)
    return v.strip() if v and v.strip() else default


def _f(name: str, default: float) -> float:
    v = os.environ.get(name)
    return float(v) if v not in (None, "") else default


def _i(name: str, default: int) -> int:
    v = os.environ.get(name)
    return int(float(v)) if v not in (None, "") else default


def _b(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v in (None, ""):
        return default
    return v.strip().lower() in ("1", "true", "yes", "y", "on")


def _t(name: str, default: str) -> dtime:
    return parse_hhmm(_s(name, default))


@dataclass
class Settings:
    # ---- identity / mode -------------------------------------------------------------------------------
    bot_name: str = "SRIKAR"
    mode: str = "paper"  # "paper" | "live"
    live_confirm: str = ""
    # ---- credentials ------------------------------------------------------------------------------------
    upstox_token: str = ""  # daily access token (needed for live orders)
    upstox_data_token: str = ""  # optional long-lived read-only Analytics Token, used for market data only
    upstox_algo_name: str = ""  # sent as X-Algo-Name on orders when your Upstox algo app has an Algo ID
    telegram_token: str = ""
    telegram_chat_id: str = ""
    # ---- instruments -------------------------------------------------------------------------------------
    index_key: str = "NSE_INDEX|Nifty 50"
    underlying_symbol: str = "NIFTY"
    strike_step: int = 50
    # ---- session (IST) -----------------------------------------------------------------------------------
    session_open: dtime = dtime(9, 15)
    entry_start: dtime = dtime(9, 30)
    entry_end: dtime = dtime(14, 15)
    force_exit: dtime = dtime(15, 10)
    session_end: dtime = dtime(15, 15)
    bar_minutes: int = 5
    poll_seconds: int = 5
    chain_refresh_seconds: int = 60
    heartbeat_seconds: int = 60  # status line in the Actions log; 15s while a position is open; set 5 for every poll
    max_wait_for_open_min: int = 20  # if started this many minutes before open or earlier, wait; else proceed
    # ---- S/R ladder --------------------------------------------------------------------------------------
    zone_atr_frac: float = 0.25
    zone_min_points: float = 6.0
    swing_k: int = 5
    profile_bin: float = 5.0
    strength_cap: float = 12.0
    min_zone_strength: int = 40
    # ---- signal ------------------------------------------------------------------------------------------
    vol_ratio_min: float = 1.3  # futures-volume expansion vs median of previous 20 candles
    vol_baseline_sessions: int = 10  # same-time-of-day volume baseline; falls back to last 20 candles if < 3 usable
    min_evidence: int = 2  # families needed among: volume, oi, candle (breakouts always need volume)
    oi_lookback_min: int = 15
    oi_near_strikes: int = 3
    oi_shift_threshold: float = 0.01
    iv_drop_veto: float = 0.05  # veto when ATM IV fell >5% (relative) over the OI lookback
    max_bar_atr: float = 2.5  # veto chasing an extended candle
    min_room_atr: float = 1.0  # veto if a strong opposing zone is closer than this many ATRs
    max_pierce_atr: float = 1.0
    break_atr: float = 0.10
    wick_frac: float = 0.35
    body_frac: float = 0.50
    # ---- option selection ---------------------------------------------------------------------------------
    min_dte: int = 1  # 1 = never buy on the expiry day itself
    target_delta: float = 0.55
    delta_min: float = 0.40
    delta_max: float = 0.70
    max_spread_pct: float = 3.0
    min_premium: float = 20.0
    # ---- exits (all on option premium) --------------------------------------------------------------------
    sl_pct: float = 0.20
    target_pct: float = 0.40
    be_trigger_pct: float = 0.15
    be_buffer_pct: float = 0.01
    trail_start_pct: float = 0.25
    trail_giveback: float = 0.35
    trail_alert_step_pct: float = 0.05  # Telegram trail alerts only when SL moved by >= this % of entry
    # ---- risk ------------------------------------------------------------------------------------------------
    max_lots: int = 1
    max_capital_per_trade: float = 30000.0
    max_loss_per_trade: float = 3000.0
    max_daily_loss: float = 5000.0
    max_trades_per_day: int = 3
    cooldown_min: int = 15
    paper_capital: float = 200000.0
    max_runtime_min: int = 0  # square off before the CI job is killed; 0 = no cap (350 by default on GitHub Actions)
    # ---- paper fill / cost model (EDIT to match your plan; only STT was verified) ------------------------------
    slippage: float = 0.10  # rupees per unit added on buys / removed on sells
    brokerage_per_order: float = 20.0
    stt_sell_pct: float = 0.0015  # options premium, sell side (0.15% from 1 Apr 2026)
    exch_txn_pct: float = 0.0003503  # approximate - verify
    sebi_per_crore: float = 10.0  # approximate - verify
    stamp_buy_pct: float = 0.00003  # approximate - verify
    gst_pct: float = 0.18
    # ---- live execution ------------------------------------------------------------------------------------------
    live_product: str = "D"  # "D" = NRML/delivery, "I" = intraday MIS
    live_buy_buffer_pct: float = 0.01
    live_sell_buffer_pcts: tuple = (0.03, 0.06, 0.10)
    live_fill_timeout_s: int = 8
    live_skip_ip_check: bool = False
    # ---- files -----------------------------------------------------------------------------------------------------
    data_dir: str = "data"

    @property
    def is_live(self) -> bool:
        return self.mode == "live"

    def validate(self) -> list:
        """Return a list of problems (empty = OK)."""
        problems = []
        if self.mode not in ("paper", "live"):
            problems.append(f"SRIKAR_MODE must be 'paper' or 'live' (got {self.mode!r})")
        if not (self.upstox_token or self.upstox_data_token):
            problems.append("No Upstox token: set UPSTOX_ACCESS_TOKEN (daily) or UPSTOX_ANALYTICS_TOKEN (read-only)")
        if not self.telegram_token or not self.telegram_chat_id:
            problems.append("Telegram not configured: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
        if self.is_live:
            if self.live_confirm != LIVE_CONFIRM_PHRASE:
                problems.append(f"Live mode needs SRIKAR_LIVE_CONFIRM={LIVE_CONFIRM_PHRASE}")
            if not self.upstox_token:
                problems.append("Live mode needs the daily UPSTOX_ACCESS_TOKEN (Analytics Token cannot place orders)")
        if not (self.entry_start < self.entry_end < self.force_exit < self.session_end):
            problems.append("Times must satisfy ENTRY_START < ENTRY_END < FORCE_EXIT < SESSION_END")
        if not (0 < self.sl_pct < 1):
            problems.append("SRIKAR_SL_PCT must be between 0 and 1")
        return problems

    @property
    def data_token(self) -> str:
        """Token used for read-only market data."""
        return self.upstox_data_token or self.upstox_token


def load_settings(env: Optional[Dict[str, str]] = None) -> Settings:
    if env is not None:  # tests
        old = dict(os.environ)
        os.environ.clear()
        os.environ.update(env)
        try:
            return load_settings()
        finally:
            os.environ.clear()
            os.environ.update(old)
    P = "SRIKAR_"
    d = Settings()
    return Settings(
        bot_name="SRIKAR",
        mode=_s(P + "MODE", "paper").lower(),
        live_confirm=_s(P + "LIVE_CONFIRM"),
        upstox_token=_s("UPSTOX_ACCESS_TOKEN"),
        upstox_data_token=_s("UPSTOX_ANALYTICS_TOKEN"),
        upstox_algo_name=_s("UPSTOX_ALGO_NAME"),
        telegram_token=_s("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=_s("TELEGRAM_CHAT_ID"),
        entry_start=_t(P + "ENTRY_START", "09:30"),
        entry_end=_t(P + "ENTRY_END", "14:15"),
        force_exit=_t(P + "FORCE_EXIT", "15:10"),
        session_end=_t(P + "SESSION_END", "15:15"),
        bar_minutes=_i(P + "BAR_MINUTES", d.bar_minutes),
        poll_seconds=_i(P + "POLL_SECONDS", d.poll_seconds),
        chain_refresh_seconds=_i(P + "CHAIN_REFRESH_SECONDS", d.chain_refresh_seconds),
        heartbeat_seconds=_i(P + "HEARTBEAT_SECONDS", d.heartbeat_seconds),
        min_zone_strength=_i(P + "MIN_ZONE_STRENGTH", d.min_zone_strength),
        vol_ratio_min=_f(P + "VOL_RATIO_MIN", d.vol_ratio_min),
        min_evidence=_i(P + "MIN_EVIDENCE", d.min_evidence),
        vol_baseline_sessions=_i(P + "VOL_BASELINE_SESSIONS", d.vol_baseline_sessions),
        max_runtime_min=_i(P + "MAX_RUNTIME_MIN", 350 if _s("GITHUB_ACTIONS") == "true" else 0),
        oi_lookback_min=_i(P + "OI_LOOKBACK_MIN", d.oi_lookback_min),
        iv_drop_veto=_f(P + "IV_DROP_VETO", d.iv_drop_veto),
        min_dte=_i(P + "MIN_DTE", d.min_dte),
        target_delta=_f(P + "TARGET_DELTA", d.target_delta),
        max_spread_pct=_f(P + "MAX_SPREAD_PCT", d.max_spread_pct),
        min_premium=_f(P + "MIN_PREMIUM", d.min_premium),
        sl_pct=_f(P + "SL_PCT", d.sl_pct),
        target_pct=_f(P + "TARGET_PCT", d.target_pct),
        be_trigger_pct=_f(P + "BE_TRIGGER_PCT", d.be_trigger_pct),
        trail_start_pct=_f(P + "TRAIL_START_PCT", d.trail_start_pct),
        trail_giveback=_f(P + "TRAIL_GIVEBACK", d.trail_giveback),
        max_lots=_i(P + "MAX_LOTS", d.max_lots),
        max_capital_per_trade=_f(P + "MAX_CAPITAL_PER_TRADE", d.max_capital_per_trade),
        max_loss_per_trade=_f(P + "MAX_LOSS_PER_TRADE", d.max_loss_per_trade),
        max_daily_loss=_f(P + "MAX_DAILY_LOSS", d.max_daily_loss),
        max_trades_per_day=_i(P + "MAX_TRADES_PER_DAY", d.max_trades_per_day),
        cooldown_min=_i(P + "COOLDOWN_MIN", d.cooldown_min),
        paper_capital=_f(P + "PAPER_CAPITAL", d.paper_capital),
        slippage=_f(P + "SLIPPAGE", d.slippage),
        brokerage_per_order=_f(P + "BROKERAGE_PER_ORDER", d.brokerage_per_order),
        exch_txn_pct=_f(P + "EXCH_TXN_PCT", d.exch_txn_pct),
        live_product=_s(P + "LIVE_PRODUCT", d.live_product).upper(),
        live_skip_ip_check=_b(P + "SKIP_IP_CHECK", False),
        data_dir=_s(P + "DATA_DIR", d.data_dir),
    )
