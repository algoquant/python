"""Retrieve open Alpaca orders from the account in the selected config file.

Without symbol arguments, all open account orders are retrieved. Positional
symbols or --symbol-file-name restrict the results; configured strategy symbols
do not. The script replaces LOG_DIR/open_orders_YYYYMMDD.csv.

Examples::

    python3 get_orders.py --config_file /path/to/config.env
    python3 get_orders.py SPY QQQ --config_file /path/to/config.env
    python3 get_orders.py --symbol-file-name symbols.csv --config_file /path/to/config.env
"""

from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

from MachineTrader.helpers.broker_orders import create_trading_client_from_env, get_all_open_orders
from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_output_path,
    resolve_script_symbols,
)


def main():
    parser = create_script_arg_parser(description="Get open orders for an account or selected symbols.")
    parser.add_argument("symbols", nargs="*")
    add_config_file_argument(parser, default=None, required=True)
    args = parse_script_arguments(parser)

    symbols = None
    if args.symbols or args.symbol_file_name:
        symbols = resolve_script_symbols(args.symbols, args.env_file, cli_symbol_file=args.symbol_file_name)

    trading_client = create_trading_client_from_env(args.env_file)
    orders = get_all_open_orders(trading_client, symbols)

    for order in orders:
        print(f"Order ID: {order.id}")
        print(f"Client order ID: {order.client_order_id}")
        print(f"Submitted at: {order.submitted_at}")
        print(f"Type: {order.type}")
        print(f"Side: {order.side}")
    if not orders:
        print("No open orders found" + (f" for {', '.join(symbols)}." if symbols else "."))

    date_short = datetime.now(ZoneInfo("America/New_York")).strftime("%Y%m%d")
    orders_file = resolve_output_path(args.env_file, f"open_orders_{date_short}.csv")
    pd.DataFrame([order.model_dump() for order in orders]).to_csv(orders_file, index=False)
    print(f"Finished getting orders and saved to {orders_file}")


if __name__ == "__main__":
    main()
