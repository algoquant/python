"""Submit an Alpaca order and listen for trade-update confirmations.

This can submit an actual order to the configured account. For limit orders,
the adjustment is subtracted from the ask for buys or added to the bid for
sells. --price supplies an explicit limit price and implies a limit order.
Missing arguments may trigger prompts. --feed overrides DATA_FEED;
the default is IEX. Submissions, confirmations and errors are appended to
LOG_DIR/blotter_YYYYMMDD.csv.

Example::

    python3 submit_callback.py SPY limit buy 1 0.5 --config_file /path/to/config.env
    python3 submit_callback.py SPY --side buy --shares 1 --price 730.5 --config_file /path/to/config.env
"""

import asyncio
from datetime import datetime
from functools import partial
from zoneinfo import ZoneInfo

from MachineTrader.helpers.parse_args import (
    add_submit_order_arguments,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_submit_order_inputs,
)
from MachineTrader.helpers.alpacasdk import AlpacAPI
from MachineTrader.helpers.broker_orders import build_submit_order_request, compute_limit_price, parse_submit_order_side
from MachineTrader.helpers.confirmation_stream import record_matching_trade_update
from MachineTrader.helpers.market_data import MarketDataError, add_feed_argument, fetch_order_reference_quote, resolve_data_feed, resolve_iex_data_credentials
from MachineTrader.helpers.utils import convert_to_nytzone


parser = create_script_arg_parser(description="Submit an order and listen for confirmations.")
add_submit_order_arguments(parser, adjustment_name="price_adjustment")
add_feed_argument(parser)
args = parse_script_arguments(parser)
data_feed = resolve_data_feed(args.feed, args.env_file) if args.price is None else None
data_credentials = resolve_iex_data_credentials(data_feed, args.env_file) if data_feed is not None else None

# --------- Create the SDK clients --------

# Create AlpacaSDK instance and initialize clients
alpaca_sdk = AlpacAPI()
trading_client, confirm_stream = alpaca_sdk.create_trade_clients(env_file=args.env_file)
data_client = (
    alpaca_sdk.create_data_client(env_file=args.env_file, credentials=data_credentials)
    if data_feed is not None else None
)


# --------- Get the trading parameters from the command line arguments --------

symbol, order_type, side_input, shares_per_trade, price_adjustment = resolve_submit_order_inputs(
    args, adjustment_name="price_adjustment",
)

# Convert side_input to OrderSide
side = parse_submit_order_side(side_input)

price_description = f"limit price={args.price}" if args.price is not None else f"limit price_adjustment={price_adjustment}"
print(f"Trading parameters: symbol={symbol}, order_type={order_type}, side={side}, shares_per_trade={shares_per_trade}, {price_description}\n")

# Get the trading parameters
# symbol = "SPY"
# shares_per_trade = 1  # Number of shares
# order_type = "market"
# order_type = "limit"
# side = OrderSide.BUY  # Set to BUY or SELL as needed
# side = OrderSide.SELL
# Adjustment to the limit price to make it below the ask or above the bid
# price_adjustment = 0.5


# --------- Check if there are available shares to trade for the symbol --------

# Get the current position from the broker and the number of available shares to trade for the symbol
position_broker, shares_available, shares_owned = alpaca_sdk.get_position_and_available_shares(symbol, shares_per_trade)
shares_available, shares_to_trade = alpaca_sdk.get_shares_to_trade(symbol, shares_per_trade, side)

if shares_to_trade <= 0:
    print(f"No shares available to trade for {symbol}: available={shares_available} but requested {shares_per_trade} shares.")
    exit(1)  # Exit if no shares are available

print(f"The shares available to trade for {symbol}: available={shares_available} but requested {shares_per_trade} shares.")



# --------- Create the file names using MachineTrader --------

tzone = ZoneInfo("America/New_York")
alpaca_sdk.configure_script_blotter(args.env_file)
print(f"Trade blotter file: {alpaca_sdk.script_blotter_path()}\n")


# --------- Specify the order parameters based on the order type --------

limit_price = None

# Submit market order
if order_type == "market":
    order_params = build_submit_order_request(symbol, shares_to_trade, side, order_type)
    # print(f"Submitting a {order_type} {side} order for {shares_to_trade} shares of {symbol}")

# Submit limit order
elif order_type == "limit":
    if args.price is not None:
        limit_price = args.price
    else:
        if data_client is None or data_feed is None or price_adjustment is None:
            raise RuntimeError("Market data and price adjustment are required without an explicit limit price")
        try:
            price_quotes, reference_price = fetch_order_reference_quote(
                data_client, symbol, data_feed, side, validate_both=True,
            )
            print(f"Latest quotes for {symbol}: Ask = {price_quotes.ask_price}, Bid = {price_quotes.bid_price}")
        except MarketDataError as exc:
            try:
                alpaca_sdk.record_script_trade_event(
                    "error", {"timestamp": datetime.now(tzone), "symbol": symbol, "side": side, "error": str(exc)},
                )
            except (OSError, ValueError, TypeError, AttributeError) as log_error:
                raise SystemExit(f"{exc}; unable to write error log: {log_error}") from log_error
            raise SystemExit(str(exc)) from exc
        limit_price = compute_limit_price(side, reference_price, volatility=1.0, limit_spread=price_adjustment)
    # Define the limit order parameters
    order_params = build_submit_order_request(symbol, shares_to_trade, side, order_type, limit_price=limit_price)
    # print(f"Submitting a {order_type} {side} order for {shares_to_trade} shares of {symbol} at {limit_price}")



# --------- Submit the trade order --------

order_response = None  # Initialize response variable
order_id = None  # Initialize order_id variable

order_response = alpaca_sdk.submit_order(symbol, shares_to_trade, side, order_type, limit_price)
if order_response is None:
    raise SystemExit("Order submission failed; see the trade blotter.")
order_id = str(order_response.id)
print(f"✅ Submitted {side} order for {shares_to_trade} shares of {symbol} with the order-id: {order_id}")
print(f"📁 Order appended to {alpaca_sdk.script_blotter_path()}")

print("🔍 Checking order status after submission...")
try:
    import time
    time.sleep(0.1)
    order_status = trading_client.get_order_by_id(order_id)
except Exception as e:
    alpaca_sdk.record_script_trade_event(
        "error", {"timestamp": datetime.now(tzone), "symbol": symbol, "order_id": order_id, "error": str(e)},
    )
    print(f"⚠️ Could not check order status: {e}")
    print("🔄 Proceeding with WebSocket to catch events...")
else:
    print(f"📊 Order status: {order_status.status}")
    alpaca_sdk.record_script_trade_event("confirmation", convert_to_nytzone(order_status.model_dump()))
    if order_status.status.value in ['filled', 'partially_filled']:
        print(f"✅ Order already filled! No need to wait for WebSocket events.")
        print(f"💰 Filled {order_status.filled_qty} shares at average price {order_status.filled_avg_price}")
        print("🎉 Trading completed successfully!")
        exit(0)
    elif order_status.status.value in ['canceled', 'expired', 'rejected']:
        print(f"❌ Order {order_status.status.value}. No WebSocket needed.")
        exit(1)
    else:
        print(f"⏳ Order status: {order_status.status.value} - will use WebSocket to monitor")


# --------- Set up AlpacaSDK trade update handler --------

# Set the file paths as instance variables for AlpacaSDK
if order_response is not None:
    print(f"⚙️ Configured AlpacaSDK trade handler for order {order_id}")
    print(f"📝 Order {order_id} is automatically tracked in orders_list")


# --------- Run the WebSocket to handle trade updates and confirms, and exceptions and Ctrl-C interrupt --------

handle_trade_update = partial(
    record_matching_trade_update, order_id=order_id, record_event=alpaca_sdk.record_script_trade_event,
)


confirm_stream.subscribe_trade_updates(handle_trade_update)



# Define the main function to run the confirm_stream until the order is filled
async def main():
    try:
        print("Starting WebSocket connection...")
        await confirm_stream._run_forever()
    except Exception as e:
        print(f"WebSocket error: {e}")
        raise
    finally:
        print("\nClosing WebSocket connection...")
        try:
            await confirm_stream.close()
        except:
            pass  # Ignore errors when closing


# Check whether the script is being run directly or is imported as a module
if __name__ == "__main__":
    if (order_response is not None):  # Only run if order was successfully submitted
        print("Starting WebSocket stream to listen for trade updates...")
        
        # Simplified event loop handling
        try:
            asyncio.run(main())
        except RuntimeError as e:
            if "cannot be called from a running event loop" in str(e):
                print("Running in existing event loop...")
                # Create a task in the existing loop
                loop = asyncio.get_event_loop()
                task = loop.create_task(main())
                # You might need to await this task manually in Jupyter
            else:
                # Suppress traceback for other RuntimeErrors
                print(f"Runtime error: {str(e)}")
        except KeyboardInterrupt:
            print("\nProgram interrupted by user")
        except Exception as e:
            print(f"Error occurred: {str(e)}")
            raise
    else:
        print("No order was submitted, skipping WebSocket stream.")


