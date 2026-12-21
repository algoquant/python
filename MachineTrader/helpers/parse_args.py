from __future__ import annotations

import argparse
import csv
import math
import os
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from dotenv import dotenv_values


ScriptNamespace = argparse.Namespace
ScriptRawDescriptionHelpFormatter = argparse.RawDescriptionHelpFormatter
ScriptArgumentTypeError = argparse.ArgumentTypeError


def add_config_file_argument(
    parser: argparse.ArgumentParser,
    *,
    default: str | Path | None = ".env",
    include_symbol_file: bool = True,
    required: bool = False,
) -> None:
    parser.add_argument(
        "--config_file",
        "--env-file",
        "--env_file",
        dest="env_file",
        metavar="CONFIG_FILE",
        default=str(default) if default is not None else None,
        required=required,
        help="Path to the configuration file (--env-file and --env_file remain aliases).",
    )
    if include_symbol_file:
        add_symbol_file_argument(parser)


def parse_script_arguments(parser: argparse.ArgumentParser, argv: list[str] | None = None) -> argparse.Namespace:
    """Parse script arguments through the shared MachineTrader CLI helper."""
    return parser.parse_args(argv)


def parse_known_script_arguments(
    parser: argparse.ArgumentParser,
    argv: list[str] | None = None,
) -> tuple[argparse.Namespace, list[str]]:
    """Parse known script arguments while preserving unrecognized arguments."""
    return parser.parse_known_args(argv)


def normalize_script_argv(argv: list[str] | None = None) -> list[str]:
    """Return normalized process arguments for shared script parsing."""
    import sys

    return list(sys.argv[1:] if argv is None else argv)


def create_script_arg_parser(*args, **kwargs) -> argparse.ArgumentParser:
    """Create a script ArgumentParser through the shared MachineTrader helper."""
    return argparse.ArgumentParser(*args, **kwargs)


def _submit_limit_price(value: str) -> float:
    from MachineTrader.helpers.market_data import require_positive_price

    try:
        return require_positive_price(value, "limit price")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _option_strike(value: str) -> Decimal:
    try:
        strike = Decimal(value)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError("Strike must be a positive finite number") from exc
    if not strike.is_finite() or strike <= 0:
        raise argparse.ArgumentTypeError("Strike must be a positive finite number")
    return strike


def _option_expiration(value: str) -> date:
    try:
        expiration = date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Expiration must be a date in YYYY-MM-DD format") from exc
    if expiration.isoformat() != value:
        raise argparse.ArgumentTypeError("Expiration must be a date in YYYY-MM-DD format")
    return expiration


def add_submit_order_arguments(parser: argparse.ArgumentParser, *, adjustment_name: str) -> None:
    parser.add_argument("symbol", nargs="?", help="Ticker symbol, e.g. SPY")
    parser.add_argument("order_type", nargs="?", help="Order type: market, limit, or option")
    parser.add_argument("side", nargs="?", help="Order side: buy or sell")
    parser.add_argument("shares", nargs="?", type=float, help="Quantity to trade")
    parser.add_argument(adjustment_name, nargs="?", type=float, help="Limit price adjustment")
    parser.add_argument("--order-type", dest="order_type_option", choices=("market", "limit", "option"))
    parser.add_argument("--side", dest="side_option", choices=("buy", "sell"))
    parser.add_argument("--shares", dest="shares_option", type=float, help="Shares, or whole option contracts")
    parser.add_argument("--delta", dest=f"{adjustment_name}_option", type=float)
    parser.add_argument(
        "--price", type=_submit_limit_price,
        help="Explicit limit price; options use a market order when omitted",
    )
    parser.add_argument("--option-type", choices=("call", "put"), help="Option contract type")
    parser.add_argument("--strike", type=_option_strike, help="Option strike price")
    parser.add_argument("--expiration", type=_option_expiration, help="Option expiration in YYYY-MM-DD format")
    parser.add_argument(
        "--position-intent", choices=("buy_to_open", "buy_to_close", "sell_to_open", "sell_to_close"),
        help="Required option position intent",
    )
    parser.add_argument("--option-symbol", help="Exact contract symbol when multiple contracts match")
    add_config_file_argument(parser)


def resolve_submit_order_inputs(
    args: argparse.Namespace, *, adjustment_name: str,
) -> tuple[str, str, str, float, float | None]:
    option_fields = (args.option_type, args.strike, args.expiration, args.position_intent, args.option_symbol)
    if str(args.order_type_option or args.order_type or "").strip().lower() == "option":
        symbol = str(args.symbol or "").strip().upper()
        if not symbol:
            raise ValueError("An underlying symbol is required for an option order")
        if any(value is None for value in option_fields[:4]):
            raise ValueError("Option orders require --option-type, --strike, --expiration, and --position-intent")
        side = str(args.side_option or args.side or "").strip().lower()
        if side not in ("buy", "sell") or not args.position_intent.startswith(f"{side}_to_"):
            raise ValueError("Option --side must match --position-intent")
        quantity = args.shares_option if args.shares_option is not None else args.shares
        if quantity is None or not math.isfinite(quantity) or quantity <= 0 or not quantity.is_integer():
            raise ValueError("Option --shares must be an explicit positive whole number of contracts")
        if getattr(args, f"{adjustment_name}_option") is not None or getattr(args, adjustment_name) is not None:
            raise ValueError("--delta is not used for option orders; use --price for a limit order")
        return symbol, "option", side, quantity, None
    if any(value is not None for value in option_fields):
        raise ValueError("Option arguments require --order-type option")
    symbol = resolve_script_symbol(args.symbol, args.env_file, cli_symbol_file=args.symbol_file_name)
    if not symbol:
        symbol = input("Enter symbol: ").strip().upper()
    if args.price is not None:
        order_type = "limit"
    else:
        order_type = (args.order_type_option or args.order_type or input("Enter order type (market/limit): ")).strip().lower()
    side = (args.side_option or args.side or input("Enter side (buy/sell): ")).strip().lower()
    cli_shares = args.shares_option if args.shares_option is not None else args.shares
    quantities = resolve_script_quantities(
        [symbol], args.env_file,
        cli_quantities={symbol: cli_shares} if cli_shares is not None else None,
        cli_symbol_file=args.symbol_file_name,
    )
    if symbol in quantities:
        shares = quantities[symbol]
    else:
        shares_input = input("Enter number of shares to trade (default 1): ").strip()
        shares = float(shares_input) if shares_input else 1
    adjustment = None
    if args.price is None:
        adjustment = getattr(args, f"{adjustment_name}_option")
        if adjustment is None:
            adjustment = getattr(args, adjustment_name)
        if adjustment is None:
            adjustment_input = input("Enter price adjustment (default 0.5): ").strip()
            adjustment = float(adjustment_input) if adjustment_input else 0.5
    if shares <= 0:
        raise ValueError(f"Order quantity for {symbol} must be positive.")
    return symbol, order_type, side, shares, adjustment


def add_symbol_file_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--symbol-file-name", "--symbol_file_name", "--SYMBOL_FILE_NAME",
        dest="symbol_file_name", metavar="CSV",
        help="Symbols CSV; relative paths are resolved from the current directory.",
    )


def hhmm_to_minutes(hhmm: str) -> int:
    text = str(hhmm or "").strip()
    parts = text.split(":")
    if len(parts) < 2:
        raise ValueError(f"Invalid time value '{hhmm}'. Expected HH:MM or HH:MM:SS")
    return int(parts[0]) * 60 + int(parts[1])


def hhmm_to_minutes_or_default(raw_time: str, default_minutes: int) -> int:
    text = str(raw_time or "").strip()
    if not text:
        return int(default_minutes)
    try:
        return int(hhmm_to_minutes(text))
    except (TypeError, ValueError):
        return int(default_minutes)


def minutes_to_hhmm(total_minutes: int) -> str:
    minutes = int(total_minutes)
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def resolve_close_minutes(
    end_minutes: int | None,
    market_close_minutes: int | None,
    *,
    default_close_minutes: int = 16 * 60,
) -> int:
    candidates: list[int] = []
    if end_minutes is not None:
        candidates.append(int(end_minutes))
    if market_close_minutes is not None:
        candidates.append(int(market_close_minutes))
    if not candidates:
        return int(default_close_minutes)
    return min(candidates)


def parse_bool_env(value) -> bool | None:
    text = str(value or "").strip().lower()
    if not text:
        return None
    if text in {"1", "true", "t", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "f", "no", "n", "off"}:
        return False
    return None


def parse_bool_with_default(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    parsed = parse_bool_env(value)
    if parsed is None:
        return bool(default)
    return parsed


def parse_hhmm_or_default(raw_value, default_hhmm: str):
    value = raw_value if raw_value is not None else default_hhmm
    if hasattr(value, "hour") and hasattr(value, "minute"):
        return value

    text = str(value).strip() or default_hhmm
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue

    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(str(default_hhmm).strip(), fmt).time()
        except ValueError:
            continue

    return datetime.strptime("09:30", "%H:%M").time()


def resolve_symbols_from_env(env_file: str | None) -> list[str]:
    env_path = str(env_file or "").strip()
    if not env_path or not os.path.exists(env_path):
        return []

    values = dotenv_values(env_path)
    # Canonical source is STRATEGY_SYMBOLS; keep STRATEGY_SYMBOL as backward-compatible fallback.
    strategy_symbols_raw = values.get("STRATEGY_SYMBOLS", "") or values.get("STRATEGY_SYMBOL", "") or ""
    strategy_symbols_text = str(strategy_symbols_raw).strip()
    if not strategy_symbols_text:
        return []

    return [s.strip().upper() for s in strategy_symbols_text.replace(",", " ").split() if s.strip()]


def resolve_symbols_from_args(args: argparse.Namespace, *, env_file: str | None = None) -> list[str]:
    cli_symbols = [str(symbol).strip().upper() for symbol in (getattr(args, "symbols", []) or []) if str(symbol).strip()]
    if cli_symbols:
        return cli_symbols
    source_env_file = env_file if env_file is not None else getattr(args, "env_file", None)
    return resolve_symbols_from_env(source_env_file)


def split_tokens(raw) -> list[str]:
    text = str(raw or "").replace(",", " ")
    return [token.strip() for token in text.split() if token.strip()]


def resolve_config_value(values, canonical: str, *legacy_names: str, default: str = "") -> str:
    """Resolve a canonical configuration field with legacy aliases."""
    for name in (canonical, *legacy_names):
        if isinstance(values, dict):
            raw = values.get(name)
        else:
            raw = None
        text = str(raw or "").strip()
        if text:
            return text
    return str(default or "").strip()


def resolve_config_file(config_file: str | Path | None = None, values=None) -> str:
    explicit = str(config_file or "").strip()
    if explicit:
        return explicit
    return resolve_config_value(values, "CONFIG_FILE", "ENV_FILE_NAME")


def resolve_source_dir(values=None, *, config_file: str | Path | None = None, default: str = "") -> str:
    selected_values = values
    if selected_values is None and config_file:
        path = Path(config_file).expanduser()
        selected_values = dotenv_values(path) if path.is_file() else {}
    return resolve_config_value(
        selected_values, "SOURCE_DIR", "SOURCE_DIR_NAME",
        default=str(os.getenv("SOURCE_DIR") or os.getenv("SOURCE_DIR_NAME") or default).strip(),
    )


def resolve_log_dir(values=None, *, config_file: str | Path | None = None, default: str = "") -> str:
    selected_values = values
    if selected_values is None and config_file:
        path = Path(config_file).expanduser()
        selected_values = dotenv_values(path) if path.is_file() else {}
    return resolve_config_value(
        selected_values,
        "LOG_DIR",
        "LOG_DIR_NAME",
        "STRATEGY_LOG_DIR",
        "STRATEGY_LOG_DIR_NAME",
        "log_dir",
        "log_dir_name",
        default=str(os.getenv("LOG_DIR") or os.getenv("LOG_DIR_NAME") or default).strip(),
    )


def resolve_output_path(config_file: str | Path, filename: str | Path) -> Path:
    """Resolve an output filename under LOG_DIR from the selected config file."""
    path = Path(filename).expanduser()
    if path.is_absolute():
        return path
    log_dir = resolve_log_dir(config_file=config_file, default=".")
    output_dir = Path(log_dir).expanduser()
    output_dir.mkdir(parents=True, exist_ok=True)
    return output_dir / path


def _script_symbols_file(values, env_file: str | Path | None) -> Path | None:
    raw_path = str(values.get("SYMBOL_FILE_NAME") or "").strip()
    if not raw_path:
        return None
    path = Path(raw_path).expanduser()
    if not path.is_absolute() and env_file:
        path = Path(env_file).expanduser().resolve().parent / path
    return path


def _load_script_symbols_file(symbols_file: Path) -> list[str]:
    from .ohlc import load_symbols_file

    symbols = load_symbols_file(symbols_file)
    if not symbols:
        raise ValueError(f"No symbols found in SYMBOL_FILE_NAME: {symbols_file}")
    return symbols


def resolve_script_symbols_from_values(
    cli_symbols, values, env_file: str | Path | None = None, *, cli_symbol_file: str | Path | None = None,
) -> list[str]:
    """Resolve script symbols without consulting unrelated process variables."""
    symbols = [token.upper() for value in (cli_symbols or []) for token in split_tokens(value)]
    if symbols:
        return list(dict.fromkeys(symbols))
    symbols_file = Path(cli_symbol_file).expanduser() if cli_symbol_file else _script_symbols_file(values, env_file)
    if symbols_file:
        return _load_script_symbols_file(symbols_file)
    return list(dict.fromkeys(token.upper() for token in split_tokens(values.get("STRATEGY_SYMBOLS"))))


def resolve_script_symbols(
    cli_symbols, env_file: str | Path | None, *, cli_symbol_file: str | Path | None = None,
) -> list[str]:
    symbols = resolve_script_symbols_from_values(cli_symbols, {}, cli_symbol_file=cli_symbol_file)
    if symbols:
        return symbols
    path = Path(env_file).expanduser() if env_file else None
    values = dotenv_values(path) if path is not None and path.is_file() else {}
    return resolve_script_symbols_from_values([], values, path)


def resolve_script_symbol(
    cli_symbol: str | None, env_file: str | Path | None, *, cli_symbol_file: str | Path | None = None,
) -> str | None:
    symbols = resolve_script_symbols([cli_symbol] if cli_symbol else [], env_file, cli_symbol_file=cli_symbol_file)
    return symbols[0] if symbols else None


def resolve_script_quantities(
    symbols: list[str], env_file: str | Path | None, *, cli_quantities: dict[str, float] | None = None,
    cli_symbol_file: str | Path | None = None,
) -> dict[str, float]:
    """Resolve explicit, CSV, then matching configured quantities."""
    selected = {symbol.upper() for symbol in symbols}
    quantities: dict[str, float] = {}

    def add_quantity(symbol: str, raw, source: str) -> None:
        try:
            value = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid quantity for {symbol} in {source}") from exc
        if not math.isfinite(value) or value == 0:
            raise ValueError(f"Quantity for {symbol} in {source} must be finite and non-zero")
        quantities[symbol] = value

    for symbol, value in (cli_quantities or {}).items():
        symbol = symbol.upper()
        if symbol in selected:
            add_quantity(symbol, value, "CLI")
    if selected <= quantities.keys():
        return quantities

    path = Path(env_file).expanduser() if env_file else None
    values = dotenv_values(path) if path is not None and path.is_file() else {}
    files = [
        Path(cli_symbol_file).expanduser() if cli_symbol_file else None,
        _script_symbols_file(values, path),
    ]
    for symbols_file in files:
        if symbols_file is None or selected <= quantities.keys():
            continue
        _load_script_symbols_file(symbols_file)
        with symbols_file.open(newline="", encoding="utf-8-sig") as file:
            reader = csv.reader(file)
            header = next(reader)
            quantity_columns = [
                index for index, name in enumerate(header)
                if name.strip().lower() in {"quantity", "qty", "shares", "amount"}
            ]
            if len(quantity_columns) > 1:
                raise ValueError(f"Multiple quantity columns in {symbols_file}")
            if quantity_columns:
                index = quantity_columns[0]
                for row in reader:
                    if not row:
                        continue
                    symbol = row[0].strip().upper()
                    if symbol not in selected or symbol in quantities or index >= len(row) or not row[index].strip():
                        continue
                    add_quantity(symbol, row[index].strip(), symbols_file)

    if not selected <= quantities.keys() and str(values.get("STRATEGY_QUANTITY") or "").strip():
        env_symbols, env_quantities = resolve_symbol_quantity_map_from_env(str(path) if path else None)
        for symbol in env_symbols:
            if symbol in selected and symbol not in quantities:
                add_quantity(symbol, env_quantities[symbol], "STRATEGY_QUANTITY")
    return quantities


def resolve_symbol_quantity_map_from_env(
    env_file: str | None,
    *,
    symbols_key: str = "STRATEGY_SYMBOLS",
    quantities_key: str = "STRATEGY_QUANTITY",
) -> tuple[list[str], dict[str, float]]:
    env_path = str(env_file or "").strip()
    if not env_path or not os.path.exists(env_path):
        return [], {}

    values = dotenv_values(env_path)
    symbol_tokens = [token.upper() for token in split_tokens(values.get(symbols_key, ""))]
    quantity_tokens = split_tokens(values.get(quantities_key, ""))
    if not symbol_tokens:
        return [], {}

    if len(quantity_tokens) != len(symbol_tokens):
        raise ValueError(
            f"{quantities_key} must contain one quantity per {symbols_key} entry. "
            f"symbols={len(symbol_tokens)} quantities={len(quantity_tokens)}"
        )

    quantity_by_symbol: dict[str, float] = {}
    for idx, symbol in enumerate(symbol_tokens):
        raw_qty = quantity_tokens[idx]
        try:
            qty = float(raw_qty)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid quantity '{raw_qty}' for symbol '{symbol}'") from exc
        quantity_by_symbol[symbol] = qty

    return symbol_tokens, quantity_by_symbol


def resolve_symbols_and_quantity_map_from_args(
    args: argparse.Namespace,
    *,
    symbols_key: str = "STRATEGY_SYMBOLS",
    quantities_key: str = "STRATEGY_QUANTITY",
    default_quantity: float = 1.0,
) -> tuple[list[str], dict[str, float]]:
    env_symbols, env_quantity_by_symbol = resolve_symbol_quantity_map_from_env(
        getattr(args, "env_file", None),
        symbols_key=symbols_key,
        quantities_key=quantities_key,
    )

    cli_symbols = list(getattr(args, "symbols", []) or [])
    source_symbols = cli_symbols if cli_symbols else env_symbols
    symbols = [str(symbol).strip().upper() for symbol in source_symbols if str(symbol).strip()]

    quantity_by_symbol: dict[str, float] = {}
    for symbol in symbols:
        quantity_by_symbol[symbol] = float(env_quantity_by_symbol.get(symbol, default_quantity) or default_quantity)

    return symbols, quantity_by_symbol


def warn_ignored_pair_cli_symbols(
    args: argparse.Namespace,
    *,
    pair_symbol1: str,
    pair_symbol2: str,
    normalize_symbol,
    print_fn,
    prefix: str = "INFO",
) -> None:
    cli_symbols = {
        normalize_symbol(symbol)
        for symbol in (getattr(args, "symbols", []) or [])
        if normalize_symbol(symbol)
    }
    pair_symbols = {str(pair_symbol1).strip().upper(), str(pair_symbol2).strip().upper()}
    if cli_symbols and cli_symbols != pair_symbols:
        print_fn(
            prefix,
            "Ignoring CLI symbol list for master_pairs. "
            f"Using STRATEGY_SYMBOL1/2 from env file: {pair_symbol1}, {pair_symbol2}",
        )


def create_common_driver_arg_parser(
    *,
    description: str,
    symbols_help: str,
    limit_spread_help: str,
    eod_flatten_help: str,
    message_file_help: str,
    config_file_option: bool = False,
    require_config_file: bool = False,
) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("symbols", nargs="*", help=symbols_help)
    parser.add_argument("--strategy", action="append", default=[], help="Strategy function spec in module:function format. Repeat flag for multiple strategies.")
    parser.add_argument("--strategy-bundle", action="append", default=[], help="Named strategy bundle from strategy_registry.py (for example: core, bollinger, tanaka).")
    parser.add_argument("--data-proxy-url", default=os.getenv("DATA_PROXY_URL", "ws://localhost:8765"))
    add_config_file_argument(
        parser,
        default=None if require_config_file else "",
        include_symbol_file=config_file_option,
        required=require_config_file,
    )
    parser.add_argument("--preflight-timeout", type=float, default=10.0)
    parser.add_argument("--preflight-bars-timeout", type=float, default=60.0)
    parser.add_argument("--preflight-connect-only", action="store_true", help="Only verify websocket connectivity during preflight; do not require immediate bar events.")
    parser.add_argument("--order-fill-timeout", type=float, default=30.0)
    parser.add_argument("--order-fill-poll", type=float, default=0.5)
    parser.add_argument("--alpha", type=float, default=None, help="EMA decay parameter (0 < alpha <= 1).")
    parser.add_argument(
        "--vol-floor",
        type=float,
        default=None,
        help="Minimum volatility floor as a percentage of each stock price (0.5 means 0.5%%).",
    )
    parser.add_argument("--risk-premium", type=float, default=None, help="Risk premium used for Z-score calculations.")
    parser.add_argument("--price-premium", type=float, default=None, help="Inventory price-band shift premium.")
    parser.add_argument("--vol-premium", type=float, default=None, help="Inventory volatility-buffer premium.")
    parser.add_argument("--pos-cap", type=float, default=None, help="Maximum absolute target position; zero disables the cap.")
    parser.add_argument("--limit-spread", type=float, default=None, help=limit_spread_help)
    parser.add_argument("--take-profit-threshold", type=float, default=None, help="Take-profit multiplier for EMA Bollinger strategy.")
    parser.add_argument("--take-profit-factor", type=float, default=None, help="Per-share take-profit multiplier for EMA Bollinger strategy.")
    parser.add_argument("--start-time", type=str, default=None, help="Strategy trading-window start time in HH:MM (America/New_York). Default: 09:30.")
    parser.add_argument("--end-time", type=str, default=None, help="Strategy trading-window end time in HH:MM (America/New_York). Default: 16:00.")
    parser.add_argument("--heartbeat-interval", type=float, default=None, help="Heartbeat interval in seconds.")
    parser.add_argument("--cancel-stale-order-seconds", type=float, default=10.0, help="Auto-cancel active pending market order after this many seconds (0 disables).")
    parser.add_argument("--eod-flatten", action=argparse.BooleanOptionalAction, default=None, help=eod_flatten_help)
    parser.add_argument("--use-limit", action=argparse.BooleanOptionalAction, default=None, help="Use limit orders during market hours. Default: disabled.")
    parser.add_argument("--hold-overnight", action=argparse.BooleanOptionalAction, default=None, help="Retain positions overnight without end-of-day liquidation. Default: disabled.")
    parser.add_argument("--suppress-console-messages", action=argparse.BooleanOptionalAction, default=None, help="Suppress strategy console print messages. Default: disabled.")
    parser.add_argument("--message-file", type=str, default="", help=message_file_help)
    parser.add_argument("--eod-report-file", type=str, default="", help="Optional csv file path for end-of-day summary rows.")
    parser.add_argument("--strategy-reverse", action=argparse.BooleanOptionalAction, default=None, help="Reverse all trade signals from strategy: buy becomes sell and vice versa. Can also be set via STRATEGY_REVERSE in the env file.")
    return parser


def create_data_proxy_arg_parser(
    *,
    default_env_file: str | Path,
    description: str = "Alpaca WebSocket proxy for bar relaying",
    config_file_option: bool = False,
) -> argparse.ArgumentParser:
    parser = create_common_driver_arg_parser(
        description=description,
        symbols_help="Symbols expected from proxy stream. If omitted, uses SYMBOL_FILE_NAME or STRATEGY_SYMBOLS from the config file.",
        limit_spread_help="Unused in live_data_proxy.py.",
        eod_flatten_help="Unused in live_data_proxy.py.",
        message_file_help="Unused in live_data_proxy.py.",
        config_file_option=config_file_option,
    )
    parser.set_defaults(env_file=str(default_env_file))
    parser.add_argument("--force", action="store_true", help="Break stale lock file if PID is no longer running.")
    return parser


def parse_stream_bars_single_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Stream bars from local websocket proxy.")
    parser.add_argument("symbol", nargs="?", help="Ticker symbol, e.g. SPY")
    parser.add_argument("--nofile", action="store_true", help="Print bars only, do not write CSV")
    add_config_file_argument(parser)
    return parser.parse_args(argv)


def create_liquidate_positions_limit_arg_parser(*, default_env_file: str | Path) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Liquidate open positions using limit orders.")
    parser.add_argument(
        "symbols",
        nargs="*",
        help="Optional symbols to liquidate. If omitted, liquidates all open positions.",
    )
    parser.add_argument(
        "--limit-spread",
        type=float,
        default=None,
        help="Limit spread override. If omitted, reads STRATEGY_LIMIT_SPREAD/LIMIT_SPREAD from env file.",
    )
    add_config_file_argument(parser, default=default_env_file)
    parser.add_argument(
        "--bar-poll-seconds",
        type=float,
        default=1.0,
        help="Polling interval while waiting for the next bar.",
    )
    parser.add_argument(
        "--data-proxy-url",
        type=str,
        default=None,
        help="Proxy URL override. If omitted, reads DATA_PROXY_URL from the env file.",
    )
    return parser


def parse_liquidate_positions_limit_runtime(
    args: argparse.Namespace,
) -> tuple[str, list[str], float | None, float, str | None]:
    env_file = str(getattr(args, "env_file", "") or "").strip()
    env_values = dotenv_values(env_file) if env_file and Path(env_file).exists() else {}

    symbols = [str(symbol).strip().upper() for symbol in (getattr(args, "symbols", []) or []) if str(symbol).strip()]

    limit_spread_cli = getattr(args, "limit_spread", None)
    if limit_spread_cli is not None:
        limit_spread = float(limit_spread_cli)
    else:
        raw = env_values.get(
            "STRATEGY_LIMIT_SPREAD",
            env_values.get("LIMIT_SPREAD", os.getenv("STRATEGY_LIMIT_SPREAD", "")),
        )
        limit_spread = None
        if str(raw or "").strip():
            try:
                limit_spread = float(raw)
            except (TypeError, ValueError):
                limit_spread = None

    bar_poll_seconds = max(0.2, float(getattr(args, "bar_poll_seconds", 1.0)))
    data_proxy_url = str(getattr(args, "data_proxy_url", "") or "").strip() or None

    return env_file, symbols, limit_spread, bar_poll_seconds, data_proxy_url


__all__ = [
    "ScriptNamespace",
    "ScriptRawDescriptionHelpFormatter",
    "ScriptArgumentTypeError",
    "add_config_file_argument",
    "add_symbol_file_argument",
    "parse_script_arguments",
    "parse_known_script_arguments",
    "normalize_script_argv",
    "create_script_arg_parser",
    "create_common_driver_arg_parser",
    "create_data_proxy_arg_parser",
    "create_liquidate_positions_limit_arg_parser",
    "parse_liquidate_positions_limit_runtime",
    "parse_stream_bars_single_args",
    "hhmm_to_minutes",
    "hhmm_to_minutes_or_default",
    "minutes_to_hhmm",
    "parse_bool_env",
    "parse_bool_with_default",
    "parse_hhmm_or_default",
    "resolve_close_minutes",
    "resolve_symbols_from_args",
    "resolve_script_symbol",
    "resolve_script_symbols",
    "resolve_script_symbols_from_values",
    "resolve_script_quantities",
    "warn_ignored_pair_cli_symbols",
    "resolve_symbol_quantity_map_from_env",
    "resolve_symbols_and_quantity_map_from_args",
    "resolve_symbols_from_env",
    "resolve_config_value",
    "resolve_config_file",
    "resolve_source_dir",
    "resolve_log_dir",
    "resolve_output_path",
    "split_tokens",
]
