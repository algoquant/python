"""Print the open Alpaca position for one symbol.

The config file is required. The symbol is chosen from the CLI, the symbol
CSV, or the config file; if none is configured, the script prompts for one.
Errors and missing positions are printed; no CSV is written.

Example::

    python3 get_position.py SPY --config_file /path/to/config.env
"""

import os
import sys

from alpaca.trading.client import TradingClient
from dotenv import load_dotenv

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_script_symbol,
)
from MachineTrader.helpers.alpacasdk import AlpacAPI


# --------- Create the SDK clients --------

# Load the API keys from .env file
parser = create_script_arg_parser(description="Get an open position for one symbol.")
parser.add_argument("symbol", nargs="?")
add_config_file_argument(parser, default=None, required=True)
args = parse_script_arguments(parser)
symbol = resolve_script_symbol(args.symbol, args.env_file, cli_symbol_file=args.symbol_file_name)
if not symbol:
    symbol = input("Enter symbol: ").strip().upper()
load_dotenv(args.env_file)
# Data keys
# DATA_KEY = os.getenv("DATA_KEY")
# DATA_SECRET = os.getenv("DATA_SECRET")
# Trade keys
ALPACA_TRADE_KEY = os.getenv("ALPACA_TRADE_KEY")
ALPACA_TRADE_SECRET = os.getenv("ALPACA_TRADE_SECRET")

# Create the SDK trading client
alpaca_sdk = AlpacAPI()
alpaca_sdk.create_trade_clients(env_file=args.env_file)
trading_client = alpaca_sdk.get_trading_client()

# Get the open position for the symbol
def get_position(trading_client, symbol):
    try:
        # Get the open position for the symbol
        position = trading_client.get_open_position(symbol)
        if position:
            print(f"Open position for {symbol}: {position.qty} shares at {position.avg_entry_price}")
            return position
        else:
            print(f"No open position for {symbol}.")
            return None
    except Exception as e:
        print(f"Error getting open position for {symbol}: {e}")
        return None
# End of get_position


# Get the symbol from the user
# Get the open position for the symbol
position = get_position(trading_client, symbol)


# Print the open position for the symbol
if position:
    print(f"Symbol: {position.symbol}, Side: {position.side}, Qty: {position.qty}, QtyAvail: {position.qty_available}, Unreal_PnL: {position.unrealized_pl}")
else:
    print(f"No open position for {symbol}.")

