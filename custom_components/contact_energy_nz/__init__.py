"""Contact Energy NZ integration for Home Assistant."""

from __future__ import annotations

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant, callback

from .api import ContactEnergyClient
from .config_flow import new_session, new_title
from .const import CONF_HISTORY_DONE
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
    email, password = entry.data[CONF_EMAIL], entry.data[CONF_PASSWORD]
    session = new_session(hass)
    # If the last try failed, keep its client, which knows how long to wait before
    # sending the password again. That try's session has been closed.
    earlier: ContactEnergyRuntime | None = getattr(entry, "runtime_data", None)
    if earlier is not None and earlier.client.can_carry_on(email, password):
        client = earlier.client
        client.session = session
    else:
        client = ContactEnergyClient(session, email, password)
    account = AccountCoordinator(hass, entry, client)
    usage = UsageCoordinator(hass, entry, client, account)
    # Set before anything can fail, so that diagnostics can show what went wrong.
    entry.runtime_data = ContactEnergyRuntime(client, account, usage)
    await account.async_config_entry_first_refresh()
    register_account_devices(hass, entry, account)

    @callback
    def handle_account_update() -> None:
        """Prepare for new accounts and services before their sensors are added."""
        register_account_devices(hass, entry, account)
        if usage.has_new_contract():
            # In the background, so that changing a setting doesn't wait for it.
            entry.async_create_background_task(
                hass, usage.async_request_refresh(), f"{entry.domain} new service"
            )

    entry.async_on_unload(account.async_add_listener(handle_account_update))
    # Updates stop when nothing listens, but history should carry on even if every
    # usage sensor is disabled.
    entry.async_on_unload(usage.async_add_listener(lambda: None))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # The first import can take hundreds of requests, so it mustn't hold up startup.
    entry.async_create_background_task(
        hass, usage.async_refresh(), f"{entry.domain} first usage import"
    )
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: ContactEnergyConfigEntry
) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_migrate_entry(
    hass: HomeAssistant, entry: ContactEnergyConfigEntry
) -> bool:
    """Bring a login saved by an earlier version up to date."""
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        # Earlier versions could leave gaps, so look through all of it once more.
        data = {k: v for k, v in entry.data.items() if k != CONF_HISTORY_DONE}
        title = entry.title
        if title == entry.data[CONF_EMAIL]:
            title = new_title(hass)
        hass.config_entries.async_update_entry(
            entry, data=data, title=title, minor_version=2
        )
    return True
