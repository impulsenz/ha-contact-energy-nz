"""Diagnostics: what the API returned, as field names and types only."""

from __future__ import annotations

from collections import Counter
from typing import Any

from homeassistant.core import HomeAssistant

from .coordinator import ContactEnergyConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ContactEnergyConfigEntry
) -> dict[str, Any]:
    """Return details that are safe to post publicly."""
    found: dict[str, Any] = {
        "note": "Field names and types only. No values from your account are included.",
        "state": entry.state.value,
    }
    # Missing if setup hasn't run, and has no account data if setup failed.
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        return found
    if data := runtime.account.data:
        found["accounts"] = len(data.accounts)
        found["contracts"] = dict(Counter(c.kind for c in data.contracts.values()))
    return {
        **found,
        "account_update_ok": runtime.account.last_update_success,
        "usage_update_ok": runtime.usage.last_update_success,
        "responses": runtime.client.shapes,
    }
