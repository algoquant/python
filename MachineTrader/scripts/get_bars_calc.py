"""Compare Alpaca minute-bar volume with aggregated trade sizes.

The example requests data for the fixed 10:30-11:00 New York interval on
2024-06-03; edit the dates in the script to use a different interval.
The symbol may come from the CLI, --symbol-file-name, or the configuration.
--feed overrides DATA_FEED; the default is IEX.

Example::

    python3 get_bars_calc.py SPY --config_file /path/to/config.env --feed iex
"""

import os

import pandas as pd
from alpaca.data import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockTradesRequest
from alpaca.data.timeframe import TimeFrame
from dotenv import load_dotenv

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_script_symbol,
)
from MachineTrader.helpers.market_data import add_feed_argument, resolve_data_feed, resolve_iex_data_credentials, stop_on_market_data_error

parser = create_script_arg_parser(description="Compare historical stock bars and trades.")
parser.add_argument("symbol", nargs="?")
add_config_file_argument(parser, default=None, required=True)
add_feed_argument(parser)
args = parse_script_arguments(parser)
data_feed = resolve_data_feed(args.feed, args.env_file)

symbol = resolve_script_symbol(args.symbol, args.env_file, cli_symbol_file=args.symbol_file_name)
if not symbol:
    raise ValueError("Provide a symbol or configure SYMBOL_FILE_NAME or STRATEGY_SYMBOLS.")
startd = pd.to_datetime('2024-06-03 10:30:00').tz_localize('America/New_York')
endd = pd.to_datetime('2024-06-03 11:00:00').tz_localize('America/New_York')

# Load the API keys from .env file
load_dotenv(args.env_file)
# Data keys
DATA_KEY = os.getenv("DATA_KEY")
DATA_SECRET = os.getenv("DATA_SECRET")
DATA_KEY, DATA_SECRET = resolve_iex_data_credentials(data_feed, args.env_file) or (DATA_KEY, DATA_SECRET)

data_client = StockHistoricalDataClient(DATA_KEY, DATA_SECRET)

with stop_on_market_data_error(f"historical bars for {symbol}"):
    bars = (data_client.get_stock_bars(StockBarsRequest(
                                  symbol_or_symbols = symbol,
                                  timeframe = TimeFrame.Minute,
                                  start = startd,
                                  end = endd,
                                  feed = data_feed))
                                  .df
                                  .tz_convert('America/New_York', level='timestamp')
                                  .reset_index('symbol'))
    if bars.empty:
        raise ValueError(f"No historical bars returned for {symbol}")

with stop_on_market_data_error(f"historical trades for {symbol}"):
    trades = (data_client.get_stock_trades(StockTradesRequest(
                                  symbol_or_symbols = symbol,
                                  start = startd,
                                  end = endd,
                                  feed = data_feed))
                                  .df
                                  .tz_convert('America/New_York', level='timestamp')
                                  .reset_index('symbol'))
    if trades.empty:
        raise ValueError(f"No historical trades returned for {symbol}")

calculated_sizes = trades.resample('1T')['size'].sum()

bars['calculated_sizes'] = calculated_sizes
bars['calculated_diff'] = bars.calculated_sizes - bars.volume
