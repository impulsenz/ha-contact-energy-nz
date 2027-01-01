"""Stores hourly usage as long-term statistics for the Energy dashboard.

Contact publishes usage a day or more late. A normal sensor would record it at
the time it arrived, so it is written to the hours it was actually used instead.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, date, datetime, time

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy, UnitOfInformation
from homeassistant.core import HomeAssistant
from homeassistant.util import slugify
from homeassistant.util.unit_conversion import EnergyConverter, InformationConverter

from .const import DOMAIN, NZ_TIME_ZONE
from .models import Usage, running_totals

# Usage field, statistic id suffix, name and whether it is money
SERIES = (
    ("energy", "consumption", "consumption", False),
    ("cost", "cost", "cost excl. GST", True),
    ("offpeak_energy", "offpeak_consumption", "off-peak consumption", False),
    ("offpeak_cost", "offpeak_cost", "off-peak cost excl. GST", True),
    ("free_energy", "free_consumption", "free consumption", False),
)


def statistic_id(contract_id: str, suffix: str) -> str:
    """Return the id of one of a contract's statistics."""
    return f"{DOMAIN}:{slugify(contract_id)}_{suffix}"


async def async_last_hour(hass: HomeAssistant, contract_id: str) -> datetime | None:
    """Return the newest hour stored for a contract."""
    last = await _async_last(hass, statistic_id(contract_id, "consumption"))
    return None if last is None else last[0]


async def _async_last(
    hass: HomeAssistant, stat_id: str
) -> tuple[datetime, float] | None:
    """Return the start and running total of a statistic's newest hour."""
    found = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, stat_id, True, {"sum"}
    )
    if not found.get(stat_id):
        return None
    row = found[stat_id][0]
    return datetime.fromtimestamp(row["start"], UTC), row.get("sum") or 0.0


async def async_complete_days(
    hass: HomeAssistant, contract_id: str, since: date
) -> set[date]:
    """Return the days with nothing missing from a contract's stored history."""
    usage, costs = [
        await get_instance(hass).async_add_executor_job(
            _rows_by_day, hass, statistic_id(contract_id, suffix), since
        )
        for suffix in ("consumption", "cost")
    ]
    # Contact can publish a day's cost later than its usage, or never give costs.
    first_cost = min(costs, default=date.max)
    return {
        day
        for day, hours in usage.items()
        # The day that daylight saving starts has 23 hours.
        if hours >= 23 and (day in costs or day < first_cost)
    }


async def async_broadband_days(
    hass: HomeAssistant, account_id: str, since: date
) -> set[date]:
    """Return the days with an account's broadband usage stored."""
    return set(
        await get_instance(hass).async_add_executor_job(
            _rows_by_day, hass, statistic_id(account_id, "broadband"), since
        )
    )


def _rows_by_day(hass: HomeAssistant, stat_id: str, since: date) -> Counter[date]:
    found = statistics_during_period(
        hass,
        datetime.combine(since, time(), NZ_TIME_ZONE).astimezone(UTC),
        None,
        {stat_id},
        # Days would start at midnight in Home Assistant's time zone, not Contact's.
        "hour",
        None,
        {"state"},
    )
    return Counter(
        datetime.fromtimestamp(row["start"], NZ_TIME_ZONE).date()
        for row in found.get(stat_id, [])
    )


async def async_flush(hass: HomeAssistant) -> None:
    """Wait until statistics written earlier can be read back.

    Waits for Home Assistant to finish starting, so never call it during setup.
    """
    await get_instance(hass).async_block_till_done()


async def async_store(
    hass: HomeAssistant,
    contract_id: str,
    name: str,
    window_start: datetime,
    hours: dict[datetime, Usage],
) -> None:
    """Write hours on or after window_start, updating the totals that follow."""
    for attribute, suffix, label, is_money in SERIES:
        fresh = {
            start: value
            for start, usage in hours.items()
            if (value := getattr(usage, attribute)) is not None
        }
        await _async_write(
            hass,
            statistic_id(contract_id, suffix),
            f"{name} {label}",
            "NZD" if is_money else UnitOfEnergy.KILO_WATT_HOUR,
            None if is_money else EnergyConverter.UNIT_CLASS,
            window_start,
            fresh,
        )


async def async_store_broadband(
    hass: HomeAssistant, account_id: str, days: dict[date, float]
) -> None:
    """Write daily broadband usage, in GB, at the start of each day."""
    if not days:
        return
    fresh = {
        datetime.combine(day, time(), NZ_TIME_ZONE).astimezone(UTC): used
        for day, used in days.items()
    }
    await _async_write(
        hass,
        statistic_id(account_id, "broadband"),
        f"Contact Energy {account_id} broadband",
        UnitOfInformation.GIGABYTES,
        InformationConverter.UNIT_CLASS,
        min(fresh),
        fresh,
    )


async def _async_write(
    hass: HomeAssistant,
    stat_id: str,
    name: str,
    unit: str,
    unit_class: str | None,
    window_start: datetime,
    fresh: dict[datetime, float],
) -> None:
    last = await _async_last(hass, stat_id)
    if not fresh or (last is None and not any(fresh.values())):
        # Don't create, for example, an off-peak series on a flat-rate plan.
        return
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        window_start,
        None,
        {stat_id},
        "hour",
        None,
        {"state", "sum"},
    )
    existing = [
        (
            datetime.fromtimestamp(row["start"], UTC),
            row.get("state") or 0.0,
            row.get("sum") or 0.0,
        )
        for row in found.get(stat_id, [])
    ]
    rows = running_totals(existing, fresh, last[1] if last else 0.0)
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=name,
            source=DOMAIN,
            statistic_id=stat_id,
            unit_class=unit_class,
            unit_of_measurement=unit,
        ),
        [StatisticData(start=s, state=v, sum=t) for s, v, t in rows],
    )
