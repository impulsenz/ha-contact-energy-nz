"""Fetches account details and usage on a schedule."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import CannotConnect, ContactEnergyClient, InvalidAuth
from .const import (
    BACKFILL_DAYS,
    CONF_HISTORY_DONE,
    DOMAIN,
    HISTORY_DAYS,
    MAX_FAILED_DAYS,
    MAX_FETCH_DAYS,
    MAX_STALLED_UPDATES,
    NZ_TIME_ZONE,
    RANGE_DAYS,
    REFETCH_DAYS,
    REQUEST_SPACING,
    UPDATE_INTERVAL,
)
from .history import (
    async_first_hour,
    async_flush,
    async_has_broadband,
    async_last_hour,
    async_store,
    async_store_broadband,
)
from .models import (
    OTHER,
    AccountData,
    Broadband,
    Contract,
    Usage,
    UsageData,
    account_ids,
    merge_plans,
    parse_bill,
    parse_broadband,
    parse_contracts,
    parse_hours,
    parse_months,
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
            services: dict[str, str] = {}
            for account_id in account_ids(first):
                detail = first.get("accountDetail")
                if not isinstance(detail, dict) or str(detail.get("id")) != account_id:
                    detail = await self._async_other_account(account_id)
                if not isinstance(detail, dict):
                    continue
                data.accounts[account_id] = detail
                for contract in parse_contracts(account_id, detail):
                    data.contracts[contract.contract_id] = contract
                energy_ids = {
                    c.contract_id for c in data.contracts.values() if c.kind != OTHER
                }
                for plans in await self.client.async_get_plans(account_id):
                    merge_plans(data.plans, plans, energy_ids)
                    for contract_id in data.plans:
                        services.setdefault(contract_id, account_id)
                await self._async_bill(account_id, data)
            # Services such as broadband are only listed with the plans.
            for contract_id, account_id in services.items():
                if contract_id not in data.contracts:
                    data.contracts[contract_id] = Contract(
                        contract_id, account_id, OTHER, {}
                    )
            # Only ask about broadband where there is something besides energy.
            for account_id in dict.fromkeys(
                c.account_id
                for c in data.contracts.values()
                if c.kind == OTHER or c.details.get("broadband")
            ):
                await self._async_broadband(account_id, data)
        except InvalidAuth as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except CannotConnect as err:
            raise UpdateFailed(str(err)) from err
        if not data.accounts:
            raise UpdateFailed("Contact Energy returned no account details")
        return data

    async def _async_other_account(self, account_id: str) -> Any:
        """Read a further account; one that fails mustn't stop the rest."""
        try:
            response = await self.client.async_get_account(account_id)
        except CannotConnect as err:
            _LOGGER.debug("One account is unavailable: %s", err)
            return self.data.accounts.get(account_id) if self.data else None
        return response.get("accountDetail")

    async def _async_broadband(self, account_id: str, data: AccountData) -> None:
        """Read broadband usage, keeping the previous figures if that fails."""
        today = dt_util.now(NZ_TIME_ZONE).date()
        old = self.data.broadband.get(account_id) if self.data else None
        stored = await async_has_broadband(self.hass, account_id)
        try:
            periods, days = [
                parse_broadband(
                    await self.client.async_get_broadband(
                        account_id, interval, today - timedelta(days=age), today
                    ),
                    NZ_TIME_ZONE,
                )
                for interval, age in (
                    ("monthly", 100),
                    ("daily", 10 if stored else HISTORY_DAYS),
                )
            ]
        except CannotConnect as err:
            _LOGGER.debug("Broadband usage unavailable: %s", err)
            if old:
                data.broadband[account_id] = old
            return
        # Today's figure is still growing.
        days = {day: used for day, used in days.items() if day < today}
        await async_store_broadband(self.hass, account_id, days)
        if periods or days:
            data.broadband[account_id] = Broadband(periods, days)

    async def _async_bill(self, account_id: str, data: AccountData) -> None:
        """Read the latest bill, keeping the previous one if that fails."""
        try:
            response = await self.client.async_get_bill(account_id)
        except CannotConnect as err:
            _LOGGER.debug("Bill unavailable: %s", err)
            if self.data and account_id in self.data.bills:
                data.bills[account_id] = self.data.bills[account_id]
            return
        if response:
            data.bills[account_id] = parse_bill(response)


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
        # Updates in a row that found no older history, by contract id
        self._stalled: dict[str, int] = {}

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
                try:
                    new.months = await self._async_months(contract) or old.months
                except CannotConnect:
                    # Smart meters still have their hours; others have nothing else.
                    if not contract.hourly:
                        raise
                self._publish(contract, new)
                if contract.hourly:
                    await self._async_hours(contract, new)
                else:
                    await self._async_save_months(contract, new.months)
            except InvalidAuth as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except CannotConnect as err:
                _LOGGER.debug("No %s usage this time: %s", contract.kind, err)
                errors.append(err)
        if contracts and len(errors) == len(contracts):
            raise UpdateFailed(str(errors[0]))
        return result

    def _publish(self, contract: Contract, data: UsageData) -> None:
        """Show values now, as the first import can take several minutes."""
        self.data = {**(self.data or {}), contract.contract_id: data}
        self.async_update_listeners()

    async def _async_days(
        self, contract: Contract, first_day: date, last_day: date
    ) -> dict[datetime, Usage]:
        """Ask for some days' hours; empty if they aren't published."""
        rows = await self.client.async_get_usage(
            contract.account_id, contract.contract_id, "hourly", first_day, last_day
        )
        # Ignore anything outside the days that were asked for.
        return {
            start: usage
            for start, usage in parse_hours(rows).items()
            if first_day <= start.astimezone(NZ_TIME_ZONE).date() <= last_day
        }

    async def _async_preview(
        self, contract: Contract, data: UsageData, today: date
    ) -> None:
        """Find the newest published day before starting a long import."""
        for days_ago in range(1, REFETCH_DAYS + 1):
            day = today - timedelta(days=days_ago)
            try:
                hours = await self._async_days(contract, day, day)
            except CannotConnect:
                # The import retries this day and reports lasting problems.
                continue
            if hours:
                data.latest_day = day
                data.day = total(list(hours.values()))
                self._publish(contract, data)
                return

    async def _async_months(self, contract: Contract) -> dict[date, Usage]:
        today = dt_util.now(NZ_TIME_ZONE).date()
        rows = await self.client.async_get_usage(
            contract.account_id,
            contract.contract_id,
            "monthly",
            (today - timedelta(days=HISTORY_DAYS)).replace(day=1),
            today,
        )
        return parse_months(rows)

    async def _async_hours(self, contract: Contract, data: UsageData) -> None:
        """Fetch recent days and store their hours."""
        today = dt_util.now(NZ_TIME_ZONE).date()
        last = await async_last_hour(self.hass, contract.contract_id)
        if last is None:
            first_day = today - timedelta(days=BACKFILL_DAYS)
            await self._async_preview(contract, data, today)
        else:
            first_day = max(
                last.astimezone(NZ_TIME_ZONE).date() - timedelta(days=REFETCH_DAYS),
                today - timedelta(days=MAX_FETCH_DAYS),
            )

        hours: dict[datetime, Usage] = {}
        error: CannotConnect | None = None
        while first_day < today and error is None:
            last_day = min(
                first_day + timedelta(days=RANGE_DAYS - 1), today - timedelta(days=1)
            )
            found, error = await self._async_range(contract, first_day, last_day)
            hours.update(found)
            first_day = last_day + timedelta(days=1)

        if hours:
            newest = max(hours).astimezone(NZ_TIME_ZONE).date()
            if data.latest_day is None or newest >= data.latest_day:
                data.latest_day = newest
                data.day = total(
                    [
                        usage
                        for start, usage in hours.items()
                        if start.astimezone(NZ_TIME_ZONE).date() == newest
                    ]
                )
            await self._async_save(contract, hours)
            self._publish(contract, data)
        if error is not None:
            if not hours:
                raise error
            return
        await self._async_older(contract, today)

    async def _async_save_months(
        self, contract: Contract, months: dict[date, Usage]
    ) -> None:
        """Store each month's total at its start, where there is nothing finer.

        Kept apart from hourly history, in case a smart meter is fitted later.
        """
        if months:
            hours = {
                datetime.combine(month, time(), NZ_TIME_ZONE).astimezone(UTC): usage
                for month, usage in months.items()
            }
            await async_store(
                self.hass,
                f"{contract.contract_id}_monthly",
                f"Contact Energy {contract.contract_id} monthly",
                min(hours),
                hours,
            )

    async def _async_save(
        self, contract: Contract, hours: dict[datetime, Usage]
    ) -> None:
        await async_store(
            self.hass,
            contract.contract_id,
            f"Contact Energy {contract.contract_id}",
            min(hours),
            hours,
        )

    async def _async_older(self, contract: Contract, today: date) -> None:
        """Extend the history back to where Contact's records start, once."""
        entry = self.config_entry
        done = entry.data.get(CONF_HISTORY_DONE, [])
        stalled = self._stalled.get(contract.contract_id, 0)
        if contract.contract_id in done or stalled >= MAX_STALLED_UPDATES:
            return
        await async_flush(self.hass)
        oldest = await async_first_hour(self.hass, contract.contract_id)
        if oldest is None:
            return
        limit = today - timedelta(days=HISTORY_DAYS)
        last_day = oldest.astimezone(NZ_TIME_ZONE).date() - timedelta(days=1)
        hours: dict[datetime, Usage] = {}
        error: CannotConnect | None = None
        while last_day >= limit:
            first_day = max(limit, last_day - timedelta(days=RANGE_DAYS - 1))
            found, error = await self._async_range(contract, first_day, last_day)
            # Hours before a failure are kept, and the next update carries on.
            hours.update(found)
            if error is not None or not found:
                break
            last_day = first_day - timedelta(days=1)
        if hours:
            await self._async_save(contract, hours)
        if error is not None:
            _LOGGER.debug("Older history stopped early: %s", error)
            # Contact may never answer for days before its records begin.
            self._stalled[contract.contract_id] = 0 if hours else stalled + 1
            return
        self.hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_HISTORY_DONE: [*done, contract.contract_id]},
        )

    async def _async_range(
        self, contract: Contract, first_day: date, last_day: date
    ) -> tuple[dict[datetime, Usage], CannotConnect | None]:
        """Fetch hours for some days, and the error if that had to stop early.

        Contact may answer a range with only part of it, so days it left out are
        then asked for one at a time.
        """
        count = (last_day - first_day).days + 1
        missing = {first_day + timedelta(days=n) for n in range(count)}
        hours: dict[datetime, Usage] = {}
        try:
            hours = await self._async_days(contract, first_day, last_day)
            if not hours and count > 1:
                hours = await self._async_days(contract, last_day, last_day)
            if not hours:
                return {}, None
        except CannotConnect as err:
            _LOGGER.debug("Fetching one day at a time instead: %s", err)
        missing -= {start.astimezone(NZ_TIME_ZONE).date() for start in hours}

        failed = 0
        error: CannotConnect | None = None
        # Newest first, so an early stop leaves no gap after the oldest hour.
        for day in sorted(missing, reverse=True):
            await asyncio.sleep(REQUEST_SPACING)
            try:
                hours.update(await self._async_days(contract, day, day))
                failed = 0
            except CannotConnect as err:
                failed += 1
                error = err
                if failed >= MAX_FAILED_DAYS:
                    return hours, err
        return hours, None if hours else error
