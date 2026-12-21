"""Print the count and names of selected ticker symbols.

Selection order is CLI symbols, --symbol-file-name, config SYMBOL_FILE_NAME,
then config STRATEGY_SYMBOLS. A selected CSV must have a header and symbols in
its first column. Unlike get_symbols.py, this script does not prompt.

Examples::

    python3 get_ticker_list.py SPY QQQ
    python3 get_ticker_list.py --symbol-file-name /path/to/symbols.csv
"""

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_script_symbols,
)


parser = create_script_arg_parser(description="Print the selected ticker symbols.")
parser.add_argument("symbols", nargs="*", help="Ticker symbols.")
add_config_file_argument(parser)
args = parse_script_arguments(parser)
symbols = resolve_script_symbols(args.symbols, args.env_file, cli_symbol_file=args.symbol_file_name)
if not symbols:
    raise ValueError("Provide symbols or configure SYMBOL_FILE_NAME or STRATEGY_SYMBOLS.")

print("Count: ", len(symbols))
for symbol in symbols:
    print(symbol)
