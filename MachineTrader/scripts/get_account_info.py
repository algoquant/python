"""Download Alpaca account details and account configuration.

The required configuration file supplies the trading credentials and LOG_DIR.
The script prints account details and writes account_info_YYYYMMDD.csv and
config_info_YYYYMMDD.csv to the resolved output directory. Existing files for
the current New York date are replaced. Account configuration is read from
the raw API response because some responses omit fields required by older SDK
models; only fields returned by Alpaca are saved.

Example, from this directory::

    python3 get_account_info.py --config_file /path/to/config.env
"""

import os
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
from dotenv import load_dotenv

from MachineTrader.helpers.account_data import fetch_account_configuration
from MachineTrader.helpers.alpacasdk import AlpacAPI
from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
    resolve_output_path,
)

parser = create_script_arg_parser(description="Download Alpaca account information.")
add_config_file_argument(parser, include_symbol_file=False, required=True)
args = parse_script_arguments(parser)


# --------- Create the SDK clients --------

# Load the API keys from .env file
alpaca_sdk = AlpacAPI()
alpaca_sdk.create_trade_clients(env_file=args.env_file)
trading_client = alpaca_sdk.get_trading_client()


### Get account information
account = trading_client.get_account()

# Print account info
print("Account info:")
print("Account ID:", account.id)
print("Status:", account.status)
print("Equity:", account.equity)
print("Buying Power:", account.buying_power)
print("Cash:", account.cash)
portfolio_value = account.model_dump().get("portfolio_value")
print("Portfolio Value:", portfolio_value if portfolio_value is not None else account.equity)

# Convert account object to data frame
account_frame = pd.DataFrame(account)
# account_frame.shape

# Save account info to CSV file
time_now = datetime.now(ZoneInfo("America/New_York"))
date_short = time_now.strftime("%Y%m%d")
filename = str(resolve_output_path(args.env_file, "account_info_" + date_short + ".csv"))
account_frame.to_csv(filename, index=False)


### Get account configurations
config = fetch_account_configuration(trading_client)

# Print configuration info
print("Account configuration:")
print("Fractional trading:", config["fractional_trading"])
print("Margin multiplier:", config["max_margin_multiplier"])
print("No shorting:", config["no_shorting"])

# Convert config object to data frame
config_frame = pd.DataFrame(list(config.items()))
# config_frame.shape

# Save config info to CSV file
filename = str(resolve_output_path(args.env_file, "config_info_" + date_short + ".csv"))
config_frame.to_csv(filename, index=False)


