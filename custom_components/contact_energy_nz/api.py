"""Client for the private API behind Contact Energy's customer website.

The API is undocumented, so every response is treated as untrusted. This module
deliberately imports nothing from Home Assistant: scripts/probe.py uses it alone.
"""

from __future__ import annotations

import asyncio
from datetime import date
import logging
import re
import time
from typing import Any
from urllib.parse import quote

import aiohttp

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://api.contact-digital-prod.net"

# Contact's website sends one of these to every visitor's browser. They identify
# the app, not a customer, and are not secrets. Contact can rotate them.
APP_KEYS = (
    "z840P4lQCH9TqcjC9L2pP157DZcZJMcr5tVQCvyx",
    "kbIthASA7e1M3NmpMdGrn2Yqe0yHcCjL4QNPSUij",
)

REQUEST_TIMEOUT = 30
# Most different answers remembered for each endpoint.
MAX_SHAPES = 6
# Sign in again once a token is this old, in seconds.
TOKEN_MAX_AGE = 25 * 60
# An error on a token younger than this is not blamed on the token.
TOKEN_FRESH = 60


class ContactEnergyError(Exception):
    """Base error."""


class CannotConnect(ContactEnergyError):
    """Contact could not be reached, or gave an unusable answer."""


class InvalidAuth(ContactEnergyError):
    """Contact refused the email address or password."""


class ContactEnergyClient:
    """Signs in and reads one customer's data."""

    def __init__(
        self, session: aiohttp.ClientSession, email: str, password: str
    ) -> None:
        """Initialise; nothing is sent until the first request."""
        self._http = session
        self._email = email
        self._password = password
        self._token: str | None = None
        self._token_time = 0.0
        self._business_partner: str | None = None
        self._app_key = APP_KEYS[0]
        self._refused = False
        self._login_lock = asyncio.Lock()
        # The different answers seen from each endpoint, as field names and types.
        # Never holds values, so it is safe to put in diagnostics.
        self.shapes: dict[str, list[Any]] = {}

    async def async_login(self, stale_token: str | None = None) -> None:
        """Sign in, unless another task has already replaced stale_token."""
        async with self._login_lock:
            if self._token is not None and self._token != stale_token:
                return
            # Repeating a refused password could lock the customer's account.
            if self._refused:
                raise InvalidAuth("The email address or password was refused")
            self._token = None
            await self._async_sign_in()

    async def _async_sign_in(self) -> None:
        status, data = 0, None
        keys = [self._app_key, *(k for k in APP_KEYS if k != self._app_key)]
        for key in keys:
            status, data = await self._async_send(
                "POST",
                "/login/v2",
                "login",
                headers={"x-api-key": key},
                json={"username": self._email, "password": self._password},
            )
            # 403 is the gateway rejecting the app key, not the password.
            if status != 403:
                self._app_key = key
                break
        if status == 401:
            self._refused = True
            raise InvalidAuth("The email address or password was refused")
        token = data.get("token") if isinstance(data, dict) else None
        if status != 200 or not isinstance(token, str) or not token:
            raise CannotConnect(f"Sign-in failed (HTTP {status})")
        self._token = token
        self._token_time = time.monotonic()
        partner = data.get("bp")
        self._business_partner = str(partner) if partner else None

    async def _async_send(
        self, method: str, path: str, name: str, **kwargs: Any
    ) -> tuple[int, Any]:
        """Send one request. Errors never include the URL, which holds ids."""
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                async with self._http.request(
                    method, BASE_URL + path, allow_redirects=False, **kwargs
                ) as response:
                    status = response.status
                    data = None
                    if status == 200:
                        data = await response.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            raise CannotConnect(f"{name}: {type(err).__name__}") from None
        _LOGGER.debug("%s returned HTTP %s", name, status)
        # Accounts on one login can differ, so keep each kind of answer.
        shape = describe(data) if status == 200 else f"HTTP {status}"
        seen = self.shapes.setdefault(name, [])
        if shape not in seen and len(seen) < MAX_SHAPES:
            seen.append(shape)
        return status, data

    async def _async_call(
        self, method: str, path: str, name: str, params: dict[str, str] | None = None
    ) -> Any:
        """Send an authenticated request, renewing the token once if needed."""
        if time.monotonic() - self._token_time > TOKEN_MAX_AGE:
            await self.async_login(stale_token=self._token)
        elif self._token is None:
            await self.async_login()

        for attempt in range(2):
            token = self._token
            if token is None:
                raise CannotConnect("Not signed in")
            status, data = await self._async_send(
                method,
                path,
                name,
                params=params or {},
                headers={
                    "x-api-key": self._app_key,
                    "session": token,
                    "authorization": token,
                },
            )
            if status == 200:
                return data
            if status in (204, 404):
                return None
            # Contact can answer an expired token with a 5xx rather than a 401.
            may_be_stale = status in (401, 403) or status >= 500
            token_age = time.monotonic() - self._token_time
            if attempt or not may_be_stale or token_age < TOKEN_FRESH:
                break
            await self.async_login(stale_token=token)
        raise CannotConnect(f"{name} failed (HTTP {status})")

    async def async_get_account(self, account_id: str | None = None) -> dict[str, Any]:
        """Return one account's details, and a summary of all of them."""
        params = {"ba": account_id} if account_id else None
        data = await self._async_call("GET", "/accounts/v2", "accounts", params)
        if not isinstance(data, dict):
            raise CannotConnect("accounts: unexpected response")
        return data

    async def async_get_plans(self, account_id: str) -> list[dict[str, Any]]:
        """Return the plan responses available; an empty list if none are."""
        plans = []
        for path, name in (
            ("/usage/v2/plan-details", "plan_details"),
            ("/panel-plans/v2", "panel_plans"),
        ):
            try:
                data = await self._async_call("GET", path, name, {"ba": account_id})
            except CannotConnect as err:
                _LOGGER.debug("Plan details unavailable: %s", err)
                continue
            if isinstance(data, dict):
                plans.append(data)
        return plans

    async def async_get_usage(
        self, account_id: str, contract_id: str, interval: str, start: date, end: date
    ) -> list[dict[str, Any]]:
        """Return usage records; empty if none are published for the dates."""
        data = await self._async_call(
            "POST",
            f"/usage/v2/{quote(contract_id, safe='')}",
            f"usage_{interval}",
            {
                # Costs are only returned when the account is given.
                "ba": account_id,
                "interval": interval,
                "from": start.isoformat(),
                "to": end.isoformat(),
            },
        )
        if data is None:
            return []
        if not isinstance(data, list):
            raise CannotConnect("usage: unexpected response")
        return [row for row in data if isinstance(row, dict)]

    async def async_get_broadband(
        self, account_id: str, interval: str, start: date, end: date
    ) -> dict[str, Any] | None:
        """Return an account's broadband usage, or None if it has none.

        Monthly figures follow the account's billing periods.
        """
        data = await self._async_call(
            "GET",
            "/devoli/v2/bbusage",
            f"broadband_{interval}",
            {
                "ba": account_id,
                "range": interval,
                "start": start.isoformat(),
                "end": end.isoformat(),
            },
        )
        return data if isinstance(data, dict) else None

    async def async_get_bill(self, account_id: str) -> dict[str, Any] | None:
        """Return the latest bill, or None if there isn't one.

        It holds the customer's name and address, so callers must keep only the
        figures they need.
        """
        if self._business_partner is None:
            return None
        data = await self._async_call(
            "GET",
            "/interactive-bill",
            "interactive_bill",
            {"ba": account_id, "bp": self._business_partner},
        )
        return data if isinstance(data, dict) else None


_NUMERIC = re.compile(r"-?\d+(\.\d+)?")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}.*|\d{1,2} [A-Za-z]{3} \d{4}")
_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z_ ]*[0-9]{0,2}")


def describe(value: Any) -> Any:
    """Describe JSON by field name and type, leaving out every value."""
    if isinstance(value, dict):
        return {
            # A key that isn't a plain name could itself be an account number.
            (key if _FIELD_NAME.fullmatch(key) else "<key>"): describe(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        shapes: list[Any] = []
        for item in value:
            shape = describe(item)
            if shape not in shapes:
                shapes.append(shape)
        return shapes[:5]
    if value is None:
        return "null"
    if isinstance(value, str):
        if not value:
            return "text (empty)"
        if _NUMERIC.fullmatch(value):
            return "text (number)"
        if _DATE.fullmatch(value):
            return "text (date)"
        return "text"
    return type(value).__name__
