"""Example trade-update callback for a previously submitted Alpaca order.

The callback matches updates against a ``response`` order and appends them
to the daily blotter in LOG_DIR. This is not currently a standalone listener:
``response`` is not initialized and ``asyncio`` is not imported. Integrate
those dependencies before using the example with an account.

Intended invocation after integration::

    python3 stream_confirmations.py --config_file /path/to/config.env
"""

import os
from datetime import datetime
from zoneinfo import ZoneInfo

from alpaca.trading.stream import TradingStream

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_log_dir,
)
from MachineTrader.helpers.alpacasdk import AlpacAPI
from MachineTrader.helpers.file_handlers import (
    append_script_trade_blotter_row,
    refresh_order_daily_file_names,
)

parser = create_script_arg_parser(description="Stream trade confirmations.")
add_config_file_argument(parser)
args = parse_script_arguments(parser)


# --------- Create the SDK clients --------

alpaca_sdk = AlpacAPI()
alpaca_sdk.create_trade_clients(env_file=args.env_file)

# Create the SDK confirm trading update client
confirm_stream = alpaca_sdk.get_confirm_stream()


# --------- Create the file names --------

# Create the strategy name
# Define the trading parameters
symbol = "SPY"

# Create the file names for the submitted trade orders and the fills
tzone = ZoneInfo("America/New_York")
dir_name = resolve_log_dir(config_file=args.env_file, default=os.getenv("LOG_DIR") or os.getenv("DATA_DIR_NAME"))
print(f"The trade blotter is: {refresh_order_daily_file_names(dir_name, tzone, config_file=args.env_file)['blotter_file']}\n")

# Initialize the global variables
position = 0  # Initialize position variable



# Callback function to handle trade updates
async def handle_trade_update(event_data):
    global response  # Access the global response variable
    
    # Debug: Print incoming event data
    print(f"Received trade update: {event_data.event} for order {event_data.order.id}")
    
    # Compare order IDs (ensure both are strings)
    if response and str(event_data.order.id) == str(response.id):
        print(f"Trade update for our order {response.id}: {event_data.event}")
        
        # Convert to dictionary for processing
        event_dict = event_data.model_dump()
        event_name = event_dict["event"]
        orderinfo = event_dict.pop("order", {})
        blotter_file = refresh_order_daily_file_names(dir_name, tzone, config_file=args.env_file)["blotter_file"]
        append_script_trade_blotter_row(
            blotter_file, {**orderinfo, **event_dict}, event_type="confirmation",
        )
        print(f"Trade update saved to {blotter_file}")
        
        # Process fill events
        if event_name in ["fill", "partial_fill"]:
            print(f"Order {response.id} filled!")
            # Stop the stream after receiving fill
            await confirm_stream.stop_ws()
            
        print("Finished processing trade update\n")
    else:
        print(f"Trade update for different order: {event_data.order.id}")

# End of callback function handle_trade_update


# Subscribe to trade updates and supply the handler as a parameter
# data_client.subscribe_trades(handle_trade, symbol)
confirm_stream.subscribe_trade_updates(handle_trade_update)


# Start the WebSocket streaming
async def main():
    # Run the confirm_stream until order is filled
    await confirm_stream.run()


# Check whether the script is being run directly or is imported as a module
# Check whether the script is being run directly or is imported as a module
if __name__ == "__main__":
    if response:  # Only run if order was successfully submitted
        print("Starting WebSocket stream to listen for trade updates...")
        
        # Use asyncio.run() directly - simpler and more reliable
        try:
            asyncio.run(main())
        except RuntimeError as e:
            if "cannot be called from a running event loop" in str(e):
                # If we're in Jupyter or similar/Users/jerzy/Develop/Python/.environment with existing loop
                import nest_asyncio
                nest_asyncio.apply()
                asyncio.run(main())
            else:
                raise e
        except Exception as e:
            print(f"Error running WebSocket stream: {e}")
    else:
        print("No order was submitted, skipping WebSocket stream.")

