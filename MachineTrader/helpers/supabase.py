"""Helpers for retrieving Alpaca data credentials from Supabase."""

from pathlib import Path
from typing import Any

import requests

from .setup_strat import read_env_file_if_changed


DEFAULT_SUPABASE_ENV_FILE = Path("/Users/jerzy/Develop/trading/config/.env_proxymt4")


def fetch_supabase_data_keys(
    env_file: str | Path = DEFAULT_SUPABASE_ENV_FILE,
) -> dict[str, str]:
    """Fetch the apikey and apisecret for SUPABASE_ROW_NAME from data_key."""
    env_path = Path(env_file).expanduser()
    if not env_path.is_file():
        raise FileNotFoundError(f"Supabase environment file not found: {env_path}")

    env_values, _ = read_env_file_if_changed(str(env_path))
    values: dict[str, Any] = env_values or {}
    supabase_url = str(values.get("SUPABASE_URL", "") or "").strip().rstrip("/")
    supabase_secret_key = str(values.get("SUPABASE_SECRET_KEY", "") or "").strip()
    row_name = str(values.get("SUPABASE_ROW_NAME", "") or "").strip()

    for variable, value in (
        ("SUPABASE_URL", supabase_url),
        ("SUPABASE_SECRET_KEY", supabase_secret_key),
        ("SUPABASE_ROW_NAME", row_name),
    ):
        if not value:
            raise ValueError(f"{variable} is missing from the Supabase environment file.")

    response = requests.get(
        f"{supabase_url}/rest/v1/data_key",
        headers={
            "apikey": supabase_secret_key,
            "Accept": "application/json",
        },
        params={
            "name": f"eq.{row_name}",
            "select": "apikey,apisecret",
        },
        timeout=15,
    )
    response.raise_for_status()
    rows = response.json()

    if not isinstance(rows, list) or len(rows) != 1:
        row_count = len(rows) if isinstance(rows, list) else "an invalid response"
        raise ValueError(
            f"Expected exactly one data_key row named '{row_name}'; found {row_count}."
        )

    row = rows[0]
    if not isinstance(row, dict):
        raise ValueError(f"The data_key row named '{row_name}' is invalid.")

    api_key = str(row.get("apikey") or "").strip()
    api_secret = str(row.get("apisecret") or "").strip()
    if not api_key or not api_secret:
        raise ValueError(
            f"The data_key row named '{row_name}' is missing apikey or apisecret."
        )

    return {"apikey": api_key, "apisecret": api_secret}
