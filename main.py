# ════════════════════════════════════════════════════════════════
#  main.py — SRIKAR Options Bot
#  Orchestration layer: wakes up at 9:00 AM IST every trading day,
#  runs until 3:20 PM IST. All logic delegated to modules.
# ════════════════════════════════════════════════════════════════
import time
import sys
import logging
from datetime import datetime
import pytz
import config
from data_feed import get_feed
from indicators import IndicatorSuite
from gates import run_all_gates
from strategy import TradingSession, PositionState, monitor_position  # FIX 5: import monitor_position
from risk import SessionRiskState, DrawdownTracker
from orders import OrderManager
from telegram_alerts import AlertManager

# ─────────────────────────────────────────────────────────────────
# Logging
# ─────────────────────────────────────────────────────────────────
logging.basicConfig(
    level  = logging.INFO,
    format = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger(f"{config.BOT_NAME}_Main")

IST = pytz.timezone("Asia/Kolkata")


class SrikarBot:

    def __init__(self):
        # ── Identity ──────────────────────────────────────────────────────
        self.bot_name = config.BOT_NAME

        # ── Core Modules ──────────────────────────────────────────────────
        self.feed       = get_feed()
        self.alerts     = AlertManager(
                            config.TELEGRAM_BOT_TOKEN,
                            config.TELEGRAM_CHAT_ID,
                            self.bot_name
                          )
        self.risk       = SessionRiskState()
        self.drawdown   = DrawdownTracker()
        self.orders     = OrderManager(self.feed)
        self.session    = TradingSession()
        self.indicators = IndicatorSuite()

        # ── State Flags ───────────────────────────────────────────────────
        self.is_running                 = True
        self.last_gate_fail_reason      = ""
        self.alert_0_sent               = False
        self.pre_exit_warning_sent      = False
        self.circuit_breaker_alert_sent = False

        # ── Candle Refresh Trackers ───────────────────────────────────────
        self.last_15m_refresh = None
        self.last_5m_refresh  = None

    # ─────────────────────────────────────────────────────────────────────
    # Helpers
    # ─────────────────────────────────────────────────────────────────────

    def now_time(self):
        """Returns current IST time object."""
        return datetime.now(IST).time()

    def now_dt(self):
        """Returns current IST datetime."""
        return datetime.now(IST)

    def select_itm_strike(self, spot_price: float, side: str) -> int:
        """
        1-strike ITM selection.
        CE ITM = ATM - 50 (one strike below ATM)
        PE ITM = ATM + 50 (one strike above ATM)
        """
        atm = round(spot_price / config.STRIKE_INTERVAL) * config.STRIKE_INTERVAL
        if side == "CE":
            return int(atm - config.ITM_OFFSET)
        else:
            return int(atm + config.ITM_OFFSET)

    # ─────────────────────────────────────────────────────────────────────
    # Candle Refresh (called inside loop, not every iteration)
    # ─────────────────────────────────────────────────────────────────────

    def refresh_candles_if_due(self):
        now = self.now_dt()

        # 15-min candles — refresh every 15 minutes
        if (self.last_15m_refresh is None or
                (now - self.last_15m_refresh).seconds >=
                config.CANDLE_TREND_INTERVAL * 60):
            self.feed.get_historical_data(
                config.NIFTY_INDEX_KEY,
                config.CANDLE_TREND_INTERVAL,
                config.CANDLE_HISTORY_COUNT
            )
            self.last_15m_refresh = now
            logger.info("15-min candles refreshed.")

        # 5-min candles — refresh every 5 minutes
        if (self.last_5m_refresh is None or
                (now - self.last_5m_refresh).seconds >=
                config.CANDLE_ENTRY_INTERVAL * 60):
            self.feed.get_historical_data(
                config.NIFTY_INDEX_KEY,
                config.CANDLE_ENTRY_INTERVAL,
                config.CANDLE_HISTORY_COUNT
            )
            self.last_5m_refresh = now
            logger.info("5-min candles refreshed.")

    # ─────────────────────────────────────────────────────────────────────
    # Startup
    # ─────────────────────────────────────────────────────────────────────

    def startup_sequence(self):
        logger.info(
            f"[{self.bot_name}] Starting up. "
            f"Mode: {config.TRADE_MODE.upper()}"
        )

        # 1. Authenticate
        if not self.feed.login():
            logger.error("Upstox login failed. Exiting.")
            sys.exit(1)

        # 2. Crash recovery — reconcile any existing positions (live mode only)
        if config.TRADE_MODE == "live":
            reconciled = self.orders.reconcile_on_startup()
            if reconciled:
                self.session.open_position(reconciled)
                logger.info(
                    f"Recovered existing position: "
                    f"{reconciled.instrument_key}"
                )

        # 3. Start V3 WebSocket
        self.feed.start_websocket()

        # 4. Subscribe to Nifty Index + Futures in full (5-level) mode
        self.feed.subscribe(
            [config.NIFTY_INDEX_KEY, config.NIFTY_FUT_KEY],
            mode=config.WEBSOCKET_MODE
        )

        # ── FIX 1 & 2: Wait 5 seconds for WebSocket to connect,
        #   then fetch Nifty LTP + VIX via REST before Alert 1 fires.
        #   Previously Alert 1 fired instantly → LTP not available yet
        #   → showed "Fetching..." on phone. ─────────────────────────
        logger.info(
            "Waiting 5 seconds for WebSocket + LTP to populate..."
        )
        time.sleep(5)

        nifty_ltp = None
        vix       = None

        try:
            nifty_ltp = self.feed.get_last_price(config.NIFTY_INDEX_KEY)
            logger.info(f"Nifty LTP fetched: {nifty_ltp}")
        except Exception as e:
            logger.warning(f"Could not fetch Nifty LTP: {e}")

        try:
            snap = self.feed.get_market_snapshot()
            vix  = snap.get("vix") if snap else None
            logger.info(f"India VIX fetched: {vix}")
        except Exception as e:
            logger.warning(f"Could not fetch VIX: {e}")

        # 5. Alert 1 — Bot Started (now with real LTP + VIX)
        self.alerts.bot_started(
            config.TRADE_MODE,
            config.CAPITAL,
            nifty_ltp   = nifty_ltp,
            vix         = vix,
        )

        logger.info(
            "Startup complete. Waiting for observation window (9:15 AM)."
        )

    # ─────────────────────────────────────────────────────────────────────
    # Observation Phase: 9:15 AM – 9:45 AM
    # ─────────────────────────────────────────────────────────────────────

    def observation_phase(self):
        """
        9:15–9:45 AM: Collect data, build indicators.
        No gate checks. No trades. No alerts.
        """
        logger.info(
            "Observation phase started. Fetching initial candle history..."
        )
        self.feed.get_historical_data(
            config.NIFTY_INDEX_KEY,
            config.CANDLE_TREND_INTERVAL,    # 15
            config.CANDLE_HISTORY_COUNT      # 50
        )
        self.feed.get_historical_data(
            config.NIFTY_INDEX_KEY,
            config.CANDLE_ENTRY_INTERVAL,    # 5
            config.CANDLE_HISTORY_COUNT      # 50
        )
        self.last_15m_refresh = self.now_dt()
        self.last_5m_refresh  = self.now_dt()

        # Wait loop until 9:45 AM
        while self.now_time() < config.TRADE_START_TIME:
            logger.info(
                f"Observation mode. "
                f"Trade window opens at {config.TRADE_START_TIME}. "
                f"Current: {self.now_time().strftime('%H:%M:%S')}"
            )
            time.sleep(config.OBSERVATION_LOOP_SLEEP_SEC)

        logger.info("Observation phase complete. Entering trade window.")

    # ─────────────────────────────────────────────────────────────────────
    # Shutdown
    # ─────────────────────────────────────────────────────────────────────

    def shutdown_sequence(self):
        logger.info("Shutdown sequence initiated.")

        # Alert 5 — EOD Summary
        self.alerts.send_eod_summary(
            self.session.trade_history, self.risk
        )

        # Alert 0 — No Trade Today (if no trades were taken)
        if not self.session.trade_history and not self.alert_0_sent:
            self.alerts.send_no_trade_alert(self.last_gate_fail_reason)
            self.alert_0_sent = True

        # Stop WebSocket
        self.feed.stop_websocket()
        self.is_running = False
        logger.info(f"[{self.bot_name}] Bot stopped cleanly.")

    # ─────────────────────────────────────────────────────────────────────
    # Main 1-Minute Loop
    # ─────────────────────────────────────────────────────────────────────

    def run_loop(self):
        logger.info("Main 1-minute loop started.")

        while self.is_running:
            loop_start = self.now_dt()

            try:
                now = self.now_time()

                # ── BOT STOP TIME (3:20 PM) ──────────────────────────────
                if now >= config.BOT_STOP_TIME:
                    self.shutdown_sequence()
                    break

                # ── PRE-EXIT WARNING at 3:05 PM ──────────────────────────
                if (now >= config.PRE_EXIT_WARNING_TIME and
                        not self.pre_exit_warning_sent):
                    self.alerts.send_pre_exit_warning()
                    self.pre_exit_warning_sent = True
                    logger.info("Pre-exit warning sent at 3:05 PM.")

                # ── HARD EXIT at 3:10 PM ─────────────────────────────────
                if now >= config.HARD_EXIT_TIME:
                    # FIX 3: was PositionState.NONE — use has_open_position
                    if self.session.has_open_position:
                        logger.warning(
                            "HARD EXIT: Forcing close of all positions."
                        )
                        exit_rec = self.orders.emergency_exit(
                            self.session.current_position
                        )
                        if exit_rec:
                            self.session.apply_full_exit(exit_rec)
                            self.alerts.send_trade_exited(
                                exit_rec, "HARD_EXIT_3:10PM"
                            )
                            self.risk.update_after_trade(exit_rec)
                            self.drawdown.update(self.risk.total_pnl)
                    # Wait for BOT_STOP_TIME (3:20 PM) to send EOD
                    time.sleep(config.MAIN_LOOP_SLEEP_SEC)
                    continue

                # ── REFRESH CANDLES (5-min and 15-min cadence) ───────────
                self.refresh_candles_if_due()

                # ══════════════════════════════════════════════════════════
                # BRANCH A: POSITION OPEN — Monitor SL/T1/T2/Trail
                # ══════════════════════════════════════════════════════════

                # FIX 3: was (self.session.state != PositionState.NONE)
                #         PositionState.NONE does not exist in strategy.py
                #         TradingSession exposes has_open_position instead
                if self.session.has_open_position:
                    pos = self.session.current_position

                    # Get live price from WebSocket feed
                    ltp = self.feed.get_last_price(pos.entry.instrument_key)
                    if not ltp:
                        logger.warning(
                            "LTP unavailable. Skipping monitor this cycle."
                        )
                        time.sleep(config.MAIN_LOOP_SLEEP_SEC)
                        continue

                    # Check Alert 3 — Profit milestone ≥ ₹1000
                    unrealized_pnl = (
                        (ltp - pos.entry.entry_premium) * pos.qty_remaining
                    )
                    self.alerts.check_profit_milestone(unrealized_pnl)

                    # FIX 5: monitor_position is a standalone function in
                    #   strategy.py — NOT a method on TradingSession.
                    #   Was: signal = self.session.monitor_position(ltp)
                    #   Now: signal = monitor_position(pos, ltp, self.now_dt())
                    signal = monitor_position(
                        pos,
                        current_premium = ltp,
                        current_time    = self.now_dt(),
                    )

                    if signal.signal_type.value == "EXIT_PARTIAL":
                        # T1 hit — exit 50% of position
                        exit_rec = self.orders.place_exit_order(
                            pos,
                            qty    = signal.exit_qty,
                            reason = "T1"
                        )
                        if exit_rec:
                            self.session.handle_signal(
                                signal,
                                fill_premium = exit_rec.fill_price,
                                fill_time    = self.now_dt(),
                                nifty_ltp    = self.feed.get_last_price(
                                    config.NIFTY_INDEX_KEY
                                ) or 0.0,
                            )
                            self.alerts.send_trade_exited(
                                exit_rec, "T1_TARGET"
                            )
                            self.risk.update_on_t1(exit_rec)
                            logger.info(
                                f"T1 hit. Exited {signal.exit_qty} units."
                            )

                    elif signal.signal_type.value in (
                        "EXIT_FULL", "HARD_EXIT"
                    ):
                        # SL / T2 / Trail / Hard exit — exit full remaining
                        exit_rec = self.orders.place_exit_order(
                            pos,
                            qty    = signal.exit_qty,
                            reason = signal.exit_reason.value
                              if signal.exit_reason else "EXIT"
                        )
                        if exit_rec:
                            record = self.session.handle_signal(
                                signal,
                                fill_premium = exit_rec.fill_price,
                                fill_time    = self.now_dt(),
                                nifty_ltp    = self.feed.get_last_price(
                                    config.NIFTY_INDEX_KEY
                                ) or 0.0,
                            )
                            self.alerts.send_trade_exited(
                                exit_rec,
                                signal.exit_reason.value
                                  if signal.exit_reason else "EXIT"
                            )
                            self.risk.update_after_trade(exit_rec)
                            self.drawdown.update(self.risk.total_pnl)
                            logger.info(
                                f"Full exit on signal: "
                                f"{signal.signal_type.value}"
                            )

                # ══════════════════════════════════════════════════════════
                # BRANCH B: NO POSITION — Scan for Entry
                # ══════════════════════════════════════════════════════════

                elif (now >= config.TRADE_START_TIME and
                      # FIX 4: was self.session.trades_today (does not exist)
                      #         correct attribute is trades_taken
                      self.session.trades_taken < config.MAX_TRADES_PER_DAY):

                    # 1. Get market snapshot for gate evaluation
                    snapshot = self.feed.get_market_snapshot()
                    if not snapshot:
                        logger.warning(
                            "Market snapshot unavailable. "
                            "Skipping entry scan."
                        )
                        time.sleep(config.MAIN_LOOP_SLEEP_SEC)
                        continue

                    # 2. Run all 12 gates
                    gate_results = run_all_gates(snapshot, self.indicators)
                    if not gate_results.passed:
                        self.last_gate_fail_reason = gate_results.fail_reason
                        logger.info(
                            f"Gates failed: {gate_results.fail_reason}"
                        )
                    else:
                        # 3. Pre-trade risk checks
                        risk_pass, risk_msg = self.risk.check_pre_trade_risk(
                            config.CAPITAL
                        )
                        if not risk_pass:
                            self.last_gate_fail_reason = (
                                f"Risk Block: {risk_msg}"
                            )
                            if not self.circuit_breaker_alert_sent:
                                self.alerts.send_circuit_breaker_alert(
                                    risk_msg
                                )
                                self.circuit_breaker_alert_sent = True
                            logger.warning(
                                f"Risk check blocked trade: {risk_msg}"
                            )
                        else:
                            # 4. Select 1-strike ITM
                            side         = gate_results.direction
                            spot         = snapshot["index_ltp"]
                            strike_price = self.select_itm_strike(spot, side)

                            # 5. Resolve option instrument key from broker
                            opt_key = self.feed.search_option_symbol(
                                config.NIFTY_SYMBOL, strike_price, side
                            )
                            if not opt_key:
                                logger.warning(
                                    f"Could not resolve option key for "
                                    f"{config.NIFTY_SYMBOL} "
                                    f"{strike_price} {side}"
                                )
                            else:
                                # 6. Place entry order
                                entry_rec = self.orders.place_entry_order(
                                    opt_key, config.LOT_SIZE, side
                                )
                                if entry_rec:
                                    # 7. Register position in session
                                    self.session.open_position(entry_rec)

                                    # 8. Alert 2 — Trade Taken
                                    self.alerts.send_trade_taken(
                                        entry_rec, gate_results
                                    )

                                    # 9. Subscribe option WebSocket LTP
                                    self.feed.subscribe(
                                        [opt_key],
                                        mode=config.WEBSOCKET_MODE
                                    )
                                    logger.info(
                                        f"Trade entered: {side} "
                                        f"{strike_price} @ "
                                        f"{entry_rec.entry_price}"
                                    )

            except Exception as e:
                logger.error(
                    f"Unhandled exception in main loop: {e}",
                    exc_info=True
                )
                self.alerts.send_error_alert(str(e))
                time.sleep(30)   # Brief pause before retrying
                continue

            # ── Maintain precise 1-minute loop cadence ────────────────────
            elapsed   = (self.now_dt() - loop_start).total_seconds()
            sleep_for = max(0, config.MAIN_LOOP_SLEEP_SEC - elapsed)
            time.sleep(sleep_for)


# ══════════════════════════════════════════════════════════════════
# Entry Point
# ══════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    bot = SrikarBot()

    # Phase 0: Startup (9:00 AM — login, WebSocket, Alert 1)
    bot.startup_sequence()

    # Phase 1: Wait for 9:15 AM data flow
    while bot.now_time() < config.OBSERVATION_START_TIME:
        time.sleep(30)

    # Phase 2: Observation (9:15 AM – 9:45 AM)
    bot.observation_phase()

    # Phase 3: Main loop (9:45 AM – 3:20 PM)
    bot.run_loop()
