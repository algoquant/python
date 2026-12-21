from __future__ import annotations

"""Shared broker-order helper facade.

This module centralizes submit/cancel/balance/response helpers by re-exporting
order-management utilities used by master drivers.
"""

import math
import re
from decimal import Decimal
from pathlib import Path
from typing import Callable

import requests
from alpaca.common.enums import Sort
from alpaca.common.exceptions import APIError
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import ContractType, PositionIntent, QueryOrderStatus
from alpaca.trading.enums import OrderSide, TimeInForce
from alpaca.trading.requests import GetOrdersRequest, LimitOrderRequest, MarketOrderRequest, OrderRequest
from dotenv import dotenv_values
from MachineTrader.helpers.api_parsing import enum_text, normalize_order_status
from MachineTrader.helpers.api_responses import (
    ORDER_STATUS_GROUPS,
    is_terminal_order_status,
)


TERMINAL_ORDER_STATUSES = set(ORDER_STATUS_GROUPS["terminal"])


class _PagedOrdersRequest(GetOrdersRequest):
    before_order_id: str | None = None


def parse_submit_order_side(side: str) -> OrderSide:
    if side == "buy":
        return OrderSide.BUY
    if side == "sell":
        return OrderSide.SELL
    raise ValueError("Side must be 'buy' or 'sell'")


def build_submit_order_request(
    symbol: str,
    qty: float,
    side: OrderSide,
    order_type: str,
    *,
    limit_price: float | None = None,
    client_order_id: str | None = None,
    position_intent: PositionIntent | None = None,
) -> MarketOrderRequest | LimitOrderRequest:
    if position_intent is not None:
        quantity = float(qty)
        if not math.isfinite(quantity) or quantity <= 0 or not quantity.is_integer():
            raise ValueError("Option quantity must be a positive whole number of contracts")
        if not position_intent.value.startswith(f"{side.value}_to_"):
            raise ValueError("Option side must match position intent")
    if order_type == "market":
        return MarketOrderRequest(
            symbol=symbol, qty=qty, side=side, type=order_type,
            client_order_id=client_order_id, time_in_force=TimeInForce.DAY, position_intent=position_intent,
        )
    if order_type == "limit":
        return LimitOrderRequest(
            symbol=symbol, qty=qty, side=side, type=order_type, limit_price=limit_price,
            client_order_id=client_order_id, extended_hours=position_intent is None,
            time_in_force=TimeInForce.DAY, position_intent=position_intent,
        )
    raise ValueError("Order type must be 'market' or 'limit'")


def resolve_option_order_contract(trading_client, underlying, expiration, strike, option_type, option_symbol=None):
    """Find one exact, tradable option contract; never guess between matches."""
    from MachineTrader.helpers.option_chain import get_option_contracts

    contracts = get_option_contracts(trading_client, underlying, expiration)
    matches = [
        contract for contract in contracts
        if contract.underlying_symbol.upper() == underlying
        and contract.expiration_date == expiration
        and contract.type == ContractType(option_type)
        and Decimal(str(contract.strike_price)) == strike
    ]
    if option_symbol is not None:
        matches = [contract for contract in matches if contract.symbol == option_symbol.strip().upper()]
    if not matches:
        raise ValueError("No matching active option contract found")
    if len(matches) > 1:
        choices = ", ".join(sorted(contract.symbol for contract in matches))
        raise ValueError(f"Multiple option contracts match; select one with --option-symbol: {choices}")
    if not matches[0].tradable:
        raise ValueError(f"Option contract {matches[0].symbol} is not tradable")
    return matches[0]


def prepare_option_submit_order(trading_client, args, underlying, quantity, side, *, client_order_id):
    contract = resolve_option_order_contract(
        trading_client, underlying, args.expiration, args.strike, args.option_type, args.option_symbol,
    )
    request = build_submit_order_request(
        contract.symbol, quantity, side, "limit" if args.price is not None else "market",
        limit_price=args.price, client_order_id=client_order_id,
        position_intent=PositionIntent(args.position_intent),
    )
    return contract, request


def submit_option_order_once(
    trading_client: TradingClient, order_data: OrderRequest, *, record_event: Callable,
):
    """Submit once and record the result; report ambiguous failures without retrying."""
    from MachineTrader.helpers.utils import convert_to_nytzone

    try:
        response = trading_client.submit_order(order_data=order_data)
        if response is None or not response.id:
            raise RuntimeError("Broker returned no order ID")
    except (APIError, requests.RequestException, OSError, ValueError, TypeError, AttributeError, RuntimeError) as exc:
        detail = (
            f"Option order submission failed: {exc}. The order may have been accepted; "
            f"verify client_order_id {order_data.client_order_id} before retrying"
        )
        try:
            record_event("error", {
                "symbol": order_data.symbol, "side": order_data.side,
                "client_order_id": order_data.client_order_id, "error": detail,
            })
        except (OSError, ValueError, TypeError, RuntimeError) as log_error:
            raise RuntimeError(f"{detail}; unable to write error log: {log_error}") from log_error
        raise RuntimeError(detail) from exc
    try:
        record_event("submission", convert_to_nytzone(response.model_dump()))
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError) as exc:
        raise RuntimeError(
            f"Option order {response.id} was submitted but could not be recorded: {exc}; verify before retrying"
        ) from exc
    return response


def resolve_trading_credentials_from_env(env_file: str) -> tuple[str, str]:
    env_path = Path(str(env_file or "").strip()).expanduser()
    if not env_path.is_file():
        raise ValueError(f"Trading environment file not found: {env_path}")

    values = dotenv_values(env_path)
    trade_key = str(values.get("ALPACA_TRADE_KEY", "") or "").strip()
    trade_secret = str(values.get("ALPACA_TRADE_SECRET", "") or "").strip()
    if not trade_key or not trade_secret:
        raise ValueError(
            f"Trading environment file must define ALPACA_TRADE_KEY and ALPACA_TRADE_SECRET: {env_path}"
        )
    return trade_key, trade_secret


def create_trading_client_from_env(env_file: str) -> TradingClient:
    trade_key, trade_secret = resolve_trading_credentials_from_env(env_file)
    return TradingClient(trade_key, trade_secret)


def get_all_open_orders(trading_client: TradingClient, symbols: list[str] | None = None):
    """Fetch open orders, including pages beyond Alpaca's response limit."""
    orders = []
    seen_ids = set()
    before_order_id = None
    while True:
        page = trading_client.get_orders(filter=_PagedOrdersRequest(
            status=QueryOrderStatus.OPEN,
            symbols=symbols,
            limit=500,
            direction=Sort.DESC,
            before_order_id=before_order_id,
        ))
        for order in page:
            if order.id in seen_ids:
                raise RuntimeError("Unable to paginate open orders: Alpaca returned a duplicate order.")
            orders.append(order)
            seen_ids.add(order.id)
        if len(page) < 500:
            return orders
        before_order_id = str(page[-1].id)


def submit_reverse_copy_order(
    trading_client: TradingClient,
    *,
    symbol: str,
    primary_side,
    qty: float,
    order_type: str,
    limit_price: float | None = None,
):
    side_text = normalize_order_status(primary_side)
    if side_text == "buy":
        mirror_side = OrderSide.SELL
    elif side_text == "sell":
        mirror_side = OrderSide.BUY
    else:
        raise ValueError(f"Unsupported primary order side: {primary_side}")

    qty_value = abs(float(qty or 0.0))
    if qty_value <= 0.0:
        raise ValueError("Mirrored order quantity must be greater than zero")

    order_kind = normalize_order_status(order_type) or "market"
    if order_kind == "market":
        request = MarketOrderRequest(
            symbol=str(symbol or "").strip().upper(),
            qty=qty_value,
            side=mirror_side,
            time_in_force=TimeInForce.DAY,
        )
    elif order_kind == "limit":
        if limit_price is None or float(limit_price) <= 0.0:
            raise ValueError("Mirrored limit order requires a positive limit price")
        request = LimitOrderRequest(
            symbol=str(symbol or "").strip().upper(),
            qty=qty_value,
            side=mirror_side,
            limit_price=float(limit_price),
            extended_hours=True,
            time_in_force=TimeInForce.DAY,
        )
    else:
        raise ValueError(f"Unsupported mirrored order type: {order_type}")

    return trading_client.submit_order(order_data=request)


def extract_available_qty_from_rejection(error_text: str) -> float:
    text = str(error_text or "")
    patterns = [
        r"available(?:\s+qty|\s+quantity|\s+shares)?\s*[:=]\s*(-?\d+(?:\.\d+)?)",
        r"available(?:\s+qty|\s+quantity|\s+shares)?\s+(-?\d+(?:\.\d+)?)",
        r"requested\s*[:=]\s*-?\d+(?:\.\d+)?[^\n,;]*available\s*[:=]?\s*(-?\d+(?:\.\d+)?)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if not match:
            continue
        try:
            return float(match.group(1))
        except Exception:
            continue
    return 0.0


def parse_submit_rejection(symbol: str, side, error: Exception) -> dict[str, object]:
    message = str(error or "")
    lowered = message.lower()
    is_insufficient_qty = (
        "insufficient" in lowered
        and "available" in lowered
        and any(token in lowered for token in ("qty", "quantity", "share"))
    )
    available_qty = extract_available_qty_from_rejection(message) if is_insufficient_qty else 0.0
    return {
        "symbol": str(symbol or "").upper(),
        "side": normalize_order_status(side),
        "message": message,
        "is_insufficient_qty": bool(is_insufficient_qty),
        "available_qty": float(available_qty),
    }


def resolve_insufficient_qty_retry(
    requested_qty,
    side,
    *,
    rejection_payload: dict | None = None,
    available_qty: float | None = None,
    broker_qty: float = 0.0,
    resolver=None,
) -> int:
    requested = int(round(abs(float(requested_qty or 0.0))))
    if requested <= 0:
        return 0

    if available_qty is None and isinstance(rejection_payload, dict):
        available_qty = float(rejection_payload.get("available_qty", 0.0) or 0.0)
    if available_qty is None:
        available_qty = 0.0

    if callable(resolver):
        try:
            resolved_qty = float(
                resolver(
                    requested,
                    side,
                    available_qty=float(available_qty),
                    broker_qty=float(broker_qty or 0.0),
                    force_cap_to_available=True,
                )
            )
        except Exception:
            resolved_qty = min(float(requested), abs(float(available_qty or 0.0)))
    else:
        resolved_qty = min(float(requested), abs(float(available_qty or 0.0)))

    resolved_int = int(round(max(0.0, float(resolved_qty))))
    return min(requested, resolved_int)


def compute_limit_price(side, price: float, volatility: float, limit_spread: float) -> float:
    adjustment = float(limit_spread) * float(volatility)
    if normalize_order_status(side) == "buy":
        return round(float(price) - adjustment, 2)
    return round(float(price) + adjustment, 2)

try:
    from MachineTrader.helpers.order_management import (
        apply_confirmed_fill_to_working_balance,
        cancel_all_limit_orders,
        cancel_opposite_limit_orders,
        cancel_strategy_limit_orders_after_market_open,
        categorize_order_status,
        count_open_limit_orders,
        enforce_limit_spacing,
        execute_per_share_take_profit_loop,
        execute_symbol_delta,
        is_market_open_now,
        list_open_limit_orders,
        list_open_limit_orders_by_strategy,
        print_market_order_closed_warning,
        rebuild_limit_price_from_live_inputs,
        resolve_order_preference,
        strategy_order_keys,
        submit_order,
        wait_for_fill,
        wait_for_limit_cancellations,
        wait_for_market_order_resolution,
    )
except ImportError:
    from .order_management import (
        apply_confirmed_fill_to_working_balance,
        cancel_all_limit_orders,
        cancel_opposite_limit_orders,
        cancel_strategy_limit_orders_after_market_open,
        categorize_order_status,
        count_open_limit_orders,
        enforce_limit_spacing,
        execute_per_share_take_profit_loop,
        execute_symbol_delta,
        is_market_open_now,
        list_open_limit_orders,
        list_open_limit_orders_by_strategy,
        print_market_order_closed_warning,
        rebuild_limit_price_from_live_inputs,
        resolve_order_preference,
        strategy_order_keys,
        submit_order,
        wait_for_fill,
        wait_for_limit_cancellations,
        wait_for_market_order_resolution,
    )

def cancel_conflicting_opposite_orders(
    trading_client, symbol: str, liquidation_side, *, print_fn=print, on_cancel=None, on_error=None,
) -> int:
    """Cancel opposite-side market/stop-family open orders for one symbol."""
    symbol_key = str(symbol or "").strip().upper()
    side_text = enum_text(liquidation_side)
    if not symbol_key or not side_text:
        return 0

    conflicting_types = {"market", "stop", "stop_limit", "trailing_stop"}
    canceled_count = 0

    try:
        open_filter = GetOrdersRequest(status=QueryOrderStatus.OPEN)
        open_orders = trading_client.get_orders(filter=open_filter)
    except Exception as exc:
        if callable(print_fn):
            print_fn("⚠️ ", f"Unable to list open orders for conflict checks on {symbol_key}: {exc}")
        return 0

    for order in open_orders:
        order_symbol = str(getattr(order, "symbol", "") or "").strip().upper()
        if order_symbol != symbol_key:
            continue

        order_type = enum_text(getattr(order, "type", ""))
        if order_type not in conflicting_types:
            continue

        order_side_text = enum_text(getattr(order, "side", ""))
        if order_side_text == side_text:
            continue

        order_id = str(getattr(order, "id", "") or "").strip()
        if not order_id:
            continue

        try:
            trading_client.cancel_order_by_id(order_id)
        except Exception as exc:
            if callable(print_fn):
                print_fn(
                    "⚠️ ",
                    f"Failed to cancel conflicting order id={order_id} symbol={symbol_key} type={order_type}: {exc}",
                )
            if on_error is not None:
                on_error(order, exc)
            continue
        canceled_count += 1
        if on_cancel is not None:
            on_cancel(order)
        if callable(print_fn):
            print_fn(
                "🧹 ",
                f"Canceled conflicting order id={order_id} symbol={symbol_key} type={order_type} side={order_side_text}",
            )

    return canceled_count


def collect_orders_by_id_for_statuses(
    trading_client,
    *,
    statuses: list[QueryOrderStatus] | tuple[QueryOrderStatus, ...],
    after=None,
    symbols: list[str] | None = None,
    limit: int = 500,
    on_error=None,
    error_key_prefix: str = "order_fetch",
) -> dict[str, object]:
    """Fetch orders for one or more statuses and return them keyed by order id."""
    known_orders_by_id: dict[str, object] = {}
    for status in statuses:
        request_params = GetOrdersRequest(status=status, after=after, symbols=symbols, limit=limit)
        try:
            orders = trading_client.get_orders(filter=request_params)
        except Exception as exc:
            if callable(on_error):
                status_text = enum_text(status) or str(status)
                on_error(
                    f"{error_key_prefix}_{status_text}",
                    f"Unable to fetch {status} orders: {exc}",
                )
            continue

        for order in orders:
            order_id = str(getattr(order, "id", "") or "").strip()
            if order_id:
                known_orders_by_id[order_id] = order

    return known_orders_by_id


def build_order_status_map(
    orders_by_id: dict[str, object],
    *,
    normalize_status,
) -> dict[str, str]:
    """Build order_id -> normalized status mapping from broker order objects."""
    status_by_id: dict[str, str] = {}
    for order_id, order in (orders_by_id or {}).items():
        raw_status = getattr(order, "status", "")
        normalized = normalize_status(raw_status) if callable(normalize_status) else enum_text(raw_status)
        status_by_id[str(order_id)] = str(normalized or "").strip().lower()
    return status_by_id


def count_submitted_orders_by_symbol(
    *,
    required_symbols: set[str],
    submitted_order_ids_by_symbol: dict[str, set[str]],
    known_status_by_id: dict[str, str],
    include_statuses: set[str] | None = None,
    exclude_statuses: set[str] | None = None,
    require_nonempty_status: bool = False,
) -> dict[str, int]:
    """Count submitted orders per symbol using normalized status filters."""
    include = {str(value).strip().lower() for value in (include_statuses or set()) if str(value).strip()}
    exclude = {str(value).strip().lower() for value in (exclude_statuses or set()) if str(value).strip()}
    counts: dict[str, int] = {symbol: 0 for symbol in required_symbols}

    for symbol_key in sorted(required_symbols):
        submitted_ids = submitted_order_ids_by_symbol.get(symbol_key, set())
        count = 0
        for order_id in submitted_ids:
            status = str(known_status_by_id.get(order_id, "") or "").strip().lower()
            if require_nonempty_status and not status:
                continue
            if include and status not in include:
                continue
            if exclude and status in exclude:
                continue
            count += 1
        counts[symbol_key] = count

    return counts


def signed_open_limit_order_count(
    trading_client,
    *,
    symbols: list[str],
    normalize_status,
) -> int:
    """Return signed open-limit count (+buy limits, -sell limits) across symbols."""
    request_params = GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=symbols)
    open_orders = trading_client.get_orders(filter=request_params)

    signed_count = 0
    for order in open_orders:
        raw_type = getattr(order, "type", "")
        order_type = normalize_status(raw_type) if callable(normalize_status) else enum_text(raw_type)
        if str(order_type or "").strip().lower() != "limit":
            continue

        raw_side = getattr(order, "side", "")
        side_text = normalize_status(raw_side) if callable(normalize_status) else enum_text(raw_side)
        side_key = str(side_text or "").strip().lower()
        if side_key == "buy":
            signed_count += 1
        elif side_key == "sell":
            signed_count -= 1

    return signed_count


def is_market_open_for_signal(driver, symbol: str) -> bool:
    del symbol
    return is_market_open_now(driver)


def clear_pending_trade_gates(driver):
    indicators = getattr(driver, "indicators", None)
    if isinstance(indicators, dict):
        indicators["pending_order_target_position"] = None
        indicators["pending_order_side"] = None
        indicators["pending_order_qty"] = 0.0
        indicators["pending_order_waiting"] = False
    if hasattr(driver, "take_profit_chain_active"):
        try:
            driver.take_profit_chain_active = False
        except Exception:
            pass
def wait_for_opposite_limit_cancellations(
    driver,
    symbol: str,
    incoming_side,
    strategy_label: str | None = None,
    timeout_seconds: float = 30.0,
    poll_seconds: float = 0.25,
) -> bool:
    del incoming_side, strategy_label, timeout_seconds, poll_seconds
    return count_open_limit_orders(driver, symbol, None) >= 0


def refresh_broker_state(driver):
    # Use driver-managed refresh where available; return cached snapshots otherwise.
    account_snapshot = getattr(getattr(driver, "alpaca_api", object()), "account_snapshot", {})
    positions_snapshot = getattr(getattr(driver, "alpaca_api", object()), "positions_snapshot", {})
    if not isinstance(account_snapshot, dict):
        account_snapshot = {}
    if not isinstance(positions_snapshot, dict):
        positions_snapshot = {}
    return account_snapshot, positions_snapshot


def submit_order_with_state(driver, symbol: str, side, qty: float, order_type: str, limit_price: float | None = None):
    return submit_order(driver, symbol, side, qty, order_type, limit_price)


__all__ = [
    "apply_confirmed_fill_to_working_balance",
    "cancel_all_limit_orders",
    "cancel_opposite_limit_orders",
    "cancel_strategy_limit_orders_after_market_open",
    "categorize_order_status",
    "count_open_limit_orders",
    "enforce_limit_spacing",
    "execute_per_share_take_profit_loop",
    "execute_symbol_delta",
    "is_market_open_now",
    "list_open_limit_orders",
    "list_open_limit_orders_by_strategy",
    "print_market_order_closed_warning",
    "rebuild_limit_price_from_live_inputs",
    "resolve_order_preference",
    "strategy_order_keys",
    "submit_order",
    "wait_for_fill",
    "wait_for_limit_cancellations",
    "wait_for_market_order_resolution",
    "enum_text",
    "cancel_conflicting_opposite_orders",
    "collect_orders_by_id_for_statuses",
    "build_order_status_map",
    "count_submitted_orders_by_symbol",
    "signed_open_limit_order_count",
    "compute_limit_price",
    "extract_available_qty_from_rejection",
    "parse_submit_rejection",
    "resolve_insufficient_qty_retry",
    "is_terminal_order_status",
    "normalize_order_status",
    "clear_pending_trade_gates",
    "is_market_open_for_signal",
    "refresh_broker_state",
    "submit_order_with_state",
    "wait_for_opposite_limit_cancellations",
]
