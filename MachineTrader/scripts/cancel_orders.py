"""Cancel open Alpaca orders for selected symbols.

This changes orders in the configured account; verify the account before
running. Symbols come from the CLI, --symbol-file-name, or the config, with
an interactive prompt as the final fallback. Cancellations and errors are
appended to LOG_DIR/blotter_YYYYMMDD.csv.

Examples::

    python3 cancel_orders.py SPY QQQ --config_file /path/to/config.env
    python3 cancel_orders.py --config_file /path/to/config.env
"""

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_script_symbols,
)
from MachineTrader.helpers.alpacasdk import AlpacAPI


alpaca_sdk = AlpacAPI()


def parse_arguments():
    """Parse symbols and the optional configuration file."""
    parser = create_script_arg_parser(description="Cancel open trade orders for a symbol.")
    parser.add_argument("symbols", nargs="*", help="Ticker symbols, e.g. SPY NVDA")
    add_config_file_argument(parser)
    return parse_script_arguments(parser)


args = parse_arguments()
env_file = args.env_file
symbols = resolve_script_symbols(args.symbols, env_file, cli_symbol_file=args.symbol_file_name)

if not symbols:
    symbols_input = input("Enter symbol(s), separated by spaces: ").strip()
    symbols = [s.strip().upper() for s in symbols_input.replace(",", " ").split() if s.strip()]

if not symbols:
    raise ValueError(
        "No symbols provided. Supply symbols as CLI arguments or set SYMBOL_FILE_NAME or STRATEGY_SYMBOLS in the config file."
    )

alpaca_sdk.create_trade_clients(env_file=env_file)

alpaca_sdk.configure_script_blotter(env_file)
print(f"Trade blotter file: {alpaca_sdk.script_blotter_path()}\n")


# Get all open orders for each symbol
for symbol in symbols:
    print(f"Canceling open orders for: {symbol}")
    alpaca_sdk.cancel_orders(symbol)

