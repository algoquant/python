"""Cancel all open Alpaca orders in the configured account.

This affects every open order, not just orders for configured symbols.
Confirm the account before running. Cancellations and errors are appended to
LOG_DIR/blotter_YYYYMMDD.csv.

Example::

    python3 cancel_orders_all.py --config_file /path/to/config.env
"""

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
)
from MachineTrader.helpers.alpacasdk import AlpacAPI

parser = create_script_arg_parser(description="Cancel all open trade orders.")
add_config_file_argument(parser)
args = parse_script_arguments(parser)


alpaca_sdk = AlpacAPI()
alpaca_sdk.create_trade_clients(env_file=args.env_file)


alpaca_sdk.configure_script_blotter(args.env_file)
canceled_orders = alpaca_sdk.cancel_all_orders()
if canceled_orders:
    print(f"Finished cancelling orders and saved to {alpaca_sdk.script_blotter_path()}")

