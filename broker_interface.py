"""
Broker Interface Wrapper for SRIKAR Bot.
This file ensures that main.py remains broker-agnostic.
"""
from data_feed import get_feed
from orders import OrderManager
import config

class BrokerInterface:
    def __init__(self):
        self.feed = get_feed()
        self.orders = OrderManager(self.feed)

    def get_market_data(self):
        """Returns the standard snapshot required by gates.py"""
        return self.feed.get_market_snapshot()

    def execute_buy(self, symbol, qty):
        """Places a market buy order"""
        return self.orders.place_entry_order(symbol, qty, "BUY")

    def execute_sell(self, symbol, qty):
        """Places a market sell order (exit)"""
        # Logic to find existing position object would go here
        pass

    def get_positions(self):
        """Fetch current open positions from broker"""
        if config.TRADE_MODE == "live":
            return self.orders.api.get_positions()
        return []

# Usage in main.py: 
# broker = BrokerInterface()
# data = broker.get_market_data()