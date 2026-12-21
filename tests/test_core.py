import unittest
from datetime import date, datetime, timedelta

import requests

from srikar import chain as ch
from srikar.broker import OrderFailed, UpstoxLiveBroker, charges
from srikar.candles import atr, closed_only, merge_bars, session_vwap, volume_profile, volume_ratio
from srikar.clock import IST, FakeClock
from srikar.config import LIVE_CONFIRM_PHRASE, Settings, load_settings
from srikar.futures import resolve_volume_future
from srikar.levels import Level, cluster
from srikar.marketdata import parse_candle_rows
from srikar.models import Bar, Candle, Fill, OptionContract, Quote, Signal, Zone
from srikar.notifier import Alerts, RecordingNotifier, TelegramNotifier
from srikar.risk import RiskManager
from srikar.selector import pick_expiry, select_option
from srikar.stops import on_tick, open_position
from srikar.strategy import SignalEngine
from srikar.upstox import AuthError, UpstoxClient, UpstoxError, enc

T0 = datetime(2026, 12, 21, 9, 15, tzinfo=IST)


def bar(i, o, h, l, c, v=100000.0):
    return Bar(T0 + timedelta(minutes=5 * i), o, h, l, c, v)


class FakeResp:
    def __init__(self, status=200, body=None):
        self.status_code, self._b, self.text = status, body if body is not None else {}, str(body)

    def json(self):
        if isinstance(self._b, Exception):
            raise self._b
        return self._b


class FakeSession:
    def __init__(self, resps):
        self.resps, self.calls = list(resps), []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self.resps.pop(0)

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        r = self.resps.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class TestCandles(unittest.TestCase):
    def test_parse_sort_and_dedupe(self):
        rows = [["2026-12-18T09:20:00+05:30", 2, 3, 1, 2.5, 10, 0], ["2026-12-18T09:15:00+05:30", 1, 2, 0.5, 1.5, 5, 0],
                ["2026-12-18T09:15:00+05:30", 1, 2, 0.5, 1.5, 5, 0], ["bad"]]
        c = parse_candle_rows(rows)
        self.assertEqual([x.t.minute for x in c], [15, 20])

    def test_merge_uses_futures_volume_only(self):
        idx = [Candle(T0, 1, 2, 0.5, 1.5, v=0), Candle(T0 + timedelta(minutes=5), 1, 2, 0.5, 1.5, v=0)]
        fut = [Candle(T0, 1, 2, 0.5, 1.5, v=777)]
        b = merge_bars(idx, fut)
        self.assertEqual(b[0].v, 777)
        self.assertIsNone(b[1].v)

    def test_closed_only(self):
        bars = [bar(0, 1, 2, 0, 1), bar(1, 1, 2, 0, 1)]
        self.assertEqual(len(closed_only(bars, T0 + timedelta(minutes=5, seconds=4), 5)), 1)
        self.assertEqual(len(closed_only(bars, T0 + timedelta(minutes=10, seconds=4), 5)), 2)

    def test_volume_ratio_and_vwap_profile(self):
        bars = [bar(i, 100, 101, 99, 100, 100.0) for i in range(25)] + [bar(25, 100, 101, 99, 100, 300.0)]
        self.assertAlmostEqual(volume_ratio(bars), 3.0)
        self.assertIsNone(volume_ratio(bars[:5]))
        self.assertAlmostEqual(session_vwap(bars[:3]), 100.0)
        poc, vah, val = volume_profile(bars, 1.0)
        self.assertTrue(val <= poc <= vah)

    def test_atr_positive(self):
        self.assertGreater(atr([bar(i, 100, 105, 95, 100) for i in range(30)]), 5)


class TestChain(unittest.TestCase):
    def snap(self, put_extra=0):
        rows = []
        for k, c_oi, p_oi, cd, pd in [(24900, 500, 2000, .65, -.35), (24950, 800, 1500, .55, -.45),
                                      (25000, 3000, 900, .45, -.55), (25050, 2500, 400, .33, -.67),
                                      (25100, 2200, 200, .25, -.75)]:
            rows.append({"strike_price": k, "underlying_spot_price": 24960,
                         "call_options": {"instrument_key": f"C{k}", "market_data": {"ltp": 100, "oi": c_oi, "bid_price": 99, "ask_price": 101},
                                          "option_greeks": {"delta": cd, "iv": 14, "gamma": .001}},
                         "put_options": {"instrument_key": f"P{k}", "market_data": {"ltp": 90, "oi": p_oi + put_extra, "bid_price": 89, "ask_price": 91},
                                         "option_greeks": {"delta": pd, "iv": 15, "gamma": .001}}})
        return ch.parse_chain(rows, T0, "2026-12-22")

    def test_metrics(self):
        s = self.snap()
        calls, puts = ch.oi_walls(s, 2)
        self.assertEqual(calls[0][0], 25000)
        self.assertEqual(puts[0][0], 24900)
        self.assertEqual(ch.max_pain(s), 25000)
        self.assertEqual(ch.atm_straddle(s), 190)
        self.assertAlmostEqual(ch.atm_iv(s), 14.5)
        self.assertAlmostEqual(ch.skew25(s), 1.0)

    def test_oi_shift_sign(self):
        then, now = self.snap(), self.snap(put_extra=500)
        self.assertGreater(ch.oi_shift(now, then, 3, 50), 0)
        self.assertLess(ch.oi_shift(then, now, 3, 50), 0)

    def test_history_lookback(self):
        h = ch.ChainHistory()
        a, b = self.snap(), self.snap()
        a.asof, b.asof = T0, T0 + timedelta(minutes=16)
        h.add(a)
        h.add(b)
        self.assertIs(h.lookback(15), a)
        self.assertIsNone(h.lookback(30))


class TestLevels(unittest.TestCase):
    def test_same_family_cannot_fake_confluence(self):
        same = cluster([Level(100, "prior", 2.5, "a"), Level(100.5, "prior", 2.5, "b"), Level(101, "prior", 2.5, "c")], 3, 12)[0]
        mixed = cluster([Level(100, "prior", 2.5, "a"), Level(100.5, "options", 2.5, "b"), Level(101, "volume", 2.5, "c")], 3, 12)[0]
        self.assertLess(same.strength, mixed.strength)

    def test_far_levels_split(self):
        self.assertEqual(len(cluster([Level(100, "prior", 2, "a"), Level(200, "prior", 2, "b")], 3, 12)), 2)


def mk_cfg(**kw):
    return Settings(**kw)


class TestStrategy(unittest.TestCase):
    def setUp(self):
        self.cfg = mk_cfg()
        self.zone = Zone(lo=99.0, hi=101.0, center=100.0, score=8, strength=67, families=["options", "prior"], labels=["x"])
        self.eng = SignalEngine(self.cfg)

    def bars(self, vol_last=400000.0, last=None):
        b = [bar(i, 110, 112, 108, 110) for i in range(30)]
        b[-1] = bar(29, 110, 112, 108, 110)
        b.append(bar(30, 104, 105, 100, 103))  # prev closes above zone
        b[-1].c = 103
        b.append(last or bar(31, 103, 107, 99.5, 106, vol_last))  # dips into zone, closes above, green, long wick
        for i, x in enumerate(b):
            x.t = T0 + timedelta(minutes=5 * i)
        return b

    def hist(self, up=True):
        h = ch.ChainHistory()
        a = TestChain().snap()
        b = TestChain().snap(put_extra=500 if up else 0)
        a.asof, b.asof = T0, T0 + timedelta(minutes=16)
        h.add(a)
        h.add(b)
        return h

    def test_bounce_with_volume_and_oi(self):
        sig, _ = self.eng.evaluate(self.bars(), [self.zone], 8.0, self.hist())
        self.assertIsNotNone(sig)
        self.assertEqual((sig.setup, sig.side), ("support_bounce", "CE"))
        self.assertGreaterEqual(len(sig.evidence), 2)

    def test_not_enough_evidence(self):
        sig, why = self.eng.evaluate(self.bars(vol_last=100000.0, last=bar(31, 103, 104, 102.5, 103.4, 100000.0)),
                                     [self.zone], 8.0, self.hist(up=False))
        self.assertIsNone(sig)

    def test_iv_drop_veto(self):
        h = self.hist()
        for s in h.snaps:  # make older snapshot IV much higher
            pass
        older = h.snaps[0]
        for r in older.rows:
            r.call.iv *= 1.3
            r.put.iv *= 1.3
        sig, why = self.eng.evaluate(self.bars(), [self.zone], 8.0, h)
        self.assertIsNone(sig)
        self.assertTrue(any("IV" in w for w in why))

    def test_breakout_requires_volume(self):
        b = [bar(i, 90, 92, 88, 90) for i in range(30)]
        b.append(bar(30, 97, 100, 96, 99))
        b.append(bar(31, 99, 106, 99, 105, 100000.0))  # strong close above zone, normal volume
        for i, x in enumerate(b):
            x.t = T0 + timedelta(minutes=5 * i)
        sig, why = self.eng.evaluate(b, [self.zone], 8.0, self.hist())
        self.assertIsNone(sig)
        self.assertTrue(any("volume" in w for w in why))


class TestStops(unittest.TestCase):
    def setUp(self):
        self.cfg = mk_cfg()
        c = OptionContract("K", 25000, "CE", "2026-12-22", 65, "NIFTY 25000 CE")
        z = Zone(99, 101, 100, 5, 60)
        sig = Signal("CE", "support_bounce", z, ["volume"], T0, 100.0, 95.0)
        self.pos = open_position(self.cfg, c, Fill("1", 100.0, 65, 10.0, T0), sig)

    def test_levels(self):
        self.assertAlmostEqual(self.pos.sl, 80.0)
        self.assertAlmostEqual(self.pos.target, 140.0)

    def test_initial_sl(self):
        ev, reason = on_tick(self.cfg, self.pos, 79.0, 78.5)
        self.assertEqual(reason, "SL")

    def test_breakeven_then_trail_then_trail_sl(self):
        ev, r = on_tick(self.cfg, self.pos, 116.0, 115.5)
        self.assertEqual((ev[0][0], r), ("BREAKEVEN", None))
        self.assertAlmostEqual(self.pos.sl, 101.0)
        ev, r = on_tick(self.cfg, self.pos, 130.0, 129.5)
        self.assertEqual(ev[0][0], "TRAIL")
        self.assertGreater(self.pos.sl, 101.0)
        sl = self.pos.sl
        ev, r = on_tick(self.cfg, self.pos, 112.0, sl - 1)
        self.assertEqual(r, "TRAIL_SL")

    def test_target(self):
        _, r = on_tick(self.cfg, self.pos, 140.5, 140.0)
        self.assertEqual(r, "TARGET")

    def test_sl_never_moves_down(self):
        on_tick(self.cfg, self.pos, 130.0, 129)
        sl = self.pos.sl
        on_tick(self.cfg, self.pos, 120.0, 119)
        self.assertGreaterEqual(self.pos.sl, sl)


class TestRiskAndCharges(unittest.TestCase):
    def test_size_caps(self):
        r = RiskManager(mk_cfg(max_lots=2, max_capital_per_trade=30000, max_loss_per_trade=3000))
        lots, _ = r.size(100.0, 65)  # 6500/lot, sl 1300/lot
        self.assertEqual(lots, 2)
        lots, why = r.size(400.0, 65)  # 26000/lot, sl 5200/lot > 3000
        self.assertEqual(lots, 0)

    def test_daily_loss_and_cooldown(self):
        r = RiskManager(mk_cfg(max_daily_loss=1000, cooldown_min=15))
        t = T0
        self.assertTrue(r.can_enter(t)[0])
        r.record(-600, t)
        self.assertFalse(r.can_enter(t + timedelta(minutes=5))[0])
        self.assertTrue(r.can_enter(t + timedelta(minutes=16))[0])
        r.record(-600, t + timedelta(minutes=20))
        ok, why = r.can_enter(t + timedelta(hours=2))
        self.assertFalse(ok)
        self.assertIn("daily loss", why)

    def test_stt_only_on_sell(self):
        cfg = mk_cfg(brokerage_per_order=0, exch_txn_pct=0, sebi_per_crore=0, stamp_buy_pct=0, gst_pct=0)
        self.assertEqual(charges(cfg, "BUY", 100, 100), 0)
        self.assertAlmostEqual(charges(cfg, "SELL", 100, 100), 100 * 100 * 0.0015)


class TestSelector(unittest.TestCase):
    def test_pick_expiry_skips_expiry_day(self):
        self.assertEqual(pick_expiry(["2026-12-21", "2026-12-28"], date(2026, 12, 21), 1), "2026-12-28")
        self.assertEqual(pick_expiry(["2026-12-21", "2026-12-28"], date(2026, 12, 21), 0), "2026-12-21")

    def test_select_nearest_delta_and_filters(self):
        snap = TestChain().snap()
        c, leg, why = select_option(snap, "CE", 65, mk_cfg())
        self.assertIsNotNone(c)
        self.assertAlmostEqual(abs(leg.delta), 0.55)
        for r in snap.rows:
            r.call.bid = 0
        c, leg, why = select_option(snap, "CE", 65, mk_cfg())
        self.assertIsNone(c)


class FakeMD:
    def __init__(self, rows, vols):
        self.rows, self.vols = rows, vols

    def search_futures(self, sym, kw):
        return [r for r in self.rows if r["_kw"] == kw]

    def daily_candles(self, key, n, today):
        return [Candle(T0, 1, 1, 1, 1, v=self.vols[key])]


class TestFutures(unittest.TestCase):
    def rows(self):
        mk = lambda k, e, kw: {"instrument_key": k, "instrument_type": "FUT", "underlying_symbol": "NIFTY", "expiry": e,
                               "lot_size": 65, "trading_symbol": k, "_kw": kw}
        return [mk("NEAR", "2026-12-29", "current_month"), mk("NEXT", "2027-01-27", "next_month"),
                mk("TODAY", "2026-12-21", "current_month")]

    def test_picks_higher_volume_and_skips_expiring_today(self):
        fc = resolve_volume_future(FakeMD(self.rows(), {"NEAR": 100, "NEXT": 500, "TODAY": 9999}), date(2026, 12, 21))
        self.assertEqual(fc.key, "NEXT")
        fc = resolve_volume_future(FakeMD(self.rows(), {"NEAR": 900, "NEXT": 500, "TODAY": 9999}), date(2026, 12, 21))
        self.assertEqual(fc.key, "NEAR")

    def test_no_volume_falls_back_to_nearest(self):
        fc = resolve_volume_future(FakeMD(self.rows(), {"NEAR": 0, "NEXT": 0, "TODAY": 0}), date(2026, 12, 21))
        self.assertEqual(fc.key, "NEAR")


class TestUpstoxClient(unittest.TestCase):
    def test_auth_error(self):
        c = UpstoxClient("t", session=FakeSession([FakeResp(401, {"errors": [{"message": "expired"}]})]), sleep=lambda s: None)
        with self.assertRaises(AuthError):
            c.get("/x")

    def test_rate_limit_retry_then_success(self):
        s = FakeSession([FakeResp(429, {}), FakeResp(200, {"status": "success", "data": {"a": 1}})])
        self.assertEqual(UpstoxClient("t", session=s, sleep=lambda x: None).get("/x"), {"a": 1})
        self.assertEqual(len(s.calls), 2)

    def test_bad_status_raises(self):
        c = UpstoxClient("t", session=FakeSession([FakeResp(200, {"status": "error"})]), sleep=lambda s: None)
        with self.assertRaises(UpstoxError):
            c.get("/x")

    def test_key_encoding(self):
        self.assertEqual(enc("NSE_INDEX|Nifty 50"), "NSE_INDEX%7CNifty%2050")

    def test_algo_header_on_orders_only(self):
        s = FakeSession([FakeResp(200, {"status": "success", "data": {}})] * 2)
        c = UpstoxClient("t", session=s, sleep=lambda x: None, algo_name="SRIKAR")
        c.request("POST", "/v2/order/place", json_body={}, order=True)
        c.request("GET", "/v2/x")
        self.assertEqual(s.calls[0][2]["headers"].get("X-Algo-Name"), "SRIKAR")
        self.assertNotIn("X-Algo-Name", s.calls[1][2]["headers"])


class FakeLiveClient:
    def __init__(self, details, positions=None, ip=None):
        self.details, self.calls, self.positions = list(details), [], positions or []
        self.ip = ip or {"primary_ip": "1.2.3.4"}
        self.next_id = 0

    def get(self, path, params=None, base=None):
        self.calls.append(("GET", path))
        if path == "/v2/order/details":
            return self.details.pop(0)
        if path == "/v2/portfolio/short-term-positions":
            return self.positions
        if path == "/v2/user/ip":
            return self.ip
        raise AssertionError(path)

    def request(self, method, path, params=None, json_body=None, base=None, order=False):
        self.calls.append((method, path, json_body))
        if method == "POST":
            self.next_id += 1
            return {"status": "success", "data": {"order_id": f"OID{self.next_id}"}}
        return {"status": "success", "data": {}}


class TestLiveBroker(unittest.TestCase):
    def broker(self, client, ip="1.2.3.4", **cfgkw):
        cfg = mk_cfg(live_fill_timeout_s=0, **cfgkw)
        return UpstoxLiveBroker(cfg, client, FakeClock(T0), ip_lookup=lambda: ip, sleep=lambda s: None)

    C = OptionContract("NSE_FO|1", 25000, "CE", "2026-12-22", 65, "NIFTY 25000 CE")

    def test_preflight_ip_mismatch_blocks(self):
        probs = self.broker(FakeLiveClient([]), ip="9.9.9.9").preflight()
        self.assertTrue(any("not a registered Upstox static IP" in p for p in probs))
        self.assertEqual(self.broker(FakeLiveClient([]), ip="1.2.3.4").preflight(), [])

    def test_preflight_blocks_on_open_nifty_position(self):
        c = FakeLiveClient([], positions=[{"quantity": 65, "trading_symbol": "NIFTY25DEC25000CE"}])
        self.assertTrue(any("open NIFTY position" in p for p in self.broker(c).preflight()))

    def test_buy_fill(self):
        c = FakeLiveClient([{"status": "complete", "filled_quantity": 65, "average_price": 101.5}])
        f = self.broker(c).buy(self.C, 65, Quote("k", ltp=100, bid=99.5, ask=100.5))
        self.assertEqual((f.qty, f.price), (65, 101.5))
        body = [x for x in c.calls if x[0] == "POST"][0][2]
        self.assertEqual((body["transaction_type"], body["order_type"], body["tag"]), ("BUY", "LIMIT", "SRIKAR"))

    def test_buy_unfilled_cancels_and_raises(self):
        c = FakeLiveClient([{"status": "open", "filled_quantity": 0}] * 4)
        with self.assertRaises(OrderFailed):
            self.broker(c).buy(self.C, 65, Quote("k", ltp=100, bid=99.5, ask=100.5))
        self.assertTrue(any(x[0] == "DELETE" for x in c.calls))

    def test_sell_escalates_to_market(self):
        unfilled = {"status": "open", "filled_quantity": 0}
        c = FakeLiveClient([unfilled, unfilled] * 3 + [{"status": "complete", "filled_quantity": 65, "average_price": 90.0}])
        f = self.broker(c).sell(self.C, 65, Quote("k", ltp=100, bid=99.5, ask=100.5))
        self.assertEqual(f.qty, 65)
        types = [x[2]["order_type"] for x in c.calls if x[0] == "POST"]
        self.assertEqual(types, ["LIMIT", "LIMIT", "LIMIT", "MARKET"])


class TestNotifier(unittest.TestCase):
    def test_failure_never_raises(self):
        s = FakeSession([requests.ConnectionError("x")] * 3)
        n = TelegramNotifier("t", "1", session=s, sleep=lambda x: None)
        self.assertFalse(n.send("hello"))

    def test_success_and_payload(self):
        s = FakeSession([FakeResp(200, {"ok": True})])
        n = TelegramNotifier("TOKEN", "42", session=s, sleep=lambda x: None)
        self.assertTrue(n.send("hi"))
        self.assertIn("botTOKEN/sendMessage", s.calls[0][1])
        self.assertEqual(s.calls[0][2]["json"]["chat_id"], "42")

    def test_long_message_is_chunked(self):
        s = FakeSession([FakeResp(200, {})] * 3)
        TelegramNotifier("t", "1", session=s, sleep=lambda x: None).send("x" * 8000)
        self.assertEqual(len(s.calls), 3)

    def test_html_escaped(self):
        rec = RecordingNotifier()
        Alerts(rec, "paper").warn("a<b> & c")
        self.assertIn("a&lt;b&gt; &amp; c", rec.messages[0])
        self.assertIn("SRIKAR [PAPER]", rec.messages[0])


class TestConfig(unittest.TestCase):
    def test_live_requires_confirmation_and_daily_token(self):
        base = {"UPSTOX_ANALYTICS_TOKEN": "a", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1", "SRIKAR_MODE": "live"}
        probs = load_settings(base).validate()
        self.assertTrue(any("SRIKAR_LIVE_CONFIRM" in p for p in probs))
        self.assertTrue(any("Analytics Token cannot place orders" in p for p in probs))
        ok = dict(base, UPSTOX_ACCESS_TOKEN="d", SRIKAR_LIVE_CONFIRM=LIVE_CONFIRM_PHRASE)
        self.assertEqual(load_settings(ok).validate(), [])

    def test_paper_default(self):
        s = load_settings({"UPSTOX_ANALYTICS_TOKEN": "a", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"})
        self.assertEqual((s.mode, s.validate()), ("paper", []))

    def test_empty_env_values_fall_back_to_defaults(self):
        s = load_settings({"UPSTOX_ANALYTICS_TOKEN": "a", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1",
                           "SRIKAR_MODE": "", "SRIKAR_MAX_LOTS": "", "SRIKAR_ENTRY_START": "", "SRIKAR_SL_PCT": ""})
        self.assertEqual((s.mode, s.max_lots, s.sl_pct), ("paper", 1, 0.2))
        self.assertEqual(s.entry_start.strftime("%H:%M"), "09:30")


if __name__ == "__main__":
    unittest.main()
