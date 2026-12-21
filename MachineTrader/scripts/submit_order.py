"""Submit one Alpaca order and stream its confirmations.

This submits an actual order to the configured account; verify the account
before running. For limit orders, delta is subtracted from the ask for buys
or added to the bid for sells. --price supplies an explicit limit price,
implying a limit order and bypassing the quote and delta. Missing arguments may trigger prompts.
Symbols and quantities can also come from the symbol CSV or config.
--feed overrides DATA_FEED; the default is IEX. Submits and confirmations
are recorded in the daily blotter under the resolved log directory.

For options, --shares is a whole number of contracts. --price sets a limit
price per underlying share; without it the option order is a market order.
--position-intent selects buy_to_open (open/increase a long), sell_to_close
(reduce/close a long), sell_to_open (open/increase a short), or buy_to_close
(reduce/close a short). The intent must match --side and applies to calls and puts.
The broker validates positions and account permissions.

Examples::

Sell market order:
    python3 submit_order.py SPY --order-type market --side sell --shares 1 --config_file /path/to/config.env
Sell limit order with price spread:
    python3 submit_order.py SPY limit sell 1 0.5 --config_file /path/to/config.env
Buy limit order with limit price:
    python3 submit_order.py SPY --side buy --shares 1 --price 730.5 --config_file /path/to/config.env

Buy one call with a limit price:
    python3 submit_order.py SPY --order-type option --side buy --shares 1 --option-type call --strike 730 --expiration 2027-01-15 --position-intent buy_to_open --price 2.5 --config_file /path/to/config.env

"""

import asyncio
import os
import sys
from datetime import datetime
from uuid import uuid4

from MachineTrader.helpers.parse_args import (
    add_submit_order_arguments,
    create_script_arg_parser,
    resolve_log_dir,
    resolve_submit_order_inputs,
)
from MachineTrader.helpers.alpacasdk import AlpacAPI
from MachineTrader.helpers.broker_orders import (
    build_submit_order_request, compute_limit_price, parse_submit_order_side, prepare_option_submit_order,
)
from MachineTrader.helpers.confirmation_stream import submit_order_with_confirmations
from MachineTrader.helpers.file_handlers import NY_TZ
from MachineTrader import GetArgs
from MachineTrader.helpers.market_data import (
    MarketDataError, add_feed_argument, fetch_order_reference_quote,
    resolve_data_feed, resolve_iex_data_credentials,
)


# --------- Create the SDK clients --------

# --------- Get the trading parameters from the command line arguments --------

# Supports automated CLI usage and interactive prompts for manual execution.


def parse_arguments():
    """Parse optional order arguments; fall back to prompts when incomplete."""
    args_handler = GetArgs()
    parser = create_script_arg_parser(
        description="Submit one trade order and fetch order confirmation.",
    )
    add_submit_order_arguments(parser, adjustment_name="delta")
    add_feed_argument(parser)
    return args_handler.parse_custom(parser)


# Get the environment file argument first (needed before creating clients)
temp_args = parse_arguments()
env_file = temp_args.env_file
args = temp_args
symbol, order_type, side_input, shares_per_trade, delta = resolve_submit_order_inputs(args, adjustment_name="delta")
data_feed = resolve_data_feed(temp_args.feed, env_file) if temp_args.price is None and order_type != "option" else None
data_credentials = resolve_iex_data_credentials(data_feed, env_file) if data_feed is not None else None

# Create AlpacaSDK instance and initialize clients
alpaca_sdk = AlpacAPI()
trading_client, confirm_stream = alpaca_sdk.create_trade_clients(env_file=env_file)
data_client = (
    alpaca_sdk.create_data_client(env_file=env_file, credentials=data_credentials)
    if data_feed is not None else None
)

# Convert side_input to OrderSide
side = parse_submit_order_side(side_input)


if order_type == "option":
    shares_to_trade = shares_per_trade
else:
    shares_available, shares_to_trade = alpaca_sdk.get_shares_to_trade(symbol, shares_per_trade, side)
    print(f"Available shares for {symbol}: {shares_available}")
    print(f"Shares to submit for {symbol}: {shares_to_trade}")
    if shares_to_trade <= 0:
        print(f"No shares can be submitted for {symbol} with side={side}. Exiting.")
        sys.exit(1)

# symbol = "SPY"
# order_type = "market"
# order_type = "limit"
# side = OrderSide.BUY  # Set to BUY or SELL as needed
# side = OrderSide.SELL
# Adjustment to the limit price to make it below the ask or above the bid
# delta = 0.5



# --------- Create the file names --------

dir_name = resolve_log_dir(config_file=env_file, default=os.getenv("LOG_DIR") or os.getenv("DATA_DIR_NAME"))
alpaca_sdk.configure_script_blotter(env_file, log_dir=dir_name)


# --------- Define the order parameters --------

# For limit orders, use the explicit price or derive it from a quote and delta.

client_order_id = f"submit_{uuid4().hex}"

# Define the order parameters based on the order type
if order_type == "option":
    contract, order_params = prepare_option_submit_order(
        trading_client, args, symbol, shares_to_trade, side, client_order_id=client_order_id,
    )
    symbol = contract.symbol
    price_text = f" at {args.price}" if args.price is not None else ""
    print(f"Preparing {args.position_intent} {order_params.type.value} order for {shares_to_trade:g} contracts of {symbol}{price_text}")
elif order_type == "market":
    # Submit market order
    order_params = build_submit_order_request(
        symbol, shares_to_trade, side, order_type, client_order_id=client_order_id,
    )
    print(f"Preparing a {order_type} {side} order for {shares_to_trade} shares of {symbol}")
elif order_type == "limit":
    if args.price is not None:
        limit_price = args.price
    else:
        if data_client is None or data_feed is None or delta is None:
            raise RuntimeError("Market data and price adjustment are required without an explicit limit price")
        try:
            price_quotes, reference_price = fetch_order_reference_quote(data_client, symbol, data_feed, side)
        except MarketDataError as exc:
            alpaca_sdk.record_script_trade_event(
                "error", {"timestamp": datetime.now(NY_TZ).isoformat(), "symbol": symbol, "side": side,
                          "id": None, "client_order_id": None, "error": str(exc)},
            )
            raise SystemExit(str(exc)) from exc
        print(f"Latest quotes for {symbol}: Ask = {getattr(price_quotes, 'ask_price', None)}, Bid = {getattr(price_quotes, 'bid_price', None)}")
        limit_price = compute_limit_price(side, reference_price, volatility=1.0, limit_spread=delta)
    # Define the limit order parameters
    order_params = build_submit_order_request(
        symbol, shares_to_trade, side, order_type, limit_price=limit_price, client_order_id=client_order_id,
    )
    print(f"Preparing a {order_type} {side} order for {shares_to_trade} shares of {symbol} at {limit_price}")
else:
    raise ValueError("Order type must be 'market', 'limit', or 'option'")


try:
    asyncio.run(submit_order_with_confirmations(
        trading_client, order_params, env_file=env_file, record_event=alpaca_sdk.record_script_trade_event,
    ))
except RuntimeError as exc:
    raise SystemExit(str(exc)) from exc
