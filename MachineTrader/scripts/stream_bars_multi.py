"""Stream Alpaca stock bars for multiple symbols.

Select symbols on the CLI, through --symbol-file-name, or from the config;
otherwise the script prompts. Bars are appended to
DATA_DIR_NAME + price_bars_SYMBOL_YYYYMMDD.csv. DATA_DIR_NAME must include
the desired trailing path separator. --feed overrides DATA_FEED, default IEX.
Stop the stream with Ctrl+C.

Example::

    python3 stream_bars_multi.py SPY QQQ --config_file /path/to/config.env
"""

import os
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_script_symbols,
)
from MachineTrader.helpers.alpacasdk import AlpacAPI
from MachineTrader.helpers.market_data import add_feed_argument, resolve_data_feed, resolve_iex_data_credentials, stop_on_market_data_error

parser = create_script_arg_parser(description="Stream stock bars for multiple symbols.")
parser.add_argument("symbols", nargs="*")
add_config_file_argument(parser)
add_feed_argument(parser)
args = parse_script_arguments(parser)
data_feed = resolve_data_feed(args.feed, args.env_file)
data_credentials = resolve_iex_data_credentials(data_feed, args.env_file)


# --------- Create the SDK clients --------

# Create the SDK live data client for live stock prices
alpaca_sdk = AlpacAPI()
data_client = alpaca_sdk.create_data_stream_client(env_file=args.env_file, feed=data_feed, credentials=data_credentials, stop_on_error=True)



# --------- Get the trading symbols from the command line arguments --------

# Get multiple symbols from command line arguments
symbols = resolve_script_symbols(args.symbols, args.env_file, cli_symbol_file=args.symbol_file_name)
if not symbols:
    # If no arguments, prompt for symbols
    symbol_input = input("Enter symbols (comma-separated, e.g., SPY,AAPL,GOOGL): ").strip().upper()
    symbols = [s.strip() for s in symbol_input.split(',') if s.strip()]

print(f"This script streams real-time stock bar prices for {', '.join(symbols)} via the Alpaca websocket API, and saves them to CSV files.\n")



# --------- Create the file names --------

# Create today's NY date
tzone = ZoneInfo("America/New_York")
time_now = datetime.now(tzone)
date_short = time_now.strftime("%Y%m%d")

# Create a dictionary with file names for each symbol
dir_name = os.getenv("DATA_DIR_NAME")
file_dict = {
    symbol: f"{dir_name}price_bars_{symbol}_{date_short}.csv"
    for symbol in symbols
}


# --------- Define the callback function --------

# Define the bar handler callback function
async def handle_bar(bar):
    # print(f"Bar: {bar}")
    time_stamp = bar.timestamp.astimezone(tzone).strftime("%Y-%m-%d %H:%M:%S")
    print(f"Time: {time_stamp}, Symbol: {bar.symbol}, Open: {bar.open}, High: {bar.high}, Low: {bar.low}, Close: {bar.close}, Volume: {bar.volume}, Trade_count: {bar.trade_count}, VWAP: {bar.vwap}")
    # print(f"Symbol: {bar.symbol}, Open: {bar.open}, High: {bar.high}, Low: {bar.low}, Close: {bar.close}, Volume: {bar.volume}, Trade_count: {bar.trade_count}, VWAP: {bar.vwap}")
    # Prepare a dict for the bar
    bar_dict = {
        "timestamp": time_stamp,
        "symbol": bar.symbol,
        "open": bar.open,
        "high": bar.high,
        "low": bar.low,
        "close": bar.close,
        "volume": bar.volume,
        "trade_count": bar.trade_count,
        "vwap": bar.vwap
    }
    # Append the price bars to the CSV file for the symbol
    price_bar = pd.DataFrame([bar_dict])
    file_name = file_dict[bar.symbol]
    price_bar.to_csv(file_name, mode="a", header=not os.path.exists(file_name), index=False)
# End bar handler callback function



# --------- Run the websocket stream --------

# Subscribe to the websocket price bar updates for all the symbols
for symbol in symbols:
    data_client.subscribe_bars(handle_bar, symbol)


# Stop rather than reconnecting after a market-data error.
with stop_on_market_data_error("stock bar stream"):
    data_client.run()



# --------- Handle Ctrl-C interrupt --------

# The code below stops the stream when the user presses Ctrl-C

def signal_handler(sig, frame):
    """Handle Ctrl-C (SIGINT) gracefully"""
    print("\n\nCtrl-C pressed! Exiting gracefully...")
    # Stop the stream client before exiting
    try:
        data_client.stop()
    except:
        pass
    sys.exit(0)

# Set up signal handler for Ctrl-C
print("Press Ctrl-C to stop the stream... \n")
signal.signal(signal.SIGINT, signal_handler)


