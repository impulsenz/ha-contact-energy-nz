"""Fetches account details and usage on a schedule."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import CannotConnect, ContactEnergyClient, InvalidAuth
from .const import (
    BACKFILL_DAYS,
    DOMAIN,
    MAX_FAILED_DAYS,
    MAX_FETCH_DAYS,
    NZ_TIME_ZONE,
    REFETCH_DAYS,
    REQUEST_SPACING,
    UPDATE_INTERVAL,
)
from .history import async_last_hour, async_store
from .models import (
    ELECTRICITY,
    OTHER,
    AccountData,
    Contract,
    Usage,
    UsageData,
    account_ids,
    parse_contracts,
    parse_hours,
    parse_months,
    parse_plan_names,
    total,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class ContactEnergyRuntime:
    """Objects shared by the platforms of one config entry."""

    client: ContactEnergyClient
    account: AccountCoordinator
    usage: UsageCoordinator


type ContactEnergyConfigEntry = ConfigEntry[ContactEnergyRuntime]


class AccountCoordinator(DataUpdateCoordinator[AccountData]):
    """Fetches balances, bills, contracts and plans."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ContactEnergyConfigEntry,
        client: ContactEnergyClient,
    ) -> None:
        """Initialise."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} account",
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client
        # Device registry ids by account id, filled in during setup.
        self.device_ids: dict[str, str] = {}

    async def _async_update_data(self) -> AccountData:
        try:
            first = await self.client.async_get_account()
            data = AccountData(accounts={}, contracts={}, plans={})
            for account_id in account_ids(first):
                detail = first.get("accountDetail")
                if not isinstance(detail, dict) or str(detail.get("id")) != account_id:
                    response = await self.client.async_get_account(account_id)
                    detail = response.get("accountDetail")
                if not isinstance(detail, dict):
                    continue
                data.accounts[account_id] = detail
                for contract in parse_contracts(account_id, detail):
                    data.contracts[contract.contract_id] = contract
                for plans in await self.client.async_get_plans(account_id):
                    data.plans.update(parse_plan_names(plans))
        except InvalidAuth as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except CannotConnect as err:
            raise UpdateFailed(str(err)) from err
        if not data.accounts:
            raise UpdateFailed("Contact Energy returned no account details")
        return data


class UsageCoordinator(DataUpdateCoordinator[dict[str, UsageData]]):
    """Fetches usage and stores its hourly history."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ContactEnergyConfigEntry,
        client: ContactEnergyClient,
        account: AccountCoordinator,
    ) -> None:
        """Initialise."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} usage",
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client
        self.account = account

    async def _async_update_data(self) -> dict[str, UsageData]:
        previous = self.data or {}
        result: dict[str, UsageData] = {}
        contracts = [c for c in self.account.data.contracts.values() if c.kind != OTHER]
        errors: list[CannotConnect] = []
        for contract in contracts:
            old = previous.get(contract.contract_id, UsageData())
            new = UsageData(old.latest_day, old.day, old.months)
            result[contract.contract_id] = new
            try:
                new.months = await self._async_months(contract) or old.months
                # Contact only has monthly figures for gas.
                if contract.kind == ELECTRICITY:
                    await self._async_hours(contract, new)
            except InvalidAuth as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except CannotConnect as err:
                _LOGGER.debug("No %s usage this time: %s", contract.kind, err)
                errors.append(err)
        if contracts and len(errors) == len(contracts):
            raise UpdateFailed(str(errors[0]))
        return result

    async def _async_months(self, contract: Contract) -> dict[date, Usage]:
        today = dt_util.now(NZ_TIME_ZONE).date()
        rows = await self.client.async_get_usage(
            contract.account_id,
            contract.contract_id,
            "monthly",
            today.replace(year=today.year - 1, day=1),
            today,
        )
        return parse_months(rows)

    async def _async_hours(self, contract: Contract, data: UsageData) -> None:
        """Fetch recent days one at a time and store their hours."""
        today = dt_util.now(NZ_TIME_ZONE).date()
        last = await async_last_hour(self.hass, contract.contract_id)
        if last is None:
            first_day = today - timedelta(days=BACKFILL_DAYS)
        else:
            first_day = max(
                last.astimezone(NZ_TIME_ZONE).date() - timedelta(days=REFETCH_DAYS),
                today - timedelta(days=MAX_FETCH_DAYS),
            )

        hours: dict[datetime, Usage] = {}
        failed = 0
        error: CannotConnect | None = None
        current = first_day
        while current < today:
            try:
                rows = await self.client.async_get_usage(
                    contract.account_id,
                    contract.contract_id,
                    "hourly",
                    current,
                    current,
                )
            except CannotConnect as err:
                failed += 1
                error = err
                if failed >= MAX_FAILED_DAYS:
                    break
            else:
                failed = 0
                # Ignore anything outside the day that was asked for.
                day_hours = {
                    start: usage
                    for start, usage in parse_hours(rows).items()
                    if start.astimezone(NZ_TIME_ZONE).date() == current
                }
                if day_hours:
                    hours.update(day_hours)
                    data.latest_day = current
                    data.day = total(list(day_hours.values()))
            current += timedelta(days=1)
            await asyncio.sleep(REQUEST_SPACING)

        if hours:
            await async_store(
                self.hass,
                contract.contract_id,
                f"Contact Energy {contract.contract_id}",
                datetime.combine(first_day, time(), NZ_TIME_ZONE),
                hours,
            )
        elif error is not None:
            raise error
