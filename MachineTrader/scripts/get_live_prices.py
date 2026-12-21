"""Print the latest Alpaca quotes or trades for selected symbols.

The --config_file option is required. Symbols come from the CLI, a CLI symbol
CSV, or the config file. --type selects quote (default) or trade. --feed
overrides DATA_FEED; the default is IEX.
Prices are printed as returned, including invalid or missing values; they are
not validated for trading. One latest bar per symbol is appended to
LOG_DIR/prices_live__YYYYMMDD.csv with its symbol and bar timestamp. The CSV
contains bars, not the displayed quotes or trades. The date is New York time.
The Type column records the selected quote or trade mode; older rows have a
blank Type because their mode was not recorded.

Examples::

    python3 get_live_prices.py SPY NVDA --config_file /path/to/config.env
    python3 get_live_prices.py --config_file /path/to/config.env
    python3 get_live_prices.py SPY --type trade --feed iex --config_file /path/to/config.env
"""

from pathlib import Path

from MachineTrader.helpers.parse_args import (
    parse_script_arguments,
    resolve_script_symbols,
)
from MachineTrader.helpers.alpacasdk import AlpacAPI
from MachineTrader.helpers.auth import AccountAuth
from MachineTrader.helpers.file_handlers import append_live_price_bars
from MachineTrader.helpers.market_data import (
    add_feed_argument,
    fetch_latest_stock_bars,
    fetch_latest_stock_quotes,
    fetch_latest_stock_trades,
    resolve_data_feed,
    resolve_iex_data_credentials,
    stop_on_market_data_error,
)
from MachineTrader.helpers.parse_args import create_common_driver_arg_parser as _create_common_driver_arg_parser


# --------- Create the SDK clients --------

DEFAULT_ENV_FILE = Path("/Users/jerzy/Develop/trading/config/.env_proxy")


def main():
    parser = _create_common_driver_arg_parser(
        description="Get latest stock prices from Alpaca",
        symbols_help="Symbols to request. If omitted, uses SYMBOL_FILE_NAME or STRATEGY_SYMBOLS from the config file.",
        limit_spread_help="Unused in get_live_prices.py.",
        eod_flatten_help="Unused in get_live_prices.py.",
        message_file_help="Unused in get_live_prices.py.",
        config_file_option=True,
        require_config_file=True,
    )
    parser.set_defaults(env_file=str(DEFAULT_ENV_FILE))
    parser.add_argument(
        "--type",
        choices=["quote", "trade"],
        default="quote",
        help="Price type: latest quote or latest trade.",
    )
    add_feed_argument(parser)
    args = parse_script_arguments(parser)
    env_file_path = str(args.env_file or "").strip() or str(DEFAULT_ENV_FILE)

    symbols = resolve_script_symbols(args.symbols, env_file_path, cli_symbol_file=args.symbol_file_name)
    if not symbols:
        raise ValueError(
            "No symbols provided. Supply symbols as CLI arguments or set SYMBOL_FILE_NAME or STRATEGY_SYMBOLS in the config file. "
            "Example: python3 get_live_prices.py SPY NVDA"
        )
    data_feed = resolve_data_feed(args.feed, env_file_path)
    data_credentials = resolve_iex_data_credentials(data_feed, env_file_path)

    if data_credentials is None:
        auth = AccountAuth(env_file=env_file_path)
        auth.resolve_data_credentials()

    alpaca_sdk = AlpacAPI()
    data_client = alpaca_sdk.create_data_client(credentials=data_credentials)

# For options:
# quotes_request = OptionLatestQuotesRequest(symbols=["AAPL240719C00150000"], feed=DataFeed.OPRA)  # Use OPRA for options
# latest_prices = client.get_latest_option_quotes(quotes_request)


    if args.type == "quote":
        print(f"Latest quote prices")
        with stop_on_market_data_error("latest quotes"):
            quotes = fetch_latest_stock_quotes(data_client, symbols, data_feed)
        for symbol, (ask_price, bid_price) in quotes.items():
            print(f"{symbol}: Ask = {ask_price}, Bid = {bid_price}")
    elif args.type == "trade":
        print(f"Latest trade prices")
        with stop_on_market_data_error("latest trades"):
            trades = fetch_latest_stock_trades(data_client, symbols, data_feed)
        for symbol, (trade_price, trade_size) in trades.items():
            print(f"Latest trade price for {symbol}: Price = {trade_price}, Size = {trade_size}")

    with stop_on_market_data_error("latest bars"):
        bars = fetch_latest_stock_bars(data_client, symbols, data_feed)
    output_path = append_live_price_bars(env_file_path, bars, price_type=args.type)
    print(f"Latest bars saved to {output_path}")
    print("Finished getting live prices")


if __name__ == "__main__":
    main()


''' 

### Alternative method of downloading live prices using requests and the Alpaca endpoint.

import requests
# Define the request parameters for live stock prices
headers = {
    "APCA-API-KEY-ID": DATA_KEY,
    "APCA-API-SECRET-KEY": DATA_SECRET
}
params = {"symbols": symbol, "feed": data_feed.value}
# Submit the request to get the latest bid/ask prices
response = requests.get(
    "https://data.alpaca.markets/v2/stocks/quotes/latest", 
    headers = headers, 
    params = params)
json_data = response.json()
ask_price = json_data["quotes"][symbol]["ap"]
bid_price = json_data["quotes"][symbol]["bp"]
print(f"Endpoint latest quotes for {symbol}: Ask = {ask_price}, Bid = {bid_price}")


### Get the latest OHLCV bar of prices
response = requests.get(
    "https://data.alpaca.markets/v2/stocks/bars/latest",
    headers=headers,
    params=params
)
bar_data = response.json()
bar_data = bar_data["bars"][symbol]
print(f"Latest price bar for {symbol}: {bar_data}")
# Example: print open, high, low, close, volume
print(f"Open: {bar_data['o']}, High: {bar_data['h']}, Low: {bar_data['l']}, Close: {bar_data['c']}, Volume: {bar_data['v']}, VWAP: {bar_data['vw']}")

'''