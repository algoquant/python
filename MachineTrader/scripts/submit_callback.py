"""Submit an Alpaca order and listen for trade-update confirmations.

This can submit an actual order to the configured account. For limit orders,
the adjustment is subtracted from the ask for buys or added to the bid for
sells. Missing arguments may trigger prompts. --feed overrides DATA_FEED;
the default is IEX. Submissions, confirmations and errors are appended to
LOG_DIR/blotter_YYYYMMDD.csv.

Example::

    python3 submit_callback.py SPY limit buy 1 0.5 --config_file /path/to/config.env
"""

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from alpaca.data.requests import StockLatestQuoteRequest
from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest
from alpaca.trading.enums import OrderSide, TimeInForce

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_script_quantities,
    resolve_script_symbol,
)
from MachineTrader.helpers.alpacasdk import AlpacAPI
from MachineTrader.helpers.market_data import MarketDataError, add_feed_argument, market_data_errors, quote_prices, resolve_data_feed, resolve_iex_data_credentials
from MachineTrader.helpers.utils import convert_to_nytzone


parser = create_script_arg_parser(description="Submit an order and listen for confirmations.")
parser.add_argument("symbol", nargs="?")
parser.add_argument("order_type", nargs="?")
parser.add_argument("side", nargs="?")
parser.add_argument("shares", nargs="?", type=float)
parser.add_argument("price_adjustment", nargs="?", type=float)
parser.add_argument("--order-type", dest="order_type_option", choices=("market", "limit"))
parser.add_argument("--side", dest="side_option", choices=("buy", "sell"))
parser.add_argument("--shares", dest="shares_option", type=float)
parser.add_argument("--delta", dest="price_adjustment_option", type=float)
add_config_file_argument(parser)
add_feed_argument(parser)
args = parse_script_arguments(parser)
data_feed = resolve_data_feed(args.feed, args.env_file)
data_credentials = resolve_iex_data_credentials(data_feed, args.env_file)

# --------- Create the SDK clients --------

# Create AlpacaSDK instance and initialize clients
alpaca_sdk = AlpacAPI()
trading_client, confirm_stream = alpaca_sdk.create_trade_clients(env_file=args.env_file)
data_client = alpaca_sdk.create_data_client(env_file=args.env_file, credentials=data_credentials)


# --------- Get the trading parameters from the command line arguments --------

symbol = resolve_script_symbol(args.symbol, args.env_file, cli_symbol_file=args.symbol_file_name)
if not symbol:
    symbol = input("Enter symbol: ").strip().upper()
order_type = (args.order_type_option or args.order_type or input("Enter order type (market/limit): ")).strip().lower()
side_input = (args.side_option or args.side or input("Enter side (buy/sell): ")).strip().lower()
cli_shares = args.shares_option if args.shares_option is not None else args.shares
quantities = resolve_script_quantities(
    [symbol], args.env_file,
    cli_quantities={symbol: cli_shares} if cli_shares is not None else None,
    cli_symbol_file=args.symbol_file_name,
)
if symbol in quantities:
    shares_per_trade = quantities[symbol]
else:
    shares_input = input("Enter number of shares to trade (default 1): ").strip()
    shares_per_trade = float(shares_input) if shares_input else 1
cli_adjustment = args.price_adjustment_option if args.price_adjustment_option is not None else args.price_adjustment
if cli_adjustment is None:
    price_adjustment_input = input("Enter price adjustment (default 0.5): ").strip()
    price_adjustment = float(price_adjustment_input) if price_adjustment_input else 0.5
else:
    price_adjustment = cli_adjustment
if shares_per_trade <= 0:
    raise ValueError(f"Order quantity for {symbol} must be positive.")

# Convert side_input to OrderSide
if side_input == "buy":
    side = OrderSide.BUY
elif side_input == "sell":
    side = OrderSide.SELL
else:
    raise ValueError("Side must be 'buy' or 'sell'")

print(f"Trading parameters: symbol={symbol}, order_type={order_type}, side={side}, shares_per_trade={shares_per_trade}, limit price_adjustment={price_adjustment}\n")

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
    order_params = MarketOrderRequest(
        symbol = symbol,
        qty = shares_to_trade,
        side = side,
        type = order_type,
        time_in_force = TimeInForce.DAY
    ) # end order_params
    # print(f"Submitting a {order_type} {side} order for {shares_to_trade} shares of {symbol}")

# Submit limit order
elif order_type == "limit":
    # Get the limit order price based on the latest bid/ask prices
    # Use the data_client created by create_data_client
    # Create the request parameters for live stock prices - SIP for comprehensive data, or IEX for free data.
    request_params = StockLatestQuoteRequest(symbol_or_symbols=symbol, feed=data_feed)
    # Get the latest bid/ask price quotes - as a dictionary
    try:
        with market_data_errors(f"latest quote for {symbol}"):
            latest_quotes = data_client.get_stock_latest_quote(request_params)
            price_quotes = latest_quotes[symbol]
            ask_price, bid_price = quote_prices(price_quotes, symbol)
            print(f"Latest quotes for {symbol}: Ask = {price_quotes.ask_price}, Bid = {price_quotes.bid_price}")
    except MarketDataError as exc:
        try:
            alpaca_sdk.record_script_trade_event(
                "error", {"timestamp": datetime.now(tzone), "symbol": symbol, "side": side, "error": str(exc)},
            )
        except (OSError, ValueError, TypeError, AttributeError) as log_error:
            raise SystemExit(f"{exc}; unable to write error log: {log_error}") from log_error
        raise SystemExit(str(exc)) from exc
    
    if side == OrderSide.BUY:
        # Submit a limit order to buy at the current ask price minus a small adjustment
        limit_price = round(ask_price - price_adjustment, 2)
    elif side == OrderSide.SELL:
        # Submit a limit order to sell at the current bid price plus a small adjustment
        limit_price = round(bid_price + price_adjustment, 2)
    # Define the limit order parameters
    order_params = LimitOrderRequest(
        symbol = symbol,
        qty = shares_to_trade,
        side = side,
        type = order_type,
        limit_price = limit_price,
        extended_hours = True,
        time_in_force = TimeInForce.DAY
    ) # end order_params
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

async def handle_trade_update(event_data):
    if str(event_data.order.id) != order_id:
        return
    event = convert_to_nytzone(event_data.model_dump())
    order = event.pop("order", {})
    alpaca_sdk.record_script_trade_event("confirmation", {**order, **event})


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


