"""
This is a script for running trading strategies using the Alpaca API.
It first creates a strategy object, which is an instance of the CreateStrategy class, and then it subscribes to the bar data stream via the proxy server.
It passes the bar data to the strategy object via the AlpacaSDK.stream_bars method.

Strategy trades a single stock using the streaming real-time stock price bars from the proxy server - not directly the Alpaca API.
The strategy is based on the Z-score, equal to the difference between the stock's price minus its Moving Average Price (EMA), divided by the volatility.

    Z-score = (price - EMA) / volatility

The strategy uses streaming bar prices and streaming confirms via the proxy server.

The strategy either takes profit if the unrealized P&L is above a certain threshold, or it executes the contrarian rule based on the Z-score.

The strategy uses the contrarian rule based on the Bollinger Bands concept, where the Z-score indicates if the stock is cheap or rich (expensive).

The script can submit trades to the configured account. It currently imports
CreateStrategy from MachineTrader and Bar from TechIndic; these imports are
not available in the current project setup. Resolve them before running it.

Examples after resolving the dependencies:

    python3 run_strat.py SPY --config_file /path/to/config.env

    python3 run_strat.py AAPL --shares 5 --type limit --alpha 0.2 \
        --vol_floor 0.05 --thresholdz 1.5 --take_profit 15.0 --delay 2.0 \
        --strategy trade_zscore --config_file /path/to/config.env

The num_shares parameter specifies the number of shares for each trade.

The type parameter specifies the order type, either "market" or "limit".

The alpha parameter is the EMA decay parameter (0 < alpha <= 1).
It's used to calculate the Exponential Moving Average (EMA) of the stock price.
Larger alpha values apply more weight to past prices, with more smoothing, and a slower response to new prices.
Smaller alpha values provide less smoothing and a faster response to new prices.

The vol_floor is the minimum value of the dollar volatility used in the Z-score calculations.
This prevents division by very small numbers when the price volatility is low.
Typical values range from 0.01 to 0.2 depending on the asset and the time horizon.

The thresholdz parameter serves two purposes:
1. It adjusts the limit price for limit orders.
2. It serves as the threshold for the Z-score.

The thresholdz parameter is used to determine the limit price, compared to the ask or bid price.
The limit price adjustment pa is equal to the thresholdz parameter times the volatility.
For example, if the thresholdz is 2.0 and the volatility is $0.1, then the price adjustment pa is $0.2.
If the ask price is $100, then the limit buy price is set to $99.8.
If the bid price is $99, then the limit sell price is set to $99.2.
The subsequent limit order prices are spread apart by the price adjustment pa, to avoid submitting multiple limit orders at the same price.
If another limit order is submitted, then its price is set based on the previous limit order price and the thresholdz parameter.
For example, the next limit buy price after $99.8 would be set to $99.6.
This is to avoid submitting multiple limit orders at the same price.

The thresholdz serves as the threshold level for the Z-score.
If the Z-score is between -thresholdz and thresholdz, then the strategy does not trade.
If the Z-score is below -thresholdz, then it buys the stock.
If the Z-score is above +thresholdz, then it sells the stock.
It submits either limit or market orders when the Z-score is above +thresholdz or below -thresholdz.

The profit_factor is used to determine the take profit level for the strategy.
It is a multiplier applied to the average cost basis of the position.
For example, if the profit_factor is 2.0 and the average cost basis is $100, then the take profit level is set to $102.

The delay parameter specifies the number of seconds to wait before submitting trade orders.
This delay allows for better timing control and can help avoid rapid-fire trading.
For example, if the delay is 5.0, then the strategy will wait 5 seconds before submitting each trade order.
A delay of 0.0 means no delay (immediate order submission).

NOTE:
This script is only for illustration purposes, and not a real trading strategy.
This is only an illustration how to use the streaming real-time data from the proxy server.
"""

import asyncio
from zoneinfo import ZoneInfo

from MachineTrader.helpers.parse_args import (
    ScriptRawDescriptionHelpFormatter,
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_script_quantities,
    resolve_script_symbol,
)
from MachineTrader import CreateStrategy
from MachineTrader.helpers.alpacasdk import AlpacAPI as AlpacaSDK
from MachineTrader.helpers.market_data import MarketDataError
from TechIndic import Bar


# --------- Get the trading parameters from the command line arguments --------

# Define a function to parse command line arguments
def parse_arguments():
    parser = create_script_arg_parser(
        description='Bollinger Bands trading strategy using Alpaca API',
        formatter_class=ScriptRawDescriptionHelpFormatter,
        epilog="""
Examples:
  python3 run_strat.py SPY --shares 1 --type limit --alpha 0.3 --config_file /path/to/config.env
  python3 run_strat.py AAPL --shares 10 --thresholdz 2.0 --delay 5.0 --config_file /path/to/config.env
        """
    )
    
    # Required arguments
    parser.add_argument('symbol', nargs='?', help='Stock symbol to trade (e.g., SPY, AAPL)')
    add_config_file_argument(parser, default="/Users/jerzy/Develop/Python/.env")
    
    # Optional arguments with defaults
    parser.add_argument('--shares', type=float, default=None,
                       help='Number of shares per trade (default: 1.0)')
    parser.add_argument('--type', choices=['market', 'limit'], default='limit',
                       help='Order type: market or limit (default: limit)')
    parser.add_argument('--alpha', type=float, default=0.1,
                       help='EMA decay factor 0 < alpha <= 1 (default: 0.1) - larger values produce smoother EMA')
    parser.add_argument('--vol_floor', type=float, default=0.1,
                       help='Minimum volatility floor (default: 0.1)')
    parser.add_argument('--thresholdz', type=float, default=2.0,
                       help='The Z-score threshold (default: 2.0) - trade if the Z-score exceeds the threshold')
    parser.add_argument('--take_profit', type=float, default=20.0,
                       help='Take profit factor (default: 20.0) - Take profit if the unrealized PnL exceeds the factor times the volatility')
    parser.add_argument('--delay', type=float, default=0.0,
                       help='Delay the trade order submission in seconds (default: 0.0) - to avoid different strategies from submitting at the same time')
    parser.add_argument('--strategy', default='trade_zscore',
                       help='Name of the trading strategy function (default: trade_zscore)')

    return parse_script_arguments(parser)

# end parse_arguments


# Parse the arguments
args = parse_arguments()

symbol = resolve_script_symbol(args.symbol, args.env_file, cli_symbol_file=args.symbol_file_name)
if not symbol:
    symbol = input("Enter symbol: ").strip().upper()
quantities = resolve_script_quantities(
    [symbol], args.env_file,
    cli_quantities={symbol: args.shares} if args.shares is not None else None,
    cli_symbol_file=args.symbol_file_name,
)
shares_per_trade = quantities.get(symbol, 1.0)
if shares_per_trade <= 0:
    raise ValueError(f"Order quantity for {symbol} must be positive.")
type = args.type
alpha = args.alpha
vol_floor = args.vol_floor
thresholdz = args.thresholdz
profit_factor = args.take_profit
delay = args.delay
strategy_function = args.strategy

print(f"Trading parameters: symbol={symbol}, type={type}, shares_per_trade={shares_per_trade}, alpha={alpha}, thresholdz={thresholdz}, vol_floor={vol_floor}, profit_factor={profit_factor}, delay={delay}, strategy_function={strategy_function}\n")


# --------- Initialize the CreateStrategy instance (will be created after getting parameters) --------

# Define the timezone for date/time operations
timezone = ZoneInfo("America/New_York")

# Initialize the CreateStrategy instance with all state variables
# The strategy name, MovAvg, and SDK clients will be created automatically
strategy = CreateStrategy(
    symbol=symbol,
    shares_per_trade=shares_per_trade,
    timezone=timezone,
    type=type,
    alpha=alpha,
    vol_floor=vol_floor,
    thresholdz=thresholdz,
    profit_factor=profit_factor,
    delay=delay,
    strategy_function=strategy_function,
    env_file=args.env_file
)


# --------- Run the WebSocket to handle trade updates and confirmations, and exceptions and Ctrl-C interrupt --------
# --------- Run the data WebSocket stream --------

# Define the main function to run the WebSockets
async def main():

    try:
        # Subscribe to the trade updates and confirms, and handle them using handle_trade_update()
        strategy.alpaca_sdk.get_confirm_stream().subscribe_trade_updates(strategy.handle_trade_update)
        # Run both WebSocket streams concurrently
        print("\nStarting the data WebSocket connection...")
        print("\nStarting the trade updates and confirmations WebSocket connection...")
        await asyncio.gather(
            AlpacaSDK.stream_bars(symbol, strategy, stop_on_error=True),
            strategy.alpaca_sdk.get_confirm_stream()._run_forever()
        )
    except MarketDataError:
        raise
    except Exception as e:
        pass  # Handle exceptions here if needed
        # print(f"WebSocket error: {e}")
    finally:
        print("\nClosing the trade updates and confirmations WebSocket connection...")
        try:
            # await data_client.close()
            await strategy.alpaca_sdk.get_confirm_stream().close()
        except:
            pass  # Ignore errors when closing


# Check whether the script is being run directly or is imported as a module
if __name__ == "__main__":
    # Perform simplified event loop handling
    try:
        asyncio.run(main())
    except MarketDataError as e:
        raise SystemExit(str(e)) from e
    except RuntimeError as e:
        if "Cannot be called from a running event loop" in str(e):
            print("Running in existing event loop/Users/jerzy/Develop/Python/.environment...")
            # Create a task in the existing loop
            loop = asyncio.get_event_loop()
            task = loop.create_task(main())
            # You might need to await this task manually in Jupyter
        else:
            # Suppress traceback for other RuntimeErrors
            print(f"Runtime error: {str(e)}")
    except KeyboardInterrupt:
        print("\nProgram interrupted by user")
    except Exception as e:
        # Suppress full traceback, just show error message
        print(f"Error occurred: {str(e)}")

