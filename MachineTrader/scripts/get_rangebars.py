"""Download monthly Alpaca stock bars over a configurable date range.

Despite the script name, the current timeframe is one month. Set
RANGEBARS_START_DATE, RANGEBARS_END_DATE, and optionally RANGEBARS_OUTPUT_FILE
in the config. Defaults are 2024-01-01, 2024-06-01, and AAPL_bars.csv.
The output is resolved against LOG_DIR; an absolute filename is used as-is.
APCA_API_DATA_URL optionally overrides the Alpaca market-data endpoint.

Example::

    python3 get_rangebars.py SPY --config_file /path/to/config.env --feed iex
"""

from datetime import datetime
import os

import pandas as pd
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from dotenv import load_dotenv

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_output_path,
    resolve_script_symbol,
)
from MachineTrader.helpers.market_data import add_feed_argument, resolve_data_feed, resolve_iex_data_credentials, stop_on_market_data_error

parser = create_script_arg_parser(description="Get historical range bars.")
parser.add_argument("symbol", nargs="?")
add_config_file_argument(parser, required=True)
add_feed_argument(parser)
args = parse_script_arguments(parser)
data_feed = resolve_data_feed(args.feed, args.env_file)

# Alpaca API credentials
load_dotenv(args.env_file)

API_KEY = os.getenv("ALPACA_API_KEY", "")
SECRET_KEY = os.getenv("ALPACA_SECRET_KEY", "")
API_KEY, SECRET_KEY = resolve_iex_data_credentials(data_feed, args.env_file) or (API_KEY, SECRET_KEY)
if not API_KEY or not SECRET_KEY:
	raise ValueError("Missing ALPACA_API_KEY or ALPACA_SECRET_KEY in environment")

data_url = os.getenv("APCA_API_DATA_URL")
api = StockHistoricalDataClient(
	API_KEY, SECRET_KEY, url_override=data_url.rstrip("/") if data_url else None,
)

# Define timeframe
timeframe = TimeFrame.Month

# Define start and end dates (ISO8601 format)
start_date = os.getenv("RANGEBARS_START_DATE", "2024-01-01T00:00:00Z")
end_date = os.getenv("RANGEBARS_END_DATE", "2024-06-01T00:00:00Z")
rangebars_symbol = resolve_script_symbol(args.symbol, args.env_file, cli_symbol_file=args.symbol_file_name)
if not rangebars_symbol:
	raise ValueError("Provide a symbol or configure SYMBOL_FILE_NAME or STRATEGY_SYMBOLS.")

# Fetch historical bars with date range
with stop_on_market_data_error(f"historical bars for {rangebars_symbol}"):
	request = StockBarsRequest(
		symbol_or_symbols=rangebars_symbol,
		timeframe=timeframe,
		start=start_date,
		end=end_date,
		feed=data_feed,
	)
	bars = api.get_stock_bars(request).df
	if bars.empty:
		raise ValueError(f"No historical bars returned for {rangebars_symbol}")

# Convert to DataFrame and display
bars_df = pd.DataFrame(bars)
print(bars_df)

# Save DataFrame to a CSV file
csv_filename = str(resolve_output_path(args.env_file, os.getenv("RANGEBARS_OUTPUT_FILE", "AAPL_bars.csv")))
bars_df.to_csv(csv_filename, index=False)

print(f"CSV file saved: {csv_filename}")