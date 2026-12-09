"""
Script to get portfolio holdings using Kotak Neo API v2 REST API.
This script reads authentication data from Google Cloud Secret Manager
and makes REST API calls without using the Python SDK.
"""
import os
import pyotp
from datetime import datetime, date
from google.cloud import firestore

from utils.storage_utils import get_next_expiry_date_v2, _get_underlying_reference_data
import pandas as pd

from dotenv import load_dotenv
from neo_api_client import NeoAPI

load_dotenv()

   
def get_client():
    data = get_cached_kotak_token()
    
    if not data:
        print("Failed to load authentication data. Cannot initialize NeoAPI client.")
        return None
    client = NeoAPI(environment='prod', access_token=None, neo_fin_key=None, consumer_key=os.getenv('NEO_TOKEN'))
    client.configuration.edit_token = data.get("token")
    client.configuration.edit_sid = data.get("sid")
    client.configuration.edit_rid = data.get("rid")
    client.configuration.serverId = data.get("hsServerId")
    client.configuration.data_center = data.get("dataCenter")
    client.configuration.base_url = data.get("baseUrl")
    return client

def get_purchase_price(underlying, transaction_type="B"):
    """ Fetches the exacty purchase price from the trade_report sorted by the most recent trade for the given underlying and transaction type. """
    client = get_client()
    if not client:
        print("Failed to initialize Kotak Neo client.")
        return 0.0

    try:
        trade_report = client.trade_report()
        trades = trade_report.get('data', [])
        
        # Filter trades for the given underlying and transaction type
        filtered_trades = [
            trade for trade in trades 
            if trade.get("sym", "").upper().startswith(underlying.upper()) and trade.get("trnsTp") == transaction_type
        ]
        
        # Sort by timestamp descending to get the most recent trade first
        sorted_trades = sorted(filtered_trades, key=lambda x: x.get("flTm", ""), reverse=True)
        
        if sorted_trades:
            most_recent_trade = sorted_trades[0]
            return float(most_recent_trade.get("avgPrc", 0.0))
        
    except Exception as e:
        print(f"Error fetching purchase price for {underlying}: {e}")
    
    return 0.0

def refresh_kotak_token_in_firestore():
    """Generates token and caches it directly to your active Firestore database."""
    print("🔄 Executing Firestore-backed session token refresh...")
    
    # Generate current 2FA PIN
    totp_seed = os.getenv('NEO_TOTP_SEED')
    clean_seed = totp_seed.replace(" ", "").upper().rstrip("=")
    current_totp_pin = pyotp.TOTP(clean_seed).now()

    client = NeoAPI(
        environment='prod', 
        access_token=None, 
        neo_fin_key=None, 
        consumer_key=os.getenv('NEO_TOKEN')
    )
    
    totp_response = client.totp_login(
        mobile_number=os.getenv('NEO_MOBILE'), 
        ucc=os.getenv('NEO_UCC'), 
        totp=current_totp_pin
    )

    
    if totp_response['data'].get('status') == 'success':
        validate_response = client.totp_validate(mpin=os.getenv('NEO_MPIN'))
        
        data = validate_response.get('data', {})
        
        if data:
            # Overwrite the persistent validation record
            db = firestore.Client()
            doc_ref = db.collection("auth_tokens").document("kotak_neo")
            
            doc_ref.set({
                "data": data,
                "updated_at": datetime.now().isoformat()
            })
            print("✅ Session token successfully stored inside Firestore state documents.")
            return
            
    print("❌ Token initialization workflow failed.")

def get_cached_kotak_token() -> str:
    """Retrieves active session key directly from Firestore tracking blocks."""
    db = firestore.Client()
    doc_snapshot = db.collection("auth_tokens").document("kotak_neo").get()
    if doc_snapshot.exists:
        return doc_snapshot.to_dict().get("data", "")
    return ""


def place_order(payload):
    client = get_client()
    if not client:
        print("Failed to initialize Kotak Neo client.")
        return None
    tradingsymbol=calculate_trading_symbol(payload["underlying"], payload["strike_price"], payload["right"], payload['exchange_segment'])
    if tradingsymbol == "":
        print(f"Tradingsymbol is not calculated properly for {payload['underlying']} in Kotak Neo..")
        return 0
    print(f"Placing order for {tradingsymbol} with quantity {payload['quantity']} and transaction type {payload['transaction_type']}")
    try:

        order_id = client.place_order(
            product=payload["product"],  # Must match the original product (e.g., MIS, NRML, CNC)
            exchange_segment=payload['exchange_segment'],
            order_type=payload['order_type'],
            trading_symbol=tradingsymbol,
            validity="DAY",
            price="0",  # Price is ignored for market orders
            transaction_type=payload['transaction_type'],
            quantity=str(payload['quantity'] * _get_underlying_reference_data(payload['underlying'])['lot_size']),
        )
        return order_id
    except Exception as e:
        print(f"Error placing order: {e}")
        print("The payload was:", payload)
        return None

def square_off_strategy_positions(underlying):
    client = get_client()
    try:
        # Fetch all day and net positions
        positions = client.positions()['data']

        for pos in positions:
            if underlying.upper() not in pos.get("sym", "").upper():
                continue  # Skip positions that don't match the underlying filter
            buy_qty = int(pos.get("flBuyQty", 0))
            sell_qty = int(pos.get("flSellQty", 0))
            net_qty = buy_qty - sell_qty
            

            print(f"Preparing to square off position: {pos['trdSym']} | Quantity: {net_qty}")
            
            # Skip if the position is already squared off (quantity is 0)
            if net_qty == 0:
                continue

            # Determine the opposite transaction type to close out
            exit_side = "S" if net_qty > 0 else "B"
            exit_qty = str(abs(net_qty))
            print( pos)

            # Place the counter order to square off
            order_id = client.place_order(
                product=pos["prod"],  # Must match the original product (e.g., MIS, NRML, CNC)
                exchange_segment=pos['exSeg'],
                order_type="MKT",  # Market order ensures instant exit
                trading_symbol=pos["trdSym"],
                validity="DAY",
                price="0",  # Price is ignored for market orders
                transaction_type=exit_side,
                quantity=exit_qty
            )
            print(f"Squared off {pos['trdSym']} | Order ID: {order_id}")

    except Exception as e:
        print(f"Error executing square off: {e}")


def calculate_trading_symbol(underlying, strike, right, exchange_segment):

    expiry_date_v2, is_last_in_month = get_next_expiry_date_v2(date.today().strftime("%Y-%m-%d"), underlying)
    expiry_date = pd.to_datetime(expiry_date_v2).strftime("%d%b%Y").upper()

    client = get_client()
    # We we will use the search_scrip feature in the client instead of manually figuring out the values

    results = client.search_scrip(exchange_segment=exchange_segment, symbol=underlying, expiry=expiry_date, strike_price=str(strike), option_type=right.upper())
    # if the results is of dict type with a message, then we will go with a fall back option of removing the expiry and trying
    if isinstance(results, dict):
        # First fallback - Deduct 10 years from the expiry date. Even the SDK does that for other segments like sensex.
        ten_years = pd.to_timedelta(315511200, unit="s")
        new_expiry = (pd.to_datetime(expiry_date_v2) - ten_years).strftime("%Y-%m-%d")
        expiry_date = pd.to_datetime(new_expiry).strftime("%d%b%Y").upper()
        results = client.search_scrip(exchange_segment=exchange_segment, symbol=underlying, expiry=expiry_date, strike_price=str(strike), option_type=right.upper())

        if isinstance(results, dict):
            # Fallback #2
            results = client.search_scrip(exchange_segment=exchange_segment, symbol=underlying, strike_price=str(strike), option_type=right.upper())
            # verify whether the results is a list
            # it is a hack that we look for the symbol in the pScripRefKey
            lookfor = underlying + expiry_date + str(strike)
            for result in results:
                if result['pScripRefKey'].startswith(lookfor):
                    return result['pTrdSymbol']
        else:
            return results[0]['pTrdSymbol']
    else:
        return results[0]['pTrdSymbol']

    # We should implement something manually - TBD
    return ""




if __name__ == "__main__":
    pass