"""Stream Alpaca trade ticks for one symbol and append them to CSV.

Select a symbol on the CLI, through --symbol-file-name, or from the config;
otherwise the script prompts. The output path is DATA_DIR_NAME concatenated
with price_trades_SYMBOL_YYYYMMDD.csv, so include a trailing path separator.
--feed overrides DATA_FEED; the default is IEX. Stop with Ctrl+C.

Example::

    python3 stream_prices_single.py SPY --config_file /path/to/config.env
"""

import time
from datetime import datetime
from zoneinfo import ZoneInfo
import os
import sys

import pandas as pd

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_script_symbol,
)
from MachineTrader.helpers.alpacasdk import AlpacAPI
from MachineTrader.helpers.market_data import add_feed_argument, resolve_data_feed, resolve_iex_data_credentials, stop_on_market_data_error

parser = create_script_arg_parser(description="Stream stock prices for one symbol.")
parser.add_argument("symbol", nargs="?")
add_config_file_argument(parser)
add_feed_argument(parser)
args = parse_script_arguments(parser)
data_feed = resolve_data_feed(args.feed, args.env_file)
data_credentials = resolve_iex_data_credentials(data_feed, args.env_file)

# --------- Create the SDK clients --------

# Create the SDK live data client for live stock prices
alpaca_sdk = AlpacAPI()
data_client = alpaca_sdk.create_data_stream_client(env_file=args.env_file, feed=data_feed, credentials=data_credentials, stop_on_error=True)

# Get the trading symbol
symbol = resolve_script_symbol(args.symbol, args.env_file, cli_symbol_file=args.symbol_file_name)
if not symbol:
    symbol = input("Enter symbol: ").strip().upper()
# symbol = "SPY"

# Create a file name with today's NY date
tzone = ZoneInfo("America/New_York")
time_now = datetime.now(tzone)
date_short = time_now.strftime("%Y%m%d")
dir_name = os.getenv("DATA_DIR_NAME")
file_name = f"{dir_name}price_trades_{symbol}_{date_short}.csv"


# --------- Define the callback function --------

# The callback EMA function is called after each trade price update
async def handle_trade(latest_price):

    # Get the latest trade price and size
    # latest_price = latest_price[symbol]
    trade_price = latest_price.price
    trade_size = latest_price.size
    time_stamp = latest_price.timestamp.astimezone(tzone).strftime("%Y-%m-%d %H:%M:%S")
    print(f"Time: {time_stamp}, Symbol: {symbol}, Price: {trade_price}, Size: {trade_size}")

    # Prepare a dict with the price bar
    price_dict = {
        "timestamp": time_stamp,
        "symbol": symbol,
        "price": trade_price,
        "volume": trade_size,
    }
    # Append the price bars to the CSV file for the symbol
    price_frame = pd.DataFrame([price_dict])
    price_frame.to_csv(file_name, mode="a", header=not os.path.exists(file_name), index=False)

# End of callback function handle_trade


# Subscribe to the websocket trade price updates
data_client.subscribe_trades(handle_trade, symbol)


# Define the price quote handler callback function
# async def handle_quote(quote):
#     print(f"Quote: {quote}")
# Subscribe to the quote updates
# data_client.subscribe_quotes(handle_quote, symbol)

# Define the price trade handler callback function
# async def handle_trade(trade):
#     print(f"Trade: {trade}")
# Subscribe to the trade updates
# data_client.subscribe_trades(handle_trade, symbol)


with stop_on_market_data_error("stock trade stream"):
    data_client.run()


# --------- Handle Ctrl-C interrupt --------

# The code below stops the stream when the user presses Ctrl-C

def signal_handler(sig, frame):
    # Handle Ctrl-C (SIGINT) gracefully
    print("\n\nCtrl-C pressed! Exiting...")
    # Stop the stream client before exiting
    try:
        data_client.stop()
        print("Stream stopped by user.")
    except:
        pass
    sys.exit(0)

# Set up signal handler for Ctrl-C
print("Press Ctrl-C to stop the stream... \n")
signal.signal(signal.SIGINT, signal_handler)


