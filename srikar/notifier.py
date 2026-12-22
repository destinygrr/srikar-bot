"""Telegram alerts. send() NEVER raises: a failing alert must not break trading."""
from __future__ import annotations

import html
import logging
import time
from datetime import datetime
from typing import Dict, List, Optional

import requests

from .models import Position, Signal, TradeRecord

log = logging.getLogger("srikar.notify")
E = html.escape


class Notifier:
    def send(self, text: str) -> bool:  # pragma: no cover - interface
        raise NotImplementedError


class TelegramNotifier(Notifier):
    def __init__(self, token: str, chat_id: str, session: Optional[requests.Session] = None, sleep=time.sleep):
        self.token, self.chat_id = token, chat_id
        self.session = session or requests.Session()
        self.sleep = sleep

    def send(self, text: str) -> bool:
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        for chunk in [text[i:i + 3900] for i in range(0, len(text), 3900)] or [""]:
            ok = False
            for attempt in range(3):
                try:
                    r = self.session.post(url, json={"chat_id": self.chat_id, "text": chunk, "parse_mode": "HTML",
                                                     "disable_web_page_preview": True}, timeout=10)
                    if r.status_code == 200:
                        ok = True
                        break
                    if r.status_code == 429:
                        try:
                            wait = float(r.json().get("parameters", {}).get("retry_after", 2))
                        except Exception:
                            wait = 2.0
                        self.sleep(min(wait, 10))
                        continue
                    log.warning("Telegram HTTP %s: %s", r.status_code, r.text[:200])
                except requests.RequestException as exc:
                    log.warning("Telegram error (attempt %d): %s", attempt + 1, exc)
                self.sleep(1.0 * (attempt + 1))
            if not ok:
                return False
        return True


class ConsoleNotifier(Notifier):
    def __init__(self):
        self.messages: List[str] = []

    def send(self, text: str) -> bool:
        self.messages.append(text)
        print("\n--- TELEGRAM " + "-" * 50 + "\n" + html.unescape(text))
        return True


class RecordingNotifier(Notifier):
    def __init__(self):
        self.messages: List[str] = []

    def send(self, text: str) -> bool:
        self.messages.append(text)
        return True


def _rs(x: float) -> str:
    return f"{'+' if x >= 0 else '-'}₹{abs(x):,.0f}"


class Alerts:
    """Builds the alert texts. Header carries the bot name and PAPER/LIVE so they can never be confused."""

    def __init__(self, notifier: Notifier, mode: str, bot_name: str = "SRIKAR"):
        self.n, self.mode, self.name = notifier, mode.upper(), bot_name

    def _h(self, emoji: str, title: str) -> str:
        return f"{emoji} <b>{E(self.name)} [{self.mode}]</b> — {E(title)}\n"

    def started(self, now: datetime, info: Dict[str, str]) -> None:
        body = "\n".join(f"• {E(k)}: {E(str(v))}" for k, v in info.items())
        self.n.send(self._h("🟢", "Bot started") + f"{now:%d %b %Y %H:%M} IST\n{body}")

    def warn(self, text: str) -> None:
        self.n.send(self._h("⚠️", "Warning") + E(text))

    def trade_taken(self, pos: Position, sig: Signal, lots: int, extras: Dict[str, str]) -> None:
        c = pos.contract
        ev = ", ".join(sig.evidence)
        ex = "\n".join(f"• {E(k)}: {E(v)}" for k, v in extras.items())
        self.n.send(self._h("📥", "Trade taken") +
                    f"<b>BUY {E(c.symbol)}</b>\n(strike {c.strike:.0f} {c.side}, expiry {E(c.expiry)})\n"
                    f"Time {pos.entry_time:%H:%M:%S} IST\nQty {pos.qty} ({lots} lot) @ ₹{pos.entry_price:.2f}\n"
                    f"SL ₹{pos.sl:.2f} • Target ₹{pos.target:.2f}\n"
                    f"Setup: {E(sig.setup)} at zone {E(pos.zone_desc)}\nEvidence: {E(ev)}\n"
                    f"Spot {sig.spot:.1f} • setup fails if index closes beyond {pos.invalidation:.1f}\n{ex}")

    def breakeven(self, pos: Position) -> None:
        self.n.send(self._h("🔒", "SL moved to breakeven") +
                    f"{E(pos.contract.symbol)}\nSL ₹{pos.sl:.2f} (entry ₹{pos.entry_price:.2f}) • peak ₹{pos.peak:.2f}")

    def trail(self, pos: Position) -> None:
        self.n.send(self._h("📈", "Trailing SL raised") +
                    f"{E(pos.contract.symbol)}\nNew SL ₹{pos.sl:.2f} • peak ₹{pos.peak:.2f} • entry ₹{pos.entry_price:.2f}")

    def exited(self, t: TradeRecord, reason: str) -> None:
        titles = {"SL": ("🛑", "SL hit"), "TRAIL_SL": ("🔔", "Trailing SL hit"), "TARGET": ("🎯", "Target hit"),
                  "STRUCTURE": ("↩️", "Exit: S/R setup failed"), "TIME": ("⏰", "Exit: end-of-day square-off"),
                  "SHUTDOWN": ("⏹️", "Exit: bot stopping")}
        emoji, title = titles.get(reason, ("🔚", f"Exit: {reason}"))
        self.n.send(self._h(emoji, title) +
                    f"<b>{E(t.symbol)}</b>\n"
                    f"Bought {E(t.entry_time)} @ ₹{t.entry_price:.2f}\nSold {E(t.exit_time)} @ ₹{t.exit_price:.2f}\n"
                    f"Qty {t.qty} • move {(t.exit_price / t.entry_price - 1):+.1%}\n"
                    f"Setup: {E(t.setup)} at zone {E(t.zone)}\n"
                    f"Gross {_rs(t.gross_pnl)} • charges ₹{t.charges:,.0f} • <b>Net {_rs(t.net_pnl)}</b>")

    def exit_failed(self, symbol: str, err: str) -> None:
        self.n.send(self._h("🚨", "EXIT FAILED — act manually") +
                    f"{E(symbol)}\n{E(err)}\nThe bot will keep retrying; check your broker app now.")

    def eod(self, date: str, trades: List[TradeRecord], capital: float, skipped: Dict[str, int]) -> None:
        net = sum(t.net_pnl for t in trades)
        gross = sum(t.gross_pnl for t in trades)
        chg = sum(t.charges for t in trades)
        wins = sum(1 for t in trades if t.net_pnl > 0)
        lines = [f"• {E(t.symbol.split(' ', 1)[1])}: {E(t.exit_reason)} {_rs(t.net_pnl)}" for t in trades]
        sk = ", ".join(f"{E(k)} ×{v}" for k, v in sorted(skipped.items(), key=lambda kv: -kv[1])[:4]) or "none"
        pct = f" ({net / capital:+.2%} of ₹{capital:,.0f})" if capital else ""
        body = (f"{date}\nTrades: {len(trades)} • wins {wins} • losses {len(trades) - wins}\n"
                f"Gross {_rs(gross)} • charges ₹{chg:,.0f}\n<b>Net {_rs(net)}</b>{pct}\n")
        self.n.send(self._h("📊", "End-of-day summary") + body + ("\n".join(lines) + "\n" if lines else "No trades.\n") +
                    f"Most common reasons for no-entry: {sk}")

    def bot_exit(self, reason: str, code: int) -> None:
        emoji = "🔴" if code else "⚪"
        self.n.send(self._h(emoji, "Bot exited") + f"{E(reason)}\nExit code {code}")
