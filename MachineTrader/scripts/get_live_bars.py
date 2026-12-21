"""Get the latest stock bars and quotes using the Alpaca API.

The required configuration file supplies credentials. Choose symbols on
the CLI, with --symbol-file-name, or in the config. --feed overrides
DATA_FEED; the default is IEX. The latest SDK bar for each symbol is appended to
LOG_DIR/prices_live__YYYYMMDD.csv with its symbol and bar timestamp; the
date is New York time. The other displayed bar samples are not saved.
The Type column is quote because this script retrieves a quote. Older rows
have a blank Type because their mode was not recorded.

Examples::

    python3 get_live_bars.py SPY --config_file /path/to/config.env --feed iex
    python3 get_live_bars.py SPY QQQ --config_file /path/to/config.env
    python3 get_live_bars.py --config_file /path/to/config.env

The latest bar close need not equal the latest trade or quote. This example
also demonstrates the latest-bar HTTP endpoint and a historical bars request.
Prices are printed as returned, including invalid or missing values; they are
not validated for trading.
"""


# from alpaca.data.historical import StockHistoricalDataClient

import os
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

import requests
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_script_symbols,
)
from MachineTrader.helpers.alpacasdk import AlpacAPI
from MachineTrader.helpers.file_handlers import append_live_price_bars
from MachineTrader.helpers.market_data import (
    add_feed_argument,
    fetch_latest_stock_bars,
    fetch_latest_stock_quotes,
    resolve_data_feed,
    resolve_iex_data_credentials,
    stop_on_market_data_error,
)

parser = create_script_arg_parser(description="Get the latest stock bars.")
parser.add_argument("symbols", nargs="*")
add_config_file_argument(parser, required=True)
add_feed_argument(parser)
args = parse_script_arguments(parser)
data_feed = resolve_data_feed(args.feed, args.env_file)
data_credentials = resolve_iex_data_credentials(data_feed, args.env_file)


# --------- Create the SDK clients --------

alpaca_sdk = AlpacAPI()
data_client = alpaca_sdk.create_data_client(env_file=args.env_file, credentials=data_credentials)
DATA_KEY, DATA_SECRET = data_credentials or (os.getenv("DATA_KEY"), os.getenv("DATA_SECRET"))

# Define the trading symbols
symbols = resolve_script_symbols(args.symbols, args.env_file, cli_symbol_file=args.symbol_file_name)
if not symbols:
    raise ValueError("Provide symbols or configure SYMBOL_FILE_NAME or STRATEGY_SYMBOLS.")


### Get the latest bid/ask prices using the Alpaca SDK.

with stop_on_market_data_error("latest quotes"):
    quotes = fetch_latest_stock_quotes(data_client, symbols, data_feed)
for symbol, (ask_price, bid_price) in quotes.items():
    print(f"Latest quotes for {symbol}: Ask = {ask_price}, Bid = {bid_price}")


### Get the latest OHLCV bar of prices using the Alpaca SDK get_stock_latest_bar.

with stop_on_market_data_error("latest bars"):
    bars = fetch_latest_stock_bars(data_client, symbols, data_feed)

for symbol, bar_data in bars.items():
    print(f"Prices: {symbol}, Open: {bar_data.get('open')}, High: {bar_data.get('high')}, Low: {bar_data.get('low')}, Close: {bar_data.get('close')}, Volume: {bar_data.get('volume')}, VWAP: {bar_data.get('vwap')}")
output_path = append_live_price_bars(args.env_file, bars, price_type="quote")
print(f"Latest bars saved to {output_path}")


### Get the latest OHLCV bar of prices using the endpoint requests.

# Define the request parameters for live stock prices
headers = {
    "APCA-API-KEY-ID": DATA_KEY,
    "APCA-API-SECRET-KEY": DATA_SECRET
}
params = {"symbols": ",".join(symbols), "feed": data_feed.value}
with stop_on_market_data_error("latest bar endpoint"):
    response = requests.get(
        "https://data.alpaca.markets/v2/stocks/bars/latest",
        headers=headers,
        params=params,
        timeout=15,
    )
    response.raise_for_status()
    endpoint_bars = response.json()["bars"]
    endpoint_bars = {symbol: endpoint_bars[symbol] for symbol in symbols}
# print(f"Latest price bar for {symbol}: {bar}")
# Example: print open, high, low, close, volume
for symbol, bar_data in endpoint_bars.items():
    print(f"Endpoint prices: {symbol}, Open: {bar_data.get('o')}, High: {bar_data.get('h')}, Low: {bar_data.get('l')}, Close: {bar_data.get('c')}, Volume: {bar_data.get('v')}, VWAP: {bar_data.get('vw')}")



### Get the latest OHLCV bar of prices using the Alpaca SDK get_stock_bars with time range.

# Get the current UTC time
time_utc = datetime.now(timezone.utc)
# Get the current New_York time
time_now = time_utc.astimezone(ZoneInfo("America/New_York"))
# time_utc = datetime.now(timezone.utc)
start_time = time_utc - timedelta(minutes=5)
start_time = start_time.strftime("%Y-%m-%d %H:%M:%S")
end_time = time_utc.strftime("%Y-%m-%d %H:%M:%S")
# start_time = end_time
print(f"Getting bars from {start_time} to {end_time}")

# Define the request parameters
request_params = StockBarsRequest(
    symbol_or_symbols=symbols,
    timeframe=TimeFrame.Minute,
    start=start_time,
    end=end_time,
    limit=1 if len(symbols) == 1 else None,
    feed=data_feed,
)

# Parse the bars
with stop_on_market_data_error("historical bars"):
    historical_bars = data_client.get_stock_bars(request_params)
    historical_bars = {symbol: historical_bars.data[symbol][0].model_dump() for symbol in symbols}
# bar_data["close"]

for symbol, bar_data in historical_bars.items():
    print(f"SDK price: {symbol}, Open: {bar_data.get('open')}, High: {bar_data.get('high')}, Low: {bar_data.get('low')}, Close: {bar_data.get('close')}, Volume: {bar_data.get('volume')}, VWAP: {bar_data.get('vwap')}")




