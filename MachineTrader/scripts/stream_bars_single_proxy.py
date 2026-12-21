"""
Stream real-time stock bars for one symbol via a local WebSocket proxy.

Run the proxy server in one terminal:
    python3 live_data_proxy.py SPY

Run stream client in another terminal:
    python3 stream_bars_single_proxy.py SPY
Console-only mode (no CSV writes):
    python3 stream_bars_single_proxy.py --nofile SPY
Custom env file:
    python3 stream_bars_single_proxy.py SPY --config_file /path/to/.env

The symbol can also be selected from a symbol CSV or config file. The client
uses DATA_DIR_NAME for CSV output and stops on a proxy data error. It currently
requires the ``Bar`` import from ``TechIndic``, which is not available in the
current project setup.
"""

import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo
import json
import asyncio
import signal

from dotenv import load_dotenv
import websockets

from MachineTrader.helpers.parse_args import (
    normalize_script_argv,
    parse_stream_bars_single_args,
    resolve_script_symbol,
)
from TechIndic import Bar
from MachineTrader.helpers.file_handlers import current_price_bars_file_name
from MachineTrader.helpers.live_data import event_symbol, is_bar_event, resolve_data_proxy_url
from MachineTrader.helpers.market_data import MarketDataError, market_data_errors, validate_bar_event


# --------- Get the trading symbol from command line arguments --------
def parse_arguments():
    """Parse CLI arguments for symbol, output mode, and env file path."""
    normalized_argv = ["--nofile" if str(arg).strip().lower() == "nofile" else arg for arg in normalize_script_argv()]
    return parse_stream_bars_single_args(normalized_argv)


args = parse_arguments()
no_file = bool(args.nofile)
env_file = str(args.env_file)

symbol = resolve_script_symbol(args.symbol, env_file, cli_symbol_file=args.symbol_file_name)
if not symbol:
    symbol = input("Enter symbol: ").strip().upper()


# --------- Build output filename --------
timezone = ZoneInfo("America/New_York")
time_now = datetime.now(timezone)
date_short = time_now.strftime("%Y%m%d")
load_dotenv(env_file)
dir_name = os.getenv("DATA_DIR_NAME") or "./"

file_name = current_price_bars_file_name(symbol, dir_name, timezone)
file_exists = os.path.exists(file_name)

if no_file:
    print(
        f"This script streams real-time stock bar prices for {symbol} via the Alpaca websocket API, "
        "without writing files (console update on each incoming bar).\n"
    )
else:
    print(
        f"This script streams real-time stock bar prices for {symbol} via the Alpaca websocket API, "
        f"and saves them to the CSV file {file_name}\n"
    )
    if file_exists:
        print(f"CSV exists. New bars will be appended to {file_name}\n")
    else:
        print(f"CSV does not exist. A new file will be created at {file_name}\n")


async def stream_bars():
    """Read bar events from proxy and either print or save them."""
    data_proxy_url = resolve_data_proxy_url(None)
    def print_console_bar(event):
        print(
            "[BAR] "
            f"symbol={event.get('S')} "
            f"time={event.get('t')} "
            f"open={event.get('o')} "
            f"high={event.get('h')} "
            f"low={event.get('l')} "
            f"close={event.get('c')} "
            f"volume={event.get('v')}"
        )

    with market_data_errors("proxy bar stream"):
        async with websockets.connect(data_proxy_url) as ws:
            print(f"Connected to WebSocket proxy at {data_proxy_url}")
            async for message in ws:
                data = json.loads(message)
                events = data if isinstance(data, list) else [data]

                for event in events:
                    if not isinstance(event, dict):
                        raise ValueError("Invalid proxy event")
                    if event.get("T") == "error":
                        raise ValueError(event.get("msg", "Proxy reported a data error"))
                    if not is_bar_event(event) or event_symbol(event) != symbol:
                        continue
                    validate_bar_event(event)

                    if no_file:
                        print_console_bar(event)
                    else:
                        file_name = current_price_bars_file_name(symbol, dir_name, timezone)
                        bar_object = Bar(event, timezone)
                        await bar_object.save_bar(file_name)
        raise ValueError("Proxy bar stream closed")


def signal_handler(sig, frame):
    print("\n\nCtrl-C pressed - Exiting...")
    sys.exit(0)


if __name__ == "__main__":
    print("Press Ctrl-C to stop the stream... \n")
    signal.signal(signal.SIGINT, signal_handler)
    try:
        asyncio.run(stream_bars())
    except MarketDataError as exc:
        raise SystemExit(str(exc)) from exc
