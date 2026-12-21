"""Compatibility import for the shared Supabase data-credential helper.

Use the shared helper rather than invoking this module as a command::

    from MachineTrader.scripts.supabase import fetch_supabase_data_keys

The function accepts a configuration-file path containing the Supabase
connection settings; see its definition in MachineTrader.helpers.supabase.
"""

from MachineTrader.helpers.supabase import fetch_supabase_data_keys

__all__ = ["fetch_supabase_data_keys"]
