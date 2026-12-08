from typing import List
from . import neo_utils as nu
from interfaces import BaseBroker, BrokerPosition
import strategy_config   # Assumes interface is saved in interface.py

class KotakNeoAdapter(BaseBroker):
    
    def __init__(self):
        # Cache the client instance at initialization to prevent duplicate requests
        self.client = nu.get_client()
        if not self.client:
            print("⚠️ KotakNeoAdapter Init Warning: Neo client could not be created.")

    def get_name(self) -> str:
        """Returns the name of the broker."""
        return "KotakNeo"

    def get_ltp(self, instrument_token, exchange_segment="nse_fo") -> float:
        try:
            quotes = self.client.quotes([{"instrument_token": instrument_token, "exchange_segment": exchange_segment}])
            return float(quotes[0]['ltp'])
        except Exception as e:
            print(f"Exception while calling quotes for {instrument_token} in KotakNeo")
            print(e)


    def get_positions(self, underlying: str) -> List[BrokerPosition]:
        """Fetch raw positions from Neo and convert them into the clean format."""
        raw_positions = self.client.positions()
        if raw_positions['stat'].lower() != 'ok':
            return []
        
        normalized_positions = []
        
        for pos in raw_positions['data']:
            if pos.get("trdSym", "").upper().startswith(underlying.upper()) and (int(pos.get("flBuyQty", 0)) - int(pos.get("flSellQty", 0))) != 0:
                print("adding a row now..")
                normalized_positions.append(
                    BrokerPosition(
                    trading_symbol=pos.get("trdSym", "Unknown"),
                    buy_price=float(pos.get("buyAmt", 0.0)) / float(pos.get("lotSz")),
                    current_premium=self.get_ltp(pos['tok'], exchange_segment=pos.get("exSeg", "nse_fo")),
                    quantity=int(pos.get("flBuyQty", 0)) - int(pos.get("flSellQty", 0))
                )
            )
        return normalized_positions

    def place_long_option_order(self, underlying: str, strike_price: int, right: str, quantity: int) -> str:
        """Translates strategy inputs into Neo specific payload formatting."""
        if not self.client:
            print("Error: Neo client uninitialized. Order aborted.")
            return ""

        # Use your explicit internal payload structure mapped to Neo's SDK hooks
        payload = {
            "exchange_segment": strategy_config.get_config(underlying)["neo_exchange_segment"],
            "product": "MIS",  
            "order_type": "MKT",  # Market order for immediate execution
            "underlying": underlying,
            "transaction_type": "B",  # 'B' for Buy
            "strike_price": strike_price,
            "right": right,
            "quantity": quantity  # Represents multiplier factor (e.g. 1 lot)
        }
        
        order_id = nu.place_order(payload)
        return str(order_id) if order_id else ""

    def square_off_all_positions(self, underlying: str) -> None:
        """Executes the standard counter order square-off routine via neo_utils."""
        nu.square_off_strategy_positions(underlying)
