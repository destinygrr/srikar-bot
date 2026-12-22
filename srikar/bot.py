"""SRIKAR main loop. One instance = one trading day."""
from __future__ import annotations

import logging
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from . import chain as ch
from .broker import OrderFailed
from .candles import closed_only, dedupe_sorted, merge_bars, slot_baseline
from .clock import Clock, at
from .config import Settings
from .futures import FutContract, _expiry_date, resolve_volume_future
from .journal import Journal
from .levels import build_ladder
from .models import Bar, Candle, ChainSnapshot, Position, Quote, Signal, TradeRecord
from .notifier import Alerts
from .risk import RiskManager
from .selector import pick_expiry, select_option
from .stops import on_tick, open_position
from .strategy import SignalEngine
from .upstox import AuthError, UpstoxError

log = logging.getLogger("srikar.bot")


class BotAbort(Exception):
    def __init__(self, reason: str, code: int = 0):
        super().__init__(reason)
        self.reason, self.code = reason, code


class Srikar:
    def __init__(self, cfg: Settings, md, broker, alerts: Alerts, journal: Journal, clock: Clock):
        self.cfg, self.md, self.broker, self.alerts, self.journal, self.clock = cfg, md, broker, alerts, journal, clock
        self.hist = ch.ChainHistory()
        self.engine = SignalEngine(cfg)
        self.risk = RiskManager(cfg)
        self.stop = False
        self.pos: Optional[Position] = None
        self.trades: List[TradeRecord] = []
        self.skips: Counter = Counter()
        self.hist_bars: List[Bar] = []
        self.bars: List[Bar] = []
        self.daily: List[Candle] = []
        self.fut: Optional[FutContract] = None
        self.expiries: List[str] = []
        self.chain_expiry: Optional[str] = None
        self.lot_size = 0
        self.last_bar: Optional[datetime] = None
        self.last_bar_try: Optional[datetime] = None
        self.last_chain: Optional[datetime] = None
        self.last_exit_alert: Optional[datetime] = None
        self.consec_errors = 0
        self.last_hb: Optional[datetime] = None
        self.last_ltp = 0.0
        self.session_started = False  # True once candles for today are flowing
        self.today: date = clock.now().date()

    # ================================================================================================= lifecycle
    def run(self) -> int:
        code, reason = 0, "Session complete"
        capped = self._cap_to_job_limit()
        info: Dict[str, str] = {"Mode": self.cfg.mode.upper(),
                                "Entry window": f"{self.cfg.entry_start:%H:%M}-{self.cfg.entry_end:%H:%M} IST",
                                "Square-off": f"{self.cfg.force_exit:%H:%M} IST",
                                "Max lots / trades": f"{self.cfg.max_lots} / {self.cfg.max_trades_per_day}"}
        if capped:
            info["Early square-off"] = "started early; the job time limit would cut off a later exit"
        try:
            try:
                self._init_data(info)
            finally:
                self.alerts.started(self.clock.now(), info)
            self._await_open_and_data()
            self.session_started = True
            self._loop()
            self._finish_day()
            if self.stop:
                reason = "Stopped by signal (SIGTERM/SIGINT)"
        except BotAbort as ab:
            reason, code = ab.reason, ab.code
            if self.session_started:  # an EOD summary only makes sense if the trading session actually began
                self._finish_day()
        except AuthError as exc:
            reason, code = f"Upstox token problem: {exc}. Refresh UPSTOX_ACCESS_TOKEN.", 2
            log.error(reason)
        except Exception as exc:  # noqa: BLE001
            reason, code = f"Crash: {type(exc).__name__}: {exc}", 1
            log.exception("fatal")
        finally:
            try:
                self._flatten("SHUTDOWN")
            except Exception:  # noqa: BLE001
                log.exception("flatten failed")
            self.alerts.bot_exit(reason, code)
        return code

    def _cap_to_job_limit(self) -> bool:
        """Pull square-off (and the last entry) forward if the CI job would be killed before it."""
        cfg, now = self.cfg, self.clock.now()
        if cfg.max_runtime_min <= 0:
            return False
        deadline = now + timedelta(minutes=cfg.max_runtime_min)
        if deadline >= at(now, cfg.force_exit):
            return False
        cfg.force_exit = deadline.time().replace(second=0, microsecond=0)
        last_entry = (deadline - timedelta(minutes=30)).time().replace(second=0, microsecond=0)
        cfg.entry_end = min(cfg.entry_end, last_entry)
        log.warning("Started early: square-off moved to %s, last entry %s (job time limit)",
                    f"{cfg.force_exit:%H:%M}", f"{cfg.entry_end:%H:%M}")
        return True

    # ================================================================================================= start-up
    def _init_data(self, info: Dict[str, str]) -> None:
        now = self.clock.now()
        if now.weekday() >= 5:
            raise BotAbort("Weekend - market closed")
        if now.time() >= self.cfg.force_exit:
            raise BotAbort(f"Started at {now:%H:%M} IST, after the {self.cfg.force_exit:%H:%M} square-off time - "
                           f"nothing to trade today. (To see every alert type at any hour, run the 'alert demo' "
                           f"workflow.)")
        problems = self.broker.preflight()
        if problems:
            raise BotAbort("Live pre-flight failed: " + " | ".join(problems), 1)
        rows = self.md.option_contracts(self.cfg.index_key)
        expiries, lots = set(), Counter()
        for r in rows:
            d = _expiry_date(r.get("expiry"))
            if d and d >= self.today:
                expiries.add(d.isoformat())
                if int(r.get("lot_size") or 0) > 0:
                    lots[int(r["lot_size"])] += 1
        if not expiries or not lots:
            raise BotAbort("Could not read NIFTY option expiries / lot size from Upstox", 1)
        self.expiries = sorted(expiries)
        self.lot_size = lots.most_common(1)[0][0]
        self.chain_expiry = pick_expiry(self.expiries, self.today, self.cfg.min_dte)
        if not self.chain_expiry:
            raise BotAbort("No expiry satisfies the minimum-days-to-expiry rule", 1)
        self.fut = resolve_volume_future(self.md, self.today, self.cfg.underlying_symbol)
        if not self.fut:
            raise BotAbort("Could not resolve the NIFTY futures contract needed for volume - not trading without it", 1)
        # warm-up: prior sessions (index price + futures volume) and daily candles
        frm, to = self.today - timedelta(days=8), self.today - timedelta(days=1)
        idx = self.md.history_candles(self.cfg.index_key, self.cfg.bar_minutes, frm, to)
        fut = self.md.history_candles(self.fut.key, self.cfg.bar_minutes, self.today - timedelta(days=21), to)
        self.engine.baseline, n_base = slot_baseline(fut, self.today, self.cfg.vol_baseline_sessions)
        if n_base < 3:
            self.engine.baseline = {}
        vol_method = f"same time of day, {n_base} sessions" if self.engine.baseline else "last 20 candles (too little history)"
        log.info("Volume ratio baseline: %s", vol_method)
        bars = merge_bars(idx, fut)
        dates = sorted({b.t.date() for b in bars})[-3:]
        self.hist_bars = [b for b in bars if b.t.date() in dates]
        self.daily = self.md.daily_candles(self.cfg.index_key, 12, self.today)
        if len(self.hist_bars) < 30 or not self.daily:
            raise BotAbort("Not enough historical candles to build S/R levels", 1)
        log.info("Startup OK: expiry %s, lot size %d, volume future %s, %d history candles, %d daily candles",
                 self.chain_expiry, self.lot_size, self.fut.symbol, len(self.hist_bars), len(self.daily))
        info.update({"Expiry traded": self.chain_expiry, "Lot size": str(self.lot_size),
                     "Volume source": f"{self.fut.symbol} (futures)",
                     "Volume compared with": vol_method,
                     "History": f"{len(self.hist_bars)} candles / {len(dates)} sessions"})

    def _await_open_and_data(self) -> None:
        cfg = self.cfg
        now = self.clock.now()
        open_dt = at(now, cfg.session_open)
        if now < open_dt:
            if open_dt - now > timedelta(minutes=cfg.max_wait_for_open_min):
                raise BotAbort("Started too long before the market opens", 0)
            self.clock.sleep((open_dt - now).total_seconds() + 1)
        # first candles appear shortly after 09:15; no data by 09:30 means holiday / feed problem
        deadline = at(self.clock.now(), cfg.entry_start)
        while True:
            now = self.clock.now()
            try:
                if self.md.intraday_candles(cfg.index_key, cfg.bar_minutes):
                    break
            except UpstoxError as exc:
                if isinstance(exc, AuthError):
                    raise
                log.warning("waiting for first candles: %s", exc)
            if now >= deadline:
                raise BotAbort("No NIFTY candles for today by %s - holiday or data problem" % cfg.entry_start.strftime("%H:%M"))
            self.clock.sleep(15)
        log.info("First candles of the day received - session running (status line every %ds)", self.cfg.heartbeat_seconds)
        self._refresh_chain(self.clock.now())

    # ================================================================================================= main loop
    def _loop(self) -> None:
        cfg = self.cfg
        while not self.stop:
            now = self.clock.now()
            if now >= at(now, cfg.session_end):
                return
            if now.time() >= cfg.force_exit and not self.pos:
                return
            try:
                self._tick(now)
                self.consec_errors = 0
            except AuthError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.consec_errors += 1
                log.exception("tick error (%d)", self.consec_errors)
                self.journal.event(now, f"tick error: {exc}")
                if self.consec_errors == 5:
                    self.alerts.warn(f"5 consecutive errors, still retrying. Last: {type(exc).__name__}: {exc}")
                if self.consec_errors >= 40:
                    raise BotAbort(f"Too many consecutive errors: {exc}", 1)
            self._nap(cfg.poll_seconds)

    def _nap(self, seconds: float) -> None:
        """Sleep in 1-second steps so SIGTERM/SIGINT (GitHub Actions cancel) is honoured quickly."""
        left = float(seconds)
        while left > 0 and not self.stop:
            step = min(1.0, left)
            self.clock.sleep(step)
            left -= step

    def _expected_last_bar(self, now: datetime) -> datetime:
        step = timedelta(minutes=self.cfg.bar_minutes)
        open_dt = at(now, self.cfg.session_open)
        x = now - timedelta(seconds=3)
        n = int((x - open_dt) // step)
        return open_dt + (n - 1) * step

    def _tick(self, now: datetime) -> None:
        expected = self._expected_last_bar(now)
        due = self.last_bar is None or expected > self.last_bar
        if due and (self.last_bar_try is None or (now - self.last_bar_try).total_seconds() >= 10):
            self.last_bar_try = now
            new_bar = self._refresh_bars(now)
            if new_bar is not None:
                self._on_new_bar(now, new_bar)
        if (self.last_chain is None or (now - self.last_chain).total_seconds() >= self.cfg.chain_refresh_seconds):
            self._refresh_chain(now)
        if self.pos:
            self._manage(now)
        hb = self.cfg.heartbeat_seconds if not self.pos else min(self.cfg.heartbeat_seconds, 15)
        if self.last_hb is None or (now - self.last_hb).total_seconds() >= hb:
            self.last_hb = now
            self._heartbeat(now)

    # ================================================================================================= data
    def _refresh_bars(self, now: datetime) -> Optional[Bar]:
        bm = self.cfg.bar_minutes
        idx = self.md.intraday_candles(self.cfg.index_key, bm)
        fut = self.md.intraday_candles(self.fut.key, bm)
        today_bars = closed_only(merge_bars(idx, fut), now, bm)
        allb = dedupe_sorted(self.hist_bars + today_bars)
        if not allb:
            return None
        newest = allb[-1]
        if self.last_bar is not None and newest.t <= self.last_bar:
            return None
        self.bars, self.last_bar = allb, newest.t
        if newest.t.date() != self.today:  # nothing closed yet today: warm-up data only
            return None
        return newest

    def _refresh_chain(self, now: datetime) -> Optional[ChainSnapshot]:
        try:
            rows = self.md.option_chain_raw(self.cfg.index_key, self.chain_expiry)
        except AuthError:
            raise
        except UpstoxError as exc:
            log.warning("option chain refresh failed: %s", exc)
            return self.hist.latest()
        snap = ch.parse_chain(rows, now, self.chain_expiry)
        if snap.rows and snap.spot:
            self.hist.add(snap)
            self.last_chain = now
        else:
            log.warning("Option chain for %s unusable: %d raw rows, %d parsed strikes, spot=%s",
                        self.chain_expiry, len(rows or []), len(snap.rows), snap.spot)
        return self.hist.latest()

    def _quote(self, contract_key: str, fallback=None) -> Quote:
        q = self.md.quotes([contract_key]).get(contract_key)
        if q and (q.ltp > 0 or q.bid > 0):
            return q
        if fallback is not None:
            return Quote(contract_key, ltp=fallback.ltp, bid=fallback.bid, ask=fallback.ask)
        raise UpstoxError(f"no quote for {contract_key}")

    # ================================================================================================= decisions
    def _note_skip(self, now: datetime, reasons: List[str]) -> None:
        for r in reasons:
            cat = ("no zone interaction" if r.startswith("no strong zone") else
                   "veto" if "VETO" in r else
                   "breakout without volume" if "breakout without" in r else
                   "insufficient evidence" if "evidence" in r else r.split(":")[0][:30])
            self.skips[cat] += 1
            self.journal.event(now, "skip: " + r)

    def _on_new_bar(self, now: datetime, bar: Bar) -> None:
        cfg = self.cfg
        head = f"CANDLE {bar.t:%H:%M} O{bar.o:.1f} H{bar.h:.1f} L{bar.l:.1f} C{bar.c:.1f}"
        if self.pos:
            p = self.pos
            failed = (p.contract.side == "CE" and bar.c < p.invalidation) or \
                     (p.contract.side == "PE" and bar.c > p.invalidation)
            log.info("%s | holding %s%s", head, p.contract.symbol, " | S/R setup FAILED -> exiting" if failed else "")
            if failed:
                self._exit("STRUCTURE", self._quote(p.contract.key))
            return
        if not (cfg.entry_start <= now.time() <= cfg.entry_end):
            log.info("%s | outside entry window", head)
            return
        ok, why = self.risk.can_enter(now)
        if not ok:
            log.info("%s | no entry: %s", head, why)
            self._note_skip(now, [f"risk: {why}"])
            return
        snap = self.hist.latest()
        zones, a = build_ladder(self.bars, self.daily, snap, self.lot_size, now, cfg)
        sig, skipped = self.engine.evaluate(self.bars, zones, a, self.hist)
        self._note_skip(now, skipped)
        self._log_candle(now, head, bar, zones, a, sig, skipped)
        if not sig:
            return
        self.journal.event(now, f"SIGNAL {sig.setup}/{sig.side} zone {sig.zone.describe()} evidence {sig.evidence}")
        self._enter(now, sig)

    def _log_candle(self, now, head, bar, zones, a, sig, skipped) -> None:
        strong = [z for z in zones if z.strength >= self.cfg.min_zone_strength]
        below = [z for z in strong if z.center < bar.c]
        above = [z for z in strong if z.center >= bar.c]
        sup = max(below, key=lambda z: z.center) if below else None
        res = min(above, key=lambda z: z.center) if above else None
        vr = self.engine.vol_ratio(self.bars)
        decision = (f"SIGNAL {sig.setup}/{sig.side}" if sig else (skipped[0] if skipped else "no signal"))
        line = "%s | ATR %.1f | fut-vol %s | support %s | resistance %s | %s" % (
            head, a, f"{vr:.1f}x" if vr is not None else "n/a",
            f"{sup.lo:.0f}-{sup.hi:.0f}(s{sup.strength}, {bar.c - sup.center:.0f} pts below)" if sup else "none",
            f"{res.lo:.0f}-{res.hi:.0f}(s{res.strength}, {res.center - bar.c:.0f} pts above)" if res else "none",
            decision)
        log.info(line)
        self.journal.event(now, line)

    def _heartbeat(self, now: datetime) -> None:
        snap = self.hist.latest()
        parts = [f"HEARTBEAT {now:%H:%M:%S}"]
        if snap:
            iv = ch.atm_iv(snap)
            parts.append(f"spot {snap.spot:.1f} | chain {int((now - snap.asof).total_seconds())}s old, "
                         f"{len(self.hist.snaps)} snapshots, ATM IV {iv:.1f}" if iv else
                         f"spot {snap.spot:.1f} | chain {int((now - snap.asof).total_seconds())}s old, "
                         f"{len(self.hist.snaps)} snapshots")
        else:
            parts.append("NO OPTION CHAIN YET")
        if self.bars:
            last = self.bars[-1]
            lag = (now - last.t).total_seconds() / 60 - self.cfg.bar_minutes
            if last.t.date() != self.today:
                parts.append("waiting for the first candle of today to close")
            else:
                parts.append(f"last closed candle {last.t:%H:%M} close {last.c:.1f}" +
                             (f" (STALE? {lag:.0f} min behind)" if lag > 2 * self.cfg.bar_minutes else ""))
            today = [b for b in self.bars if b.t.date() == self.today]
            parts.append(f"futures volume on {sum(1 for b in today if b.v)}/{len(today)} candles today")
        if self.pos:
            p = self.pos
            parts.append(f"POSITION {p.contract.symbol} entry {p.entry_price:.2f} ltp {self.last_ltp:.2f} "
                         f"sl {p.sl:.2f} target {p.target:.2f} peak {p.peak:.2f} stage {p.stage}")
        else:
            top = ", ".join(f"{k}x{v}" for k, v in self.skips.most_common(3)) or "-"
            parts.append(f"no position | trades {len(self.trades)} | top skip reasons: {top}")
        log.info(" | ".join(parts))

    def _enter(self, now: datetime, sig: Signal) -> None:
        snap = self._refresh_chain(now)
        if not snap or (now - snap.asof).total_seconds() > 120:
            self._note_skip(now, ["option: no fresh option chain"])
            return
        contract, leg, why = select_option(snap, sig.side, self.lot_size, self.cfg, self.cfg.underlying_symbol)
        if not contract:
            self._note_skip(now, [f"option: {why}"])
            return
        q = self._quote(contract.key, fallback=leg)
        lots, why = self.risk.size(q.ask or leg.ask, self.lot_size)
        if lots < 1:
            self._note_skip(now, [f"risk: {why}"])
            return
        try:
            fill = self.broker.buy(contract, lots * self.lot_size, q)
        except OrderFailed as exc:
            self._note_skip(now, [f"order: {exc}"])
            self.alerts.warn(f"Entry order failed for {contract.symbol}: {exc}")
            return
        self.pos = open_position(self.cfg, contract, fill, sig)
        extras = {"Expiry": snap.expiry}
        s, iv, sk, pcr = ch.atm_straddle(snap), ch.atm_iv(snap), ch.skew25(snap), ch.pcr(snap)
        if s:
            extras["ATM straddle"] = f"₹{s:.0f} (≈ ±{s * 0.85:.0f} pts expected move)"
        if iv:
            extras["ATM IV"] = f"{iv:.1f}"
        if sk is not None:
            extras["25Δ skew (put-call IV)"] = f"{sk:+.1f}"
        if pcr:
            extras["PCR (OI)"] = f"{pcr:.2f}"
        extras["Notes"] = "; ".join(sig.notes)
        self.alerts.trade_taken(self.pos, sig, lots, extras)
        self.journal.event(now, f"ENTER {contract.symbol} qty {fill.qty} @ {fill.price:.2f} [{fill.order_id}]")

    # ================================================================================================= position
    def _manage(self, now: datetime) -> None:
        p = self.pos
        if not p:
            return
        try:
            q = self._quote(p.contract.key)
        except UpstoxError as exc:
            if isinstance(exc, AuthError):
                raise
            log.warning("quote failed while in position: %s", exc)
            if now.time() >= self.cfg.force_exit:
                raise
            return
        self.last_ltp = q.ltp
        events, reason = on_tick(self.cfg, p, q.ltp, q.bid)
        for kind, sl in events:
            if kind == "BREAKEVEN":
                self.alerts.breakeven(p)
                p.last_alert_sl = sl
            elif sl - p.last_alert_sl >= self.cfg.trail_alert_step_pct * p.entry_price:
                self.alerts.trail(p)
                p.last_alert_sl = sl
        if reason is None and now.time() >= self.cfg.force_exit:
            reason = "TIME"
        if reason:
            self._exit(reason, q)

    def _exit(self, reason: str, q: Quote) -> None:
        p = self.pos
        if not p:
            return
        now = self.clock.now()
        try:
            fill = self.broker.sell(p.contract, p.qty, q)
        except OrderFailed as exc:
            log.error("exit failed: %s", exc)
            if not self.last_exit_alert or (now - self.last_exit_alert).total_seconds() >= 60:
                self.alerts.exit_failed(p.contract.symbol, str(exc))
                self.last_exit_alert = now
            return
        frac = min(1.0, fill.qty / p.qty)
        gross = (fill.price - p.entry_price) * fill.qty
        chg = p.entry_charges * frac + fill.charges
        rec = TradeRecord(date=now.date().isoformat(), symbol=p.contract.symbol, side=p.contract.side, setup=p.setup,
                          qty=fill.qty, entry_time=f"{p.entry_time:%H:%M:%S}", entry_price=round(p.entry_price, 2),
                          exit_time=f"{fill.time:%H:%M:%S}", exit_price=round(fill.price, 2), exit_reason=reason,
                          gross_pnl=round(gross, 2), charges=round(chg, 2), net_pnl=round(gross - chg, 2),
                          zone=p.zone_desc, mode=self.cfg.mode)
        self.trades.append(rec)
        self.journal.trade(rec)
        self.journal.event(now, f"EXIT {reason} {p.contract.symbol} @ {fill.price:.2f} net {rec.net_pnl:.0f}")
        self.alerts.exited(rec, reason)
        self.risk.record(rec.net_pnl, now)
        if fill.qty < p.qty:
            p.qty -= fill.qty
            p.entry_charges -= p.entry_charges * frac
            self.alerts.warn(f"Partial exit: {fill.qty} filled, {p.qty} still open - retrying")
        else:
            self.pos = None

    def _flatten(self, reason: str) -> None:
        """Make sure nothing is left open when the bot stops for any reason."""
        tries = 0
        while self.pos and tries < 3:
            tries += 1
            try:
                self._exit(reason, self._quote(self.pos.contract.key))
            except Exception as exc:  # noqa: BLE001
                log.error("flatten attempt %d failed: %s", tries, exc)
                self.clock.sleep(2)
        if self.pos:
            self.alerts.exit_failed(self.pos.contract.symbol, "Bot is exiting with a position still open")

    def _finish_day(self) -> None:
        self._flatten("SHUTDOWN" if self.stop else "TIME")
        self.alerts.eod(self.clock.now().date().isoformat(), self.trades, self.cfg.paper_capital,
                        dict(self.skips))
