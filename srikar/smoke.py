"""Data-layer smoke test: `python -m srikar.smoke`. Places NO orders. Run it once (ideally on a trading day after
09:30 IST) to confirm every Upstox call the bot depends on works with YOUR token, before trusting paper results."""
from __future__ import annotations

import sys
from datetime import timedelta

from . import chain as ch
from .clock import Clock
from .config import load_settings
from .futures import _expiry_date, resolve_volume_future
from .marketdata import UpstoxMarketData
from .notifier import TelegramNotifier
from .selector import pick_expiry
from .upstox import UpstoxClient

results = []


def check(name, fn):
    try:
        detail = fn()
        results.append((name, True, str(detail)))
        print(f"PASS  {name}: {detail}")
        return True
    except Exception as exc:  # noqa: BLE001
        results.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"FAIL  {name}: {type(exc).__name__}: {exc}")
        return False


def main() -> int:
    cfg = load_settings()
    if not cfg.data_token:
        print("Set UPSTOX_ACCESS_TOKEN (or UPSTOX_ANALYTICS_TOKEN) first.")
        return 2
    md = UpstoxMarketData(UpstoxClient(cfg.data_token))
    today = Clock().now().date()
    ctx = {}

    def contracts():
        rows = md.option_contracts(cfg.index_key)
        exp = sorted({d.isoformat() for r in rows if (d := _expiry_date(r.get("expiry"))) and d >= today})
        lots = {int(r.get("lot_size") or 0) for r in rows if r.get("lot_size")}
        ctx["expiries"], ctx["lot"] = exp, max(lots) if lots else 0
        assert exp and ctx["lot"], "no expiries / lot size parsed"
        return f"{len(rows)} contracts, expiries {exp[:3]}, lot size {sorted(lots)}"

    def futures():
        fc = resolve_volume_future(md, today, cfg.underlying_symbol)
        assert fc, "no NIFTY futures contract found"
        ctx["fut"] = fc
        return f"{fc.symbol} expiry {fc.expiry} last-session volume {fc.last_session_volume:,.0f}"

    def history():
        idx = md.history_candles(cfg.index_key, 5, today - timedelta(days=8), today - timedelta(days=1))
        fut = md.history_candles(ctx["fut"].key, 5, today - timedelta(days=8), today - timedelta(days=1))
        assert idx, "no index history"
        return f"index {len(idx)} candles, futures {len(fut)} candles (futures volume present: {any(c.v > 0 for c in fut)})"

    def daily():
        d = md.daily_candles(cfg.index_key, 8, today)
        assert d, "no daily candles"
        return f"{len(d)} daily candles, last {d[-1].t.date()} close {d[-1].c:.1f}"

    def intraday():
        c = md.intraday_candles(cfg.index_key, cfg.bar_minutes)
        return f"{len(c)} candles today" + ("" if c else " (empty is normal before open / on holidays)")

    def chain_and_quote():
        e = pick_expiry(ctx["expiries"], today, cfg.min_dte) or ctx["expiries"][0]
        snap = ch.parse_chain(md.option_chain_raw(cfg.index_key, e), Clock().now(), e)
        assert snap.rows and snap.spot, "empty option chain"
        r = ch.atm_row(snap)
        calls, puts = ch.oi_walls(snap, 1)
        q = md.quotes([r.call.key]).get(r.call.key)
        assert q is not None, "quote for ATM call missing (check instrument_token mapping)"
        return (f"expiry {e}: spot {snap.spot:.1f}, ATM {r.strike:.0f}, straddle {ch.atm_straddle(snap)}, "
                f"call wall {calls[:1]}, put wall {puts[:1]}, ATM call quote ltp {q.ltp} bid {q.bid} ask {q.ask}")

    check("option contracts + lot size", contracts)
    if ctx.get("lot"):
        check("NIFTY futures contract (volume source)", futures)
        if ctx.get("fut"):
            check("5-min history: index price + futures volume", history)
        check("daily candles", daily)
        check("today's intraday candles", intraday)
        check("option chain + live quote", chain_and_quote)
    if cfg.telegram_token and cfg.telegram_chat_id:
        ok = TelegramNotifier(cfg.telegram_token, cfg.telegram_chat_id).send(
            "✅ <b>SRIKAR smoke test</b> — Telegram works. Data checks: "
            f"{sum(1 for r in results if r[1])}/{len(results)} passed.")
        print(("PASS" if ok else "FAIL") + "  telegram message")
        results.append(("telegram", ok, ""))
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
