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
    runtime = entry.runtime_data
    for account_id in runtime.account.data.accounts:
        await runtime.client.async_probe_bill(account_id)
    return {
        "note": "Field names and types only. No values from your account are included.",
        "accounts": len(runtime.account.data.accounts),
        "contracts": dict(
            Counter(c.kind for c in runtime.account.data.contracts.values())
        ),
        "account_update_ok": runtime.account.last_update_success,
        "usage_update_ok": runtime.usage.last_update_success,
        "responses": runtime.client.shapes,
    }
