"""Liquidate open positions using limit orders.

If symbols are provided, only those symbols are liquidated.
If symbols are omitted, configured symbols are used; if none are configured,
all open positions are considered.
After Alpaca confirms that the selected positions are gone, the corresponding
queues in ``LOG_DIR/STRATEGY_NAME_positions.json`` are set to empty lists.
Interrupted, failed, or incomplete liquidation leaves the JSON file unchanged.
The script uses AlpacaSDK helpers and loads trade credentials from an
environment file. It listens to the existing DATA_PROXY_URL WebSocket and uses
its latest bars first. On startup it waits up to 65 seconds for the first
completed proxy bar batch; Alpaca market-data credentials are used only for
symbols still missing from the proxy cache. When fallback is needed, requests
are limited to those missing symbols.
Trade events are appended to LOG_DIR/blotter_YYYYMMDD.csv.

Liquidation limit orders are canceled and repriced on the next available bar;
the DAY expiration is the broker order's session lifetime, not the interval
that each individual limit order remains working. A minute-bar trade price
does not guarantee a fill: the corresponding executable bid or ask must reach
the limit while the order is active.

Examples
--------
Liquidate configured positions (or all when none are configured):

    python3 liquidate_positions_limit.py \
        --config_file /Users/jerzy/Develop/trading/config/.env_momentum

Override limit spread from CLI:

    python3 liquidate_positions_limit.py \
        --limit-spread 0.5 \
        --config_file /Users/jerzy/Develop/trading/config/.env_momentum
"""

from __future__ import annotations

from pathlib import Path

from MachineTrader.helpers.parse_args import (
    create_liquidate_positions_limit_arg_parser,
    parse_liquidate_positions_limit_runtime,
    parse_script_arguments,
    resolve_script_symbols,
)
from MachineTrader.helpers.driver_common import rounded_print as _rounded_print
from MachineTrader.helpers.liquidation_limit import liquidate_positions_with_limit_loop
from MachineTrader.helpers.market_data import add_feed_argument, resolve_data_feed

DEFAULT_ENV_FILE = Path(__file__).resolve().parent / ".env"


def print(*args, **kwargs):
    _rounded_print(*args, **kwargs)


def main():
    parser = create_liquidate_positions_limit_arg_parser(default_env_file=DEFAULT_ENV_FILE)
    add_feed_argument(parser)
    args = parse_script_arguments(parser)
    env_file, symbols, limit_spread, bar_poll_seconds, data_proxy_url = parse_liquidate_positions_limit_runtime(args)
    symbols = resolve_script_symbols(symbols, env_file, cli_symbol_file=args.symbol_file_name)
    data_feed = resolve_data_feed(args.feed, env_file)

    result = liquidate_positions_with_limit_loop(
        env_file=env_file,
        limit_spread=limit_spread,
        bar_poll_seconds=bar_poll_seconds,
        data_proxy_url=data_proxy_url,
        selected_feed=data_feed,
        symbols=symbols,
        print_fn=print,
    )
    if result.get("error"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
