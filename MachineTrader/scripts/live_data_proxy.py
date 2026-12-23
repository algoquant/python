"""
Proxy server for the Alpaca WebSocket, using websockets and asyncio. 
It listens for client connections, subscribes to Alpaca's WebSocket, and relays messages to all connected clients.
You need to install in command line: pip3 install websockets aiohttp

How it works:
Client scripts connect to ws://localhost:8765 and receive all the messages from Alpaca's WebSocket.
The proxy authenticates and subscribes to Alpaca's stream, then relays all messages to connected clients.
You can expand this to handle client-specific subscriptions or message filtering.

Credentials and feed:
--feed overrides DATA_FEED in the config file; IEX is the default. IEX uses
ALPACA_TRADE_KEY and ALPACA_TRADE_SECRET from that file. For other feeds, the
proxy uses ALPACA_DATA_KEY and ALPACA_DATA_SECRET; if absent, it retrieves
data keys from Supabase using SUPABASE_URL, SUPABASE_SECRET_KEY, and
SUPABASE_ROW_NAME. An authentication rejection stops the proxy.

To stream stock prices through the WebSocket proxy, run the proxy in a terminal and specify the symbols, for example SPY and NVDA:
    python3 live_data_proxy.py SPY NVDA

If SYMBOL_FILE_NAME or STRATEGY_SYMBOLS is set in the env file, symbols can be omitted on the CLI:
    python3 live_data_proxy.py --config_file /Users/jerzy/Develop/trading/config/.env_proxy

The listener port is read from the port in DATA_PROXY_URL (for example,
DATA_PROXY_URL=ws://localhost:8766). If unset or omitted from the URL, port 8765 is used.
On each received bar or heartbeat, the proxy checks the environment file and
symbol file for changes. The schedule and symbols are reloaded; CLI symbols
remain authoritative. Other settings, including the listener port, require a restart.
After an unexpected upstream WebSocket closure, the proxy restarts after
60 seconds and continues retrying connection failures at that interval.

Then you can run a streaming script in another terminal:
    python3 stream_bars_single_proxy.py SPY

To load credentials/settings from a specific env file (including Supabase fallback settings):
    python3 live_data_proxy.py SPY NVDA --config_file /path/to/.env


"""

import asyncio
import os
import sys
import json
import fcntl
import errno
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import websockets
from dotenv import dotenv_values

from MachineTrader.helpers.parse_args import (
    ScriptNamespace,
    create_data_proxy_arg_parser,
    normalize_script_argv,
    parse_script_arguments,
    resolve_log_dir,
    resolve_script_symbols_from_values,
)
from MachineTrader.helpers.driver_common import rounded_print as _rounded_print
from MachineTrader.helpers.file_handlers import append_bar_to_symbol_date_csv, append_proxy_error_csv
from MachineTrader.helpers.markets import Markets
from MachineTrader.helpers.market_data import (
    MarketDataError, add_feed_argument, market_data_error,
    resolve_data_feed, resolve_iex_data_credentials, validate_bar_event,
)
from MachineTrader.helpers.live_data import (
    PROXY_RECONNECT_DELAY_SECONDS,
    complete_symbol_bar_set,
    event_datetime_ny,
    minute_key_from_datetime,
    resolve_data_proxy_port,
    resolve_proxy_schedule_from_env,
    reload_proxy_configuration,
    proxy_schedule_status,
    proxy_idle_heartbeat_key,
    format_proxy_idle_heartbeat_message,
    next_proxy_start_datetime,
)
from MachineTrader.helpers.supabase import fetch_supabase_data_keys


DEFAULT_ENV_FILE = Path(__file__).resolve().parent / ".env"


def _parse_args() -> ScriptNamespace:
    parser = create_data_proxy_arg_parser(default_env_file=DEFAULT_ENV_FILE, config_file_option=True)
    add_feed_argument(parser)
    return parse_script_arguments(parser)


args = _parse_args()

raw_cli_args = normalize_script_argv()
has_cli_parameters = len(raw_cli_args) > 0
env_file_path = str(args.env_file or "").strip()
env_file_exists = bool(env_file_path) and os.path.exists(env_file_path)

if not has_cli_parameters and not env_file_exists:
    print("[Alpaca Proxy] No CLI parameters provided and no env file was found.")
    print("[Alpaca Proxy] Exiting. Provide symbols on the CLI or create an env file.")
    sys.exit(1)

if env_file_path and not env_file_exists:
    print(f"[Alpaca Proxy] Env file not found: {env_file_path}")
    print("[Alpaca Proxy] Continuing without env file; relying on CLI args and process env vars.")

effective_env_file = env_file_path if env_file_exists else None
env_values = dotenv_values(effective_env_file) if effective_env_file else {}
env_file_signature = None

symbols = resolve_script_symbols_from_values(
    args.symbols, env_values, effective_env_file, cli_symbol_file=args.symbol_file_name,
)
if not symbols:
    print(
        "No symbols provided. Supply symbols as CLI arguments or set SYMBOL_FILE_NAME or STRATEGY_SYMBOLS "
        "in the env file. "
        "Example: python3 live_data_proxy.py SPY NVDA"
    )
    sys.exit(1)
print(f"Setting up proxy for: {symbols}")

force_start = bool(args.force)

data_feed = resolve_data_feed(args.feed, effective_env_file)
data_credentials = resolve_iex_data_credentials(data_feed, effective_env_file)
API_KEY, API_SECRET = data_credentials or (
    str(env_values.get("ALPACA_DATA_KEY", "") or "").strip(),
    str(env_values.get("ALPACA_DATA_SECRET", "") or "").strip(),
)
CREDENTIAL_SOURCE = "environment file"
print(f"[Alpaca Proxy] Data credential source: {CREDENTIAL_SOURCE}")
ALPACA_DATA_FEED = data_feed.value
ALPACA_WS_URL = f"wss://stream.data.alpaca.markets/v2/{ALPACA_DATA_FEED}"
PROXY_HOST = "localhost"
DATA_PROXY_URL = str(env_values.get("DATA_PROXY_URL", "") or "").strip()
try:
    PROXY_PORT = resolve_data_proxy_port(DATA_PROXY_URL)
except ValueError as exc:
    print(f"[Alpaca Proxy] Invalid DATA_PROXY_URL in the environment file: {exc}")
    sys.exit(2)
DATA_DIR_NAME = str(env_values.get("DATA_DIR_NAME", "") or "").strip() or "data"
DATA_DIR_PATH = Path(DATA_DIR_NAME).expanduser()
DATA_DIR_PATH.mkdir(parents=True, exist_ok=True)

clients = set()
HEARTBEAT_INTERVAL = float(os.getenv("ALPACA_PROXY_HEARTBEAT_INTERVAL", "60"))
STALE_WEBSOCKET_SECONDS = float(
    os.getenv("ALPACA_PROXY_STALE_WEBSOCKET_SECONDS", str(max(90.0, HEARTBEAT_INTERVAL * 1.5)))
)
UPSTREAM_CONNECT_TIMEOUT_SECONDS = float(os.getenv("ALPACA_PROXY_UPSTREAM_CONNECT_TIMEOUT_SECONDS", "15"))
LOCK_FILE_PATH = os.getenv("ALPACA_PROXY_LOCK_FILE", "/tmp/live_data_proxy.lock")
proxy_lock_file = None
latest_prices = {}
latest_price_updated_at = {}
latest_bars = {}
pending_bar_minute_key = None
pending_bars_by_symbol = {}
last_ws_message_at = None
current_upstream_ws = None
upstream_reconfigure_requested = False
relay_task_handle = None
last_idle_heartbeat_key = None
last_schedule_should_run = None
NY_TZ = ZoneInfo("America/New_York")
PROXY_ERROR_DIR = resolve_log_dir(
    env_values,
    default="/Users/jerzy/Develop/trading/logs",
)
PROXY_START_TIME, PROXY_END_TIME = resolve_proxy_schedule_from_env(env_values)
markets = Markets()


def print(*args, **kwargs):
    _rounded_print(*args, **kwargs)


def _log_proxy_error(message: str) -> None:
    append_proxy_error_csv(message, PROXY_ERROR_DIR, timezone=NY_TZ)


class ProxyStreamDisconnected(MarketDataError):
    """The upstream WebSocket closed unexpectedly."""


class ProxyConnectionFailure(MarketDataError):
    """The upstream connection could not be established."""


def _optional_float_setting(name: str, default: float | None) -> float | None:
    raw_value = str(env_values.get(name, os.getenv(name, "")) or "").strip()
    if not raw_value:
        return default

    lowered = raw_value.lower()
    if lowered in {"none", "off", "false", "disable", "disabled"}:
        return None

    try:
        parsed = float(raw_value)
    except ValueError:
        return default

    if parsed <= 0.0:
        return None
    return parsed


def _emit_idle_heartbeat_once(now_ny: datetime, schedule_reason: str) -> None:
    global last_idle_heartbeat_key

    resume_at = next_proxy_start_datetime(
        now_ny,
        markets,
        PROXY_START_TIME,
        PROXY_END_TIME,
        timezone=NY_TZ,
    )
    idle_key = proxy_idle_heartbeat_key(now_ny, schedule_reason, PROXY_START_TIME, PROXY_END_TIME)
    if idle_key == last_idle_heartbeat_key:
        return
    last_idle_heartbeat_key = idle_key
    if ":after_end:" in idle_key:
        print("\n=================================================================")
    print(
        format_proxy_idle_heartbeat_message(
            now_ny,
            schedule_reason,
            PROXY_START_TIME,
            PROXY_END_TIME,
            resume_at,
        )
    )


def _clear_idle_heartbeat_state() -> None:
    global last_idle_heartbeat_key
    last_idle_heartbeat_key = None


def _clear_stale_market_data() -> None:
    global last_ws_message_at, pending_bar_minute_key, pending_bars_by_symbol

    last_ws_message_at = None
    pending_bar_minute_key = None
    pending_bars_by_symbol = {}
    latest_prices.clear()
    latest_price_updated_at.clear()
    latest_bars.clear()


def _complete_minute_bars(minute_key: tuple[int, int, int, int, int]) -> list[dict]:
    return complete_symbol_bar_set(
        pending_bars_by_symbol,
        latest_bars,
        symbols,
        minute_key,
        timezone=NY_TZ,
    )


def _append_completed_bars_to_csv(events: list[dict]) -> None:
    for event in events:
        append_bar_to_symbol_date_csv(
            event,
            DATA_DIR_PATH,
            fallback_tz=NY_TZ,
            date_format="%Y%m%d",
            include_symbol=False,
        )


def _flush_pending_completed_minute() -> str | None:
    global pending_bar_minute_key, pending_bars_by_symbol
    if pending_bar_minute_key is None:
        return None

    completed = _complete_minute_bars(pending_bar_minute_key)
    if not completed:
        pending_bar_minute_key = None
        pending_bar_minute_time = None
        pending_bars_by_symbol = {}
        return None

    # Always clear pending state even on failure so one bad bar can't wedge the pipeline forever.
    try:
        _append_completed_bars_to_csv(completed)
        payload = json.dumps(completed, default=str)
    except Exception as exc:
        print(f"[Alpaca Proxy] Failed to flush completed minute bars: {exc}")
        payload = None
    finally:
        pending_bar_minute_key = None
        pending_bars_by_symbol = {}
    return payload


def _record_bar_event(event: dict) -> list[str]:
    global pending_bar_minute_key, pending_bars_by_symbol

    symbol = str(event.get("S", "") or "").strip().upper()
    if not symbol or symbol not in symbols:
        return []

    bar_time_ny = event_datetime_ny(event, wall_time_ny=datetime.now(NY_TZ), timezone=NY_TZ)
    minute_key = minute_key_from_datetime(bar_time_ny, timezone=NY_TZ)
    payloads: list[str] = []

    if pending_bar_minute_key is not None and minute_key != pending_bar_minute_key:
        payload = _flush_pending_completed_minute()
        if payload is not None:
            payloads.append(payload)

    if pending_bar_minute_key is None:
        pending_bar_minute_key = minute_key
        pending_bars_by_symbol = {}

    event = dict(event)
    event["S"] = symbol
    pending_bars_by_symbol[symbol] = event
    latest_bars[symbol] = event

    close_price = event.get("c")
    if close_price is not None:
        latest_prices[symbol] = float(close_price)
        latest_price_updated_at[symbol] = datetime.now(NY_TZ)

    if set(pending_bars_by_symbol) >= set(symbols):
        payload = _flush_pending_completed_minute()
        if payload is not None:
            payloads.append(payload)

    return payloads


def _record_bar_events_from_message(msg: str) -> list[str]:
    parsed = json.loads(msg)
    events = parsed if isinstance(parsed, list) else [parsed]
    payloads: list[str] = []
    for event in events:
        if not isinstance(event, dict):
            raise ValueError("Invalid stream event")
        if event.get("T") == "error":
            raise market_data_error("proxy stream", f"{event.get('msg', 'server error')} (code {event.get('code', 'unknown')})")
        if isinstance(event, dict) and event.get("T") == "b":
            validate_bar_event(event)
            payloads.extend(_record_bar_event(event))
    return payloads


def _broadcast_completed_payloads(payloads: list[str]) -> None:
    for payload in payloads:
        websockets.broadcast(clients, payload)


def _flush_and_broadcast_pending_completed_minute() -> None:
    payload = _flush_pending_completed_minute()
    if payload is not None:
        websockets.broadcast(clients, payload)


# --------- Define the Alpaca WebSocket proxy server --------

async def websocket_handler(websocket, path=None):
    clients.add(websocket)
    try:
        # Downstream clients are receive-only for this proxy.
        # Wait until they disconnect instead of reading messages.
        await websocket.wait_closed()
    except websockets.ConnectionClosedOK:
        pass
    except websockets.ConnectionClosedError as exc:
        # Common disconnect path (for example, client timeout/termination).
        print(f"[Alpaca Proxy] Downstream client disconnected: {exc}")
    except asyncio.TimeoutError:
        print("[Alpaca Proxy] Downstream close timed out; disconnecting client.")
    finally:
        clients.discard(websocket)


# --------- Define the Alpaca WebSocket proxy server startup function --------

async def relay_alpaca_stream():
    global API_KEY, API_SECRET, CREDENTIAL_SOURCE
    global last_ws_message_at, current_upstream_ws
    global env_values, env_file_signature, symbols, PROXY_START_TIME, PROXY_END_TIME, upstream_reconfigure_requested

    if not API_KEY or not API_SECRET:
        try:
            data_credentials = fetch_supabase_data_keys(effective_env_file or env_file_path)
        except (OSError, ValueError) as exc:
            _log_proxy_error(f"Unable to load Supabase data credentials: {exc}")
            raise market_data_error("proxy credentials", exc) from exc
        API_KEY = data_credentials["apikey"]
        API_SECRET = data_credentials["apisecret"]
        CREDENTIAL_SOURCE = "Supabase"
        print(f"[Alpaca Proxy] Data credential source: {CREDENTIAL_SOURCE}")

    while True:
        now_ny = datetime.now(NY_TZ)
        should_run_now, schedule_reason = proxy_schedule_status(
            now_ny,
            markets,
            PROXY_START_TIME,
            PROXY_END_TIME,
        )
        if not should_run_now:
            _emit_idle_heartbeat_once(now_ny, schedule_reason)
            resume_at = next_proxy_start_datetime(
                now_ny,
                markets,
                PROXY_START_TIME,
                PROXY_END_TIME,
                timezone=NY_TZ,
            )
            sleep_seconds = min(
                max(5.0, (resume_at - now_ny).total_seconds()),
                max(5.0, HEARTBEAT_INTERVAL),
            )
            await asyncio.sleep(sleep_seconds)
            continue

        _clear_idle_heartbeat_state()

        try:
            # Bound the handshake itself: after sleep/wake or network changes it can hang forever with no exception.
            alpaca_ws_cm = await asyncio.wait_for(websockets.connect(ALPACA_WS_URL), timeout=UPSTREAM_CONNECT_TIMEOUT_SECONDS)
            async with alpaca_ws_cm as alpaca_ws:
                current_upstream_ws = alpaca_ws
                try:
                    # The server sends an unsolicited "connected" banner before any auth reply.
                    connected_resp = await asyncio.wait_for(alpaca_ws.recv(), timeout=10)
                    last_ws_message_at = datetime.now(NY_TZ)
                    print(f"[Alpaca Proxy] Connect response: {connected_resp}")

                    # Authenticate
                    auth_msg = {
                        "action": "auth",
                        "key": API_KEY,
                        "secret": API_SECRET
                    }
                    await alpaca_ws.send(json.dumps(auth_msg))

                    auth_resp = await asyncio.wait_for(alpaca_ws.recv(), timeout=10)
                    last_ws_message_at = datetime.now(NY_TZ)
                    print(f"[Alpaca Proxy] Auth response: {auth_resp}")
                    parsed_auth = json.loads(auth_resp)
                    auth_errors = (
                        [event for event in parsed_auth if isinstance(event, dict) and event.get("T") == "error"]
                        if isinstance(parsed_auth, list)
                        else [parsed_auth]
                        if isinstance(parsed_auth, dict) and parsed_auth.get("T") == "error"
                        else []
                    )
                    if auth_errors:
                        error = f"authentication rejected: {auth_errors[0].get('msg', 'server error')} (code {auth_errors[0].get('code', 'unknown')})"
                        _log_proxy_error(error)
                        raise market_data_error("proxy stream", error)
                    auth_events = parsed_auth if isinstance(parsed_auth, list) else [parsed_auth]
                    if not any(
                        isinstance(event, dict) and event.get("T") == "success"
                        and event.get("msg") == "authenticated"
                        for event in auth_events
                    ):
                        raise ValueError("Invalid authentication response")

                    # Subscribe to bar data only; the proxy relays bars to downstream consumers.
                    sub_msg = {
                        "action": "subscribe",
                        "bars": symbols
                    }
                    await alpaca_ws.send(json.dumps(sub_msg))

                    sub_resp = await asyncio.wait_for(alpaca_ws.recv(), timeout=10)
                    last_ws_message_at = datetime.now(NY_TZ)
                    print(f"[Alpaca Proxy] Subscription response: {sub_resp}")
                    parsed_sub = json.loads(sub_resp)
                    if not isinstance(parsed_sub, list):
                        raise ValueError("Invalid subscription response")
                    for event in parsed_sub:
                        if not isinstance(event, dict):
                            raise ValueError("Invalid subscription event")
                        if event.get("T") == "error":
                            raise market_data_error("proxy subscription", f"{event.get('msg', 'server error')} (code {event.get('code', 'unknown')})")
                    subscriptions = [event for event in parsed_sub if event.get("T") == "subscription"]
                    if not subscriptions:
                        raise ValueError("Missing subscription confirmation")
                    subscribed_bars = set(subscriptions[-1].get("bars", []) or [])
                    missing_bars = sorted(set(symbols) - subscribed_bars)
                    if missing_bars:
                        raise ValueError(f"Bar subscription not confirmed for symbols: {missing_bars}")

                    while True:
                        now_ny = datetime.now(NY_TZ)
                        should_run_now, schedule_reason = proxy_schedule_status(
                            now_ny,
                            markets,
                            PROXY_START_TIME,
                            PROXY_END_TIME,
                        )
                        if not should_run_now:
                            _flush_and_broadcast_pending_completed_minute()
                            _emit_idle_heartbeat_once(now_ny, schedule_reason)
                            break

                        try:
                            msg = await asyncio.wait_for(alpaca_ws.recv(), timeout=STALE_WEBSOCKET_SECONDS)
                        except asyncio.TimeoutError:
                            last_seen_text = (
                                last_ws_message_at.strftime("%Y-%m-%d %H:%M:%S %Z")
                                if last_ws_message_at is not None
                                else "never"
                            )
                            raise market_data_error(
                                "proxy stream",
                                f"No data for {STALE_WEBSOCKET_SECONDS:.2f} seconds; last message at {last_seen_text}",
                            )

                        last_ws_message_at = datetime.now(NY_TZ)

                        # Build complete per-minute frames before relaying to clients.
                        try:
                            completed_payloads = _record_bar_events_from_message(msg)
                        except (ValueError, KeyError, TypeError, AttributeError) as exc:
                            raise market_data_error("proxy stream payload", exc) from exc

                        _broadcast_completed_payloads(completed_payloads)
                        events = json.loads(msg)
                        if isinstance(events, dict):
                            events = [events]
                        if isinstance(events, list) and any(
                            isinstance(event, dict) and event.get("T") == "b" for event in events
                        ):
                            reload_result = reload_proxy_configuration(
                                env_file_path=env_file_path, env_values=env_values,
                                env_file_signature=env_file_signature, cli_symbols=args.symbols,
                                cli_symbol_file=args.symbol_file_name,
                                symbols=symbols, schedule=(PROXY_START_TIME, PROXY_END_TIME),
                                flush_pending=_flush_and_broadcast_pending_completed_minute,
                                clear_idle=_clear_idle_heartbeat_state,
                                market_data=(latest_prices, latest_price_updated_at, latest_bars),
                                print_fn=print,
                            )
                            env_values, env_file_signature = reload_result.env_values, reload_result.env_file_signature
                            symbols = reload_result.symbols
                            PROXY_START_TIME, PROXY_END_TIME = reload_result.schedule
                            if reload_result.symbols_changed:
                                if current_upstream_ws is not None:
                                    await current_upstream_ws.close(code=1000, reason="symbol configuration changed")
                                break
                except MarketDataError:
                    raise
                except websockets.ConnectionClosed as e:
                    if upstream_reconfigure_requested:
                        upstream_reconfigure_requested = False
                        continue
                    _log_proxy_error(f"Connection closed: {e}")
                    raise ProxyStreamDisconnected(str(market_data_error("proxy stream", e))) from e
                except (asyncio.TimeoutError, websockets.WebSocketException, OSError) as e:
                    _log_proxy_error(f"Error in Alpaca stream: {e}")
                    raise ProxyConnectionFailure(str(market_data_error("proxy stream", e))) from e
                except (ValueError, KeyError, TypeError, AttributeError) as e:
                    _log_proxy_error(f"Error in Alpaca stream: {e}")
                    raise market_data_error("proxy stream", e) from e
                finally:
                    current_upstream_ws = None
                    upstream_reconfigure_requested = False
        except (OSError, websockets.WebSocketException, asyncio.TimeoutError) as e:
            _log_proxy_error(f"Connection error: {e}")
            raise ProxyConnectionFailure(str(market_data_error("proxy connection", e))) from e

        except KeyboardInterrupt:
            print("[Alpaca Proxy] Relay stopped by user.")
            break


def pid_is_running(pid_text):
    try:
        pid = int(pid_text)
    except (TypeError, ValueError):
        return False

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as error:
        if error.errno == errno.ESRCH:
            return False
        return True
    return True


def acquire_proxy_lock(force=False):
    global proxy_lock_file

    proxy_lock_file = open(LOCK_FILE_PATH, "w")
    try:
        fcntl.flock(proxy_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        existing_pid = "unknown"
        try:
            with open(LOCK_FILE_PATH, "r") as lock_reader:
                existing_pid = lock_reader.read().strip() or "unknown"
        except OSError:
            pass
        if force and not pid_is_running(existing_pid):
            print(f"[Alpaca Proxy] Stale lock detected for PID {existing_pid}. Breaking lock at {LOCK_FILE_PATH} and continuing.")
            proxy_lock_file.close()
            try:
                os.unlink(LOCK_FILE_PATH)
            except FileNotFoundError:
                pass
            proxy_lock_file = open(LOCK_FILE_PATH, "w")
            fcntl.flock(proxy_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            print(f"[Alpaca Proxy] Another proxy/data stream is already running (lock file: {LOCK_FILE_PATH}).")
            print(f"[Alpaca Proxy] Active process PID: {existing_pid}")
            print("[Alpaca Proxy] Stop the existing process before starting a new one.")
            if force:
                print("[Alpaca Proxy] --force can only break a stale lock; it cannot override an active process.")
            sys.exit(1)
    proxy_lock_file.seek(0)
    proxy_lock_file.truncate()
    proxy_lock_file.write(str(os.getpid()))
    proxy_lock_file.flush()


async def proxy_heartbeat_loop():
    global last_schedule_should_run
    global env_values, env_file_signature, symbols, PROXY_START_TIME, PROXY_END_TIME, upstream_reconfigure_requested

    script_name = os.path.basename(__file__)
    active_since = datetime.now(NY_TZ)
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL)
        reload_result = reload_proxy_configuration(
            env_file_path=env_file_path, env_values=env_values,
            env_file_signature=env_file_signature, cli_symbols=args.symbols,
            cli_symbol_file=args.symbol_file_name,
            symbols=symbols, schedule=(PROXY_START_TIME, PROXY_END_TIME),
            flush_pending=_flush_and_broadcast_pending_completed_minute,
            clear_idle=_clear_idle_heartbeat_state,
            market_data=(latest_prices, latest_price_updated_at, latest_bars),
            print_fn=print,
        )
        env_values, env_file_signature = reload_result.env_values, reload_result.env_file_signature
        symbols = reload_result.symbols
        PROXY_START_TIME, PROXY_END_TIME = reload_result.schedule
        if reload_result.symbols_changed:
            if current_upstream_ws is not None:
                upstream_reconfigure_requested = True
                await current_upstream_ws.close(code=1000, reason="symbol configuration changed")
            active_since = datetime.now(NY_TZ)
            continue
        now_ny = datetime.now(NY_TZ)
        should_run_now, schedule_reason = proxy_schedule_status(
            now_ny,
            markets,
            PROXY_START_TIME,
            PROXY_END_TIME,
        )

        if not should_run_now:
            last_schedule_should_run = False
            _emit_idle_heartbeat_once(now_ny, schedule_reason)
            continue

        schedule_just_resumed = last_schedule_should_run is False
        last_schedule_should_run = True
        _clear_idle_heartbeat_state()

        if schedule_just_resumed:
            print("[Alpaca Proxy] Active schedule resumed; clearing stale market data.")
            _clear_stale_market_data()
            active_since = now_ny
            continue

        if relay_task_handle is None or relay_task_handle.done():
            raise market_data_error("proxy stream", "Relay task is not running")

        prices = []
        for symbol in symbols:
            if symbol in latest_prices:
                prices.append(f"{symbol}={latest_prices[symbol]}")
            else:
                prices.append(f"{symbol}=n/a")
        prices_text = ", ".join(prices)
        params_text = (
            f"symbols={symbols}, feed={ALPACA_DATA_FEED}, proxy={PROXY_HOST}:{PROXY_PORT}, "
            f"heartbeat_interval={HEARTBEAT_INTERVAL}, force={force_start}, env_file={args.env_file}"
        )
        print(
            f"💓 [Alpaca Proxy Heartbeat] time={now_ny.strftime('%Y-%m-%d %H:%M:%S %Z')} "
            f"| script={script_name} | {params_text} | prices={prices_text}"
        )

        if last_ws_message_at is None:
            print("[Alpaca Proxy] WARNING: No websocket messages received yet.")
        else:
            stale_seconds = max(0.0, (now_ny - last_ws_message_at).total_seconds())
            if stale_seconds > STALE_WEBSOCKET_SECONDS:
                raise market_data_error(
                    "proxy stream",
                    f"Websocket data is stale: age={stale_seconds:.2f}s threshold={STALE_WEBSOCKET_SECONDS:.2f}s",
                )

        stale_price_symbols: list[str] = []
        for symbol in symbols:
            last_symbol_update = latest_price_updated_at.get(symbol)
            if last_symbol_update is None:
                stale_price_symbols.append(symbol)
                continue
            symbol_age = max(0.0, (now_ny - last_symbol_update).total_seconds())
            if symbol_age > STALE_WEBSOCKET_SECONDS:
                stale_price_symbols.append(symbol)

        all_prices_stale = bool(symbols) and len(stale_price_symbols) == len(symbols)
        if all_prices_stale and (now_ny - active_since).total_seconds() > STALE_WEBSOCKET_SECONDS:
            raise market_data_error(
                "proxy stream",
                f"All symbol prices are stale: symbols={stale_price_symbols} threshold={STALE_WEBSOCKET_SECONDS:.2f}s",
            )


# --------- Add main entry point to start the proxy server and relay ---------

async def main():
    acquire_proxy_lock(force_start)
    recovering = False
    while True:
        try:
            await _run_proxy_server()
            return
        except ProxyStreamDisconnected as exc:
            recovering = True
            error_text = str(exc)
        except ProxyConnectionFailure as exc:
            if not recovering:
                raise
            error_text = str(exc)
        print(f"[Alpaca Proxy] {error_text}. Restarting in {PROXY_RECONNECT_DELAY_SECONDS} seconds...")
        _clear_stale_market_data()
        await asyncio.sleep(PROXY_RECONNECT_DELAY_SECONDS)


async def _run_proxy_server():
    global proxy_lock_file, relay_task_handle

    downstream_ping_interval = _optional_float_setting("ALPACA_PROXY_DOWNSTREAM_PING_INTERVAL_SECONDS", None)
    downstream_ping_timeout = _optional_float_setting("ALPACA_PROXY_DOWNSTREAM_PING_TIMEOUT_SECONDS", None)
    downstream_close_timeout = _optional_float_setting("ALPACA_PROXY_DOWNSTREAM_CLOSE_TIMEOUT_SECONDS", 10.0)
    # Start proxy server for clients
    try:
        server = await websockets.serve(
            websocket_handler,
            PROXY_HOST,
            PROXY_PORT,
            ping_interval=downstream_ping_interval,
            ping_timeout=downstream_ping_timeout,
            close_timeout=float(10.0 if downstream_close_timeout is None else downstream_close_timeout),
        )
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        print(
            f"[Alpaca Proxy] Cannot listen on {PROXY_HOST}:{PROXY_PORT}: "
            "the address is already in use. Stop the service using this port "
            "before starting another proxy instance."
        )
        _log_proxy_error(f"Cannot bind to {PROXY_HOST}:{PROXY_PORT}: address already in use")
        if proxy_lock_file is not None:
            proxy_lock_file.close()
            proxy_lock_file = None
        return
    print(f"[Alpaca Proxy] Listening on ws://{PROXY_HOST}:{PROXY_PORT}")
    print(f"[Alpaca Proxy] Upstream feed: {ALPACA_DATA_FEED} ({ALPACA_WS_URL})")
    print(
        "[Alpaca Proxy] Schedule "
        f"STRATEGY_START_TIME={PROXY_START_TIME.strftime('%H:%M')} "
        f"STRATEGY_END_TIME={PROXY_END_TIME.strftime('%H:%M')} "
        "(America/New_York); weekends/holidays suspended"
    )
    # Start Alpaca stream relay in a background task
    heartbeat_task = asyncio.create_task(proxy_heartbeat_loop())
    relay_task_handle = asyncio.create_task(relay_alpaca_stream())
    server_task = asyncio.create_task(server.wait_closed())
    try:
        done, _ = await asyncio.wait(
            (heartbeat_task, relay_task_handle, server_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if relay_task_handle in done:
            relay_task_handle.result()
        for task in done:
            if task is relay_task_handle:
                continue
            task.result()
        if server_task not in done:
            raise market_data_error("proxy stream", "Relay stopped unexpectedly")
    finally:
        print("[Alpaca Proxy] Shutting down...")
        heartbeat_task.cancel()
        relay_task_handle.cancel()
        server.close()
        results = await asyncio.gather(
            heartbeat_task, relay_task_handle, server_task, return_exceptions=True
        )
        for result in results:
            if isinstance(result, Exception) and not isinstance(result, asyncio.CancelledError):
                print(f"[Alpaca Proxy] Cleanup: task ended with error: {result}")

if __name__ == "__main__":
    try:
        print("Press Ctrl-C to stop the proxy server... \n")
        asyncio.run(main())
    except KeyboardInterrupt:
        print("[Alpaca Proxy] Server stopped by user")
    except MarketDataError as exc:
        raise SystemExit(str(exc)) from exc
