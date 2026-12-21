"""Export an Alpaca option chain for one underlying and expiration to CSV.

The required configuration file supplies Alpaca trading credentials and
optionally LOG_DIR and ALPACA_BASE_URL. Each run creates a timestamped CSV
containing active calls and puts, with unavailable values left blank.

Examples, from the scripts directory::

    python3 get_live_options.py USO 2026-12-23 --config_file /path/to/config.env
    python3 get_live_options.py SPY 2027-01-15 --config_file /path/to/config.env

Alpaca selects the option feed according to the account's entitlements;
indicative trades are delayed and indicative quotes are modified.
"""

import re
from datetime import date

from MachineTrader.helpers.market_data import stop_on_market_data_error
from MachineTrader.helpers.option_chain import (
    create_option_chain_clients,
    get_option_chain_rows,
    write_option_chain_csv,
)
from MachineTrader.helpers.parse_args import (
    ScriptRawDescriptionHelpFormatter,
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
)


def main():
    parser = create_script_arg_parser(
        description="Export calls and puts for an expiration to CSV.",
        formatter_class=ScriptRawDescriptionHelpFormatter,
        epilog="Example: python3 get_live_options.py USO 2026-12-23 --config_file /path/to/config.env",
    )
    parser.add_argument("symbol", help="Underlying ticker symbol")
    parser.add_argument("expiration", help="Expiration date in YYYY-MM-DD format")
    add_config_file_argument(parser, required=True, include_symbol_file=False)
    args = parse_script_arguments(parser)

    symbol = args.symbol.strip().upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]*", symbol):
        parser.error("symbol must contain only letters, numbers, periods, and hyphens")
    try:
        expiration = date.fromisoformat(args.expiration)
    except ValueError:
        parser.error("expiration must be a date in YYYY-MM-DD format")
    if expiration.isoformat() != args.expiration:
        parser.error("expiration must be a date in YYYY-MM-DD format")

    trading_client, data_client = create_option_chain_clients(args.env_file)
    with stop_on_market_data_error(f"option chain for {symbol}"):
        rows = get_option_chain_rows(trading_client, data_client, symbol, expiration)
    path = write_option_chain_csv(args.env_file, symbol, expiration, rows)
    print(f"Saved {len(rows)} option-chain rows to {path}")


if __name__ == "__main__":
    main()
