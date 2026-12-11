
import breeze_utils as bu
import kite_utils as ku
import strategy_config
import pandas as pd
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
import os
import dotenv
import requests
from fastapi import FastAPI, BackgroundTasks, status
import uvicorn
from interfaces import BaseBroker
from adapters.zerodha_adapter import ZerodhaAdapter
from adapters.kotak_neo_adapter import KotakNeoAdapter
from adapters.neo_utils import refresh_kotak_token_in_firestore
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading

_spot_lock = threading.Lock()
dotenv.load_dotenv()


IST = ZoneInfo("Asia/Kolkata")
# Must match backtested hybrid: 25% target + trailing
# Keep these as tunables, do not hardcode 0.10 / 0.25 inside the function
TARGET_PCT = 0.25
TRAIL_OFFSET_MULT = 1.0

TELEGRAM_PROVIDER = os.getenv("TELEGRAM_URL")


import requests
from urllib.parse import quote
import os

def send_telegram_message(message: str, parse_mode: str = None):
    """
    Send message to Telegram with proper encoding and better handling.
    """
    bot_token = os.getenv("TELEGRAM_FROM")      # Usually your bot token
    chat_id = os.getenv("TELEGRAM_TO")
    
    if not bot_token or not chat_id:
        print("Error: TELEGRAM_FROM or TELEGRAM_TO environment variable not set.")
        return False

    base_url = f"{TELEGRAM_PROVIDER}{bot_token}/sendMessage"
    
    payload = {
        "chat_id": chat_id,
        "text": message,
        "disable_web_page_preview": True
    }
    
    if parse_mode:
        payload["parse_mode"] = parse_mode

    try:
        response = requests.get(base_url, params=payload, timeout=10)
        response.raise_for_status()
        
        result = response.json()
        if result.get("ok"):
            return True
        else:
            print(f"Telegram API Error: {result}")
            return False
            
    except requests.RequestException as err:
        print(f"Error sending Telegram message: {err}")
        print(f"Message was: {message[:200]}...")  # Truncated for log
        return False

def get_quote(underlying: str):
    """Get current spot price for the underlying"""
    cfg = strategy_config.get_config(underlying)
    payload = {
        "stock_code": cfg["stock_code"],
        "exchange_code": cfg["exchange_code"],
        "product_type": cfg["product_type"]
    }
    print(f"Fetching current quote for {underlying} with payload: {payload}")
    try:
        data = bu.get_prices(payload, type='quote')
        if data and len(data) > 0:
            # filter based on the exchange code
            return [filtered for filtered in data if filtered.get("exchange_code") == cfg["exchange_code"]][0].get("ltp")
    except Exception as e:
        print(f"Error fetching {underlying} quote: {e}")
    return None

def get_history(underlying: str, interval: str = "5minute"):
    """Fetch recent candles to detect big candle pattern"""
    cfg = strategy_config.get_config(underlying)
    now = datetime.now()
    # make from date to 09:00 and the todate to 15:15
    from_date = now.replace(hour=9, minute=0, second=0, microsecond=0).isoformat(timespec='seconds')
    to_date = now.replace(hour=15, minute=15, second=0, microsecond=0).isoformat(timespec='seconds')

    payload = {
        "interval": interval,
        "stock_code": cfg["stock_code"],
        "exchange_code": cfg["exchange_code"],
        "product_type": cfg["product_type"],
        "from_date": from_date,
        "to_date": to_date
    }

    
    try:
        data = bu.get_prices(payload, type='historical')
        if data:
            df = pd.DataFrame(data)
            df['datetime'] = pd.to_datetime(df['datetime'])
            df.set_index('datetime', inplace=True)

            # Define proper aggregation rules for financial data
            agg_dict = {
                'open': 'first',
                'high': 'max',
                'low': 'min',
                'close': 'last',
                'volume': 'sum',
                'exchange_code': 'first',      # constant
                'stock_code': 'first'          # constant
            }

            df = df[df.index.time != pd.to_datetime("09:00:00").time()]
            # Resample to 15 minutes
            df_15min = df.resample('15min', origin='09:15:00', ).agg(agg_dict)
            df_15min.dropna(inplace=True, how='any')  # Drop any rows with NaN values resulting from resampling

            # Optional: Reset index if you want datetime as a column again
            df_15min = df_15min.reset_index()
            return df_15min
    except Exception as e:
        print(f"Error fetching 15min history for {underlying}: {e}")
    return pd.DataFrame()

def calculate_atm(current_price, underlying: str):
    """Calculate At-The-Money strike based on underlying-specific rounding factor"""
    if current_price is None:
        return None
    cfg = strategy_config.get_config(underlying)
    rounding_factor = cfg["atm_rounding_factor"]
    return round(current_price / rounding_factor) * rounding_factor

    
# Pass the configured abstraction instance cleanly into your strategy function
def execute_strategy(underlying: str, broker: BaseBroker, df: pd.DataFrame = None, spot_cache: dict = None):
    cfg = strategy_config.get_config(underlying)
    now_ist = datetime.now(IST)
    current_time = now_ist.time()
    today_str = now_ist.strftime("%Y-%m-%d")
    
    # Breeze remains directly anchored for historical data calculations
    if df is None: df = get_history(underlying) 

    print(f"\n=== {underlying} Big Candle Strategy Check @ {now_ist} ===")

    # 1. Fetch unified data structure 
    positions = broker.get_positions(underlying)
    active_position = positions[0] if positions else None

    entry_cutoff = cfg["entry_cutoff"]
    exit_cutoff = cfg["exit_cutoff"]

    # ====================== MANAGE ACTIVE POSITION ======================
    if active_position:
        current_premium = active_position.current_premium
        entry_price = active_position.buy_price

        # Target 25% - hybrid, same as backtest
        if entry_price > 0 and (current_premium - entry_price) / entry_price >= TARGET_PCT:
            send_telegram_message(f"{underlying}: EXIT (TARGET) | Profit: {int(current_premium-entry_price)}")
            broker.square_off_all_positions(underlying)
            return

        # Stop Loss management blocks...
        
        # --- Trailing Stop, persisted in Firestore ---
        candle_reference_data = ku.retrieve_candle_reference_data(underlying, broker.get_name())

        if candle_reference_data and len(df) > 0:
            current_spot = float(df.iloc[-1]['close'])
            stop_loss_signal = candle_reference_data.get("stop_loss_signal")

            # Backward compat: position opened before this deploy has no trailing fields
            if "trail_stop" not in candle_reference_data:
                ref_high = float(candle_reference_data.get("high"))
                ref_low = float(candle_reference_data.get("low"))
                candle_reference_data["trail_offset"] = (ref_high - ref_low) * TRAIL_OFFSET_MULT
                candle_reference_data["trail_stop"] = ref_low if stop_loss_signal == "below" else ref_high
                candle_reference_data["best_spot"] = current_spot
                ku.store_candle_reference_data(candle_reference_data, underlying, broker.get_name())

            # Update trailing stop, only moves in your favour
            old_stop = float(candle_reference_data["trail_stop"])
            trail_offset = float(candle_reference_data["trail_offset"])

            if stop_loss_signal == "below":  # CE / green, stop moves up
                best_spot = max(float(candle_reference_data.get("best_spot", current_spot)), current_spot)
                candle_reference_data["best_spot"] = best_spot
                new_stop = max(old_stop, best_spot - trail_offset)
            else:  # PE / red, stop moves down
                best_spot = min(float(candle_reference_data.get("best_spot", current_spot)), current_spot)
                candle_reference_data["best_spot"] = best_spot
                new_stop = min(old_stop, best_spot + trail_offset)

            if new_stop != old_stop:
                candle_reference_data["trail_stop"] = new_stop
                ku.store_candle_reference_data(candle_reference_data, underlying, broker.get_name())
                send_telegram_message(f"{underlying}: Trail updated to {new_stop:.2f}, best_spot {best_spot:.2f}")

            # Check trailing stop on candle close, same as backtest
            trail_stop = float(candle_reference_data["trail_stop"])
            if (stop_loss_signal == "below" and current_spot < trail_stop) or (stop_loss_signal == "above" and current_spot > trail_stop):
                send_telegram_message(f"{underlying}: EXIT (TRAILING STOP {trail_stop:.2f}) | P&L: {int(current_premium-entry_price)}")
                broker.square_off_all_positions(underlying)
                return

        # EOD Exit
        if current_time >= exit_cutoff:
            send_telegram_message(f"{underlying}: EXIT (EOD)| P&L: {int(current_premium-entry_price)}")
            broker.square_off_all_positions(underlying)
            return

        print(f"{underlying}: Holding. {active_position.trading_symbol}: {current_premium:.2f}")
        return

    # ====================== ENTRY LOGIC (No Position) ======================
    if current_time >= entry_cutoff:
        return

    if len(df) < 2:
        return

    prev_candle = df.iloc[-1]
    body_size = abs(float(prev_candle['close']) - float(prev_candle['open']))
    close_p = float(prev_candle['close'])
    
    body_size_threshold_min = close_p * strategy_config.CANDLE_SIZE_MIN_PCT / 100
    body_size_threshold_max = close_p * strategy_config.CANDLE_SIZE_MAX_PCT / 100

    if body_size_threshold_min <= body_size <= body_size_threshold_max:
        is_green = float(prev_candle['close']) > float(prev_candle['open'])
        right = "CE" if is_green else "PE"
        
        if spot_cache is not None and underlying in spot_cache:
            current_spot = spot_cache[underlying]
        else:
            with _spot_lock:
                if spot_cache is not None and underlying in spot_cache:
                    current_spot = spot_cache[underlying]
                else:
                    current_spot = get_quote(underlying)
                    if spot_cache is not None and current_spot is not None:
                        spot_cache[underlying] = current_spot

            if not current_spot:
                return
            if spot_cache is not None and current_spot is not None:
                spot_cache[underlying] = current_spot

        if not current_spot: return

        atm_strike = calculate_atm(current_spot, underlying)

        # Lets introduce ITM instead of ATM. We need to add or subtract 100 to the atm_strike based on the candle color
        if is_green:
            itm_strike = atm_strike - 100
        else:
            itm_strike = atm_strike + 100

        # Execute using abstraction boundaries without passing broker constants
        success = broker.place_long_option_order(
            underlying=underlying,
            strike_price=itm_strike,
            right=right,
            quantity=cfg['quantity']
        )

        if success:
            candle_data = {
                "date": today_str,
                "open": float(prev_candle['open']),
                "high": float(prev_candle['high']),
                "low": float(prev_candle['low']),
                "close": float(prev_candle['close']),
                "body_size": body_size,
                "candle_color": "green" if is_green else "red",
                "stop_loss_signal": "below" if is_green else "above",
                # --- Trailing state, same logic as backtest ---
                "trail_offset": (float(prev_candle['high']) - float(prev_candle['low'])) * TRAIL_OFFSET_MULT,
                "trail_stop": float(prev_candle['low']) if is_green else float(prev_candle['high']),
                "best_spot": float(current_spot),
                "entry_spot": float(current_spot),
                "expireAt": (datetime.now() + timedelta(hours=7)).isoformat()
            }
            ku.store_candle_reference_data(candle_data, underlying, broker.get_name())
            send_telegram_message(f"{underlying}: {right} order @ {itm_strike} placed successfully.")


# Import your existing configuration and core execution logic
# (Assuming strategy_config and execute_strategy are imported/defined above)

app = FastAPI(
    title="Nifty Straddle Execution Engine",
    description="SEBI-compliant Cloud Run Service for Options Trading"
)



def _run_broker_loop(broker: BaseBroker, underlyings: list[str], history_by_underlying: dict, spot_cache: dict):
    """Run all enabled underlyings sequentially for a single broker."""
    broker_name = broker.get_name()
    print(f"📡 Executing the strategy at: {broker_name}")

    for underlying in underlyings:
        cfg = strategy_config.get_config(underlying)
        if broker_name not in cfg.get("brokers", []):
            print(f"Broker {broker_name} is not enabled for {underlying}")
            continue

        print(f"📊 Processing {underlying} with {broker_name}")
        try:
            execute_strategy(
                underlying,
                broker,
                df=history_by_underlying[underlying],
                spot_cache=spot_cache,
            )
        except Exception as e:
            print(f"❌ Error during strategy execution for {underlying} on {broker_name}: {str(e)}")

    print(f"✅ Strategy execution loop completed successfully for {broker_name}.")


def run_strategy_pipeline():
    """Fetch Breeze data sequentially per underlying, then run one worker per broker."""
    print("⚡ Starting live trading strategy execution...")

    # Pre-initialize brokers & warm up Breeze session before spawning threads
    bu.generate_session()  # Ensure Breeze session is ready
    brokers = [KotakNeoAdapter(), ZerodhaAdapter()]
    underlyings = strategy_config.get_all_underlyings()

    # 1. Sequential Breeze historical fetches (respects Breeze rate limits)
    history_by_underlying = {}
    for underlying in underlyings:
        print("Loading historical data for", underlying)
        history_by_underlying[underlying] = get_history(underlying)

    spot_cache = {}
    futures = []

    # 2. One worker thread per broker (each loops sequentially over its underlyings)
    with ThreadPoolExecutor(max_workers=len(brokers)) as pool:
        for broker in brokers:
            futures.append(
                pool.submit(_run_broker_loop, broker, underlyings, history_by_underlying, spot_cache)
            )

        for fut in as_completed(futures):
            try:
                fut.result()
            except Exception as e:
                print(f"❌ Error in broker worker thread: {str(e)}")

    print("✅ Strategy execution loop completed successfully.")

@app.post("/trigger", status_code=status.HTTP_202_ACCEPTED)
def trigger_trading_strategy(background_tasks: BackgroundTasks):
    """
    Endpoint triggered by Cloud Scheduler or local curl.
    Spins off the trading loop as a background thread to prevent HTTP timeouts.
    """
    background_tasks.add_task(run_strategy_pipeline)
    return {"status": "execution_triggered", "message": "Strategy running in background."}

# store the quantity to trade in firestore for the strategy. This is useful for manual adjustments without redeploying the service.
@app.post("/revise-quantity", status_code=status.HTTP_200_OK)
def revise_quantity():
    """Store the quantity to trade for a given underlying in Firestore."""
    quantity = ku.revise_quantity_to_trade()
    message = f"Lots for today's trading will be {quantity}."
    if quantity < 0 :
       message = f"Error: Quantity to trade is negative ({quantity}). Please check the available funds and strategy configuration."
    send_telegram_message(message) 
    return {"status": "success", "message": f"Quantity for today ({quantity}) stored successfully."}

@app.get("/neo-login", status_code=status.HTTP_200_OK)
def neo_login():
    """Logs into Kotak Neo and refreshes the session token in Firestore. Useful for manual triggering or debugging."""
    refresh_kotak_token_in_firestore()
    return {"status": "ok", "message": "Kotak Neo token refreshed in Firestore."}



@app.get("/healthz", status_code=status.HTTP_200_OK)
def health_check():
    """Liveness probe required by Cloud Run to ensure container is healthy"""
    return {"status": "healthy"}



if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    print("Starting the server..")
    # Adding ws="none" forces uvicorn to skip checking for the broken websockets library
    uvicorn.run("intuitive:app", host="0.0.0.0", port=port, workers=1, ws="none")
    print("🚀 FastAPI server started on port {port}")