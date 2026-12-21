from __future__ import annotations

import os
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
from alpaca.trading.client import TradingClient

from .parse_args import resolve_output_path


def fetch_account_configuration(trading_client: TradingClient) -> dict[str, Any]:
    """Fetch configuration without requiring fields from the SDK model."""
    config = trading_client.get("/account/configurations")
    if not isinstance(config, dict):
        raise ValueError("Alpaca account configuration response must be an object.")
    missing = {"fractional_trading", "max_margin_multiplier", "no_shorting"} - config.keys()
    if missing:
        raise ValueError(
            "Alpaca account configuration response is missing fields: "
            + ", ".join(sorted(missing))
        )
    return config


def account_data_filename(
    config_file: str,
    timezone: ZoneInfo = ZoneInfo("America/New_York"),
) -> str:
    date_text = datetime.now(timezone).strftime("%Y%m%d")
    return str(resolve_output_path(config_file, f"account_data_{date_text}.csv"))


def fetch_account_data(
    trading_client,
    timezone: ZoneInfo = ZoneInfo("America/New_York"),
) -> dict | None:
    try:
        account = trading_client.get_account()
        positions = trading_client.get_all_positions()
        account_fields = account.model_dump()
        daytrading_buying_power = account_fields.get("daytrading_buying_power")
        portfolio_value = account_fields.get("portfolio_value")
        return {
            "timestamp": datetime.now(timezone).strftime("%Y-%m-%d %H:%M:%S"),
            "account_number": account.account_number,
            "status": account.status,
            "currency": account.currency,
            "buying_power": float(account.buying_power),
            "regt_buying_power": float(account.regt_buying_power),
            "daytrading_buying_power": (
                float(daytrading_buying_power) if daytrading_buying_power is not None else None
            ),
            "non_marginable_buying_power": float(account.non_marginable_buying_power),
            "cash": float(account.cash),
            "accrued_fees": float(account.accrued_fees),
            "pending_transfer_out": float(account.pending_transfer_out) if account.pending_transfer_out else 0.0,
            "pending_transfer_in": float(account.pending_transfer_in) if account.pending_transfer_in else 0.0,
            "portfolio_value": float(portfolio_value if portfolio_value is not None else account.equity),
            "pattern_day_trader": account_fields.get("pattern_day_trader"),
            "trading_blocked": account.trading_blocked,
            "transfers_blocked": account.transfers_blocked,
            "account_blocked": account.account_blocked,
            "created_at": account.created_at.strftime("%Y-%m-%d %H:%M:%S") if account.created_at else None,
            "trade_suspended_by_user": account.trade_suspended_by_user,
            "multiplier": account.multiplier,
            "shorting_enabled": account.shorting_enabled,
            "equity": float(account.equity),
            "last_equity": float(account.last_equity),
            "long_market_value": float(account.long_market_value) if account.long_market_value else 0.0,
            "short_market_value": float(account.short_market_value) if account.short_market_value else 0.0,
            "initial_margin": float(account.initial_margin) if account.initial_margin else 0.0,
            "maintenance_margin": float(account.maintenance_margin) if account.maintenance_margin else 0.0,
            "last_maintenance_margin": float(account.last_maintenance_margin) if account.last_maintenance_margin else 0.0,
            "sma": float(account.sma) if account.sma else 0.0,
            "daytrade_count": account_fields.get("daytrade_count"),
            "num_positions": len(positions),
            "total_position_value": sum(float(pos.market_value) if pos.market_value else 0.0 for pos in positions),
            "unrealized_pl": sum(float(pos.unrealized_pl) if pos.unrealized_pl else 0.0 for pos in positions),
            "unrealized_plpc": (
                sum(float(pos.unrealized_plpc) if pos.unrealized_plpc else 0.0 for pos in positions) / len(positions)
                if positions
                else 0.0
            ),
        }
    except Exception as exc:
        print(f"❌ Error fetching account data: {exc}")
        return None


def append_account_data_csv(
    data: dict,
    config_file: str,
    timezone: ZoneInfo = ZoneInfo("America/New_York"),
) -> str | None:
    try:
        filename = account_data_filename(config_file, timezone)
        frame = pd.DataFrame([data])
        frame.to_csv(filename, mode="a", header=not os.path.exists(filename), index=False)
        return filename
    except Exception as exc:
        print(f"❌ Error saving to CSV: {exc}")
        return None
