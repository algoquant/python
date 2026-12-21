"""Shared Alpaca asset retrieval."""

from alpaca.trading.client import TradingClient
from alpaca.trading.enums import AssetStatus
from alpaca.trading.models import Asset
from alpaca.trading.requests import GetAssetsRequest


def fetch_active_assets(api_key: str, secret_key: str, base_url: str) -> list[Asset]:
    """Fetch active assets using the configured trading endpoint."""
    if not api_key or not secret_key:
        raise ValueError("Missing ALPACA_TRADE_KEY or ALPACA_TRADE_SECRET in config file")
    client = TradingClient(api_key, secret_key, url_override=base_url)
    assets = client.get_all_assets(GetAssetsRequest(status=AssetStatus.ACTIVE))
    if not isinstance(assets, list):
        raise ValueError("Alpaca returned an invalid active-assets response")
    return assets
