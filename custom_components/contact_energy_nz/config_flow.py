"""Config flow: signs in to Contact Energy before saving anything."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

from aiohttp import ClientSession, DummyCookieJar
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import voluptuous as vol

from .api import CannotConnect, ContactEnergyClient, InvalidAuth
from .const import CONF_INCLUDE_GST, DOMAIN, MANUFACTURER
from .coordinator import accounts_shown
from .models import account_ids

_LOGGER = logging.getLogger(__name__)

_PASSWORD = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)
USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): TextSelector(
            TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username")
        ),
        vol.Required(CONF_PASSWORD): _PASSWORD,
    }
)
PASSWORD_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): _PASSWORD})
OPTIONS_SCHEMA = vol.Schema(
    {vol.Required(CONF_INCLUDE_GST, default=False): BooleanSelector()}
)


def new_title(hass: HomeAssistant) -> str:
    """Return a title for a login.

    Home Assistant writes titles to its log, so it isn't the email address.
    """
    taken = {entry.title for entry in hass.config_entries.async_entries(DOMAIN)}
    title, number = MANUFACTURER, 1
    while title in taken:
        number += 1
        title = f"{MANUFACTURER} {number}"
    return title


def new_session(hass: HomeAssistant) -> ClientSession:
    """Return a session that keeps no cookies, so that two logins can't get mixed up.

    Home Assistant closes it when the login is unloaded, or else when it stops.
    """
    return async_create_clientsession(hass, cookie_jar=DummyCookieJar())


class ContactEnergyConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle setup and signing in again."""

    VERSION = 1
    MINOR_VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> ContactEnergyOptionsFlow:
        """Return the handler for the settings."""
        return ContactEnergyOptionsFlow()

    async def _async_check(
        self, email: str, password: str
    ) -> tuple[list[str], dict[str, str]]:
        """Try the login, and return its accounts and any form errors."""
        client = ContactEnergyClient(new_session(self.hass), email, password)
        try:
            response = await client.async_get_account()
        except InvalidAuth:
            return [], {"base": "invalid_auth"}
        except CannotConnect as err:
            _LOGGER.debug("Setup could not connect: %s", err)
            return [], {"base": "cannot_connect"}
        accounts = account_ids(response)
        return accounts, {} if accounts else {"base": "no_account"}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the Contact Energy login."""
        errors: dict[str, str] = {}
        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            await self.async_set_unique_id(email.lower())
            self._abort_if_unique_id_configured()
            accounts, errors = await self._async_check(email, user_input[CONF_PASSWORD])
            if accounts and accounts_shown(self.hass).issuperset(accounts):
                return self.async_abort(reason="accounts_shown")
            if not errors:
                return self.async_create_entry(
                    title=new_title(self.hass),
                    data={
                        CONF_EMAIL: email,
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    },
                )
            # Keep the email address but never send the password back.
            user_input = {CONF_EMAIL: email}
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start signing in again after Contact refused the saved password."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the new password."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            _, errors = await self._async_check(
                entry.data[CONF_EMAIL], user_input[CONF_PASSWORD]
            )
            if not errors:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=PASSWORD_SCHEMA,
            description_placeholders={"email": entry.data[CONF_EMAIL]},
            errors=errors,
        )


class ContactEnergyOptionsFlow(OptionsFlowWithReload):
    """Handle the settings, setting the login up again if they change."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask whether usage costs should include GST."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                OPTIONS_SCHEMA, self.config_entry.options
            ),
        )
