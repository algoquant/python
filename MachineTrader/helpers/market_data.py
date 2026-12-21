"""Shared Alpaca stock market-data feed configuration."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
import math
from pathlib import Path
from typing import Any

import requests
import websockets
from alpaca.common.exceptions import APIError
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.live.stock import StockDataStream
from alpaca.data.live.websocket import RunState
from alpaca.data.enums import DataFeed
from alpaca.data.requests import StockLatestBarRequest, StockLatestQuoteRequest, StockLatestTradeRequest
from alpaca.trading.enums import OrderSide
from dotenv import dotenv_values
from MachineTrader.helpers.timestamp_utils import coerce_market_datetime_ny


class MarketDataError(RuntimeError):
    """An Alpaca market-data operation failed."""


def market_data_error(operation: str, error: object) -> MarketDataError:
    detail = str(error).strip() or type(error).__name__
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int) and str(status) not in detail:
        detail = f"HTTP {status}: {detail}"
    return MarketDataError(f"Alpaca market data error ({operation}): {detail}")


def require_positive_price(value: object, description: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"Invalid {description}")
    price = float(value)
    if not math.isfinite(price) or price <= 0:
        raise ValueError(f"Invalid {description}")
    return price


def quote_prices(quote, symbol: str) -> tuple[float, float]:
    return (
        require_positive_price(quote.ask_price, f"ask price for {symbol}"),
        require_positive_price(quote.bid_price, f"bid price for {symbol}"),
    )


def fetch_order_reference_quote(
    client: StockHistoricalDataClient, symbol: str, feed: DataFeed, side: OrderSide, *, validate_both: bool = False,
) -> tuple[Any, float]:
    if side not in (OrderSide.BUY, OrderSide.SELL):
        raise ValueError("Side must be 'buy' or 'sell'")
    with market_data_errors(f"latest quote for {symbol}"):
        request = StockLatestQuoteRequest(symbol_or_symbols=symbol, feed=feed)
        quote = client.get_stock_latest_quote(request)[symbol]
        if validate_both:
            ask, bid = quote_prices(quote, symbol)
            price = ask if side == OrderSide.BUY else bid
        elif side == OrderSide.BUY:
            price = require_positive_price(quote.ask_price, f"ask price for {symbol}")
        else:
            price = require_positive_price(quote.bid_price, f"bid price for {symbol}")
    return quote, price


def fetch_latest_stock_quotes(
    client: StockHistoricalDataClient, symbols: list[str], feed: DataFeed,
) -> dict[str, tuple[float | None, float | None]]:
    request = StockLatestQuoteRequest(symbol_or_symbols=symbols, feed=feed)
    quotes = client.get_stock_latest_quote(request)
    return {symbol: (quotes[symbol].ask_price, quotes[symbol].bid_price) for symbol in symbols}


def fetch_latest_stock_trades(
    client: StockHistoricalDataClient, symbols: list[str], feed: DataFeed,
) -> dict[str, tuple[float | None, float | None]]:
    request = StockLatestTradeRequest(symbol_or_symbols=symbols, feed=feed)
    trades = client.get_stock_latest_trade(request)
    return {symbol: (trades[symbol].price, trades[symbol].size) for symbol in symbols}


def fetch_latest_stock_bars(
    client: StockHistoricalDataClient, symbols: list[str], feed: DataFeed,
) -> dict[str, dict[str, Any]]:
    request = StockLatestBarRequest(symbol_or_symbols=symbols, feed=feed)
    bars = client.get_stock_latest_bar(request)
    return {symbol: bars[symbol].model_dump() for symbol in symbols}


def _validate_price_event(event: dict, price_key: str, price_name: str) -> None:
    symbol = str(event.get("S", event.get("symbol", "")) or "").strip()
    if not symbol:
        raise ValueError(f"{price_name} is missing its symbol")
    timestamp = event.get("t", event.get("timestamp"))
    if callable(getattr(timestamp, "to_datetime", None)):
        timestamp = timestamp.to_datetime()
    if coerce_market_datetime_ny(timestamp, fallback_to_now=False) is None:
        raise ValueError(f"{price_name} for {symbol} has an invalid timestamp")
    require_positive_price(event.get(price_key, event.get("close" if price_key == "c" else "price")), f"{price_name} for {symbol}")


def validate_bar_event(event: dict) -> None:
    _validate_price_event(event, "c", "Bar")


@contextmanager
def market_data_errors(operation: str, *, extra_exceptions: tuple[type[Exception], ...] = ()):
    """Translate failures at an Alpaca data boundary into a shared error."""
    try:
        yield
    except MarketDataError:
        raise
    except (
        APIError, requests.RequestException, websockets.WebSocketException,
        OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError, OverflowError,
    ) + extra_exceptions as exc:
        raise market_data_error(operation, exc) from exc


@contextmanager
def stop_on_market_data_error(operation: str, *, extra_exceptions: tuple[type[Exception], ...] = ()):
    """Exit with a concise error when a market-data operation fails."""
    try:
        with market_data_errors(operation, extra_exceptions=extra_exceptions):
            yield
    except MarketDataError as exc:
        raise SystemExit(str(exc)) from exc


class FailFastStockDataStream(StockDataStream):
    """Stop instead of silently retrying errors inside alpaca-py's stream loop."""

    async def _drive_run(self, run: RunState) -> None:
        # Preserve the SDK's run reservation and stop handling without retries.
        run.loop = asyncio.get_running_loop()
        self._loop = run.loop
        try:
            if not await self._wait_for_market_subscription(run) or run.stopping:
                return
            await self._start_ws()
            if run.stopping:
                return
            await self._send_subscribe_msg()
            if run.stopping:
                return
            self._running = True
            if await self._consume(run):
                raise MarketDataError("Alpaca market data error (stream): connection became stale")
        finally:
            try:
                await self.close()
            finally:
                if self._run is run:
                    self._run = None

    async def _dispatch(self, message):
        if message.get("T") == "error":
            raise market_data_error("stream", f"{message.get('msg', 'server error')} (code {message.get('code', 'unknown')})")
        if message.get("T") in ("b", "u", "d"):
            validate_bar_event(message)
        elif message.get("T") == "t":
            _validate_price_event(message, "p", "Trade")
        await super()._dispatch(message)


def add_feed_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--feed",
        type=str.lower,
        choices=("iex", "sip"),
        default=None,
        help="Market-data feed: overrides DATA_FEED in the env file (default: iex).",
    )


def resolve_data_feed(feed: str | None, env_file: str | Path | None) -> DataFeed:
    if feed is None:
        path = Path(env_file).expanduser() if env_file else None
        values = dotenv_values(path) if path is not None and path.exists() else {}
        feed = values.get("DATA_FEED") or "iex"
    value = str(feed).strip().lower()
    if value not in ("iex", "sip"):
        raise ValueError(f"Invalid DATA_FEED {feed!r}; expected 'iex' or 'sip'.")
    return DataFeed(value)


def resolve_iex_data_credentials(
    feed: DataFeed | None, config_file: str | Path | None,
) -> tuple[str, str] | None:
    """Return config-file trading credentials for IEX, leaving other feeds unchanged."""
    if feed != DataFeed.IEX:
        return None
    if not config_file:
        raise ValueError("IEX data requires a configuration file with ALPACA_TRADE_KEY and ALPACA_TRADE_SECRET.")
    path = Path(config_file).expanduser()
    if not path.is_file():
        raise ValueError(f"IEX data configuration file not found: {path}")
    values = dotenv_values(path, interpolate=False)
    key = (values.get("ALPACA_TRADE_KEY") or "").strip()
    secret = (values.get("ALPACA_TRADE_SECRET") or "").strip()
    if not key or not secret:
        raise ValueError(f"IEX data requires ALPACA_TRADE_KEY and ALPACA_TRADE_SECRET in {path}.")
    return key, secret
