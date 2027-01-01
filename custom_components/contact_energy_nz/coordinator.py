"""Fetches account details and usage on a schedule."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncGenerator, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
import logging
from typing import Any, NamedTuple

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import TOO_MANY_REQUESTS, CannotConnect, ContactEnergyClient, InvalidAuth
from .const import (
    BROADBAND_RECENT_DAYS,
    CONF_ACCOUNTS,
    CONF_HISTORY_DONE,
    CONF_INCLUDE_GST,
    DOMAIN,
    HISTORY_DAYS,
    MAX_ACCOUNTS,
    MAX_FAILED_DAYS,
    MAX_SERVICES,
    MAX_STALLED_UPDATES,
    NZ_TIME_ZONE,
    RANGE_DAYS,
    RECENT_DAYS,
    REQUEST_COOLDOWN,
    REQUEST_SPACING,
    RETRY_INTERVAL,
    SAVE_HOURS,
    UPDATE_INTERVAL,
)
from .history import (
    async_broadband_days,
    async_complete_days,
    async_flush,
    async_last_hour,
    async_store,
    async_store_broadband,
)
from .models import (
    BROADBAND,
    OTHER,
    AccountData,
    Bill,
    Broadband,
    Contract,
    Plan,
    Usage,
    UsageData,
    account_ids,
    identifier,
    lookup,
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


class _Coordinator[DataT](DataUpdateCoordinator[DataT]):
    """Updates on a schedule, and sooner after a problem."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ContactEnergyConfigEntry,
        client: ContactEnergyClient,
        name: str,
    ) -> None:
        """Initialise."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {name}",
            update_interval=UPDATE_INTERVAL,
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=REQUEST_COOLDOWN, immediate=True
            ),
        )
        self.client = client
        # Whether this update has had a problem, and how many in a row have
        self._problem = False
        self._problems = 0

    async def _async_update_data(self) -> DataT:
        self._problem = False
        try:
            return await self._async_read()
        except InvalidAuth as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except CannotConnect as err:
            self._problem = True
            raise UpdateFailed(str(err)) from err
        except Exception:
            # Home Assistant's database may have been unavailable, for example.
            self._problem = True
            raise
        finally:
            # Try again soon, then less and less often if the problem lasts.
            self._problems = self._problems + 1 if self._problem else 0
            self.update_interval = (
                min(RETRY_INTERVAL * 2 ** min(self._problems - 1, 10), UPDATE_INTERVAL)
                if self._problem
                else UPDATE_INTERVAL
            )

    async def _async_read(self) -> DataT:
        raise NotImplementedError

    def _do_without(self, what: str, err: CannotConnect) -> None:
        """Note that part of an update failed without stopping the rest."""
        _LOGGER.debug("%s unavailable: %s", what, err)
        self._problem = True

    def _remember(self, key: str, value: list[str]) -> None:
        """Keep something with the login, so that it outlasts a restart."""
        entry = self.config_entry
        if entry.data.get(key, []) != value:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, key: value}
            )


def accounts_shown(hass: HomeAssistant, before: ConfigEntry | None = None) -> set[str]:
    """Return the accounts that logins show, or only logins added before another.

    People who share an account can each add their own login. Whichever was added
    first shows it, as the same sensors can't exist twice.
    """
    shown: set[str] = set()
    for entry in hass.config_entries.async_entries(DOMAIN):
        if before is not None and entry.entry_id == before.entry_id:
            break
        if entry.disabled_by is None:
            shown.update(entry.data.get(CONF_ACCOUNTS, []))
    return shown


class _Answer(NamedTuple):
    """What Contact said about one account."""

    detail: dict[str, Any]
    bill: Bill | None
    plans: list[dict[str, Any]]
    plans_complete: bool


class AccountCoordinator(_Coordinator[AccountData]):
    """Fetches balances, bills, contracts and plans."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ContactEnergyConfigEntry,
        client: ContactEnergyClient,
    ) -> None:
        """Initialise."""
        super().__init__(hass, entry, client, "account")
        # Device registry ids by account id, filled in when accounts are found.
        self.device_ids: dict[str, str] = {}
        # Ids of the accounts and services found since this login was set up
        self._accounts: set[str] = set()
        self._services: set[str] = set()
        # Days that Contact has no broadband usage for, by account id
        self._no_broadband: dict[str, set[date]] = {}

    async def _async_read(self) -> AccountData:
        first = await self.client.async_get_account()
        found = account_ids(first)
        taken = accounts_shown(self.hass, before=self.config_entry)
        ids = [account_id for account_id in found if account_id not in taken]
        ids = _first_ones(ids, self._accounts, MAX_ACCOUNTS, "accounts")
        self._remember(CONF_ACCOUNTS, ids)
        # Each answer can take seconds, so ask about all the accounts together.
        answers = {
            account_id: answer
            for account_id, answer in zip(
                ids,
                await asyncio.gather(*(self._async_account(i, first) for i in ids)),
                strict=True,
            )
            if answer is not None
        }
        if not found or (ids and not answers):
            raise CannotConnect("Contact Energy returned no account details")

        data = AccountData(accounts={}, contracts={}, plans={})
        for account_id, answer in answers.items():
            data.accounts[account_id] = answer.detail
            if answer.bill is not None:
                data.bills[account_id] = answer.bill
            for contract in parse_contracts(account_id, answer.detail):
                data.contracts[contract.contract_id] = contract
        self._add_plans(data, answers)
        services = _first_ones(data.contracts, self._services, MAX_SERVICES, "services")
        data.contracts = {i: data.contracts[i] for i in services}
        # Only ask about broadband where there is something besides energy.
        others = dict.fromkeys(
            c.account_id for c in data.contracts.values() if not c.is_energy
        )
        usage = await asyncio.gather(*(self._async_broadband(i) for i in others))
        for account_id, broadband in zip(others, usage, strict=True):
            if broadband is not None:
                data.broadband[account_id] = broadband
        return data

    async def _async_account(
        self, account_id: str, first: dict[str, Any]
    ) -> _Answer | None:
        """Read one account; one that fails mustn't stop the rest."""
        detail = first.get("accountDetail")
        if identifier(lookup(detail, "id")) != account_id:
            try:
                detail = (await self.client.async_get_account(account_id)).get(
                    "accountDetail"
                )
            except CannotConnect as err:
                self._do_without("One account", err)
                detail = self.data.accounts.get(account_id) if self.data else None
            if not isinstance(detail, dict):
                return None
        bill, (plans, complete) = await asyncio.gather(
            self._async_bill(account_id), self.client.async_get_plans(account_id)
        )
        if not complete:
            self._problem = True
        return _Answer(detail, bill, plans, complete)

    async def _async_bill(self, account_id: str) -> Bill | None:
        """Read the latest bill, or return the previous one if that fails."""
        try:
            response = await self.client.async_get_bill(account_id)
        except CannotConnect as err:
            self._do_without("Bill", err)
            return self.data.bills.get(account_id) if self.data else None
        return parse_bill(response) if response else None

    def _add_plans(self, data: AccountData, answers: dict[str, _Answer]) -> None:
        """Add plan details, and the services that are only listed with them."""
        energy_ids = {c.contract_id for c in data.contracts.values() if c.is_energy}
        for account_id, answer in answers.items():
            for plans in answer.plans:
                merge_plans(data.plans, plans, energy_ids)
            if not answer.plans_complete and self.data:
                # Keep what the failed request gave last time.
                for contract in self.data.contracts.values():
                    old = self.data.plans.get(contract.contract_id)
                    if contract.account_id == account_id and old:
                        data.plans.setdefault(contract.contract_id, Plan()).fill_from(
                            old
                        )
            for contract_id, plan in data.plans.items():
                kind = BROADBAND if plan.service == BROADBAND else OTHER
                data.contracts.setdefault(
                    contract_id, Contract(contract_id, account_id, kind, {})
                )

    async def _async_broadband(self, account_id: str) -> Broadband | None:
        """Read broadband usage, or return the previous figures if that fails."""
        today = dt_util.now(NZ_TIME_ZONE).date()
        recent = today - timedelta(days=BROADBAND_RECENT_DAYS)
        limit = today - timedelta(days=HISTORY_DAYS)
        stored = await async_broadband_days(self.hass, account_id, limit)
        nothing = self._no_broadband.setdefault(account_id, set())
        # One request can cover any number of days, so go back to the first gap.
        missing = [
            day
            for day in _days_between(min(stored, default=limit), recent)
            if day not in stored and day not in nothing
        ]
        try:
            # Ignore anything outside the days that could be asked for.
            periods, days = [
                {
                    day: used
                    for day, used in parse_broadband(answer, NZ_TIME_ZONE).items()
                    if limit <= day <= today
                }
                for answer in await asyncio.gather(
                    self.client.async_get_broadband(
                        account_id, "monthly", today - timedelta(days=100), today
                    ),
                    self.client.async_get_broadband(
                        account_id, "daily", min(missing, default=recent), today
                    ),
                )
            ]
        except CannotConnect as err:
            self._do_without("Broadband usage", err)
            return self.data.broadband.get(account_id) if self.data else None
        nothing.update(day for day in missing if day not in days)
        # Today's figure is still growing. Older ones are final once stored.
        days = {
            day: used
            for day, used in days.items()
            if day < today and (day >= recent or day not in stored)
        }
        await async_store_broadband(self.hass, account_id, days)
        return Broadband(periods, days) if periods or days else None


@dataclass
class _History:
    """What is known about one service's hourly history."""

    # As stored when this update started: the days with nothing missing, and the
    # newest day with anything
    complete: set[date] = field(default_factory=set)
    newest: date | None = None
    # Since Home Assistant started: older days that Contact has answered for, even
    # if it had nothing, and how often asking for a day on its own has failed
    answered: set[date] = field(default_factory=set)
    failures: Counter[date] = field(default_factory=Counter)
    # When a whole month was last read again, and older days were last asked for
    month_read: date | None = None
    older_tried: date | None = None
    # Updates in a row that got no further with older days because of errors
    stalled: int = 0


class _Request(NamedTuple):
    """Days to ask for together, and those to ask for singly if left out."""

    first: date
    last: date
    needed: list[date]


class UsageCoordinator(_Coordinator[dict[str, UsageData]]):
    """Fetches usage and stores its hourly history."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ContactEnergyConfigEntry,
        client: ContactEnergyClient,
        account: AccountCoordinator,
    ) -> None:
        """Initialise."""
        super().__init__(hass, entry, client, "usage")
        self.account = account
        # Changing this sets the login up again, so it stays the same from here on.
        self.include_gst: bool = entry.options.get(CONF_INCLUDE_GST, False)
        # By contract id
        self._history: dict[str, _History] = {}

    def _contracts(self) -> list[Contract]:
        return [c for c in self.account.data.contracts.values() if c.is_energy]

    def has_new_contract(self) -> bool:
        """Whether a service has appeared since the last update."""
        return self.data is not None and any(
            c.contract_id not in self.data for c in self._contracts()
        )

    async def _async_read(self) -> dict[str, UsageData]:
        # If the GST setting has changed, show that straight away, whatever Contact
        # answers. While Home Assistant starts, this would hold up the sensors.
        if self.hass.state is CoreState.running:
            await async_flush(self.hass)
            for contract in self._contracts():
                await self._async_store(contract, {})
                await self._async_store(contract, {}, monthly=True)
            # Costs that are read again before this is saved could be converted twice.
            await async_flush(self.hass)

        previous = self.data or {}
        result: dict[str, UsageData] = {}
        errors: list[CannotConnect] = []
        # Another service can turn up meanwhile, and asking for a second update then
        # may do nothing, so look again after each one.
        while contract := next(
            (c for c in self._contracts() if c.contract_id not in result), None
        ):
            old = previous.get(contract.contract_id, UsageData())
            new = UsageData(old.latest_day, old.day, old.months)
            result[contract.contract_id] = new
            try:
                await self._async_contract(contract, new)
            except CannotConnect as err:
                self._do_without(f"All {contract.kind} usage", err)
                errors.append(err)
            except Exception:
                # Some answers may not be saved, so ask for everything missing again.
                self._history.pop(contract.contract_id, None)
                raise
        if errors and len(errors) == len(result):
            raise errors[0]
        return result

    async def _async_contract(self, contract: Contract, data: UsageData) -> None:
        """Update one service, raising an error only if all of it fails."""
        months_failed = False
        try:
            data.months = await self._async_months(contract) or data.months
        except CannotConnect as err:
            # Smart meters still have their hours; others have nothing else.
            if not contract.hourly:
                raise
            self._do_without("Monthly usage", err)
            months_failed = True
        else:
            # Show values now, as the first import can take several minutes.
            self._publish(contract, data)
        if not contract.hourly:
            await self._async_save_months(contract, data.months)
            return

        history = await self._async_history(contract)
        try:
            await self._async_newest(contract, data, history)
        except CannotConnect as err:
            if months_failed:
                raise
            self._do_without("Recent usage", err)
            if err.status == TOO_MANY_REQUESTS:
                return
            # After a service closes, only its older days may work.
        await self._async_fill(contract, data, history)

    def _publish(self, contract: Contract, data: UsageData) -> None:
        self.data = {**(self.data or {}), contract.contract_id: data}
        # The last update may have failed, which would keep these from showing.
        self.last_update_success = True
        self.async_update_listeners()

    async def _async_months(self, contract: Contract) -> dict[date, Usage]:
        today = dt_util.now(NZ_TIME_ZONE).date()
        first = (today - timedelta(days=HISTORY_DAYS)).replace(day=1)
        rows = await self.client.async_get_usage(
            contract.account_id, contract.contract_id, "monthly", first, today
        )
        # Ignore anything outside the months that were asked for.
        return {
            month: usage
            for month, usage in parse_months(rows, self.include_gst).items()
            if first <= month <= today
        }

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
            await self._async_store(contract, hours, monthly=True)

    async def _async_history(self, contract: Contract) -> _History:
        """Look up what is stored now."""
        contract_id = contract.contract_id
        today = dt_util.now(NZ_TIME_ZONE).date()
        history = self._history.setdefault(contract_id, _History())
        last = await async_last_hour(self.hass, contract_id)
        if last is None:
            # Nothing is stored yet, or Home Assistant's database was reset.
            self._set_done(contract_id, False)
            if history.newest is not None:
                # It was deleted since the last update, so ask for all of it again.
                history = self._history[contract_id] = _History()
        history.newest = last.astimezone(NZ_TIME_ZONE).date() if last else None
        history.complete = await async_complete_days(
            self.hass, contract_id, today - timedelta(days=HISTORY_DAYS)
        )
        return history

    def _set_done(self, contract_id: str, done: bool) -> None:
        """Remember whether Contact has nothing older than the oldest stored day."""
        ids = set(self.config_entry.data.get(CONF_HISTORY_DONE, []))
        ids = ids | {contract_id} if done else ids - {contract_id}
        self._remember(CONF_HISTORY_DONE, sorted(ids))

    async def _async_newest(
        self, contract: Contract, data: UsageData, history: _History
    ) -> None:
        """Read the newest days again, as they may have changed."""
        today = dt_util.now(NZ_TIME_ZONE).date()
        recent = _days_between(today - timedelta(days=RECENT_DAYS), today)
        # Once a day, read a whole month again for late costs and corrections.
        whole_month = bool(history.complete) and history.month_read != today
        start = today - timedelta(days=RANGE_DAYS) if whole_month else recent[0]
        incomplete = [
            day
            for day in _days_between(start, recent[0])
            if day not in history.complete
        ]
        requests = [_Request(start, recent[-1], incomplete + recent)]
        last = history.newest
        if data.day is None and last is not None and last < recent[0]:
            # A service that has closed still shows its last day.
            requests.insert(0, _Request(last, last, [last]))

        hours: dict[datetime, Usage] = {}
        try:
            async for found in self._async_collect(contract, requests, history):
                hours.update(found)
        except CannotConnect:
            # Days that aren't published yet may give errors rather than nothing.
            if not hours:
                raise
        finally:
            # These may still be published, whatever the answer was.
            history.answered.difference_update(recent)
        if whole_month:
            history.month_read = today
        if hours:
            await self._async_keep(contract, data, hours)

    async def _async_fill(
        self, contract: Contract, data: UsageData, history: _History
    ) -> None:
        """Ask for any older days that are missing, saving them along the way."""
        today = dt_util.now(NZ_TIME_ZONE).date()
        recent = today - timedelta(days=RECENT_DAYS)
        first = today - timedelta(days=HISTORY_DAYS)
        done = contract.contract_id in self.config_entry.data.get(CONF_HISTORY_DONE, [])
        if done:
            first = min(history.complete, default=recent)
        missing = [
            day
            for day in _days_between(first, recent)
            if day not in history.complete and day not in history.answered
        ]
        if history.stalled >= MAX_STALLED_UPDATES and history.older_tried == today:
            return
        history.older_tried = today

        # Days that failed least go first, so that others can't hold them up. If the
        # last try got nowhere, work the other way, as a service that has closed may
        # give errors for every day since.
        by_failures: dict[int, list[date]] = {}
        for day in missing:
            by_failures.setdefault(history.failures[day], []).append(day)
        requests = [
            request
            for _, days in sorted(by_failures.items())
            for request in _group(days, newest_first=history.stalled % 2 == 0)
        ]
        answered_before = len(history.answered)
        unsaved: dict[datetime, Usage] = {}
        try:
            async for hours in self._async_collect(contract, requests, history):
                unsaved.update(hours)
                if len(unsaved) >= SAVE_HOURS:
                    await self._async_keep(contract, data, unsaved)
                    unsaved = {}
        except CannotConnect as err:
            _LOGGER.debug("Older history stopped early: %s", err)
        if unsaved:
            await self._async_keep(contract, data, unsaved)

        if history.answered.issuperset(missing):
            history.stalled = 0
            if not done and (history.newest is not None or data.latest_day is not None):
                # This outlasts a crash, so wait until the days it covers are saved.
                await async_flush(self.hass)
                self._set_done(contract.contract_id, True)
        elif len(history.answered) > answered_before:
            history.stalled = 0
            self._problem = True
        else:
            # Contact may never answer for some days, so don't keep asking as often.
            history.stalled += 1
            self._problem = history.stalled < MAX_STALLED_UPDATES or self._problem

    async def _async_collect(
        self, contract: Contract, requests: Iterable[_Request], history: _History
    ) -> AsyncGenerator[dict[datetime, Usage]]:
        """Yield the hours that Contact has for some days.

        Contact may answer a range with only part of it, or not at all, so needed
        days that it leaves out are asked for one at a time. Raises the error if
        several of those fail in a row.
        """
        failed = 0
        for first, last, needed in requests:
            left = needed
            range_answered = False
            if first != last:
                try:
                    hours = await self._async_days(contract, first, last)
                except CannotConnect as err:
                    if err.status == TOO_MANY_REQUESTS:
                        raise
                    _LOGGER.debug("Fetching one day at a time instead: %s", err)
                else:
                    range_answered = True
                    failed = 0
                    found = _days_of(hours)
                    history.answered.update(found.intersection(needed))
                    left = [day for day in needed if day not in found]
                    if hours:
                        yield hours

            for run in _runs(left):
                # If the range was answered, and both ends and the middle of a run
                # that it left out are empty too, believe it about the others.
                checks = [run[0], run[-1], run[len(run) // 2]]
                doubts = len(checks) if range_answered else len(run)
                days = list(dict.fromkeys(checks + run))
                for position, day in enumerate(days):
                    if not doubts:
                        history.answered.update(days[position:])
                        break
                    await asyncio.sleep(REQUEST_SPACING)
                    try:
                        hours = await self._async_days(contract, day, day)
                    except CannotConnect as err:
                        history.failures[day] += 1
                        failed += 1
                        if failed >= MAX_FAILED_DAYS or err.status == TOO_MANY_REQUESTS:
                            raise
                        continue
                    failed = 0
                    history.answered.add(day)
                    if hours:
                        doubts = len(days)
                        yield hours
                    else:
                        doubts -= 1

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
            for start, usage in parse_hours(rows, self.include_gst).items()
            if first_day <= start.astimezone(NZ_TIME_ZONE).date() <= last_day
        }

    async def _async_keep(
        self, contract: Contract, data: UsageData, hours: dict[datetime, Usage]
    ) -> None:
        """Show the newest day if it is new, and store every hour."""
        newest = max(_days_of(hours))
        if data.latest_day is None or newest >= data.latest_day:
            data.latest_day = newest
            data.day = total(
                [
                    usage
                    for start, usage in hours.items()
                    if start.astimezone(NZ_TIME_ZONE).date() == newest
                ]
            )
            # Storing waits until Home Assistant has started, so show this first.
            self._publish(contract, data)
        # Totals carry on from what is stored, so earlier writes must be finished.
        await async_flush(self.hass)
        await self._async_store(contract, hours)

    async def _async_store(
        self, contract: Contract, hours: dict[datetime, Usage], monthly: bool = False
    ) -> None:
        """Store some hours, and convert what is there if the GST setting changed."""
        contract_id = contract.contract_id
        name = f"Contact Energy {contract_id}"
        if monthly:
            contract_id, name = f"{contract_id}_monthly", f"{name} monthly"
        await async_store(self.hass, contract_id, name, hours, self.include_gst)


def _first_ones(ids: Iterable[str], seen: set[str], limit: int, what: str) -> list[str]:
    """Return the ids that are among the first ones ever seen, up to a limit.

    Counts those from earlier answers too, in case every answer has different ones.
    """
    found = list(ids)
    for item in found:
        if len(seen) < limit:
            seen.add(item)
    allowed = [item for item in found if item in seen]
    if len(allowed) < len(found):
        _LOGGER.warning("Only the first %s %s on this login are shown", limit, what)
    return allowed


def _days_between(first: date, end: date) -> list[date]:
    """Return the days from first up to, but not including, end."""
    return [first + timedelta(days=n) for n in range((end - first).days)]


def _days_of(hours: Iterable[datetime]) -> set[date]:
    """Return the New Zealand days that some hours fall on."""
    return {start.astimezone(NZ_TIME_ZONE).date() for start in hours}


def _runs(days: list[date]) -> list[list[date]]:
    """Split days that are in order wherever they aren't consecutive."""
    runs: list[list[date]] = []
    for day in days:
        if runs and abs((day - runs[-1][-1]).days) == 1:
            runs[-1].append(day)
        else:
            runs.append([day])
    return runs


def _group(days: list[date], newest_first: bool) -> list[_Request]:
    """Put days into as few requests as possible."""
    groups: list[list[date]] = []
    for day in sorted(days, reverse=newest_first):
        if groups and abs((day - groups[-1][0]).days) < RANGE_DAYS:
            groups[-1].append(day)
        else:
            groups.append([day])
    return [_Request(min(group), max(group), group) for group in groups]
