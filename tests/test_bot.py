import os
import tempfile
import unittest
from datetime import datetime

from srikar.bot import Srikar
from srikar.broker import PaperBroker
from srikar.clock import IST, FakeClock
from srikar.config import load_settings
from srikar.journal import Journal
from srikar.notifier import Alerts, RecordingNotifier
from srikar.runtime import build_runtime
from srikar.simulate import SIM_DAY, SimMarketData
from srikar.upstox import AuthError


def make_bot(scenario="rally", start=(9, 10), md_wrap=None, broker=None, **cfg_over):
    cfg = load_settings({})
    cfg.data_dir = tempfile.mkdtemp(prefix="srikar-test-")
    for k, v in cfg_over.items():
        setattr(cfg, k, v)
    clock = FakeClock(datetime(SIM_DAY.year, SIM_DAY.month, SIM_DAY.day, start[0], start[1], tzinfo=IST))
    md = SimMarketData(clock, scenario)
    if md_wrap:
        md = md_wrap(md)
    rec = RecordingNotifier()
    bot = Srikar(cfg, md, broker or PaperBroker(cfg, clock), Alerts(rec, cfg.mode), Journal(cfg.data_dir), clock)
    return bot, rec, clock


def titles(rec):
    out = []
    for m in rec.messages:
        line = m.split("\n")[0]
        out.append(line.split("— ", 1)[1] if "— " in line else line)
    return out


class TestFullDay(unittest.TestCase):
    def test_rally_alert_sequence(self):
        bot, rec, _ = make_bot("rally")
        self.assertEqual(bot.run(), 0)
        t = titles(rec)
        self.assertEqual(t[0], "Bot started")
        self.assertEqual(t[1], "Trade taken")
        self.assertIn("SL moved to breakeven", t)
        self.assertIn("Trailing SL raised", t)
        self.assertIn("Target hit", t)
        self.assertEqual(t[-2], "End-of-day summary")
        self.assertEqual(t[-1], "Bot exited")
        self.assertEqual(len(bot.trades), 1)
        self.assertEqual(bot.trades[0].exit_reason, "TARGET")
        self.assertGreater(bot.trades[0].net_pnl, 0)
        self.assertTrue(os.path.exists(bot.journal.trades_path))

    def test_failure_hits_sl(self):
        bot, rec, _ = make_bot("fail")
        self.assertEqual(bot.run(), 0)
        self.assertEqual(bot.trades[0].exit_reason, "SL")
        self.assertLess(bot.trades[0].net_pnl, 0)
        self.assertIn("SL hit", titles(rec))

    def test_quiet_day_no_trade(self):
        bot, rec, _ = make_bot("quiet")
        self.assertEqual(bot.run(), 0)
        self.assertEqual(bot.trades, [])
        self.assertIn("End-of-day summary", titles(rec))

    def test_time_exit_at_square_off(self):
        bot, rec, clock = make_bot("rally", target_pct=9.0, trail_start_pct=9.0)
        bot.run()
        self.assertEqual(bot.trades[0].exit_reason, "TIME")
        self.assertGreaterEqual(bot.trades[0].exit_time, "15:10:00")
        self.assertIn("Exit: end-of-day square-off", titles(rec))

    def test_no_entries_after_entry_window(self):
        bot, rec, _ = make_bot("rally")
        from datetime import time
        bot.cfg.entry_end = time(10, 0)
        bot.cfg.entry_start = time(9, 30)
        bot.run()
        self.assertEqual(bot.trades, [])

    def test_one_position_at_a_time_and_trade_cap(self):
        bot, rec, _ = make_bot("rally", max_trades_per_day=1)
        bot.run()
        self.assertLessEqual(len(bot.trades), 1)


class TestFailureModes(unittest.TestCase):
    def test_crash_sends_exit_alert_with_code_1(self):
        class Boom:
            def __init__(self, md): self._md = md
            def __getattr__(self, n): return getattr(self._md, n)
            def option_contracts(self, k): raise RuntimeError("boom")
        bot, rec, _ = make_bot("rally", md_wrap=Boom)
        self.assertEqual(bot.run(), 1)
        t = titles(rec)
        self.assertEqual((t[0], t[-1]), ("Bot started", "Bot exited"))
        self.assertIn("boom", rec.messages[-1])

    def test_expired_token_is_reported_with_code_2(self):
        class Expired:
            def __init__(self, md): self._md = md
            def __getattr__(self, n): return getattr(self._md, n)
            def option_contracts(self, k): raise AuthError("token expired")
        bot, rec, _ = make_bot("rally", md_wrap=Expired)
        self.assertEqual(bot.run(), 2)
        self.assertIn("UPSTOX_ACCESS_TOKEN", rec.messages[-1])

    def test_weekend_aborts_cleanly(self):
        bot, rec, clock = make_bot("rally")
        clock.set(datetime(2026, 12, 20, 9, 10, tzinfo=IST))  # Sunday
        self.assertEqual(bot.run(), 0)
        self.assertEqual(titles(rec), ["Bot started", "Bot exited"])

    def test_stop_signal_flattens_and_reports(self):
        bot, rec, clock = make_bot("rally", target_pct=9.0, trail_start_pct=9.0)
        orig = bot._manage
        def stop_once_in_position(now):
            orig(now)
            if bot.pos and now.hour == 10 and now.minute >= 40:
                bot.stop = True
        bot._manage = stop_once_in_position
        code = bot.run()
        self.assertEqual(code, 0)
        self.assertIsNone(bot.pos)
        self.assertEqual(bot.trades[0].exit_reason, "SHUTDOWN")
        self.assertIn("Stopped by signal", rec.messages[-1])

    def test_futures_unavailable_means_no_trading(self):
        class NoFut:
            def __init__(self, md): self._md = md
            def __getattr__(self, n): return getattr(self._md, n)
            def search_futures(self, s, k): return []
        bot, rec, _ = make_bot("rally", md_wrap=NoFut)
        self.assertEqual(bot.run(), 1)
        self.assertEqual(bot.trades, [])
        self.assertIn("futures", rec.messages[-1])

    def test_live_preflight_failure_places_no_orders(self):
        class BadBroker:
            mode = "live"
            def __init__(self): self.orders = 0
            def preflight(self): return ["IP not registered"]
            def buy(self, *a): self.orders += 1
            def sell(self, *a): self.orders += 1
        b = BadBroker()
        bot, rec, _ = make_bot("rally", broker=b)
        self.assertEqual(bot.run(), 1)
        self.assertEqual(b.orders, 0)
        self.assertIn("IP not registered", rec.messages[-1])


class TestRuntimeWiring(unittest.TestCase):
    def test_paper_mode_never_builds_live_broker(self):
        env = {"UPSTOX_ANALYTICS_TOKEN": "a", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1", "SRIKAR_MODE": "paper"}
        old = dict(os.environ)
        os.environ.update(env)
        try:
            bot, code = build_runtime(False)
            self.assertIsNone(code)
            self.assertIsInstance(bot.broker, PaperBroker)
        finally:
            os.environ.clear(); os.environ.update(old)

    def test_missing_credentials_refuse_to_start(self):
        old = dict(os.environ)
        for k in ("UPSTOX_ACCESS_TOKEN", "UPSTOX_ANALYTICS_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SRIKAR_MODE"):
            os.environ.pop(k, None)
        try:
            bot, code = build_runtime(False)
            self.assertIsNone(bot)
            self.assertEqual(code, 2)
        finally:
            os.environ.clear(); os.environ.update(old)


if __name__ == "__main__":
    unittest.main()
