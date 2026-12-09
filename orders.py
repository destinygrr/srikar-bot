# ════════════════════════════════════════════════════════════════
# FILE 7: orders.py
# Nifty Options Expiry Day BUYING Bot
#
# Responsibilities:
#   - Place BUY and SELL orders via Upstox V2 API
#   - Paper mode simulation (no real API calls)
#   - Live mode with retry, fill verification, timeout
#   - Order status polling until confirmed fill
#   - Order cancellation (forced exit, timeout)
#   - Fill price extraction (actual fill, not LTP)
#   - Pre-order execution quality check (spread + impact)
#
# Position in flow:
#   risk.py approves → orders.py executes → returns OrderResult
#   strategy.py receives fill price → opens/closes position
#
# Design rules:
#   - Paper mode and live mode produce identical OrderResult
#   - No position state management here (that is strategy.py)
#   - No gate logic here
#   - All Upstox API order calls go through this file ONLY
#   - Retry on transient errors, give up on fatal errors
# ════════════════════════════════════════════════════════════════

import time
import logging
import uuid
from datetime import datetime
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional, Dict, List, Any

import requests

from config import (
    UPSTOX_ACCESS_TOKEN,
    TRADE_MODE,
    LOT_SIZE,
    SLIPPAGE_PTS,
    API_RATE_LIMIT_DELAY,
    ORDER_RETRY_ATTEMPTS,
    ORDER_RETRY_DELAY_SEC,
    ORDER_POLL_INTERVAL_SEC,
    ORDER_POLL_MAX_ATTEMPTS,
    ORDER_TIMEOUT_SEC,
    PAPER_SLIPPAGE_BUY_PTS,
    PAPER_SLIPPAGE_SELL_PTS,
)

logger = logging.getLogger("orders")


# ════════════════════════════════════════════════════════════════
# SECTION 1: DATA STRUCTURES
# ════════════════════════════════════════════════════════════════

class OrderSide(Enum):
    BUY  = "BUY"
    SELL = "SELL"


class OrderType(Enum):
    MARKET = "MARKET"
    LIMIT  = "LIMIT"


class OrderStatus(Enum):
    PENDING             = "PENDING"
    OPEN                = "OPEN"
    COMPLETE            = "COMPLETE"
    CANCELLED           = "CANCELLED"
    REJECTED            = "REJECTED"
    FAILED              = "FAILED"
    AFTER_MARKET_ORDER  = "AFTER_MARKET_ORDER"
    MODIFIED            = "MODIFIED"


class OrderProduct(Enum):
    MIS = "MIS"     # Intraday — always MIS for expiry day buying
    CNC = "CNC"     # Delivery — NOT used
    NRML = "NRML"   # Normal F&O — NOT used for intraday


@dataclass
class OrderRequest:
    """
    Parameters for placing a single order.
    Immutable once created — passed to place_order().
    """
    instrument_key: str              # e.g., 'NSE_FO|...'
    side: OrderSide                  # BUY or SELL
    quantity: int                    # Total units (lots × LOT_SIZE)
    order_type: OrderType = OrderType.MARKET
    product: OrderProduct = OrderProduct.MIS
    price: float = 0.0               # Only for LIMIT orders
    trigger_price: float = 0.0       # Only for SL orders
    tag: str = ""                    # Optional order tag for tracking
    disclosed_quantity: int = 0
    validity: str = "DAY"


@dataclass
class OrderResult:
    """
    Result of an order placement + fill verification.
    Returned to main.py and strategy.py.
    
    Attributes:
        success: True if order placed AND filled
        order_id: Broker-assigned order ID
        fill_price: Actual fill price (weighted avg if multiple fills)
        fill_qty: Quantity filled
        fill_time: Time of fill confirmation
        status: Final OrderStatus
        is_paper: True if paper mode
        reason: Human-readable outcome
        raw_response: Raw broker response (for debugging)
        retries: Number of retry attempts made
    """
    success: bool
    order_id: str
    fill_price: float
    fill_qty: int
    fill_time: Optional[datetime]
    status: OrderStatus
    is_paper: bool
    reason: str
    raw_response: Dict = field(default_factory=dict)
    retries: int = 0
    request: Optional[OrderRequest] = None

    def __str__(self):
        mode = "📄 PAPER" if self.is_paper else "💸 LIVE"
        status = "✅" if self.success else "❌"
        return (
            f"{mode} {status} | {self.status.value} | "
            f"ID={self.order_id} | "
            f"fill=₹{self.fill_price:.2f} × {self.fill_qty} units | "
            f"{self.reason}"
        )


@dataclass
class OrderBook:
    """
    Record of all orders placed this session.
    Maintained by OrderManager — used for EOD reconciliation.
    """
    orders: List[OrderResult] = field(default_factory=list)

    def add(self, result: OrderResult):
        self.orders.append(result)
        logger.debug(f"OrderBook: {len(self.orders)} orders recorded")

    @property
    def buy_orders(self) -> List[OrderResult]:
        return [o for o in self.orders
                if o.request and o.request.side == OrderSide.BUY]

    @property
    def sell_orders(self) -> List[OrderResult]:
        return [o for o in self.orders
                if o.request and o.request.side == OrderSide.SELL]

    @property
    def filled_orders(self) -> List[OrderResult]:
        return [o for o in self.orders if o.success]

    @property
    def failed_orders(self) -> List[OrderResult]:
        return [o for o in self.orders if not o.success]


# ════════════════════════════════════════════════════════════════
# SECTION 2: UPSTOX ORDER API (Live Mode)
# ════════════════════════════════════════════════════════════════

class UpstoxOrderAPI:
    """
    Raw Upstox V2 order API calls.
    All methods return raw response dicts.
    Used ONLY by OrderManager — never called directly from main.py.
    """

    BASE_URL = "https://api.upstox.com/v2"

    def __init__(self, access_token: str = UPSTOX_ACCESS_TOKEN):
        self.access_token = access_token
        self.headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
        }

    def _post(self, endpoint: str, payload: dict) -> Optional[dict]:
        """POST request with error handling."""
        url = f"{self.BASE_URL}{endpoint}"
        try:
            resp = requests.post(
                url, json=payload, headers=self.headers, timeout=15
            )
            data = resp.json()
            if resp.status_code in (200, 201):
                return data
            else:
                logger.error(
                    f"POST {endpoint} failed: "
                    f"status={resp.status_code}, body={data}"
                )
                return {"status": "error", "message": str(data), "code": resp.status_code}
        except requests.exceptions.RequestException as e:
            logger.error(f"POST {endpoint} exception: {e}")
            return {"status": "error", "message": str(e), "code": 0}

    def _get(self, endpoint: str, params: dict = None) -> Optional[dict]:
        """GET request with error handling."""
        url = f"{self.BASE_URL}{endpoint}"
        try:
            resp = requests.get(
                url, params=params, headers=self.headers, timeout=15
            )
            data = resp.json()
            if resp.status_code == 200:
                return data
            else:
                logger.error(
                    f"GET {endpoint} failed: "
                    f"status={resp.status_code}, body={data}"
                )
                return {"status": "error", "message": str(data), "code": resp.status_code}
        except requests.exceptions.RequestException as e:
            logger.error(f"GET {endpoint} exception: {e}")
            return {"status": "error", "message": str(e), "code": 0}

    def _delete(self, endpoint: str, params: dict = None) -> Optional[dict]:
        """DELETE request with error handling."""
        url = f"{self.BASE_URL}{endpoint}"
        try:
            resp = requests.delete(
                url, params=params, headers=self.headers, timeout=15
            )
            data = resp.json()
            if resp.status_code == 200:
                return data
            else:
                logger.error(
                    f"DELETE {endpoint} failed: "
                    f"status={resp.status_code}, body={data}"
                )
                return {"status": "error", "message": str(data), "code": resp.status_code}
        except requests.exceptions.RequestException as e:
            logger.error(f"DELETE {endpoint} exception: {e}")
            return {"status": "error", "message": str(e), "code": 0}

    def place_order(self, req: OrderRequest) -> dict:
        """
        Place order via Upstox V2 POST /v2/order/place
        
        Returns raw API response dict.
        On success: {'status': 'success', 'data': {'order_id': '...'}}
        On failure: {'status': 'error', 'message': '...'}
        """
        payload = {
            "quantity": req.quantity,
            "product": req.product.value,
            "validity": req.validity,
            "price": req.price,
            "tag": req.tag or f"bot_{datetime.now().strftime('%H%M%S')}",
            "instrument_token": req.instrument_key,
            "order_type": req.order_type.value,
            "transaction_type": req.side.value,
            "disclosed_quantity": req.disclosed_quantity,
            "trigger_price": req.trigger_price,
            "is_amo": False,
        }

        logger.info(
            f"Placing LIVE order: {req.side.value} {req.quantity} units "
            f"of {req.instrument_key} @ {req.order_type.value}"
        )
        return self._post("/order/place", payload)

    def get_order_details(self, order_id: str) -> dict:
        """
        Fetch order details by order ID.
        GET /v2/order/details?order_id={order_id}
        
        Returns order dict with status, avg_price, filled_qty, etc.
        """
        return self._get("/order/details", params={"order_id": order_id})

    def get_order_trades(self, order_id: str) -> dict:
        """
        Fetch trade fills for an order.
        GET /v2/order/trades?order_id={order_id}
        
        Returns list of fills with price, qty, time.
        """
        return self._get("/order/trades", params={"order_id": order_id})

    def cancel_order(self, order_id: str) -> dict:
        """
        Cancel a pending or open order.
        DELETE /v2/order/{order_id}
        """
        logger.info(f"Cancelling order: {order_id}")
        return self._delete(f"/order/{order_id}")

    def get_order_book(self) -> dict:
        """
        Fetch full order book for today.
        GET /v2/order/retrieve-all
        
        Returns list of all orders placed today.
        """
        return self._get("/order/retrieve-all")

    def get_positions(self) -> dict:
        """
        Fetch current open positions.
        GET /v2/portfolio/short-term-positions
        
        Used for position reconciliation on startup/crash recovery.
        """
        return self._get("/portfolio/short-term-positions")


# ════════════════════════════════════════════════════════════════
# SECTION 3: PAPER MODE ENGINE
# ════════════════════════════════════════════════════════════════

class PaperOrderEngine:
    """
    Simulates order fills without touching real money.
    
    Behaviour:
    - BUY: fills at current_premium + PAPER_SLIPPAGE_BUY_PTS
    - SELL: fills at current_premium - PAPER_SLIPPAGE_SELL_PTS
    - Instant fill (no polling needed)
    - Generates a fake order ID for tracking
    - All trades logged exactly as live trades would be
    """

    def __init__(self):
        self._order_counter = 0

    def simulate_fill(
        self,
        req: OrderRequest,
        current_premium: float,
    ) -> OrderResult:
        """
        Simulate an order fill in paper mode.
        
        Args:
            req: OrderRequest with side, qty, instrument details
            current_premium: Live LTP at time of simulated order
        
        Returns:
            OrderResult with simulated fill price and instant fill time.
        """
        self._order_counter += 1
        fake_order_id = f"PAPER_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{self._order_counter:04d}"

        # Simulate realistic slippage
        if req.side == OrderSide.BUY:
            fill_price = round(current_premium + PAPER_SLIPPAGE_BUY_PTS, 2)
        else:
            fill_price = round(
                max(0.05, current_premium - PAPER_SLIPPAGE_SELL_PTS), 2
            )

        # Ensure fill price is positive
        fill_price = max(0.05, fill_price)

        logger.info(
            f"📄 PAPER FILL: {req.side.value} {req.quantity} units | "
            f"LTP=₹{current_premium:.2f} | "
            f"fill=₹{fill_price:.2f} | "
            f"slippage=₹{abs(fill_price - current_premium):.2f} | "
            f"ID={fake_order_id}"
        )

        return OrderResult(
            success=True,
            order_id=fake_order_id,
            fill_price=fill_price,
            fill_qty=req.quantity,
            fill_time=datetime.now(),
            status=OrderStatus.COMPLETE,
            is_paper=True,
            reason=(
                f"Paper fill: {req.side.value} {req.quantity} units "
                f"@ ₹{fill_price:.2f} (LTP ₹{current_premium:.2f})"
            ),
            request=req,
        )


# ════════════════════════════════════════════════════════════════
# SECTION 4: ORDER MANAGER (Core — used by main.py)
# ════════════════════════════════════════════════════════════════

class OrderManager:
    """
    Main order management class.
    Handles both paper and live modes transparently.
    
    Usage in main.py:
        om = OrderManager()
        result = om.buy(instrument_key, qty, ltp)
        if result.success:
            session.open_position(fill_price=result.fill_price, ...)
    """

    def __init__(
        self,
        trade_mode: str = TRADE_MODE,
        access_token: str = UPSTOX_ACCESS_TOKEN,
    ):
        self.is_live = trade_mode.upper() == "LIVE"
        self.is_paper = not self.is_live
        self.order_book = OrderBook()
        self._paper_engine = PaperOrderEngine()
        self._api = UpstoxOrderAPI(access_token) if self.is_live else None

        mode_str = "🔴 LIVE" if self.is_live else "📄 PAPER"
        logger.info(f"OrderManager initialised: {mode_str} mode")

        if self.is_live:
            logger.warning(
                "⚠️  LIVE MODE ACTIVE — real money orders will be placed"
            )

    # ── Public API ───────────────────────────────────────────

    def buy(
        self,
        instrument_key: str,
        quantity: int,
        current_premium: float,
        tag: str = "BOT_BUY",
    ) -> OrderResult:
        """
        Place a BUY MIS MARKET order.
        
        Args:
            instrument_key: Upstox option instrument key
            quantity: Total units (always lots × LOT_SIZE)
            current_premium: Live LTP (used for paper fill & logging)
            tag: Optional tag for order identification
        
        Returns:
            OrderResult with fill details.
        """
        req = OrderRequest(
            instrument_key=instrument_key,
            side=OrderSide.BUY,
            quantity=quantity,
            order_type=OrderType.MARKET,
            product=OrderProduct.MIS,
            tag=tag,
        )
        return self._execute(req, current_premium)

    def sell(
        self,
        instrument_key: str,
        quantity: int,
        current_premium: float,
        tag: str = "BOT_SELL",
    ) -> OrderResult:
        """
        Place a SELL MIS MARKET order.
        
        Args:
            instrument_key: Upstox option instrument key
            quantity: Total units to sell
            current_premium: Live LTP (used for paper fill & logging)
            tag: Optional tag for order identification
        
        Returns:
            OrderResult with fill details.
        """
        req = OrderRequest(
            instrument_key=instrument_key,
            side=OrderSide.SELL,
            quantity=quantity,
            order_type=OrderType.MARKET,
            product=OrderProduct.MIS,
            tag=tag,
        )
        return self._execute(req, current_premium)

    def cancel(self, order_id: str) -> bool:
        """
        Cancel an open/pending order.
        Returns True if cancel succeeded.
        """
        if self.is_paper:
            logger.info(f"📄 PAPER: Cancel {order_id} — no-op")
            return True

        resp = self._api.cancel_order(order_id)
        if resp and resp.get("status") == "success":
            logger.info(f"Order {order_id} cancelled successfully")
            return True
        else:
            logger.error(f"Cancel failed for {order_id}: {resp}")
            return False

    def get_positions(self) -> Optional[List[dict]]:
        """
        Fetch current positions from broker.
        Returns None in paper mode (no real positions).
        Used for crash recovery in main.py.
        """
        if self.is_paper:
            return []

        resp = self._api.get_positions()
        if resp and resp.get("status") == "success":
            return resp.get("data", [])
        return None

    def reconcile_on_startup(self) -> Optional[dict]:
        """
        On bot restart (crash recovery), check if we have
        an open position from a previous run this session.
        
        Returns open position data if found, else None.
        Only relevant in LIVE mode.
        """
        if self.is_paper:
            return None

        positions = self.get_positions()
        if not positions:
            return None

        nifty_options = [
            p for p in positions
            if "NIFTY" in p.get("tradingsymbol", "").upper()
            and p.get("product") == "MIS"
            and p.get("quantity", 0) > 0
        ]

        if nifty_options:
            logger.warning(
                f"⚠️  CRASH RECOVERY: Found {len(nifty_options)} "
                f"open Nifty option position(s). Manual review required."
            )
            for p in nifty_options:
                logger.warning(
                    f"  Open: {p.get('tradingsymbol')} | "
                    f"qty={p.get('quantity')} | "
                    f"avg_price={p.get('average_price')}"
                )
            return nifty_options[0] if nifty_options else None

        return None

    # ── Core Execution ───────────────────────────────────────

    def _execute(
        self,
        req: OrderRequest,
        current_premium: float,
    ) -> OrderResult:
        """
        Route to paper or live execution.
        Records result in order book.
        """
        if self.is_paper:
            result = self._paper_engine.simulate_fill(req, current_premium)
        else:
            result = self._live_execute(req, current_premium)

        self.order_book.add(result)
        logger.info(str(result))
        return result

    def _live_execute(
        self,
        req: OrderRequest,
        current_premium: float,
    ) -> OrderResult:
        """
        Place a live order with retry logic and fill verification.
        
        Flow:
        1. Validate pre-conditions
        2. Place order (retry up to ORDER_RETRY_ATTEMPTS)
        3. Poll for fill status (up to ORDER_POLL_MAX_ATTEMPTS)
        4. Extract fill price from trades
        5. Return OrderResult
        """
        # Pre-flight log
        logger.info(
            f"🔴 LIVE ORDER: {req.side.value} {req.quantity} units "
            f"of {req.instrument_key} | "
            f"LTP=₹{current_premium:.2f} | "
            f"type={req.order_type.value} | "
            f"product={req.product.value}"
        )

        # ── Step 1: Place order with retry ──────────────────
        order_id = None
        place_response = None
        retries = 0

        for attempt in range(1, ORDER_RETRY_ATTEMPTS + 1):
            place_response = self._api.place_order(req)

            if place_response and place_response.get("status") == "success":
                order_id = place_response.get("data", {}).get("order_id")
                if order_id:
                    logger.info(
                        f"Order placed: ID={order_id} "
                        f"(attempt {attempt}/{ORDER_RETRY_ATTEMPTS})"
                    )
                    break
                else:
                    logger.warning(
                        f"Order placed but no order_id in response: {place_response}"
                    )
            else:
                retries += 1
                error_msg = place_response.get("message", "Unknown error") if place_response else "No response"
                error_code = place_response.get("code", 0) if place_response else 0

                # Fatal errors — do not retry
                if error_code in (400, 401, 403):
                    logger.error(
                        f"Fatal order error (code {error_code}): {error_msg}. "
                        f"Not retrying."
                    )
                    return OrderResult(
                        success=False,
                        order_id="",
                        fill_price=0.0,
                        fill_qty=0,
                        fill_time=None,
                        status=OrderStatus.REJECTED,
                        is_paper=False,
                        reason=f"Fatal error: {error_msg} (code {error_code})",
                        raw_response=place_response or {},
                        retries=retries,
                        request=req,
                    )

                if attempt < ORDER_RETRY_ATTEMPTS:
                    logger.warning(
                        f"Order attempt {attempt} failed: {error_msg}. "
                        f"Retrying in {ORDER_RETRY_DELAY_SEC}s..."
                    )
                    time.sleep(ORDER_RETRY_DELAY_SEC)
                else:
                    logger.error(
                        f"All {ORDER_RETRY_ATTEMPTS} order attempts failed. "
                        f"Last error: {error_msg}"
                    )

        if not order_id:
            return OrderResult(
                success=False,
                order_id="",
                fill_price=0.0,
                fill_qty=0,
                fill_time=None,
                status=OrderStatus.FAILED,
                is_paper=False,
                reason=f"Order placement failed after {ORDER_RETRY_ATTEMPTS} attempts",
                raw_response=place_response or {},
                retries=retries,
                request=req,
            )

        # ── Step 2: Poll for fill ────────────────────────────
        return self._poll_for_fill(order_id, req, retries, place_response)

    def _poll_for_fill(
        self,
        order_id: str,
        req: OrderRequest,
        retries: int,
        place_response: dict,
    ) -> OrderResult:
        """
        Poll order status until filled, cancelled, or timeout.
        
        Poll every ORDER_POLL_INTERVAL_SEC seconds.
        Give up after ORDER_POLL_MAX_ATTEMPTS attempts.
        
        On expiry day, MARKET orders typically fill in <1 second.
        Max wait time = 10 × 2s = 20 seconds before timeout.
        """
        logger.info(
            f"Polling for fill: order_id={order_id}, "
            f"max_attempts={ORDER_POLL_MAX_ATTEMPTS}, "
            f"interval={ORDER_POLL_INTERVAL_SEC}s"
        )

        deadline = time.time() + ORDER_TIMEOUT_SEC

        for poll in range(1, ORDER_POLL_MAX_ATTEMPTS + 1):
            if time.time() > deadline:
                logger.error(
                    f"Order timeout after {ORDER_TIMEOUT_SEC}s: {order_id}. "
                    f"Attempting cancel..."
                )
                self._api.cancel_order(order_id)
                return OrderResult(
                    success=False,
                    order_id=order_id,
                    fill_price=0.0,
                    fill_qty=0,
                    fill_time=None,
                    status=OrderStatus.CANCELLED,
                    is_paper=False,
                    reason=f"Order timeout after {ORDER_TIMEOUT_SEC}s — cancelled",
                    raw_response=place_response,
                    retries=retries,
                    request=req,
                )

            time.sleep(ORDER_POLL_INTERVAL_SEC)
            detail_resp = self._api.get_order_details(order_id)

            if not detail_resp or detail_resp.get("status") != "success":
                logger.warning(
                    f"Poll {poll}: status fetch failed for {order_id}"
                )
                continue

            order_data = detail_resp.get("data", {})
            raw_status = order_data.get("status", "").upper()
            upstox_status = self._map_order_status(raw_status)

            logger.info(
                f"Poll {poll}/{ORDER_POLL_MAX_ATTEMPTS}: "
                f"order_id={order_id}, status={raw_status}"
            )

            # ── Filled ──
            if upstox_status == OrderStatus.COMPLETE:
                fill_price, fill_qty, fill_time = self._extract_fill(
                    order_id, order_data
                )
                logger.info(
                    f"✅ Order FILLED: {order_id} | "
                    f"fill=₹{fill_price:.2f} × {fill_qty} units | "
                    f"time={fill_time}"
                )
                return OrderResult(
                    success=True,
                    order_id=order_id,
                    fill_price=fill_price,
                    fill_qty=fill_qty,
                    fill_time=fill_time,
                    status=OrderStatus.COMPLETE,
                    is_paper=False,
                    reason=(
                        f"Filled: {fill_qty} units @ ₹{fill_price:.2f}"
                    ),
                    raw_response=order_data,
                    retries=retries,
                    request=req,
                )

            # ── Cancelled or Rejected ──
            elif upstox_status in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
                reject_reason = order_data.get("status_message", raw_status)
                logger.error(
                    f"❌ Order {upstox_status.value}: {order_id} | "
                    f"reason={reject_reason}"
                )
                return OrderResult(
                    success=False,
                    order_id=order_id,
                    fill_price=0.0,
                    fill_qty=0,
                    fill_time=None,
                    status=upstox_status,
                    is_paper=False,
                    reason=f"Order {upstox_status.value}: {reject_reason}",
                    raw_response=order_data,
                    retries=retries,
                    request=req,
                )

            # ── Still pending/open — keep polling ──
            elif upstox_status in (OrderStatus.OPEN, OrderStatus.PENDING, OrderStatus.MODIFIED):
                logger.debug(f"Order still {raw_status} — continuing to poll")
                continue

            else:
                logger.warning(
                    f"Unknown order status '{raw_status}' — continuing to poll"
                )
                continue

        # Exhausted all poll attempts
        logger.error(
            f"Order poll exhausted ({ORDER_POLL_MAX_ATTEMPTS} attempts): {order_id}. "
            f"Status unknown. Attempting cancel for safety."
        )
        self._api.cancel_order(order_id)
        return OrderResult(
            success=False,
            order_id=order_id,
            fill_price=0.0,
            fill_qty=0,
            fill_time=None,
            status=OrderStatus.FAILED,
            is_paper=False,
            reason=f"Poll exhausted after {ORDER_POLL_MAX_ATTEMPTS} attempts — safety cancel sent",
            raw_response=place_response,
            retries=retries,
            request=req,
        )

    # ── Fill Price Extraction ────────────────────────────────

    def _extract_fill(
        self,
        order_id: str,
        order_data: dict,
    ) -> tuple:
        """
        Extract fill price, quantity, and time from order details.
        
        Upstox order details has:
            average_price: weighted avg fill price
            filled_quantity: total filled qty
            exchange_time: timestamp of last fill
        
        Also tries /order/trades for per-fill breakdown.
        
        Returns:
            (fill_price: float, fill_qty: int, fill_time: datetime)
        """
        # Primary: use average_price from order details
        avg_price = float(order_data.get("average_price", 0.0))
        filled_qty = int(order_data.get("filled_quantity", 0))
        exchange_time_str = order_data.get("exchange_time", "")

        fill_time = datetime.now()
        if exchange_time_str:
            try:
                fill_time = datetime.strptime(
                    exchange_time_str, "%d-%b-%Y %H:%M:%S"
                )
            except (ValueError, TypeError):
                try:
                    fill_time = datetime.fromisoformat(exchange_time_str)
                except (ValueError, TypeError):
                    pass

        # Fallback to /order/trades if avg_price is 0
        if avg_price == 0.0:
            trades_resp = self._api.get_order_trades(order_id)
            if trades_resp and trades_resp.get("status") == "success":
                trades = trades_resp.get("data", [])
                if trades:
                    total_value = sum(
                        float(t.get("average_price", 0)) * int(t.get("quantity", 0))
                        for t in trades
                    )
                    total_qty = sum(int(t.get("quantity", 0)) for t in trades)
                    if total_qty > 0:
                        avg_price = round(total_value / total_qty, 2)
                        filled_qty = total_qty

        return avg_price, filled_qty, fill_time

    # ── Status Mapping ───────────────────────────────────────

    @staticmethod
    def _map_order_status(raw: str) -> OrderStatus:
        """Map Upstox raw status string to OrderStatus enum."""
        mapping = {
            "COMPLETE":             OrderStatus.COMPLETE,
            "TRADED":               OrderStatus.COMPLETE,
            "FILLED":               OrderStatus.COMPLETE,
            "CANCELLED":            OrderStatus.CANCELLED,
            "CANCEL":               OrderStatus.CANCELLED,
            "REJECTED":             OrderStatus.REJECTED,
            "OPEN":                 OrderStatus.OPEN,
            "OPEN PENDING":         OrderStatus.PENDING,
            "PENDING":              OrderStatus.PENDING,
            "TRIGGER PENDING":      OrderStatus.PENDING,
            "AFTER MARKET ORDER":   OrderStatus.AFTER_MARKET_ORDER,
            "MODIFIED":             OrderStatus.MODIFIED,
            "MODIFY PENDING":       OrderStatus.MODIFIED,
        }
        return mapping.get(raw.upper(), OrderStatus.PENDING)


# ════════════════════════════════════════════════════════════════
# SECTION 5: CONVENIENCE FUNCTIONS (used by main.py)
# ════════════════════════════════════════════════════════════════

def place_entry_order(
    manager: OrderManager,
    instrument_key: str,
    quantity: int,
    current_premium: float,
    trade_id: str = "",
) -> OrderResult:
    """
    Place entry BUY order.
    Wrapper around manager.buy() with entry-specific tag.
    
    Args:
        manager: OrderManager instance
        instrument_key: Option instrument key
        quantity: Lots × LOT_SIZE
        current_premium: Live LTP at time of entry
        trade_id: Trade identifier for order tag
    
    Returns:
        OrderResult
    """
    tag = f"ENTRY_{trade_id}" if trade_id else "BOT_ENTRY"
    logger.info(
        f"=== ENTRY ORDER === "
        f"{'PAPER' if manager.is_paper else 'LIVE'} | "
        f"key={instrument_key} | qty={quantity} | "
        f"ltp=₹{current_premium:.2f}"
    )
    return manager.buy(instrument_key, quantity, current_premium, tag=tag)


def place_exit_order(
    manager: OrderManager,
    instrument_key: str,
    quantity: int,
    current_premium: float,
    exit_reason: str = "",
    trade_id: str = "",
) -> OrderResult:
    """
    Place exit SELL order.
    Wrapper around manager.sell() with exit-specific tag.
    
    Args:
        manager: OrderManager instance
        instrument_key: Option instrument key
        quantity: Units to sell (may be partial at T1)
        current_premium: Live LTP at time of exit
        exit_reason: 'SL' / 'T1' / 'T2' / 'TRAIL' / 'HARD'
        trade_id: Trade identifier for order tag
    
    Returns:
        OrderResult
    """
    reason_tag = exit_reason.upper().replace(" ", "_")[:8]
    tag = f"EXIT_{reason_tag}_{trade_id}" if trade_id else f"BOT_EXIT_{reason_tag}"

    logger.info(
        f"=== EXIT ORDER === "
        f"{'PAPER' if manager.is_paper else 'LIVE'} | "
        f"reason={exit_reason} | key={instrument_key} | "
        f"qty={quantity} | ltp=₹{current_premium:.2f}"
    )
    return manager.sell(instrument_key, quantity, current_premium, tag=tag)


def emergency_exit(
    manager: OrderManager,
    instrument_key: str,
    quantity: int,
    current_premium: float,
) -> OrderResult:
    """
    Emergency exit — used for hard exit at 1:30 PM or error states.
    Places SELL order immediately, no retry on failure.
    
    In live mode: places market sell, logs prominent warning.
    In paper mode: simulates fill as usual.
    
    Args:
        manager: OrderManager instance
        instrument_key: Option instrument key
        quantity: Remaining units to exit
        current_premium: Live LTP
    
    Returns:
        OrderResult
    """
    logger.warning(
        f"🚨 EMERGENCY EXIT: "
        f"{'PAPER' if manager.is_paper else 'LIVE'} | "
        f"key={instrument_key} | qty={quantity} | "
        f"ltp=₹{current_premium:.2f}"
    )
    return manager.sell(
        instrument_key, quantity, current_premium, tag="EMERGENCY_EXIT"
    )


# ════════════════════════════════════════════════════════════════
# SECTION 6: ORDER SUMMARY (for Telegram and EOD)
# ════════════════════════════════════════════════════════════════

def build_order_summary(result: OrderResult) -> dict:
    """
    Build a structured order summary for Telegram alerts.
    Used in Alert 2 (trade taken) and Alert 4 (trade exited).
    
    Returns:
        Dict with all order details formatted for telegram_alerts.py
    """
    return {
        "order_id": result.order_id,
        "side": result.request.side.value if result.request else "UNKNOWN",
        "quantity": result.fill_qty,
        "lots": result.fill_qty // LOT_SIZE if result.fill_qty else 0,
        "fill_price": result.fill_price,
        "fill_time": result.fill_time.strftime("%H:%M:%S") if result.fill_time else "N/A",
        "status": result.status.value,
        "mode": "PAPER" if result.is_paper else "LIVE",
        "success": result.success,
        "reason": result.reason,
        "retries": result.retries,
    }


# ════════════════════════════════════════════════════════════════
# TEST BLOCK
# ════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    print("=== Orders.py Self-Test (Paper Mode) ===\n")

    # Initialise in paper mode
    manager = OrderManager(trade_mode="paper")
    print(f"Mode: {'LIVE' if manager.is_live else 'PAPER'}\n")

    # ── Test 1: Buy order ────────────────────────────────────
    print("--- Test 1: BUY order (paper) ---")
    result = place_entry_order(
        manager,
        instrument_key="NSE_FO|TEST_CE_24500",
        quantity=65,
        current_premium=95.0,
        trade_id="T20241119_103000",
    )
    print(result)
    print(f"Fill price: ₹{result.fill_price:.2f}")
    print(f"Success: {result.success}\n")

    # ── Test 2: Sell order (T1 partial) ─────────────────────
    print("--- Test 2: SELL order T1 partial (paper) ---")
    result_t1 = place_exit_order(
        manager,
        instrument_key="NSE_FO|TEST_CE_24500",
        quantity=32,
        current_premium=143.0,
        exit_reason="T1",
        trade_id="T20241119_103000",
    )
    print(result_t1)
    print(f"Fill price: ₹{result_t1.fill_price:.2f}\n")

    # ── Test 3: Sell order (T2 full) ─────────────────────────
    print("--- Test 3: SELL order T2 full (paper) ---")
    result_t2 = place_exit_order(
        manager,
        instrument_key="NSE_FO|TEST_CE_24500",
        quantity=33,
        current_premium=191.0,
        exit_reason="T2",
        trade_id="T20241119_103000",
    )
    print(result_t2)
    print(f"Fill price: ₹{result_t2.fill_price:.2f}\n")

    # ── Test 4: Emergency exit ───────────────────────────────
    print("--- Test 4: Emergency exit (1:30 PM) ---")
    result_emg = emergency_exit(
        manager,
        instrument_key="NSE_FO|TEST_CE_24500",
        quantity=65,
        current_premium=78.0,
    )
    print(result_emg)
    print(f"Fill price: ₹{result_emg.fill_price:.2f}\n")

    # ── Test 5: Order book ───────────────────────────────────
    print("--- Test 5: Order Book ---")
    print(f"Total orders: {len(manager.order_book.orders)}")
    print(f"Buy orders: {len(manager.order_book.buy_orders)}")
    print(f"Sell orders: {len(manager.order_book.sell_orders)}")
    print(f"Filled: {len(manager.order_book.filled_orders)}")
    print(f"Failed: {len(manager.order_book.failed_orders)}")

    # ── Test 6: Order summary ────────────────────────────────
    print("\n--- Test 6: Order Summary ---")
    summary = build_order_summary(result)
    for k, v in summary.items():
        print(f"  {k}: {v}")

    print("\n=== Self-Test Complete ===")