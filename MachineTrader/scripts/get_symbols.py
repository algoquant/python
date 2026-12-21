"""Resolve and print selected symbols without contacting a broker.

Selection order is CLI symbols, --symbol-file-name, config SYMBOL_FILE_NAME,
then config STRATEGY_SYMBOLS. If none are available, prompt for a comma-separated
list. CSV files have a header and symbols in the first column.

Examples::

    python3 get_symbols.py SPY QQQ
    python3 get_symbols.py --config_file /path/to/config.env
"""

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_script_symbols,
)

# Get multiple symbols from command line arguments
parser = create_script_arg_parser(description="Resolve input symbols.")
parser.add_argument("symbols", nargs="*")
add_config_file_argument(parser)
args = parse_script_arguments(parser)
symbols = resolve_script_symbols(args.symbols, args.env_file, cli_symbol_file=args.symbol_file_name)
if not symbols:
    # If no arguments, prompt for symbols
    symbol_input = input("Enter symbols (comma-separated, e.g., SPY,AAPL,GOOGL): ").strip().upper()
    symbols = [s.strip() for s in symbol_input.split(',') if s.strip()]

print(f"These are the input symbols: {', '.join(symbols)}\n")

