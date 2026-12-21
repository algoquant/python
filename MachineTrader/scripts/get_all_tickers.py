"""Download the symbols of active Alpaca assets.

The required configuration file provides ALPACA_TRADE_KEY,
ALPACA_TRADE_SECRET, and the output LOG_DIR. ALPACA_BASE_URL is optional.
The script replaces LOG_DIR/active_tickers.csv with a single Ticker column.

Example::

    python3 get_all_tickers.py --config_file /path/to/config.env
"""

import os

import pandas as pd
from dotenv import load_dotenv

from MachineTrader.helpers.assets import fetch_active_assets
from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_output_path,
)

parser = create_script_arg_parser(description="Download active Alpaca tickers.")
add_config_file_argument(parser, include_symbol_file=False, required=True)
args = parse_script_arguments(parser)

# Alpaca API credentials
load_dotenv(args.env_file)

API_KEY = os.getenv("ALPACA_TRADE_KEY", "")
SECRET_KEY = os.getenv("ALPACA_TRADE_SECRET", "")
BASE_URL = os.getenv("ALPACA_BASE_URL", "https://paper-api.alpaca.markets")

# Fetch all active assets
active_assets = fetch_active_assets(API_KEY, SECRET_KEY, BASE_URL)

# Extract ticker symbols
tickers = [asset.symbol for asset in active_assets]

# Convert to DataFrame
tickers_df = pd.DataFrame(tickers, columns=["Ticker"])

# Save to CSV
csv_filename = str(resolve_output_path(args.env_file, "active_tickers.csv"))
tickers_df.to_csv(csv_filename, index=False)

print(f"CSV file saved: {csv_filename}")
