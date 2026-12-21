"""Submit one Alpaca order and stream its confirmations.

This submits an actual order to the configured account; verify the account
before running. For limit orders, delta is subtracted from the ask for buys
or added to the bid for sells. Missing arguments may trigger prompts.
Symbols and quantities can also come from the symbol CSV or config.
--feed overrides DATA_FEED; the default is IEX. Submits and confirmations
are recorded in the daily blotter under the resolved log directory.

Examples::

    python3 submit_order.py SPY limit buy 1 0.5 --config_file /path/to/config.env
    python3 submit_order.py SPY --order-type market --side sell --shares 1 --delta 0 --config_file /path/to/config.env
"""

import asyncio
import os
import sys
from datetime import datetime
from uuid import uuid4

from alpaca.data.requests import StockLatestQuoteRequest
from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest
from alpaca.trading.enums import OrderSide, TimeInForce

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    resolve_log_dir,
    resolve_script_quantities,
    resolve_script_symbol,
)
from MachineTrader.helpers.alpacasdk import AlpacAPI
from MachineTrader.helpers.confirmation_stream import submit_order_with_confirmations
from MachineTrader.helpers.file_handlers import NY_TZ
from MachineTrader import GetArgs
from MachineTrader.helpers.market_data import (
    MarketDataError, add_feed_argument, market_data_errors, require_positive_price,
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
    parser.add_argument("symbol", nargs="?", help="Ticker symbol, e.g. SPY")
    parser.add_argument("order_type", nargs="?", help="Order type: market or limit")
    parser.add_argument("side", nargs="?", help="Order side: buy or sell")
    parser.add_argument("shares", nargs="?", type=float, help="Quantity to trade")
    parser.add_argument("delta", nargs="?", type=float, help="Limit price adjustment")
    parser.add_argument("--order-type", dest="order_type_option", choices=("market", "limit"))
    parser.add_argument("--side", dest="side_option", choices=("buy", "sell"))
    parser.add_argument("--shares", dest="shares_option", type=float)
    parser.add_argument("--delta", dest="delta_option", type=float)
    add_config_file_argument(parser)
    add_feed_argument(parser)
    return args_handler.parse_custom(parser)


# Get the environment file argument first (needed before creating clients)
temp_args = parse_arguments()
env_file = temp_args.env_file
data_feed = resolve_data_feed(temp_args.feed, env_file)
data_credentials = resolve_iex_data_credentials(data_feed, env_file)

args = temp_args
symbol = resolve_script_symbol(args.symbol, env_file, cli_symbol_file=args.symbol_file_name)
if not symbol:
    symbol = input("Enter symbol: ").strip().upper()
order_type = (args.order_type_option or args.order_type or input("Enter order type (market/limit): ")).strip().lower()
side_input = (args.side_option or args.side or input("Enter side (buy/sell): ")).strip().lower()
cli_shares = args.shares_option if args.shares_option is not None else args.shares
quantities = resolve_script_quantities(
    [symbol], env_file,
    cli_quantities={symbol: cli_shares} if cli_shares is not None else None,
    cli_symbol_file=args.symbol_file_name,
)
if symbol in quantities:
    shares_per_trade = quantities[symbol]
else:
    shares_input = input("Enter number of shares to trade (default 1): ").strip()
    shares_per_trade = float(shares_input) if shares_input else 1
cli_delta = args.delta_option if args.delta_option is not None else args.delta
if cli_delta is None:
    delta_input = input("Enter price adjustment (default 0.5): ").strip()
    delta = float(delta_input) if delta_input else 0.5
else:
    delta = cli_delta
if shares_per_trade <= 0:
    raise ValueError(f"Order quantity for {symbol} must be positive.")

# Create AlpacaSDK instance and initialize clients
alpaca_sdk = AlpacAPI()
trading_client, confirm_stream = alpaca_sdk.create_trade_clients(env_file=env_file)
data_client = alpaca_sdk.create_data_client(env_file=env_file, credentials=data_credentials)

# Convert side_input to OrderSide
if side_input == "buy":
    side = OrderSide.BUY
elif side_input == "sell":
    side = OrderSide.SELL
else:
    raise ValueError("Side must be 'buy' or 'sell'")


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

# For limit orders, derive price from latest bid/ask adjusted by delta.

client_order_id = f"submit_{uuid4().hex}"

# Define the order parameters based on the order type
if order_type == "market":
    # Submit market order
    order_params = MarketOrderRequest(
        symbol = symbol,
        qty = shares_to_trade,
        side = side,
        type = order_type,
        client_order_id = client_order_id,
        time_in_force = TimeInForce.DAY
    ) # end order_params
    print(f"Preparing a {order_type} {side} order for {shares_to_trade} shares of {symbol}")
elif order_type == "limit":
    # Get the limit order price based on the latest bid/ask prices
    # Create the request parameters for live stock prices - SIP for comprehensive data, or IEX for free data.
    quote_params = StockLatestQuoteRequest(symbol_or_symbols=symbol, feed=data_feed)
    # Get the latest bid/ask price quotes - as a dictionary
    try:
        with market_data_errors(f"latest quote for {symbol}"):
            latest_quotes = data_client.get_stock_latest_quote(quote_params)
            price_quotes = latest_quotes[symbol]
            if side == OrderSide.BUY:
                reference_price = require_positive_price(price_quotes.ask_price, f"ask price for {symbol}")
            else:
                reference_price = require_positive_price(price_quotes.bid_price, f"bid price for {symbol}")
    except MarketDataError as exc:
        alpaca_sdk.record_script_trade_event(
            "error", {"timestamp": datetime.now(NY_TZ).isoformat(), "symbol": symbol, "side": side,
                      "id": None, "client_order_id": None, "error": str(exc)},
        )
        raise SystemExit(str(exc)) from exc
    print(f"Latest quotes for {symbol}: Ask = {getattr(price_quotes, 'ask_price', None)}, Bid = {getattr(price_quotes, 'bid_price', None)}")
    if side == OrderSide.BUY:
        # Submit a limit order to buy at the current ask price minus a small adjustment
        limit_price = round(reference_price - delta, 2)
    elif side == OrderSide.SELL:
        # Submit a limit order to sell at the current bid price plus a small adjustment
        limit_price = round(reference_price + delta, 2)
    # Define the limit order parameters
    order_params = LimitOrderRequest(
        symbol = symbol,
        qty = shares_to_trade,
        side = side,
        type = order_type,
        client_order_id = client_order_id,
        limit_price = limit_price,
        extended_hours = True,
        time_in_force = TimeInForce.DAY
    ) # end order_params
    print(f"Preparing a {order_type} {side} order for {shares_to_trade} shares of {symbol} at {limit_price}")
else:
    raise ValueError("Order type must be 'market' or 'limit'")


try:
    asyncio.run(submit_order_with_confirmations(
        trading_client, order_params, env_file=env_file, record_event=alpaca_sdk.record_script_trade_event,
    ))
except RuntimeError as exc:
    raise SystemExit(str(exc)) from exc
