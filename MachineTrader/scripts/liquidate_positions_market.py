"""Liquidate selected Alpaca positions using market orders.

This submits orders and may cancel open orders. Symbols come from the CLI,
--symbol-file-name, or the config. If no symbols are selected, the script
attempts to close all open positions. Verify the configured account first.
Submissions, cancellations and errors are appended to
LOG_DIR/blotter_YYYYMMDD.csv.

Examples::

    python3 liquidate_positions_market.py SPY QQQ --config_file /path/to/config.env
    python3 liquidate_positions_market.py --config_file /path/to/config.env
"""

import sys
import time

from alpaca.trading.enums import QueryOrderStatus

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_script_symbols,
)
from MachineTrader.helpers.alpacasdk import AlpacAPI


# --------- Create the SDK clients --------

parser = create_script_arg_parser(description="Liquidate positions using market orders.")
parser.add_argument("symbols", nargs="*")
add_config_file_argument(parser)
args = parse_script_arguments(parser)
symbols = resolve_script_symbols(args.symbols, args.env_file, cli_symbol_file=args.symbol_file_name)

alpaca_sdk = AlpacAPI()
alpaca_sdk.create_trade_clients(env_file=args.env_file)
alpaca_sdk.configure_script_blotter(args.env_file)

# Create the SDK trading client
trading_client = alpaca_sdk.get_trading_client()


# --------- Get the trading parameters from the command line arguments --------

# Get the symbols from the command line arguments
if not symbols:
    print("No symbols provided. Liquidating all positions.")


# --------- Get all the open positions and their symbols --------

# Get all the open positions, then filter for the specified symbols
all_positions = trading_client.get_all_positions()
positions = []
if symbols:
    positions = [pos for pos in all_positions if pos.symbol in symbols]
else:
    positions = all_positions

# Get the symbols from the positions
symbols = [pos.symbol for pos in positions]


# --------- Liquidate all the positions --------

if symbols:
    try:
        print(f"Liquidating all positions for symbols: {', '.join(symbols)}\n")
        
        # Close the positions for each symbol using close_position method
        for symbol in symbols:
            try:
                print(f"Closing the positions for {symbol}...")
                response = trading_client.close_position(symbol)
                print(f"Successfully initiated close for {symbol}")

            except Exception as e:
                print(f"Couldn't close the position for {symbol} or error: {e}")
                alpaca_sdk.record_script_trade_event("error", {"symbol": symbol, "error": str(e)})
                print(f"Cancelling all limit orders for {symbol}")
                from alpaca.trading.requests import GetOrdersRequest
                # Get all open orders for the symbol
                orders = trading_client.get_orders(
                    filter=GetOrdersRequest(
                        status=QueryOrderStatus.OPEN,
                        symbols=[symbol]
                    )
                )
                for order in orders:
                    if order.type == "limit":
                        print(f"Cancelling limit order {order.id} for {symbol}")
                        trading_client.cancel_order_by_id(order.id)
                        alpaca_sdk.record_script_trade_event("cancel_request", order.model_dump())
                print(f"Closing the positions again for {symbol}...")
                response = trading_client.close_position(symbol)
            alpaca_sdk.record_script_trade_event("submission", response.model_dump())
        
        print("\nWaiting 2 seconds for positions to close...")
        time.sleep(2)
        
        # Check remaining positions for the specified symbols
        all_positions = trading_client.get_all_positions()
        remaining_symbols = []
        for position in all_positions:
            if position.symbol in symbols:
                remaining_symbols.append(position.symbol)
        if not remaining_symbols:
            print(f"All the positions closed successfully for symbols: {', '.join(symbols)}")
        else:
            print(f"There are still open positions for: {', '.join(remaining_symbols)}")
            
    except Exception as e:
        alpaca_sdk.record_script_trade_event("error", {"error": str(e)})
        print(f"Error while liquidating positions: {e}")
        sys.exit(1)

# Close all the positions for all the symbols and also cancel all the open orders
# This will probably never run because if there are no symbols, that means there are no positions
elif positions:
    try:
        print(f"Liquidating all positions for all symbols\n")
        responses = trading_client.close_all_positions(cancel_orders=True)
        for response in responses:
            alpaca_sdk.record_script_trade_event("submission", response.model_dump())
        print("Waiting 2 seconds for positions to close...")
        time.sleep(2)
        # Get all remaining positions
        position_broker = trading_client.get_all_positions()
        if not position_broker:
            print("All the positions for all symbols closed successfully.")
        else:
            print(f"There are still {len(position_broker)} open positions.")
    except Exception as e:
        alpaca_sdk.record_script_trade_event("error", {"error": str(e)})
        print(f"No position found for any symbols or error: {e}")
        sys.exit(1)

