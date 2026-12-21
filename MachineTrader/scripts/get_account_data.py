"""
Account Data Script - Downloads brokerage account information every minute into a CSV file.

This script continuously monitors your Alpaca brokerage account and logs key account metrics
to a CSV file with timestamps. It captures account value, buying power, positions, and other
important account statistics.

Usage:
    python3 get_account_data.py --config_file /path/to/config.env

The script will run continuously until stopped with Ctrl+C.
Data is appended to LOG_DIR/account_data_YYYYMMDD.csv
Deprecated account metrics are left blank when Alpaca omits them. Portfolio
value uses equity when the deprecated portfolio_value field is absent.

Account metrics captured:
- Account value (equity)
- Buying power
- Cash available
- Portfolio value
- Day trade buying power
- Pattern day trader status
- Number of positions
- Account status
- Timestamp

Press Ctrl+C to stop the monitoring.
"""

import sys
import time
from zoneinfo import ZoneInfo

from MachineTrader.helpers.alpacasdk import AlpacAPI
from MachineTrader.helpers.account_data import (
    account_data_filename,
    append_account_data_csv,
    fetch_account_data,
)
from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
)

# --------- Configuration --------

parser = create_script_arg_parser(description="Monitor Alpaca account data.")
add_config_file_argument(parser, include_symbol_file=False, required=True)
ARGS = parse_script_arguments(parser)
DATA_DIR = None

# Time zone
TIMEZONE = ZoneInfo("America/New_York")

# Update interval (seconds) - 60 seconds = 1 minute
UPDATE_INTERVAL = 60

# --------- Create the SDK client --------

# Create the SDK trading client
alpaca_sdk = AlpacAPI()
alpaca_sdk.create_trade_clients(env_file=ARGS.env_file)
trading_client = alpaca_sdk.get_trading_client()

# --------- Main monitoring loop --------

def main():
    """Main monitoring loop"""
    print("🚀 Starting Account Monitor...")
    print(f"📊 Data will be saved to: {account_data_filename(ARGS.env_file, TIMEZONE)}")
    print(f"⏱️ Update interval: {UPDATE_INTERVAL} seconds")
    print(f"🕐 Time zone: {TIMEZONE}")
    print("Press Ctrl+C to stop monitoring\n")
    
    iteration = 0
    
    try:
        while True:
            iteration += 1
            start_time = time.time()
            
            print(f"📈 Iteration {iteration}: Fetching account data...")
            
            # Get account data
            account_data = fetch_account_data(trading_client, TIMEZONE)
            
            if account_data:
                # Save to CSV
                filename = append_account_data_csv(account_data, ARGS.env_file, TIMEZONE)
                
                if filename:
                    print(f"✅ Account data saved to {filename}")
                    print(f"💰 Portfolio Value: ${account_data['portfolio_value']:,.2f}")
                    print(f"💵 Cash: ${account_data['cash']:,.2f}")
                    print(f"📊 Buying Power: ${account_data['buying_power']:,.2f}")
                    print(f"📈 Positions: {account_data['num_positions']}")
                    print(f"💹 Unrealized P&L: ${account_data['unrealized_pl']:,.2f}")
                else:
                    print("❌ Failed to save account data")
            else:
                print("❌ Failed to fetch account data")
            
            # Calculate sleep time to maintain exact interval
            elapsed_time = time.time() - start_time
            sleep_time = max(0, UPDATE_INTERVAL - elapsed_time)
            
            if sleep_time > 0:
                print(f"⏳ Waiting {sleep_time:.1f} seconds until next update...\n")
                time.sleep(sleep_time)
            else:
                print("⚠️ Warning: Data collection took longer than update interval\n")
                
    except KeyboardInterrupt:
        print("\n🛑 Monitoring stopped by user")
        print(f"📁 Data saved in: {account_data_filename(ARGS.env_file, TIMEZONE)}")
        print("✨ Account monitoring completed")
        
    except Exception as e:
        print(f"\n❌ Unexpected error: {e}")
        sys.exit(1)

# --------- Entry point --------

if __name__ == "__main__":
    main()
