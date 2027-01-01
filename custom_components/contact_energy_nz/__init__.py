"""Contact Energy NZ integration for Home Assistant."""

from __future__ import annotations

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import ContactEnergyClient
from .coordinator import (
    AccountCoordinator,
    ContactEnergyConfigEntry,
    ContactEnergyRuntime,
    UsageCoordinator,
)
from .entity import register_account_devices

PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]


async def async_setup_entry(
    hass: HomeAssistant, entry: ContactEnergyConfigEntry
) -> bool:
    """Set up one Contact Energy login."""
    client = ContactEnergyClient(
        async_get_clientsession(hass), entry.data[CONF_EMAIL], entry.data[CONF_PASSWORD]
    )
    account = AccountCoordinator(hass, entry, client)
    await account.async_config_entry_first_refresh()
    register_account_devices(hass, entry, account)
    usage = UsageCoordinator(hass, entry, client, account)
    entry.runtime_data = ContactEnergyRuntime(client, account, usage)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # The first import makes a request per day, so it must not hold up startup.
    entry.async_create_background_task(
        hass, usage.async_refresh(), f"{entry.domain} first usage import"
    )
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: ContactEnergyConfigEntry
) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
