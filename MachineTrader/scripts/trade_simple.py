"""Run a simple scheduled Alpaca trading example for one symbol.

Every ten seconds during the script's 04:00-20:00 New York window, compare
the latest bar close with VWAP and potentially submit a limit order.
This can trade repeatedly in the configured account; verify the account and
settings before running. Submissions and errors are appended to
LOG_DIR/blotter_YYYYMMDD.csv. Ctrl+C stops the loop.

The symbol and quantity can come from the CLI or configuration; --shares
overrides the configured quantity. --feed overrides DATA_FEED, default IEX.

Example::

    python3 trade_simple.py SPY --shares 1 --config_file /path/to/config.env
"""

import time
from datetime import datetime

import schedule
import pytz
from alpaca.data.requests import StockLatestBarRequest, StockLatestQuoteRequest
from alpaca.trading.enums import OrderSide

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_script_quantities,
    resolve_script_symbol,
)
from MachineTrader.helpers.alpacasdk import AlpacAPI
from MachineTrader.helpers.market_data import add_feed_argument, quote_prices, require_positive_price, resolve_data_feed, resolve_iex_data_credentials, stop_on_market_data_error

parser = create_script_arg_parser(description="Trade a single stock.")
parser.add_argument("symbol", nargs="?")
parser.add_argument("--shares", type=float, default=None)
add_config_file_argument(parser)
add_feed_argument(parser)
args = parse_script_arguments(parser)
data_feed = resolve_data_feed(args.feed, args.env_file)
data_credentials = resolve_iex_data_credentials(data_feed, args.env_file)
symbol = resolve_script_symbol(args.symbol, args.env_file, cli_symbol_file=args.symbol_file_name)
if not symbol:
    raise ValueError("Provide a symbol or configure SYMBOL_FILE_NAME or STRATEGY_SYMBOLS.")
quantities = resolve_script_quantities(
    [symbol], args.env_file,
    cli_quantities={symbol: args.shares} if args.shares is not None else None,
    cli_symbol_file=args.symbol_file_name,
)
qty = quantities.get(symbol, 1)
if qty <= 0:
    raise ValueError(f"Order quantity for {symbol} must be positive.")

alpaca_sdk = AlpacAPI()
alpaca_sdk.create_trade_clients(env_file=args.env_file)
alpaca_sdk.configure_script_blotter(args.env_file)
data_client = alpaca_sdk.create_data_client(env_file=args.env_file, credentials=data_credentials)
trading_client = alpaca_sdk.get_trading_client()
# Define the request parameters for live stock prices
params = {"symbols": symbol, "feed": data_feed.value}


# Define the trading function
def fetch_and_trade():
    try:
        print("Running trading script...")

        ny_timezone = pytz.timezone("America/New_York")
        current_time = datetime.now(ny_timezone)
        if current_time.hour < 4 or current_time.hour >= 20:
            print("Current time is outside of trading hours. Exiting script.")
            return

        print("Date and time: ", current_time.strftime("%Y-%m-%d %H:%M:%S"))

        bar_request = StockLatestBarRequest(symbol_or_symbols=symbol, feed=data_feed)
        with stop_on_market_data_error(f"latest bar for {symbol}"):
            bar_data = data_client.get_stock_latest_bar(bar_request)
            bar = bar_data[symbol].model_dump()
            close_price = require_positive_price(bar["close"], f"close price for {symbol}")
            vwap = require_positive_price(bar["vwap"], f"VWAP for {symbol}")
            for field in ("open", "high", "low", "volume"):
                if bar[field] is None:
                    raise ValueError(f"Missing {field} in latest bar for {symbol}")
        print(f"Last close price: {close_price}, VWAP: {vwap}")
        print(f"Open: {bar['open']}, High: {bar['high']}, Low: {bar['low']}, Close: {bar['close']}, Volume: {bar['volume']}, VWAP: {bar['vwap']}")

        quote_request = StockLatestQuoteRequest(symbol_or_symbols=symbol, feed=data_feed)
        with stop_on_market_data_error(f"latest quote for {symbol}"):
            quote_data = data_client.get_stock_latest_quote(quote_request)
            ask, bid = quote_prices(quote_data[symbol], symbol)
            spread = int((ask - bid) * 1000)
        spreadlimit = 61

        signal = "Buy" if close_price > vwap else "Sell"
        vol_signal = "trade"

        print(f"Ask: {ask}, Bid: {bid}, Spread: {spread}")
        print(f"Signal: {signal}, Volume Signal: {vol_signal}, Spread: {spread}")

        if signal == "Buy" and spread < spreadlimit:
            order = alpaca_sdk.submit_order(
                symbol=symbol,
                shares_per_trade=qty,
                side=OrderSide.BUY,
                type="limit",
                limit_price=ask,
            )
            print(f"Order placed at {ask}: {order.client_order_id}")
        elif signal == "Sell" and spread < spreadlimit:
            order = alpaca_sdk.submit_order(
                symbol=symbol,
                shares_per_trade=qty,
                side=OrderSide.SELL,
                type="limit",
                limit_price=bid,
            )
            print(f"Order placed at {bid}: {order.client_order_id}")
    except Exception as e:
        print(f"Error in fetch_and_trade: {e}")
        raise

# schedule.every(1).minutes.do(fetch_and_trade)
schedule.every(10).seconds.do(fetch_and_trade)

while True:
    try:
        schedule.run_pending()
        time.sleep(1)  # Prevent CPU overload
    except Exception as e:
        print(f"Loop error: {e}")  # Log loop errors
        raise


