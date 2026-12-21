"""Download recent Alpaca stock quotes.

Requests quotes for approximately the most recent second and replaces
LOG_DIR/price_quotes_SYMBOL_YYYYMMDD.csv for each selected symbol.
Symbols can be passed explicitly or selected through --symbol-file-name or
the configuration. --feed overrides DATA_FEED; the default is IEX.

Example::

    python3 get_historical_prices.py SPY QQQ --config_file /path/to/config.env
"""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import os

import pandas as pd
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockQuotesRequest, StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from dotenv import load_dotenv

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_output_path,
    resolve_script_symbols,
)
from MachineTrader.helpers.market_data import add_feed_argument, resolve_data_feed, resolve_iex_data_credentials, stop_on_market_data_error

parser = create_script_arg_parser(description="Get historical stock quotes.")
parser.add_argument("symbols", nargs="*")
add_config_file_argument(parser, default=None, required=True)
add_feed_argument(parser)
args = parse_script_arguments(parser)
data_feed = resolve_data_feed(args.feed, args.env_file)


# --------- Create the SDK clients --------

# Load the API keys from .env file
load_dotenv(args.env_file)
# Data keys
DATA_KEY = os.getenv("DATA_KEY")
DATA_SECRET = os.getenv("DATA_SECRET")
DATA_KEY, DATA_SECRET = resolve_iex_data_credentials(data_feed, args.env_file) or (DATA_KEY, DATA_SECRET)

data_client = StockHistoricalDataClient(DATA_KEY, DATA_SECRET)

# Define the trading symbol
symbols = resolve_script_symbols(args.symbols, args.env_file, cli_symbol_file=args.symbol_file_name)
if not symbols:
    raise ValueError("Provide symbols or configure SYMBOL_FILE_NAME or STRATEGY_SYMBOLS.")
# Define the time range
# time_utc = datetime(2025, 6, 30, 15, 0, 0, tzinfo=timezone.utc)
# Get the current UTC time
time_utc = datetime.now(timezone.utc)
end_time = time_utc
start_time = end_time - timedelta(seconds=1)
# Get the current New_York time
time_now = time_utc.astimezone(ZoneInfo("America/New_York"))

# Create the request for historical quotes
quotes_request = StockQuotesRequest(
    symbol_or_symbols = symbols,
    start = start_time,
    end = end_time,
    feed = data_feed
)

# Get the price quotes
with stop_on_market_data_error("historical quotes"):
    price_quotes = data_client.get_stock_quotes(quotes_request)
    if not isinstance(price_quotes.data, dict):
        raise ValueError("Invalid historical quote response")
    missing = [symbol for symbol in symbols if not price_quotes.data.get(symbol)]
    if missing:
        raise ValueError(f"No historical quotes returned for {', '.join(missing)}")
# Get the trade prices
# price_quotes = data_client.get_stock_trades(quotes_request)


'''
# Example: Print the first 5 quotes for SPY
# price_quotes is a dict: {symbol: [Quote, Quote, ...]}
spy_quotes = price_quotes.data[symbol]
print(f"Number of quotes for {symbol}: {len(price_quotes)}")
for q in spy_quotes[:5]:  # Print first 5 quotes
    print(f"Bid: {q.bid_price}, Ask: {q.ask_price}, Time: {q.timestamp}")
'''

# Loop and save each symbol's price quotes to a separate CSV file
date_short = time_now.strftime("%Y%m%d")
if len(price_quotes.data) > 0:
    for symbol in symbols:
        # Check if prices were returned for the symbol
        if price_quotes[symbol]:
            price_df = pd.DataFrame([price.model_dump() for price in price_quotes.data[symbol]])
            # Save data frame to CSV
            filename = str(resolve_output_path(args.env_file, f"price_quotes_{symbol}_{date_short}.csv"))
            price_df.to_csv(filename, index=False)
            print(f"Saved historical price quotes for {symbol} and saved to {filename}")
        else:
            print(f"No prices were returned for {symbol} in the requested time range.")
    print("Finished getting historical price quotes.")
else:
    print(f"No prices were returned in the requested time range.")
