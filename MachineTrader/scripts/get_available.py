"""Show available shares for Alpaca positions.

Prints each open position's quantity and available quantity, then writes the
first position to LOG_DIR/positions_YYYYMMDD.csv, replacing an existing file.
At least one open position is required by this script.

Example::

    python3 get_available.py --config_file /path/to/config.env
"""

# import requests

from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import os

import pandas as pd
from dotenv import load_dotenv

from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_output_path,
)
from MachineTrader.helpers.alpacasdk import AlpacAPI

parser = create_script_arg_parser(description="Download available Alpaca position shares.")
add_config_file_argument(parser, include_symbol_file=False, required=True)
args = parse_script_arguments(parser)


# --------- Create the SDK clients --------

# Load the API keys from .env file
alpaca_sdk = AlpacAPI()
alpaca_sdk.create_trade_clients(env_file=args.env_file)
trading_client = alpaca_sdk.get_trading_client()

# Get all the open positions using the trading client
portfolio = trading_client.get_all_positions()
# type(portfolio)  # Check if it's a list or object
# portfolio  # Print the portfolio to see its contents

# Loop through the portfolio and print each position's details
for position in portfolio:
    print(f"Symbol: {position.symbol}, Side: {position.side}, Qty: {position.qty}, QtyAvail: {position.qty_available}, Unreal_PnL: {position.unrealized_pl}")
#     # Define the request parameters
# Extract 'qty' as an integer from the first position
#qty = int(portfolio[0]['qty'])

# Access the first position's quantity
position = portfolio[0]  # Get the first position
qty = int(position.qty)  # ✅ Use dot notation instead of brackets
symbol = position.symbol
# print(qty)  # Output: -2    

if ( qty < 0  ):
    print(f"Your first position is a short position of {qty} shares of {symbol}, with an unrealized PnL of: {position.unrealized_pl}")
else:
    print(f"Your first position is a long position of {qty} shares of {symbol}, with an unrealized PnL of: {position.unrealized_pl}")

# Convert positions to data frame
position_frame = pd.DataFrame(position)
position_frame.shape
# print(position_frame)


# Get current NY time
time_now = datetime.now(ZoneInfo("America/New_York"))
date_short = time_now.strftime("%Y%m%d")
filename = str(resolve_output_path(args.env_file, "positions_" + date_short + ".csv"))
position_frame.to_csv(filename, index=False)
print("Finished getting positions and saving to CSV file")


''' 

### Alternative way to get the positions using requests
# Get the positions from Alpaca, with the available shares to trade.
# Define Alpaca API request parameters
headers = {
    "APCA-API-KEY-ID": TRADE_KEY,
    "APCA-API-SECRET-KEY": TRADE_SECRET
}
url = "https://paper-api.alpaca.markets/v2/positions"

# Submit the request to get the positions from the Alpaca endpoint
response = requests.get(url, headers=headers)

# Parse the response into json format
positions = response.json()

# Check if positions are not empty
if not positions:
    print("No open positions found.")
else:
    positions = positions[0]
    for key, value in positions.items():
        print(f"{key}: {value}")
    # Extract the quantity available for trading
    qty_available = int(positions["qty_available"])
# print(response.text)
response = response.json()[0]
# type(response)

# Extract the quantity available for trading
int(response["qty_available"])

''' 

