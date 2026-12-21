"""Download and enrich historical one-minute Alpaca bars for one symbol.

The date range is fixed in the script to 2024-01-01 through 2024-12-31.
The result replaces LOG_DIR/spy_minute_bars.csv regardless of the symbol.
Select a symbol on the CLI, via --symbol-file-name, or in the config file.
--feed overrides DATA_FEED; the default is IEX.

Example::

    python3 get_min_bars_alpaca.py SPY --config_file /path/to/config.env
"""

# from alpaca.data.historical import StockHistoricalDataClient

from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import os

import requests
from alpaca.data import StockHistoricalDataClient
from alpaca.data.requests import StockLatestQuoteRequest, StockBarsRequest, StockLatestBarRequest
from alpaca.data.timeframe import TimeFrame
from dotenv import load_dotenv
import pandas as pd

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_output_path,
    resolve_script_symbol,
)
from MachineTrader.helpers.market_data import add_feed_argument, resolve_data_feed, resolve_iex_data_credentials, stop_on_market_data_error

parser = create_script_arg_parser(description="Get historical minute bars.")
parser.add_argument("symbol", nargs="?")
add_config_file_argument(parser, default=None, required=True)
add_feed_argument(parser)
args = parse_script_arguments(parser)
data_feed = resolve_data_feed(args.feed, args.env_file)


# --------- Create the SDK clients --------

# Load the API keys from .env file
load_dotenv(args.env_file)
#load_dotenv("/Users/danielsavage/desktop/Python_scripts/env")
# Get API keys from environment
# Data keys
DATA_KEY = os.getenv("DATA_KEY")
DATA_SECRET = os.getenv("DATA_SECRET")
DATA_KEY, DATA_SECRET = resolve_iex_data_credentials(data_feed, args.env_file) or (DATA_KEY, DATA_SECRET)

# Data client for historical stock data
data_client = StockHistoricalDataClient(DATA_KEY, DATA_SECRET)


# --------- Get minute bars for a specific symbol --------

# Define the symbol
symbol = resolve_script_symbol(args.symbol, args.env_file, cli_symbol_file=args.symbol_file_name)
if not symbol:
    raise ValueError("Provide a symbol or configure SYMBOL_FILE_NAME or STRATEGY_SYMBOLS.")
print(f"\nGetting minute bars for {symbol}...")

# Get historical 1-minute bars for a specific date range
# Note: Adjust the dates as needed
start_date = "2024-01-01"
end_date = "2024-12-31"  # Consider shorter periods for minute data to avoid large datasets

minute_bars_request = StockBarsRequest(
    symbol_or_symbols=symbol,
    timeframe=TimeFrame.Minute,
    start=start_date,
    end=end_date,
    feed=data_feed
)

all_results = []

with stop_on_market_data_error(f"historical minute bars for {symbol}"):
    minute_bars = data_client.get_stock_bars(minute_bars_request)

    if not minute_bars.data.get(symbol):
        raise ValueError(f"No minute bars returned for {symbol}")
    for bar in minute_bars.data[symbol]:
        bar_data = bar.model_dump()
        bar_data['symbol'] = symbol
        all_results.append(bar_data)
    print(f"Collected {len(all_results)} minute bars")

# Process results
if all_results:
    # Create DataFrame from all results
    results_df = pd.DataFrame(all_results)
    
    # Add calculated columns
    results_df['change'] = results_df['close'] - results_df['open']
    results_df['pctchange'] = results_df['change'] / results_df['open']
    results_df['highlowchange'] = results_df['high'] - results_df['low']
    results_df['pcthighlowchange'] = results_df['highlowchange'] / results_df['open']
    
    # Reorder columns
    cols = ['symbol', 'timestamp', 'open', 'high', 'low', 'close', 
            'change', 'pctchange', 'highlowchange', 'pcthighlowchange',
            'volume', 'vwap']
    results_df = results_df[cols]
    
    # Save to CSV
    output_file = str(resolve_output_path(args.env_file, 'spy_minute_bars.csv'))
    results_df.to_csv(output_file, index=False)
    print(f"\nSaved {len(results_df)} records to {output_file}")
    
    # Display first few rows
    print("\nFirst few rows of data:")
    print(results_df.head())
else:
    print("No data was collected")




