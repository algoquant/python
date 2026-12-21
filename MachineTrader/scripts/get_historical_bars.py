"""Download recent one-minute Alpaca stock bars.

Requests approximately the last ten minutes for each selected symbol and
replaces LOG_DIR/price_bars_SYMBOL_YYYYMMDD.csv using the New York date.
Symbols can be passed explicitly or selected through --symbol-file-name or
the configuration. --feed overrides DATA_FEED; the default is IEX.

Example::

    python3 get_historical_bars.py SPY QQQ --config_file /path/to/config.env
"""

# from alpaca.data.historical import StockHistoricalDataClient

from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import os

import pandas as pd
from alpaca.data import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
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

parser = create_script_arg_parser(description="Get historical stock bars.")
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


### Get historical OHLCV bars of prices

# Get the current UTC time
time_utc = datetime.now(timezone.utc)
# time_utc = datetime(2025, 6, 20, 15, 0, 0, tzinfo=timezone.utc)
# Get the current New_York time
time_now = time_utc.astimezone(ZoneInfo("America/New_York"))
# Print current date and time
print("UTC date and time: ", time_utc.strftime("%Y-%m-%d %H:%M:%S"))
print("New York date and time: ", time_now.strftime("%Y-%m-%d %H:%M:%S %Z"))

# Run only between allowed hours (4 AM - 8 PM EST)
# if time_now.hour < 4 or time_now.hour >= 20:
#     print("Current time is outside of trading hours. Exiting script.")
#     exit()
                                    
# Calculate UTC start time (10 minutes ago)
start_time = time_utc - timedelta(minutes=10)
# start_time = (datetime.utcnow() - timedelta(minutes=20)).isoformat()
start_time = start_time.strftime("%Y-%m-%d %H:%M:%S")
# print("Start time: ", start_time)
end_time = time_utc.strftime("%Y-%m-%d %H:%M:%S")
# print("End time:", end_time)

# Define the trading symbol
symbols = resolve_script_symbols(args.symbols, args.env_file, cli_symbol_file=args.symbol_file_name)
if not symbols:
    raise ValueError("Provide symbols or configure SYMBOL_FILE_NAME or STRATEGY_SYMBOLS.")
# Define the request parameters for historical stock bars
request_params = StockBarsRequest(
    symbol_or_symbols = symbols,
    timeframe = TimeFrame.Minute,
    start = start_time,
    end = end_time,
    limit = 100,
    feed = data_feed,
) # end StockBarsRequest

with stop_on_market_data_error("historical bars"):
    price_bars = data_client.get_stock_bars(request_params)
    bars_by_symbol = {symbol: price_bars[symbol] for symbol in symbols}
    missing = [symbol for symbol, bars in bars_by_symbol.items() if not bars]
    if missing:
        raise ValueError(f"No historical bars returned for {', '.join(missing)}")
# print(f"Fetched {len(price_bars['SPY'])} bars for SPY from {start_time} to {end_time}")
type(price_bars)
# print(price_bars)
# price_bars = pd.DataFrame([bar.model_dump() for bar in price_bars[symbol]])

# Save data frame to CSV
date_short = time_now.strftime("%Y%m%d")
# filename = "price_bars_" + date_short + ".csv"
# price_bars.to_csv(filename, index=False)

# Loop and save each symbol's bars to a separate CSV file
for symbol in symbols:
    # Check if bars are returned for the symbol
    if bars_by_symbol[symbol]:
        price_bars_df = pd.DataFrame([bar.model_dump() for bar in bars_by_symbol[symbol]])
        # Save data frame to CSV
        filename = str(resolve_output_path(args.env_file, f"price_bars_{symbol}_{date_short}.csv"))
        price_bars_df.to_csv(filename, index=False)
        print(f"Saved historical OHLCV prices for {symbol} and saved to {filename}")
    else:
        print(f"No bars were returned for {symbol} in the requested time range.")

print("Finished getting historical OHLCV stock prices.")
