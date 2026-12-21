"""Fetch and export a complete, expiration-specific Alpaca option chain."""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from itertools import zip_longest
from pathlib import Path
from zoneinfo import ZoneInfo

from alpaca.data.historical import OptionHistoricalDataClient
from alpaca.data.requests import OptionBarsRequest, OptionChainRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import ContractType
from alpaca.trading.requests import GetCalendarRequest, GetOptionContractsRequest
from dotenv import dotenv_values

from MachineTrader.helpers.broker_orders import resolve_trading_credentials_from_env
from MachineTrader.helpers.parse_args import resolve_output_path


NY = ZoneInfo("America/New_York")
OPTION_CHAIN_COLUMNS = (
    "Call Symbol", "Call OI", "Call Vol", "Call Delta", "Call IV (%)",
    "Call Chg", "Call Bid", "Call Ask", "Call Last", "Strike",
    "Put Last", "Put Bid", "Put Ask", "Put Chg", "Put IV (%)",
    "Put Delta", "Put Vol", "Put OI", "Put Symbol",
)


def create_option_chain_clients(config_file: str) -> tuple[TradingClient, OptionHistoricalDataClient]:
    credentials = resolve_trading_credentials_from_env(config_file)
    values = dotenv_values(Path(config_file).expanduser())
    base_url = str(values.get("ALPACA_BASE_URL") or "").strip() or None
    return TradingClient(*credentials, url_override=base_url), OptionHistoricalDataClient(*credentials)


def get_option_contracts(client: TradingClient, symbol: str, expiration: date):
    """Fetch every page of active contracts, including their deliverables."""
    contracts = []
    seen_symbols = set()
    seen_tokens = set()
    token = None
    while True:
        page = client.get_option_contracts(GetOptionContractsRequest(
            underlying_symbols=[symbol], expiration_date=expiration,
            expiration_date_gte=expiration, expiration_date_lte=expiration,
            show_deliverables=True, limit=10000, page_token=token,
        ))
        if page.option_contracts is None:
            raise RuntimeError("Alpaca returned no option contract list.")
        for contract in page.option_contracts:
            if contract.symbol in seen_symbols:
                raise RuntimeError(f"Duplicate option contract returned: {contract.symbol}")
            seen_symbols.add(contract.symbol)
            contracts.append(contract)
        token = page.next_page_token
        if not token:
            return contracts
        if token in seen_tokens:
            raise RuntimeError("Alpaca returned a repeated option-contract page token.")
        seen_tokens.add(token)


def get_option_chain_rows(
    trading_client: TradingClient, data_client: OptionHistoricalDataClient,
    symbol: str, expiration: date, *, now: datetime | None = None,
) -> list[dict]:
    """Join contract metadata, snapshots and session bars without dropping contracts."""
    now = now or datetime.now(NY)
    if now.tzinfo is None:
        raise ValueError("The option-chain timestamp must include a timezone.")
    today = now.astimezone(NY).date()
    contracts = get_option_contracts(trading_client, symbol, expiration)
    if not contracts:
        return []

    calendar = trading_client.get_calendar(GetCalendarRequest(
        start=today - timedelta(days=30), end=today,
    ))
    sessions = sorted(session.date for session in calendar if session.date <= today)
    if len(sessions) < 2:
        raise RuntimeError("Alpaca did not return two recent trading sessions.")
    previous_session, current_session = sessions[-2:]

    snapshots = data_client.get_option_chain(OptionChainRequest(
        underlying_symbol=symbol, expiration_date=expiration,
    ))
    bars = {}
    symbols = [contract.symbol for contract in contracts]
    for offset in range(0, len(symbols), 100):
        response = data_client.get_option_bars(OptionBarsRequest(
            symbol_or_symbols=symbols[offset:offset + 100],
            timeframe=TimeFrame.Day,
            start=datetime.combine(previous_session, time.min, tzinfo=NY),
        ))
        bars.update(response.data)

    groups = defaultdict(lambda: {ContractType.CALL: [], ContractType.PUT: []})
    for contract in contracts:
        if contract.type not in (ContractType.CALL, ContractType.PUT):
            raise ValueError(f"Unsupported option type for {contract.symbol}: {contract.type}")
        deliverables = tuple(sorted(
            json.dumps(item.model_dump(mode="json"), sort_keys=True)
            for item in (contract.deliverables or [])
        ))
        key = (
            contract.strike_price, contract.root_symbol, contract.size,
            contract.multiplier or "", contract.style.value, deliverables,
        )
        groups[key][contract.type].append(contract)

    rows = []
    for key in sorted(groups):
        calls = sorted(groups[key][ContractType.CALL], key=lambda item: item.symbol)
        puts = sorted(groups[key][ContractType.PUT], key=lambda item: item.symbol)
        for call, put in zip_longest(calls, puts):
            call_values = _contract_values(call, snapshots, bars, previous_session, current_session)
            put_values = _contract_values(put, snapshots, bars, previous_session, current_session)
            rows.append({
                "Call Symbol": call_values["symbol"], "Call OI": call_values["oi"],
                "Call Vol": call_values["volume"], "Call Delta": call_values["delta"],
                "Call IV (%)": call_values["iv"], "Call Chg": call_values["change"],
                "Call Bid": call_values["bid"], "Call Ask": call_values["ask"],
                "Call Last": call_values["last"], "Strike": key[0],
                "Put Last": put_values["last"], "Put Bid": put_values["bid"],
                "Put Ask": put_values["ask"], "Put Chg": put_values["change"],
                "Put IV (%)": put_values["iv"], "Put Delta": put_values["delta"],
                "Put Vol": put_values["volume"], "Put OI": put_values["oi"],
                "Put Symbol": put_values["symbol"],
            })
    return rows


def _contract_values(contract, snapshots, bars, previous_session, current_session):
    values = dict.fromkeys(("symbol", "oi", "volume", "delta", "iv", "change", "bid", "ask", "last"))
    if contract is None:
        return values
    values["symbol"] = contract.symbol
    values["oi"] = contract.open_interest
    snapshot = snapshots.get(contract.symbol)
    if snapshot is not None:
        if snapshot.latest_quote is not None:
            values["bid"] = snapshot.latest_quote.bid_price
            values["ask"] = snapshot.latest_quote.ask_price
        if snapshot.latest_trade is not None:
            values["last"] = snapshot.latest_trade.price
        if snapshot.greeks is not None:
            values["delta"] = snapshot.greeks.delta
        if snapshot.implied_volatility is not None:
            values["iv"] = Decimal(str(snapshot.implied_volatility)) * 100

    previous_close = None
    for bar in bars.get(contract.symbol, []):
        if bar.timestamp.tzinfo is None:
            raise ValueError(f"Option bar for {contract.symbol} has no timezone.")
        bar_date = bar.timestamp.astimezone(NY).date()
        if bar_date == current_session:
            values["volume"] = bar.volume
        elif bar_date == previous_session:
            previous_close = bar.close
    if previous_close is None and contract.close_price_date == previous_session:
        previous_close = contract.close_price
    if values["last"] is not None and previous_close is not None:
        values["change"] = Decimal(str(values["last"])) - Decimal(str(previous_close))
    return values


def write_option_chain_csv(config_file: str, symbol: str, expiration: date, rows: list[dict]) -> Path:
    """Write a new snapshot without overwriting an existing file."""
    timestamp = datetime.now(NY).strftime("%Y%m%d_%H%M%S_%f")
    path = resolve_output_path(config_file, f"options_{symbol}_{expiration.isoformat()}_{timestamp}.csv")
    with path.open("x", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=OPTION_CHAIN_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return path
