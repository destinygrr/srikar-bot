"""Brokers. PaperBroker simulates fills against live bid/ask. UpstoxLiveBroker places real orders and is ONLY
reachable with SRIKAR_MODE=live + the confirmation phrase; it is UNTESTED against the live Upstox API (see README)."""
from __future__ import annotations

import logging
import time
from typing import Callable, List, Optional

import requests

from .clock import Clock
from .config import Settings
from .models import Fill, OptionContract, Quote
from .stops import tick
from .upstox import BASE, HFT_BASE, AuthError, UpstoxClient, UpstoxError

log = logging.getLogger("srikar.broker")


class OrderFailed(Exception):
    pass


def charges(cfg: Settings, side: str, price: float, qty: int) -> float:
    """Estimated option charges for one order. Only the STT rate is verified; the rest are editable approximations."""
    turnover = price * qty
    brokerage = cfg.brokerage_per_order
    exch = cfg.exch_txn_pct * turnover
    sebi = turnover * cfg.sebi_per_crore / 1e7
    stt = cfg.stt_sell_pct * turnover if side == "SELL" else 0.0
    stamp = cfg.stamp_buy_pct * turnover if side == "BUY" else 0.0
    gst = cfg.gst_pct * (brokerage + exch + sebi)
    return round(brokerage + exch + sebi + stt + stamp + gst, 2)


class PaperBroker:
    mode = "paper"

    def __init__(self, cfg: Settings, clock: Clock):
        self.cfg, self.clock, self.n = cfg, clock, 0

    def preflight(self) -> List[str]:
        return []

    def buy(self, contract: OptionContract, qty: int, q: Quote) -> Fill:
        base = q.ask if q.ask > 0 else q.ltp
        if base <= 0:
            raise OrderFailed("no price to simulate a buy")
        price = tick(base + self.cfg.slippage)
        self.n += 1
        return Fill(f"PAPER-{self.n}", price, qty, charges(self.cfg, "BUY", price, qty), self.clock.now())

    def sell(self, contract: OptionContract, qty: int, q: Quote) -> Fill:
        base = q.bid if q.bid > 0 else q.ltp
        if base <= 0:
            raise OrderFailed("no price to simulate a sell")
        price = max(0.05, tick(base - self.cfg.slippage))
        self.n += 1
        return Fill(f"PAPER-{self.n}", price, qty, charges(self.cfg, "SELL", price, qty), self.clock.now())


def _public_ip() -> Optional[str]:
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            r = requests.get(url, timeout=5)
            if r.status_code == 200 and r.text.strip():
                return r.text.strip()
        except requests.RequestException:
            continue
    return None


class UpstoxLiveBroker:
    mode = "live"

    def __init__(self, cfg: Settings, client: UpstoxClient, clock: Clock, order_api: str = "v2",
                 ip_lookup: Callable[[], Optional[str]] = _public_ip, sleep=time.sleep):
        self.cfg, self.c, self.clock = cfg, client, clock
        self.order_api, self.ip_lookup, self.sleep = order_api, ip_lookup, sleep

    # ---- safety checks before any order -----------------------------------------------------------------------
    def preflight(self) -> List[str]:
        problems: List[str] = []
        try:
            positions = self.c.get("/v2/portfolio/short-term-positions") or []
            open_nifty = [p for p in positions if isinstance(p, dict) and int(p.get("quantity") or 0) != 0
                          and "NIFTY" in str(p.get("trading_symbol", "")).upper()]
            if open_nifty:
                problems.append("An open NIFTY position already exists in the account - reconcile manually first")
        except AuthError as exc:
            problems.append(f"Upstox token rejected: {exc}")
        except UpstoxError as exc:
            problems.append(f"Could not read positions: {exc}")
        if not self.cfg.live_skip_ip_check:
            mine = self.ip_lookup()
            try:
                reg = self.c.get("/v2/user/ip") or {}
                registered = {str(reg.get("primary_ip") or ""), str(reg.get("secondary_ip") or "")} - {""}
            except UpstoxError as exc:
                registered = set()
                problems.append(f"Could not read your registered static IPs ({exc}); set SRIKAR_SKIP_IP_CHECK=1 "
                                f"only if you are certain")
            if not mine:
                problems.append("Could not determine this machine's public IP")
            elif registered and mine not in registered:
                problems.append(f"This machine's IP ({mine}) is not a registered Upstox static IP "
                                f"({', '.join(sorted(registered))}). Order calls from other IPs are rejected.")
        return problems

    # ---- order plumbing --------------------------------------------------------------------------------------------
    def _place(self, contract: OptionContract, qty: int, side: str, price: float, order_type: str) -> str:
        body = {"quantity": qty, "product": self.cfg.live_product, "validity": "DAY",
                "price": price if order_type == "LIMIT" else 0, "tag": "SRIKAR", "instrument_token": contract.key,
                "order_type": order_type, "transaction_type": side, "disclosed_quantity": 0, "trigger_price": 0,
                "is_amo": False}
        if self.order_api == "v3":
            body["slice"] = False
            resp = self.c.request("POST", "/v3/order/place", json_body=body, base=HFT_BASE, order=True)
        else:
            resp = self.c.request("POST", "/v2/order/place", json_body=body, base=BASE, order=True)
        data = resp.get("data") or {}
        ids = data.get("order_ids") or ([data["order_id"]] if data.get("order_id") else [])
        if not ids:
            raise OrderFailed(f"Order accepted but no order id returned: {resp}")
        return str(ids[0])

    def _details(self, order_id: str) -> dict:
        data = self.c.get("/v2/order/details", {"order_id": order_id})
        if isinstance(data, list):
            data = data[-1] if data else {}
        return data or {}

    def _await(self, order_id: str, timeout_s: int) -> dict:
        end = time.monotonic() + timeout_s
        d: dict = {}
        while True:
            try:
                d = self._details(order_id)
            except UpstoxError as exc:
                log.warning("order details failed: %s", exc)
            if str(d.get("status", "")).lower() in ("complete", "rejected", "cancelled"):
                return d
            if time.monotonic() >= end:
                return d
            self.sleep(1.0)

    def _cancel(self, order_id: str) -> None:
        try:
            self.c.request("DELETE", "/v2/order/cancel", params={"order_id": order_id}, order=True)
        except UpstoxError as exc:
            log.warning("cancel %s failed: %s", order_id, exc)

    # ---- public --------------------------------------------------------------------------------------------------------
    def buy(self, contract: OptionContract, qty: int, q: Quote) -> Fill:
        if q.ask <= 0:
            raise OrderFailed("no ask price")
        price = tick(q.ask * (1 + self.cfg.live_buy_buffer_pct))
        oid = self._place(contract, qty, "BUY", price, "LIMIT")
        d = self._await(oid, self.cfg.live_fill_timeout_s)
        if str(d.get("status", "")).lower() != "complete":
            self._cancel(oid)
            d = self._await(oid, min(3, self.cfg.live_fill_timeout_s))
        filled = int(d.get("filled_quantity") or 0)
        if filled <= 0:
            raise OrderFailed(f"BUY not filled (status {d.get('status')}: {d.get('status_message')})")
        avg = float(d.get("average_price") or price)
        return Fill(oid, avg, filled, charges(self.cfg, "BUY", avg, filled), self.clock.now())

    def sell(self, contract: OptionContract, qty: int, q: Quote) -> Fill:
        remaining, got, value, last_oid = qty, 0, 0.0, ""
        base = q.bid if q.bid > 0 else q.ltp
        attempts = [("LIMIT", max(0.05, tick(base * (1 - b)))) for b in self.cfg.live_sell_buffer_pcts] + \
                   [("MARKET", 0.0)]
        for order_type, price in attempts:
            if remaining <= 0:
                break
            oid = self._place(contract, remaining, "SELL", price, order_type)
            last_oid = oid
            d = self._await(oid, self.cfg.live_fill_timeout_s)
            if str(d.get("status", "")).lower() != "complete":
                self._cancel(oid)
                d = self._await(oid, min(3, self.cfg.live_fill_timeout_s))
            filled = int(d.get("filled_quantity") or 0)
            if filled > 0:
                got += filled
                value += filled * float(d.get("average_price") or price)
                remaining -= filled
        if got <= 0:
            raise OrderFailed("SELL not filled after limit escalation and market fallback")
        avg = value / got
        return Fill(last_oid, avg, got, charges(self.cfg, "SELL", avg, got), self.clock.now())
